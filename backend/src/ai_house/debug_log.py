"""Журнал отладки: значимые события и ошибки сервисов (миграция 0007).

`DebugLogStore` — общий контракт хранилища (PostgreSQL в продакшене, память
в тестах): append/list/cleanup. Нормализация единая для обоих хранилищ:
только JSON-значения, message ≤ 1000 символов, details сериализованный
≤ 16 КиБ с маркером `truncated`, allowlist полей (секреты, токены, пароли,
DSN/RTSP URL, cookie, изображения/base64, chat_id не попадают).

`DebugLogger` — fail-safe обёртка для кода сервисов: таймаут записи ~0.5 с,
любые ошибки журнала не пробрасываются в основной цикл, ошибка записи
печатается в stdout не чаще раза в минуту, дедупликация в памяти по
(source, dedup_key) с TTL и LRU ≤ 2048 (подавленные дубликаты считаются
и попадают в следующую запись как `suppressed_count`). Ключ дедупликации
фиксируется только после успешной записи в хранилище: сбой первой записи
не подавляет повторы в пределах TTL. При вытеснении ключа по LRU
накопленные для него suppressed не переносятся в следующую запись
(сбрасываются), но остаются учтёнными в общем `suppressed_count`.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from ai_house.db import Database, DatabaseError, db_operation

DebugLogLevel = Literal["info", "warning", "error"]

DEBUG_LOG_LEVELS: frozenset[str] = frozenset({"info", "warning", "error"})
DEBUG_LOG_SOURCE_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_DEBUG_LOG_SOURCE_RE = re.compile(DEBUG_LOG_SOURCE_PATTERN)
MAX_MESSAGE_LENGTH = 1000
MAX_DETAILS_BYTES = 16 * 1024
_DEFAULT_DEDUP_TTL_SECONDS = 60.0
_DEFAULT_DEDUP_MAX_ENTRIES = 2048
_DEFAULT_WRITE_TIMEOUT_SECONDS = 0.5
_DEFAULT_FAIL_REPORT_INTERVAL_SECONDS = 60.0
_MAX_DEPTH = 8
_SHRUNK_STRING_LIMIT = 1024

# Allowlist полей details: всё остальное (token/password/secret/dsn/url/
# cookie/chat_id/image/base64 и любые неизвестные ключи) отбрасывается.
ALLOWED_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "action",
        "actions",
        "alice_connected",
        "attempt",
        "attempts",
        "box",
        "camera",
        "cancelled_deliveries",
        "channel",
        "closed_episodes",
        "confidence",
        "count",
        "count_id",
        "decision",
        "delta",
        "delivery_size",
        "duration_seconds",
        "dwell_seconds",
        "eggs",
        "enabled",
        "end_reason",
        "ended_at",
        "endpoint",
        "episode_id",
        "episode_index",
        "error_code",
        "error_type",
        "event_id",
        "expected_zones",
        "first_seen_at",
        "frame_mode",
        "gap_seconds",
        "has_snapshot",
        "hen_present",
        "image_size",
        "incident_id",
        "key",
        "kind",
        "label",
        "last_seen_at",
        "match",
        "max_calls",
        "min_confidence",
        "model",
        "next_attempt_at",
        "notification_count",
        "occluded",
        "outcome",
        "previous_episode_id",
        "prompt",
        "raw_response",
        "reason",
        "recipient_index",
        "recipients_count",
        "removed",
        "retention_days",
        "retry_after",
        "scenario_id",
        "scenario_name",
        "snapshot_size",
        "snapshot_wait_seconds",
        "stage",
        "started_at",
        "status",
        "suppressed_count",
        "trigger",
        "truncated",
        "video_planned",
        "visit_id",
        "voice_message_id",
        "voice_status",
        "watch_home",
        "zone",
        "zones",
    }
)


def normalize_level(level: object) -> DebugLogLevel:
    """Проверяет уровень журнала; недопустимое значение → ValueError."""
    if isinstance(level, str) and level in DEBUG_LOG_LEVELS:
        return level  # type: ignore[return-value]
    raise ValueError("level должен быть info/warning/error")


def normalize_source(source: object) -> str:
    """Проверяет источник журнала (1..64 символа [A-Za-z0-9_-])."""
    if not isinstance(source, str):
        raise ValueError("source должен быть строкой")
    value = source.strip()
    if _DEBUG_LOG_SOURCE_RE.fullmatch(value) is None:
        raise ValueError("source: 1..64 допустимых символов [A-Za-z0-9_-]")
    return value


def normalize_message(message: object) -> str:
    """Сообщение: строка 1..1000 символов (не-строка → безопасный маркер типа)."""
    if isinstance(message, str):
        text = message.strip()
    else:
        text = f"<{type(message).__name__}>"
    if not text:
        text = "(пусто)"
    if len(text) > MAX_MESSAGE_LENGTH:
        text = text[: MAX_MESSAGE_LENGTH - 3] + "..."
    return text


def _sanitize_value(value: object, depth: int = 0) -> object:
    """Приводит значение к JSON-безопасному виду (без содержимого bytes и repr)."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<bytes:{len(value)}>"
    if isinstance(value, datetime):
        return value.isoformat()
    if depth >= _MAX_DEPTH:
        return f"<{type(value).__name__}>"
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str) or key not in ALLOWED_DETAIL_KEYS:
                continue
            result[key] = _sanitize_value(item, depth + 1)
        return result
    if isinstance(value, list | tuple):
        return [_sanitize_value(item, depth + 1) for item in value[:200]]
    return f"<{type(value).__name__}>"


