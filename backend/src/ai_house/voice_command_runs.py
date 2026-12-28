"""Учёт запусков голосовых команд (миграция 0013_voice_command_runs).

Хранилище метаданных и latency по этапам; аудио в БД не хранится.
Повторная запись с тем же `id` идемпотентна (`False`, первая запись не
перезаписывается). Retention — `cleanup(retention_days)` по `created_at`.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import asyncpg

from ai_house.db import Database, DatabaseError, db_operation

VoiceCommandSource = Literal["synthetic", "file", "microphone"]
VoiceCommandStatus = Literal["ok", "no_wake", "no_speech", "empty_transcript", "error"]
AnswerStatus = Literal["ok", "partial", "error"]

_SOURCES = frozenset({"synthetic", "file", "microphone"})
_STATUSES = frozenset({"ok", "no_wake", "no_speech", "empty_transcript", "error"})
_ANSWER_STATUSES = frozenset({"ok", "partial", "error"})
_LATENCY_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_MAX_TEXT_LENGTH = 20000
_MAX_MODEL_LENGTH = 128
_MAX_ERROR_LENGTH = 500
_MAX_LATENCY_KEYS = 16


def _normalize_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True)
class VoiceCommandRun:
    """Запуск голосовой команды: этапы, текст, ответ и идентификатор озвучки."""

    id: uuid.UUID
    source: VoiceCommandSource
    status: VoiceCommandStatus
    wake_model: str
    stt_model: str
    transcript: str | None = None
    reply: str | None = None
    answer_status: AnswerStatus | None = None
    voice_message_id: uuid.UUID | None = None
    error: str | None = None
    wake_score: float | None = None
    audio_duration_seconds: float | None = None
    command_duration_seconds: float | None = None
    latency_ms: dict[str, float] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))


def validate_run(run: VoiceCommandRun) -> None:
    """Проверяет инварианты записи (аналогично CHECK-ограничениям таблицы)."""
    if not isinstance(run.id, uuid.UUID):
        raise ValueError("run.id должен быть UUID")
    if run.source not in _SOURCES:
        raise ValueError("недопустимый source голосового запуска")
    if run.status not in _STATUSES:
        raise ValueError("недопустимый статус голосового запуска")
    if run.answer_status is not None and run.answer_status not in _ANSWER_STATUSES:
        raise ValueError("недопустимый статус ответа")
    if not 1 <= len(run.wake_model) <= _MAX_MODEL_LENGTH:
        raise ValueError("недопустимая длина wake_model")
    if not 1 <= len(run.stt_model) <= _MAX_MODEL_LENGTH:
        raise ValueError("недопустимая длина stt_model")
    if run.transcript is not None and len(run.transcript) > _MAX_TEXT_LENGTH:
        raise ValueError("transcript слишком длинный")
    if run.reply is not None and len(run.reply) > _MAX_TEXT_LENGTH:
        raise ValueError("reply слишком длинный")
    if run.error is not None and len(run.error) > _MAX_ERROR_LENGTH:
        raise ValueError("error слишком длинный")
    if run.wake_score is not None and not 0.0 <= run.wake_score <= 1.0:
        raise ValueError("wake_score вне диапазона 0..1")
    for name, value in (
        ("audio_duration_seconds", run.audio_duration_seconds),
        ("command_duration_seconds", run.command_duration_seconds),
    ):
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError(f"{name} должно быть неотрицательным числом")
    if not isinstance(run.latency_ms, dict) or len(run.latency_ms) > _MAX_LATENCY_KEYS:
        raise ValueError("недопустимый latency_ms")
    for key, value in run.latency_ms.items():
        if not isinstance(key, str) or _LATENCY_KEY_RE.fullmatch(key) is None:
            raise ValueError("недопустимый ключ latency_ms")
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("значение latency_ms должно быть числом")
        numeric = float(value)
        if not math.isfinite(numeric) or numeric < 0:
            raise ValueError("значение latency_ms должно быть неотрицательным")


def _normalized_run(run: VoiceCommandRun) -> VoiceCommandRun:
    validate_run(run)
    latency = {key: float(value) for key, value in run.latency_ms.items()}
    return replace(run, latency_ms=latency, created_at=_normalize_dt(run.created_at))


class VoiceCommandRunStore(Protocol):
    """Хранилище запусков голосовых команд (PostgreSQL/память)."""

    async def add(self, run: VoiceCommandRun) -> bool: ...

    async def get(self, run_id: uuid.UUID) -> VoiceCommandRun | None: ...

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int: ...


_COLUMNS = (
    "id, source, status, wake_model, stt_model, transcript, reply, answer_status, "
    "voice_message_id, error, wake_score, audio_duration_seconds, "
    "command_duration_seconds, latency_ms, created_at"
)
_INSERT_SQL = """
INSERT INTO voice_command_runs (
    id, source, status, wake_model, stt_model, transcript, reply, answer_status,
    voice_message_id, error, wake_score, audio_duration_seconds,
    command_duration_seconds, latency_ms, created_at
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb, $15)
ON CONFLICT (id) DO NOTHING
RETURNING id
"""
_SELECT_SQL = f"SELECT {_COLUMNS} FROM voice_command_runs WHERE id = $1"
_CLEANUP_SQL = (
    "DELETE FROM voice_command_runs "
    "WHERE created_at < COALESCE($2::timestamptz, now()) - make_interval(days => $1::integer)"
)


def _rowcount(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0


def _decode_latency(raw: object) -> dict[str, float]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
    elif isinstance(raw, dict):
        parsed = raw
    else:
        return {}
    if not isinstance(parsed, dict):
        return {}
    result: dict[str, float] = {}
    for key, value in parsed.items():
        if isinstance(value, int | float) and not isinstance(value, bool):
            result[str(key)] = float(value)
    return result


def _row_to_run(row: asyncpg.Record) -> VoiceCommandRun:
    return VoiceCommandRun(
        id=row["id"],
        source=row["source"],
        status=row["status"],
        wake_model=row["wake_model"],
        stt_model=row["stt_model"],
        transcript=row["transcript"],
        reply=row["reply"],
        answer_status=row["answer_status"],
        voice_message_id=row["voice_message_id"],
        error=row["error"],
        wake_score=row["wake_score"],
        audio_duration_seconds=row["audio_duration_seconds"],
        command_duration_seconds=row["command_duration_seconds"],
        latency_ms=_decode_latency(row["latency_ms"]),
        created_at=_normalize_dt(row["created_at"]),
    )


class PostgresVoiceCommandRunStore:
    """Хранилище запусков голосовых команд в PostgreSQL (миграция 0013)."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def add(self, run: VoiceCommandRun) -> bool:
        normalized = _normalized_run(run)
        latency_json = json.dumps(
            normalized.latency_ms, ensure_ascii=False, sort_keys=True, allow_nan=False
        )
        async with db_operation("запись голосового запуска"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                _INSERT_SQL,
                normalized.id,
                normalized.source,
                normalized.status,
                normalized.wake_model,
                normalized.stt_model,
                normalized.transcript,
                normalized.reply,
                normalized.answer_status,
                normalized.voice_message_id,
                normalized.error,
                normalized.wake_score,
                normalized.audio_duration_seconds,
                normalized.command_duration_seconds,
                latency_json,
                normalized.created_at,
            )
        return row is not None

    async def get(self, run_id: uuid.UUID) -> VoiceCommandRun | None:
        async with db_operation("чтение голосового запуска"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_SELECT_SQL, run_id)
        if row is None:
            return None
        return _row_to_run(row)

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        normalized_now = None if now is None else _normalize_dt(now)
        async with db_operation("очистка старых голосовых запусков"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLEANUP_SQL, retention_days, normalized_now)
        return _rowcount(status)


class InMemoryVoiceCommandRunStore:
    """Хранилище запусков голосовых команд в памяти — тесты и offline-запуски."""

    def __init__(
        self,
        *,
        failure: DatabaseError | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._runs: dict[uuid.UUID, VoiceCommandRun] = {}
        self._failure = failure
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise self._failure

    async def add(self, run: VoiceCommandRun) -> bool:
        self._raise_failure()
        normalized = _normalized_run(run)
        if normalized.id in self._runs:
            return False
        self._runs[normalized.id] = normalized
        return True

    async def get(self, run_id: uuid.UUID) -> VoiceCommandRun | None:
        self._raise_failure()
        return self._runs.get(run_id)

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        self._raise_failure()
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        reference = _normalize_dt(now or self._clock())
        cutoff = reference - timedelta(days=retention_days)
        stale_ids = [run_id for run_id, run in self._runs.items() if run.created_at < cutoff]
        for run_id in stale_ids:
            del self._runs[run_id]
        return len(stale_ids)