def _shrink_value(value: object, max_string: int = _SHRUNK_STRING_LIMIT, depth: int = 0) -> object:
    """Ужимает строки/списки перед отбрасыванием ключей при переполнении details."""
    if isinstance(value, str):
        if len(value) <= max_string:
            return value
        return value[: max_string - 3] + "..."
    if isinstance(value, list):
        return [_shrink_value(item, max_string, depth + 1) for item in value[:50]]
    if isinstance(value, dict):
        return {key: _shrink_value(item, max_string, depth + 1) for key, item in value.items()}
    return value


def _dumps_details(details: Mapping[str, object]) -> str:
    return json.dumps(details, ensure_ascii=False, separators=(",", ":"))


def _fit_details(details: dict[str, object]) -> dict[str, object]:
    shrunk = _shrink_value(details)
    result: dict[str, object] = shrunk if isinstance(shrunk, dict) else {}
    result = {str(key): value for key, value in result.items()}
    result["truncated"] = True
    while len(_dumps_details(result).encode("utf-8")) > MAX_DETAILS_BYTES and len(result) > 1:
        keys = [key for key in result if key != "truncated"]
        if not keys:
            break
        largest = max(
            keys,
            key=lambda key: len(_dumps_details({key: result[key]}).encode("utf-8")),
        )
        del result[largest]
    while len(_dumps_details(result).encode("utf-8")) > MAX_DETAILS_BYTES:
        changed = False
        for key, value in list(result.items()):
            if key == "truncated":
                continue
            if isinstance(value, str) and len(value) > 16:
                result[key] = value[: len(value) // 2]
                changed = True
                break
            if isinstance(value, dict) and value:
                result[key] = {"truncated": True}
                changed = True
                break
            if isinstance(value, list) and value:
                result[key] = value[: max(1, len(value) // 2)]
                changed = True
                break
            if value is not None:
                result[key] = None
                changed = True
                break
        if not changed:
            result = {"truncated": True}
            break
    return result


def normalize_details(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Allowlist + JSON-безопасность + лимит 16 КиБ с маркером `truncated`."""
    if raw is None or not isinstance(raw, Mapping):
        return {}
    sanitized = _sanitize_value(dict(raw))
    details: dict[str, object] = sanitized if isinstance(sanitized, dict) else {}
    if len(_dumps_details(details).encode("utf-8")) <= MAX_DETAILS_BYTES:
        return details
    return _fit_details(details)


@dataclass(frozen=True)
class DebugLogEntry:
    """Запись журнала отладки."""

    id: int
    created_at: datetime
    level: DebugLogLevel
    source: str
    message: str
    details: dict[str, object]


class DebugLogStore(Protocol):
    """Хранилище журнала отладки (PostgreSQL в продакшене, память в тестах)."""

    async def append(
        self,
        level: DebugLogLevel,
        source: str,
        message: str,
        details: Mapping[str, object] | None = None,
        *,
        created_at: datetime | None = None,
    ) -> DebugLogEntry: ...

    async def list(
        self,
        limit: int = 100,
        before_id: int | None = None,
        level: DebugLogLevel | None = None,
        source: str | None = None,
    ) -> list[DebugLogEntry]: ...

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int: ...


def _normalize_created_at(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class InMemoryDebugLogStore:
    """Хранилище журнала в памяти — тесты и offline-запуски. Не для продакшена.

    Семантика повторяет PostgreSQL: id возрастает, list сортирует по id DESC
    и поддерживает фильтры/cursor/limit, cleanup удаляет записи старше
    retention_days; `failure` имитирует сбой БД.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        failure: DatabaseError | None = None,
    ) -> None:
        self._entries: dict[int, DebugLogEntry] = {}
        self._next_id = 1
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._failure = failure

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise self._failure

    async def append(
        self,
        level: DebugLogLevel,
        source: str,
        message: str,
        details: Mapping[str, object] | None = None,
        *,
        created_at: datetime | None = None,
    ) -> DebugLogEntry:
        self._raise_failure()
        normalized_level = normalize_level(level)
        normalized_source = normalize_source(source)
        normalized_message = normalize_message(message)
        normalized_details = normalize_details(details)
        when = _normalize_created_at(created_at or self._clock())
        entry = DebugLogEntry(
            id=self._next_id,
            created_at=when,
            level=normalized_level,
            source=normalized_source,
            message=normalized_message,
            details=normalized_details,
        )
        self._next_id += 1
        self._entries[entry.id] = entry
        return entry

    async def list(
        self,
        limit: int = 100,
        before_id: int | None = None,
        level: DebugLogLevel | None = None,
        source: str | None = None,
    ) -> list[DebugLogEntry]:
        self._raise_failure()
        if limit < 1:
            raise ValueError("limit должен быть положительным")
        normalized_level = None if level is None else normalize_level(level)
        normalized_source = None if source is None else normalize_source(source)
        result: list[DebugLogEntry] = []
        for entry in sorted(self._entries.values(), key=lambda item: item.id, reverse=True):
            if before_id is not None and entry.id >= before_id:
                continue
            if normalized_level is not None and entry.level != normalized_level:
                continue
            if normalized_source is not None and entry.source != normalized_source:
                continue
            result.append(entry)
            if len(result) >= limit:
                break
        return result

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        self._raise_failure()
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        reference = _normalize_created_at(now or self._clock())
        cutoff = reference - timedelta(days=retention_days)
        to_delete = [
            entry_id for entry_id, entry in self._entries.items() if entry.created_at < cutoff
        ]
        for entry_id in to_delete:
            del self._entries[entry_id]
        return len(to_delete)


_DEBUG_LOG_COLUMNS = "id, created_at, level, source, message, details"
_INSERT_DEBUG_LOG_SQL = f"""
INSERT INTO debug_logs (level, source, message, details, created_at)
VALUES ($1, $2, $3, $4::jsonb, COALESCE($5::timestamptz, now()))
RETURNING {_DEBUG_LOG_COLUMNS}
"""
_CLEANUP_DEBUG_LOGS_SQL = (
    "DELETE FROM debug_logs "
    "WHERE created_at < COALESCE($2::timestamptz, now() - make_interval(days => $1))"
)


def _rowcount(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0


def _row_to_entry(row: object) -> DebugLogEntry:
    # asyncpg.Record поддерживает доступ по ключу.
    data = row  # type: ignore[assignment]
    raw_details = data["details"]  # type: ignore[index]
    if isinstance(raw_details, str):
        try:
            parsed = json.loads(raw_details)
        except ValueError:
            parsed = {}
    elif isinstance(raw_details, dict):
        parsed = raw_details
    else:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return DebugLogEntry(
        id=int(data["id"]),  # type: ignore[index]
        created_at=_normalize_created_at(data["created_at"]),  # type: ignore[index]
        level=normalize_level(data["level"]),  # type: ignore[index]
        source=str(data["source"]),  # type: ignore[index]
        message=str(data["message"]),  # type: ignore[index]
        details={str(key): value for key, value in parsed.items()},
    )


class PostgresDebugLogStore:
    """Хранилище журнала отладки в PostgreSQL (миграция 0007)."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def append(
        self,
        level: DebugLogLevel,
        source: str,
        message: str,
        details: Mapping[str, object] | None = None,
        *,
        created_at: datetime | None = None,
    ) -> DebugLogEntry:
        normalized_level = normalize_level(level)
        normalized_source = normalize_source(source)
        normalized_message = normalize_message(message)
        normalized_details = normalize_details(details)
        details_json = _dumps_details(normalized_details)
        normalized_created_at = None if created_at is None else _normalize_created_at(created_at)
        async with db_operation("запись в журнал отладки"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                _INSERT_DEBUG_LOG_SQL,
                normalized_level,
                normalized_source,
                normalized_message,
                details_json,
                normalized_created_at,
            )
        if row is None:  # pragma: no cover - INSERT RETURNING всегда возвращает строку
            raise DatabaseError("запись журнала отладки не найдена после вставки")
        return _row_to_entry(row)

    async def list(
        self,
        limit: int = 100,
        before_id: int | None = None,
        level: DebugLogLevel | None = None,
        source: str | None = None,
    ) -> list[DebugLogEntry]:
        if limit < 1:
            raise ValueError("limit должен быть положительным")
        normalized_level = None if level is None else normalize_level(level)
        normalized_source = None if source is None else normalize_source(source)
        conditions: list[str] = []
        args: list[object] = []
        if before_id is not None:
            args.append(before_id)
            conditions.append(f"id < ${len(args)}")
        if normalized_level is not None:
            args.append(normalized_level)
            conditions.append(f"level = ${len(args)}")
        if normalized_source is not None:
            args.append(normalized_source)
            conditions.append(f"source = ${len(args)}")
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        args.append(limit)
        sql = (
            f"SELECT {_DEBUG_LOG_COLUMNS} FROM debug_logs{where} "
            f"ORDER BY id DESC LIMIT ${len(args)}"
        )
        async with db_operation("чтение журнала отладки"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(sql, *args)
        return [_row_to_entry(row) for row in rows]

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        normalized_now = None if now is None else _normalize_created_at(now)
        async with db_operation("очистка журнала отладки"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLEANUP_DEBUG_LOGS_SQL, retention_days, normalized_now)
        return _rowcount(status)


@dataclass
class _DedupState:
    expires_at: float
    suppressed: int = 0


class DebugLogger:
    """Fail-safe запись в журнал отладки для кода сервисов.

    Любая ошибка хранилища/таймаут/невалидные данные не пробрасываются в
    основной цикл; сбой журнала печатается в stdout не чаще раза в минуту.
    Ключ дедупликации фиксируется только после успешного append: неудачная
    запись не подавляет повторы в пределах TTL. Накопленные suppressed
    записываются со следующей успешной записью того же ключа после TTL;
    при вытеснении ключа по LRU они сбрасываются (общий `suppressed_count`
    при этом их по-прежнему учитывает).
    """

    def __init__(
        self,
        store: DebugLogStore | None,
        source: str,
        *,
        clock: Callable[[], float] | None = None,
        write_timeout_seconds: float = _DEFAULT_WRITE_TIMEOUT_SECONDS,
        dedup_ttl_seconds: float = _DEFAULT_DEDUP_TTL_SECONDS,
        dedup_max_entries: int = _DEFAULT_DEDUP_MAX_ENTRIES,
        fail_report_interval_seconds: float = _DEFAULT_FAIL_REPORT_INTERVAL_SECONDS,
    ) -> None:
        self._store = store
        self._source = source
        self._clock = clock or time.monotonic
        self._timeout = write_timeout_seconds
        self._dedup_ttl = dedup_ttl_seconds
        self._dedup_max = dedup_max_entries
        self._fail_interval = fail_report_interval_seconds
        self._dedup: OrderedDict[tuple[str, str], _DedupState] = OrderedDict()
        self._suppressed_total = 0
        self._last_failure_report: float | None = None

    @property
    def source(self) -> str:
        return self._source

    @property
    def suppressed_count(self) -> int:
        """Сколько дубликатов подавлено дедупликацией за время жизни логгера."""
        return self._suppressed_total

    @property
    def dedup_size(self) -> int:
        return len(self._dedup)

    async def log(
        self,
        level: DebugLogLevel,
        message: str,
        details: Mapping[str, object] | None = None,
        *,
        dedup_key: str | None = None,
        dedup_ttl_seconds: float | None = None,
    ) -> None:
        try:
            await self._write(level, message, details, dedup_key, dedup_ttl_seconds)
        except Exception as exc:  # fail-safe: журнал не должен ломать основной цикл
            self._report_failure(type(exc).__name__)

    async def info(
        self,
        message: str,
        details: Mapping[str, object] | None = None,
        *,
        dedup_key: str | None = None,
        dedup_ttl_seconds: float | None = None,
    ) -> None:
        await self.log(
            "info", message, details, dedup_key=dedup_key, dedup_ttl_seconds=dedup_ttl_seconds
        )

    async def warning(
        self,
        message: str,
        details: Mapping[str, object] | None = None,
        *,
        dedup_key: str | None = None,
        dedup_ttl_seconds: float | None = None,
    ) -> None:
        await self.log(
            "warning", message, details, dedup_key=dedup_key, dedup_ttl_seconds=dedup_ttl_seconds
        )

    async def error(
        self,
        message: str,
        details: Mapping[str, object] | None = None,
        *,
        dedup_key: str | None = None,
        dedup_ttl_seconds: float | None = None,
    ) -> None:
        await self.log(
            "error", message, details, dedup_key=dedup_key, dedup_ttl_seconds=dedup_ttl_seconds
        )

    async def _write(
        self,
        level: DebugLogLevel,
        message: str,
        details: Mapping[str, object] | None,
        dedup_key: str | None,
        dedup_ttl_seconds: float | None,
    ) -> None:
        if self._store is None:
            return
        merged: dict[str, object] = dict(details) if details is not None else {}
        key: tuple[str, str] | None = None
        now = 0.0
        ttl = 0.0
        if dedup_key is not None:
            now = self._clock()
            key = (self._source, dedup_key)
            state = self._dedup.get(key)
            if state is not None:
                if state.expires_at > now:
                    state.suppressed += 1
                    self._suppressed_total += 1
                    self._dedup.move_to_end(key)
                    return
                # TTL истёк: накопленные suppressed уйдут в эту запись, но
                # истёкшее состояние удаляем/заменяем только после успеха —
                # при сбое append повторим с тем же счётчиком.
                if state.suppressed:
                    merged["suppressed_count"] = (
                        int(merged.get("suppressed_count", 0)) + state.suppressed
                    )
            ttl = self._dedup_ttl if dedup_ttl_seconds is None else dedup_ttl_seconds
        await asyncio.wait_for(
            self._store.append(level, self._source, message, merged),
            timeout=self._timeout,
        )
        if key is not None:
            self._dedup[key] = _DedupState(expires_at=now + ttl)
            self._dedup.move_to_end(key)
            while len(self._dedup) > self._dedup_max:
                self._dedup.popitem(last=False)

    def _report_failure(self, error_type: str) -> None:
        try:
            now = self._clock()
            if (
                self._last_failure_report is not None
                and now - self._last_failure_report < self._fail_interval
            ):
                return
            self._last_failure_report = now
            print(
                f"[debug_log] запись в журнал отладки не удалась ({error_type})",
                flush=True,
            )
        except Exception:  # pragma: no cover - защита от сбоя самого репортера
            pass
