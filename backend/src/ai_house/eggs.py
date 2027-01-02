"""Учёт яиц в курятнике: модели, контракт хранилища, PostgreSQL и память.

Схема — миграция 0014_eggs.sql: визиты кур (coop_visits), попытки подсчёта
vision (coop_egg_counts), состояние гнезда (coop_egg_state, одна строка id=1),
события кладки (coop_lay_events), сборы (coop_collections) и суточная
статистика (coop_daily_stats). Каждая мутация — одна транзакция с блокировкой
строки состояния; InMemoryEggStore повторяет ту же семантику для тестов.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Literal, Protocol

import asyncpg
from pydantic import BaseModel, ConfigDict, Field

from ai_house.db import Database, DatabaseError, db_operation

logger = logging.getLogger(__name__)

CountStatus = Literal["accepted", "pending", "rejected", "ignored"]
CountOutcome = Literal["lay", "collection", "unchanged", "unknown"]
CollectionMethod = Literal["manual", "auto"]
PendingResolutionKind = Literal["accepted", "rejected", "already_resolved"]


class EggStoreError(Exception):
    """Базовая ошибка хранилища учёта яиц."""


class EggNotFoundError(EggStoreError):
    """Запись подсчёта не найдена."""


class EggConflictError(EggStoreError):
    """Конфликт состояния: устаревший baseline, противоположное решение или занятость."""


PHOTO_ATTEMPTS_UNRETRYABLE = 1_000_000  # has_snapshot=False: снимка не будет


class CoopVisitDraft(BaseModel):
    model_config = ConfigDict(frozen=True)

    frigate_event_id: str
    camera: str
    started_at: datetime
    ended_at: datetime
    has_snapshot: bool = True


class CoopVisit(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    frigate_event_id: str
    camera: str
    started_at: datetime
    ended_at: datetime
    photo_file: str | None = None
    photo_attempts: int = Field(default=0, ge=0)
    photo_next_attempt_at: datetime | None = None
    created_at: datetime


class CoopEggCount(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    counted_at: datetime
    eggs: int | None = Field(default=None, ge=0)
    confidence: float | None = Field(default=None, ge=0, le=1)
    hen_present: bool | None = None
    occluded: bool | None = None
    reason: str | None = Field(default=None, max_length=500)
    error: str | None = Field(default=None, max_length=500)
    raw: dict[str, object] = Field(default_factory=dict)
    status: CountStatus = "ignored"
    outcome: CountOutcome = "unknown"
    delta: int | None = None
    current_before: int = Field(ge=0)
    photo_file: str | None = None
    visit_id: uuid.UUID | None = None
    verification_of: uuid.UUID | None = None
    completed_at: datetime | None = None


class CoopEggState(BaseModel):
    model_config = ConfigDict(frozen=True)

    initialized: bool = False
    current_eggs: int = Field(default=0, ge=0)
    laid_today: int = Field(default=0, ge=0)
    day: date
    dirty: bool = True
    pending_count_id: uuid.UUID | None = None
    last_count_at: datetime | None = None
    last_visit_end_at: datetime | None = None
    next_count_at: datetime | None = None
    night_recount_day: date | None = None
    night_attempts: int = Field(default=0, ge=0)
    night_attempt_day: date | None = None
    event_cursor_start_at: datetime | None = None
    updated_at: datetime


class CoopLayEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    laid_at: datetime
    visit_id: uuid.UUID | None = None
    count_id: uuid.UUID
    photo_file: str | None = None
    eggs_after: int | None = Field(default=None, ge=0)
    delta: int | None = None
    created_at: datetime


class CoopCollection(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    collected_at: datetime
    method: CollectionMethod
    eggs_before: int | None = Field(default=None, ge=0)
    current_after: int | None = Field(default=None, ge=0)
    count_id: uuid.UUID | None = None


class CoopDailyStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    day: date
    laid_count: int = 0
    final_eggs: int | None = None
    updated_at: datetime


class PendingResolution(BaseModel):
    model_config = ConfigDict(frozen=True)

    resolution: PendingResolutionKind
    state: CoopEggState


class EggStore(Protocol):
    async def get_state(self) -> CoopEggState: ...
    async def rollover_day(self, now: datetime, day: date) -> CoopEggState: ...
    async def record_visit(self, draft: CoopVisitDraft, now: datetime) -> CoopVisit: ...
    async def get_last_visit(self) -> CoopVisit | None: ...
    async def list_visits(self, limit: int = 12) -> list[CoopVisit]: ...
    async def list_pending_visits(
        self,
        count: CoopEggCount,
        previous_counted_at: datetime | None,
        limit: int = 12,
    ) -> list[CoopVisit]: ...
    async def list_visits_missing_photos(
        self,
        now: datetime | None = None,
        limit: int = 20,
        max_attempts: int = 10,
    ) -> list[CoopVisit]: ...
    async def mark_visit_photo_failed(
        self, visit_id: uuid.UUID, next_attempt_at: datetime
    ) -> bool: ...
    async def defer_visit_photo(self, visit_id: uuid.UUID, next_attempt_at: datetime) -> bool: ...
    async def set_visit_photo(
        self, visit_id: uuid.UUID, photo_file: str, now: datetime
    ) -> bool: ...
    async def advance_event_cursor(self, cursor: datetime, now: datetime) -> datetime: ...
    async def note_bird_activity(
        self, observed_at: datetime, now: datetime, quiet_seconds: float
    ) -> datetime: ...
    async def claim_count(
        self,
        now: datetime,
        max_calls_per_hour: int,
        next_count_at: datetime,
        visit_id: uuid.UUID | None = None,
        photo_file: str | None = None,
        verification_of: uuid.UUID | None = None,
    ) -> CoopEggCount | None: ...
    async def complete_count(
        self,
        count_id: uuid.UUID,
        now: datetime,
        eggs: int | None = None,
        confidence: float | None = None,
        hen_present: bool | None = None,
        occluded: bool | None = None,
        reason: str | None = None,
        raw: dict[str, object] | None = None,
        error: str | None = None,
        photo_file: str | None = None,
        status: CountStatus = "ignored",
        outcome: CountOutcome = "unknown",
        delta: int | None = None,
        laid_at: datetime | None = None,
        next_count_at: datetime | None = None,
        finalize: bool = True,
    ) -> CoopEggCount: ...
    async def apply_count(
        self,
        count_id: uuid.UUID,
        now: datetime,
        min_confidence: float,
        laid_at: datetime | None = None,
        next_count_at: datetime | None = None,
    ) -> CoopEggCount: ...
    async def resolve_pending(
        self,
        count_id: uuid.UUID,
        accept: bool,
        now: datetime,
        retry_seconds: float,
    ) -> PendingResolution: ...
    async def collect_manual(self, now: datetime) -> CoopEggState: ...
    async def finalize_night_recount(self, day: date, now: datetime) -> CoopEggState: ...
    async def record_night_attempt(self, day: date, now: datetime) -> CoopEggState: ...
    async def get_pending(self) -> CoopEggCount | None: ...
    async def list_lays(self, limit: int = 50) -> list[CoopLayEvent]: ...
    async def list_days(self, limit: int = 60) -> list[CoopDailyStats]: ...
    async def list_photo_references(self) -> set[str]: ...
    async def cleanup(self, retention_days: int, now: datetime) -> int: ...


def _truncate(value: str | None, limit: int = 500) -> str | None:
    if value is None:
        return None
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def _normalize_raw(raw: dict[str, object] | None) -> dict[str, object]:
    if not isinstance(raw, dict):
        return {}
    try:
        json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return {"error": "unserializable"}
    return raw


def _parse_raw(value: object) -> dict[str, object]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def _next_after_accepted(
    state_dirty: bool, last_visit_end_at: datetime | None, counted_at: datetime
) -> bool:
    return state_dirty and last_visit_end_at is not None and last_visit_end_at > counted_at


class InMemoryEggStore:
    """Хранилище учёта яиц в памяти — тесты и offline-запуски. Не для продакшена."""

    def __init__(
        self,
        *,
        house_timezone: tzinfo | None = None,
        clock: datetime | None = None,
    ) -> None:
        self._tz = house_timezone or UTC
        now = clock or datetime.now(tz=UTC)
        self._state = CoopEggState(day=now.astimezone(self._tz).date(), updated_at=now)
        self._visits: dict[uuid.UUID, CoopVisit] = {}
        self._counts: dict[uuid.UUID, CoopEggCount] = {}
        self._lays: dict[uuid.UUID, CoopLayEvent] = {}
        self._collections: dict[uuid.UUID, CoopCollection] = {}
        self._days: dict[date, CoopDailyStats] = {}
        self._lock = asyncio.Lock()

    async def get_state(self) -> CoopEggState:
        async with self._lock:
            return self._state

    def _set_state(self, **updates: object) -> CoopEggState:
        self._state = self._state.model_copy(update=updates)
        return self._state

    def _daily(self, day: date, now: datetime) -> CoopDailyStats:
        existing = self._days.get(day)
        if existing is not None:
            return existing
        row = CoopDailyStats(day=day, laid_count=0, final_eggs=None, updated_at=now)
        self._days[day] = row
        return row

    def _set_daily(self, day: date, now: datetime, **updates: object) -> CoopDailyStats:
        row = self._daily(day, now).model_copy(update={**updates, "updated_at": now})
        self._days[day] = row
        return row

    async def rollover_day(self, now: datetime, day: date) -> CoopEggState:
        async with self._lock:
            if day <= self._state.day:
                return self._state
            old_day = self._state.day
            existing = self._days.get(old_day)
            laid_count = existing.laid_count if existing is not None else self._state.laid_today
            final_eggs = existing.final_eggs if existing is not None else None
            if final_eggs is None and self._state.initialized:
                final_eggs = self._state.current_eggs
            self._set_daily(old_day, now, laid_count=laid_count, final_eggs=final_eggs)
            return self._set_state(
                day=day,
                laid_today=0,
                night_attempts=0,
                night_attempt_day=None,
                updated_at=now,
            )

    async def record_visit(self, draft: CoopVisitDraft, now: datetime) -> CoopVisit:
        async with self._lock:
            for visit in self._visits.values():
                if visit.frigate_event_id == draft.frigate_event_id:
                    return visit
            visit = CoopVisit(
                id=uuid.uuid4(),
                frigate_event_id=draft.frigate_event_id,
                camera=draft.camera,
                started_at=draft.started_at,
                ended_at=draft.ended_at,
                photo_file=None,
                photo_attempts=0 if draft.has_snapshot else PHOTO_ATTEMPTS_UNRETRYABLE,
                created_at=now,
            )
            self._visits[visit.id] = visit
            last_end = self._state.last_visit_end_at
            if last_end is None or draft.ended_at > last_end:
                last_end = draft.ended_at
            self._set_state(dirty=True, last_visit_end_at=last_end, updated_at=now)
            return visit

    async def get_last_visit(self) -> CoopVisit | None:
        async with self._lock:
            if not self._visits:
                return None
            return max(self._visits.values(), key=lambda v: (v.ended_at, v.created_at, str(v.id)))

    async def list_visits(self, limit: int = 12) -> list[CoopVisit]:
        async with self._lock:
            visits = sorted(
                self._visits.values(),
                key=lambda v: (v.ended_at, v.created_at, str(v.id)),
                reverse=True,
            )
            return visits[: max(0, limit)]

    async def list_pending_visits(
        self,
        count: CoopEggCount,
        previous_counted_at: datetime | None,
        limit: int = 12,
    ) -> list[CoopVisit]:
        async with self._lock:
            if limit <= 0:
                return []
            linked = self._visits.get(count.visit_id) if count.visit_id is not None else None
            others = [
                visit
                for visit in self._visits.values()
                if visit.id != count.visit_id
                and visit.ended_at <= count.counted_at
                and (previous_counted_at is None or visit.ended_at > previous_counted_at)
            ]
            others.sort(
                key=lambda v: (v.ended_at, v.created_at, str(v.id)),
                reverse=True,
            )
            slots = max(0, limit - (1 if linked is not None else 0))
            selected = others[:slots]
            if linked is not None:
                selected.append(linked)
            selected.sort(
                key=lambda v: (v.ended_at, v.created_at, str(v.id)),
                reverse=True,
            )
            return selected

    async def list_visits_missing_photos(
        self,
        now: datetime | None = None,
        limit: int = 20,
        max_attempts: int = 10,
    ) -> list[CoopVisit]:
        async with self._lock:
            reference = now or datetime.now(tz=UTC)
            missing = [
                visit
                for visit in self._visits.values()
                if visit.photo_file is None
                and visit.photo_attempts < max_attempts
                and (
                    visit.photo_next_attempt_at is None or visit.photo_next_attempt_at <= reference
                )
            ]
            missing.sort(key=lambda v: (v.ended_at, v.created_at, str(v.id)))
            return missing[: max(0, limit)]

    async def mark_visit_photo_failed(self, visit_id: uuid.UUID, next_attempt_at: datetime) -> bool:
        async with self._lock:
            visit = self._visits.get(visit_id)
            if visit is None or visit.photo_file is not None:
                return False
            self._visits[visit_id] = visit.model_copy(
                update={
                    "photo_attempts": visit.photo_attempts + 1,
                    "photo_next_attempt_at": next_attempt_at,
                }
            )
            return True

    async def defer_visit_photo(self, visit_id: uuid.UUID, next_attempt_at: datetime) -> bool:
        async with self._lock:
            visit = self._visits.get(visit_id)
            if visit is None or visit.photo_file is not None:
                return False
            self._visits[visit_id] = visit.model_copy(
                update={"photo_next_attempt_at": next_attempt_at}
            )
            return True

    async def set_visit_photo(self, visit_id: uuid.UUID, photo_file: str, now: datetime) -> bool:
        async with self._lock:
            visit = self._visits.get(visit_id)
            if visit is None or visit.photo_file is not None:
                return False
            self._visits[visit_id] = visit.model_copy(update={"photo_file": photo_file})
            for lay_id, lay in list(self._lays.items()):
                if lay.visit_id == visit_id and lay.photo_file is None:
                    self._lays[lay_id] = lay.model_copy(update={"photo_file": photo_file})
            return True

    async def advance_event_cursor(self, cursor: datetime, now: datetime) -> datetime:
        async with self._lock:
            existing = self._state.event_cursor_start_at
            if existing is not None and existing >= cursor:
                return existing
            self._set_state(event_cursor_start_at=cursor, updated_at=now)
            return cursor

    async def note_bird_activity(
        self, observed_at: datetime, now: datetime, quiet_seconds: float
    ) -> datetime:
        async with self._lock:
            candidate = observed_at + timedelta(seconds=quiet_seconds)
            existing = self._state.next_count_at
            if existing is None or candidate > existing:
                self._set_state(next_count_at=candidate, updated_at=now)
                return candidate
            return existing

    async def claim_count(
        self,
        now: datetime,
        max_calls_per_hour: int,
        next_count_at: datetime,
        visit_id: uuid.UUID | None = None,
        photo_file: str | None = None,
        verification_of: uuid.UUID | None = None,
    ) -> CoopEggCount | None:
        async with self._lock:
            if self._state.pending_count_id is not None:
                return None
            if any(count.status == "pending" for count in self._counts.values()):
                return None
            if verification_of is None:
                if self._state.next_count_at is not None and now < self._state.next_count_at:
                    return None
            window_start = now - timedelta(hours=1)
            attempts = sum(1 for count in self._counts.values() if count.counted_at >= window_start)
            if attempts >= max_calls_per_hour:
                return None
            count = CoopEggCount(
                id=uuid.uuid4(),
                counted_at=now,
                current_before=self._state.current_eggs,
                photo_file=photo_file,
                visit_id=visit_id,
                verification_of=verification_of,
            )
            self._counts[count.id] = count
            self._set_state(next_count_at=next_count_at, updated_at=now)
            return count

    def _check_baseline(self, count: CoopEggCount) -> None:
        if self._state.current_eggs != count.current_before:
            raise EggConflictError("устаревший подсчёт: текущее число яиц изменилось")

    def _validate_photo(self, photo_file: str | None) -> None:
        if photo_file is None:
            return
        from ai_house.egg_photos import validate_photo_name

        try:
            validate_photo_name(photo_file)
        except ValueError as exc:
            raise EggConflictError("недопустимое имя фото") from exc

    def _update_count(self, count: CoopEggCount, **updates: object) -> CoopEggCount:
        updated = count.model_copy(update=updates)
        self._counts[updated.id] = updated
        return updated

    def _accept_locked(
        self,
        count: CoopEggCount,
        *,
        now: datetime,
        laid_at: datetime | None,
        next_count_at: datetime | None,
        clear_pending: bool,
    ) -> CoopEggCount:
        if count.eggs is None:
            raise EggConflictError("в подсчёте отсутствует число яиц")
        self._check_baseline(count)
        if not clear_pending and self._state.pending_count_id is not None:
            raise EggConflictError("есть неразрешённая проверка")
        eggs = count.eggs
        current = self._state.current_eggs
        initialized = self._state.initialized
        laid_today = self._state.laid_today
        if not initialized:
            outcome: CountOutcome = "unchanged"
            delta = 0
            new_current = eggs
            initialized = True
        elif eggs == current:
            outcome = "unchanged"
            delta = 0
            new_current = current
        elif eggs < current:
            outcome = "collection"
            delta = eggs - count.current_before
            new_current = eggs
            collection_id = uuid.uuid4()
            self._collections[collection_id] = CoopCollection(
                id=collection_id,
                collected_at=now,
                method="auto",
                eggs_before=current,
                current_after=eggs,
                count_id=count.id,
            )
        else:
            outcome = "lay"
            delta = eggs - count.current_before
            new_current = eggs
            visit = self._visits.get(count.visit_id) if count.visit_id is not None else None
            lay_laid_at = laid_at or (visit.ended_at if visit is not None else count.counted_at)
            photo_file = visit.photo_file if visit is not None else None
            self._lays[uuid.uuid4()] = CoopLayEvent(
                id=uuid.uuid4(),
                laid_at=lay_laid_at,
                visit_id=count.visit_id if visit is not None else None,
                count_id=count.id,
                photo_file=photo_file,
                eggs_after=eggs,
                delta=delta,
                created_at=now,
            )
            lay_day = lay_laid_at.astimezone(self._tz).date()
            if lay_day == self._state.day:
                laid_today = self._state.laid_today + delta
                daily = self._daily(self._state.day, now)
                self._set_daily(
                    self._state.day,
                    now,
                    laid_count=max(daily.laid_count, laid_today),
                )
            else:
                daily = self._daily(lay_day, now)
                self._set_daily(
                    lay_day,
                    now,
                    laid_count=daily.laid_count + delta,
                    final_eggs=eggs,
                )
        updated_count = self._update_count(
            count,
            status="accepted",
            outcome=outcome,
            delta=delta,
            completed_at=now,
        )
        daily_today = self._daily(self._state.day, now)
        laid_count_today = laid_today if outcome == "lay" else daily_today.laid_count
        self._set_daily(
            self._state.day,
            now,
            laid_count=laid_count_today,
            final_eggs=new_current,
        )
        dirty = _next_after_accepted(
            self._state.dirty, self._state.last_visit_end_at, count.counted_at
        )
        updates: dict[str, object] = {
            "initialized": initialized,
            "current_eggs": new_current,
            "laid_today": laid_today,
            "dirty": dirty,
            "last_count_at": now,
            "next_count_at": next_count_at if next_count_at is not None else now,
            "updated_at": now,
        }
        if clear_pending:
            updates["pending_count_id"] = None
        self._set_state(**updates)
        return updated_count

    async def complete_count(
        self,
        count_id: uuid.UUID,
        now: datetime,
        eggs: int | None = None,
        confidence: float | None = None,
        hen_present: bool | None = None,
        occluded: bool | None = None,
        reason: str | None = None,
        raw: dict[str, object] | None = None,
        error: str | None = None,
        photo_file: str | None = None,
        status: CountStatus = "ignored",
        outcome: CountOutcome = "unknown",
        delta: int | None = None,
        laid_at: datetime | None = None,
        next_count_at: datetime | None = None,
        finalize: bool = True,
    ) -> CoopEggCount:
        async with self._lock:
            original = self._counts.get(count_id)
            if original is None:
                raise EggNotFoundError("подсчёт не найден")
            if original.completed_at is not None and not (
                status == "pending" and original.status == "pending"
            ):
                raise EggConflictError("подсчёт уже завершён")
            self._validate_photo(photo_file)
            completed_at = now if status == "pending" or finalize else original.completed_at
            fields: dict[str, object] = {
                "eggs": eggs,
                "confidence": confidence,
                "hen_present": hen_present,
                "occluded": occluded,
                "reason": _truncate(reason),
                "error": _truncate(error),
                "raw": _normalize_raw(raw) if raw is not None else original.raw,
                "status": status,
                "outcome": outcome if status != "pending" else "unknown",
                "delta": delta,
                "completed_at": completed_at,
            }
            if photo_file is not None:
                fields["photo_file"] = photo_file
            updated = original.model_copy(update=fields)
            if status == "pending":
                if updated.eggs is None:
                    raise EggConflictError("pending без числа яиц")
                if self._state.current_eggs != updated.current_before:
                    raise EggConflictError("устаревший подсчёт")
                if (
                    self._state.pending_count_id is not None
                    and self._state.pending_count_id != updated.id
                ) or any(
                    other.status == "pending" and other.id != updated.id
                    for other in self._counts.values()
                ):
                    raise EggConflictError("уже есть неразрешённая проверка")
                updated = updated.model_copy(
                    update={"delta": updated.eggs - updated.current_before}
                )
                self._counts[updated.id] = updated
                self._set_state(
                    pending_count_id=updated.id,
                    dirty=False,
                    next_count_at=(
                        next_count_at if next_count_at is not None else self._state.next_count_at
                    ),
                    updated_at=now,
                )
                return updated
            self._counts[updated.id] = updated
            try:
                if status == "accepted":
                    updated = self._accept_locked(
                        updated,
                        now=now,
                        laid_at=laid_at,
                        next_count_at=next_count_at,
                        clear_pending=False,
                    )
                elif next_count_at is not None:
                    self._set_state(next_count_at=next_count_at, updated_at=now)
            except Exception:
                self._counts[original.id] = original
                raise
            return self._counts[updated.id]

    async def apply_count(
        self,
        count_id: uuid.UUID,
        now: datetime,
        min_confidence: float,
        laid_at: datetime | None = None,
        next_count_at: datetime | None = None,
    ) -> CoopEggCount:
        async with self._lock:
            count = self._counts.get(count_id)
            if count is None:
                raise EggNotFoundError("подсчёт не найден")
            if count.status != "ignored" or count.completed_at is not None:
                raise EggConflictError("подсчёт уже обработан")
            self._check_baseline(count)
            if (
                count.error is not None
                or count.eggs is None
                or count.confidence is None
                or count.hen_present is None
                or count.occluded is None
            ):
                updated = self._update_count(
                    count,
                    status="ignored",
                    outcome="unknown",
                    delta=None,
                    completed_at=now,
                )
                if next_count_at is not None:
                    self._set_state(next_count_at=next_count_at, updated_at=now)
                return updated
            requires_review = count.hen_present is True or count.occluded is True
            if requires_review and not (
                count.confidence >= min_confidence and count.eggs > count.current_before
            ):
                updated = self._update_count(
                    count,
                    status="ignored",
                    outcome="unknown",
                    delta=None,
                    completed_at=now,
                )
                if next_count_at is not None:
                    self._set_state(next_count_at=next_count_at, updated_at=now)
                return updated
            if requires_review or count.confidence < min_confidence:
                if self._state.pending_count_id is not None:
                    raise EggConflictError("уже есть неразрешённая проверка")
                updated = self._update_count(
                    count,
                    status="pending",
                    outcome="unknown",
                    delta=count.eggs - count.current_before,
                    completed_at=now,
                )
                self._set_state(
                    pending_count_id=updated.id,
                    dirty=False,
                    next_count_at=(
                        next_count_at if next_count_at is not None else self._state.next_count_at
                    ),
                    updated_at=now,
                )
                return updated
            return self._accept_locked(
                count,
                now=now,
                laid_at=laid_at,
                next_count_at=next_count_at,
                clear_pending=False,
            )

    async def resolve_pending(
        self,
        count_id: uuid.UUID,
        accept: bool,
        now: datetime,
        retry_seconds: float,
    ) -> PendingResolution:
        async with self._lock:
            count = self._counts.get(count_id)
            if count is None:
                raise EggNotFoundError("подсчёт не найден")
            if count.status == "pending":
                if self._state.pending_count_id != count.id:
                    raise EggConflictError("проверка устарела")
                self._check_baseline(count)
                if accept:
                    if count.eggs is None:
                        raise EggConflictError("в проверке нет числа яиц")
                    self._accept_locked(
                        count,
                        now=now,
                        laid_at=None,
                        next_count_at=now,
                        clear_pending=True,
                    )
                    return PendingResolution(resolution="accepted", state=self._state)
                # Отклонение: повторный подсчёт после retry; baseline и статистика не меняются.
                self._update_count(
                    count,
                    status="rejected",
                    outcome="unknown",
                    delta=None,
                    completed_at=now,
                )
                retry_at = now + timedelta(seconds=retry_seconds)
                existing_next = self._state.next_count_at
                next_count_at = retry_at if existing_next is None else max(retry_at, existing_next)
                self._set_state(
                    pending_count_id=None,
                    dirty=True,
                    next_count_at=next_count_at,
                    updated_at=now,
                )
                return PendingResolution(resolution="rejected", state=self._state)
            if count.status == "accepted":
                if accept:
                    return PendingResolution(resolution="already_resolved", state=self._state)
                raise EggConflictError("проверка уже подтверждена")
            if count.status == "rejected":
                if not accept:
                    return PendingResolution(resolution="already_resolved", state=self._state)
                raise EggConflictError("проверка уже отклонена")
            raise EggConflictError("запись не является проверкой")

    async def collect_manual(self, now: datetime) -> CoopEggState:
        async with self._lock:
            if self._state.pending_count_id is not None:
                pending = self._counts.get(self._state.pending_count_id)
                if pending is not None and pending.status == "pending":
                    self._update_count(
                        pending,
                        status="ignored",
                        outcome="unknown",
                        error="инвалидирован ручным сбором",
                    )
            collection_id = uuid.uuid4()
            self._collections[collection_id] = CoopCollection(
                id=collection_id,
                collected_at=now,
                method="manual",
                eggs_before=self._state.current_eggs,
                current_after=0,
                count_id=None,
            )
            return self._set_state(
                current_eggs=0,
                pending_count_id=None,
                dirty=True,
                updated_at=now,
            )

    async def finalize_night_recount(self, day: date, now: datetime) -> CoopEggState:
        async with self._lock:
            if self._state.initialized:
                self._set_daily(day, now, final_eggs=self._state.current_eggs)
            return self._set_state(
                night_recount_day=day,
                night_attempts=0,
                night_attempt_day=day,
                updated_at=now,
            )

    async def record_night_attempt(self, day: date, now: datetime) -> CoopEggState:
        async with self._lock:
            attempts = self._state.night_attempts + 1 if self._state.night_attempt_day == day else 1
            return self._set_state(
                night_attempts=attempts,
                night_attempt_day=day,
                updated_at=now,
            )

    async def get_pending(self) -> CoopEggCount | None:
        async with self._lock:
            if self._state.pending_count_id is not None:
                count = self._counts.get(self._state.pending_count_id)
                if count is not None and count.status == "pending":
                    return count
            for count in self._counts.values():
                if count.status == "pending":
                    return count
            return None

    async def list_lays(self, limit: int = 50) -> list[CoopLayEvent]:
        async with self._lock:
            lays = sorted(
                self._lays.values(),
                key=lambda item: (item.laid_at, item.created_at, str(item.id)),
                reverse=True,
            )
            return lays[: max(0, limit)]

    async def list_days(self, limit: int = 60) -> list[CoopDailyStats]:
        async with self._lock:
            days = sorted(self._days.values(), key=lambda item: item.day, reverse=True)
            return days[: max(0, limit)]

    async def list_photo_references(self) -> set[str]:
        async with self._lock:
            refs: set[str] = set()
            for visit in self._visits.values():
                if visit.photo_file:
                    refs.add(visit.photo_file)
            for count in self._counts.values():
                if count.photo_file:
                    refs.add(count.photo_file)
            for lay in self._lays.values():
                if lay.photo_file:
                    refs.add(lay.photo_file)
            return refs

    async def cleanup(self, retention_days: int, now: datetime) -> int:
        async with self._lock:
            cutoff = now - timedelta(days=retention_days)
            removed = 0
            if self._state.pending_count_id is not None:
                pending = self._counts.get(self._state.pending_count_id)
                if pending is not None and pending.counted_at < cutoff:
                    self._set_state(pending_count_id=None, dirty=True, updated_at=now)
            old_lays = [
                lay_id
                for lay_id, lay in self._lays.items()
                if lay.created_at < cutoff or lay.count_id not in self._counts
            ]
            for lay_id in old_lays:
                del self._lays[lay_id]
                removed += 1
            old_collections = [
                cid for cid, item in self._collections.items() if item.collected_at < cutoff
            ]
            for cid in old_collections:
                del self._collections[cid]
                removed += 1
            old_counts = {cid for cid, count in self._counts.items() if count.counted_at < cutoff}
            if old_counts:
                if self._state.pending_count_id in old_counts:
                    self._set_state(pending_count_id=None, dirty=True, updated_at=now)
                for cid in old_counts:
                    del self._counts[cid]
                    removed += 1
                for lay_id, lay in list(self._lays.items()):
                    if lay.count_id in old_counts:
                        del self._lays[lay_id]
                        removed += 1
                for collection in self._collections.values():
                    if collection.count_id in old_counts:
                        self._collections[collection.id] = collection.model_copy(
                            update={"count_id": None}
                        )
                for count in list(self._counts.values()):
                    updates: dict[str, object] = {}
                    if count.visit_id is not None and count.visit_id not in self._visits:
                        updates["visit_id"] = None
                    if count.verification_of in old_counts:
                        updates["verification_of"] = None
                    if updates:
                        self._counts[count.id] = count.model_copy(update=updates)
            old_visits = {vid for vid, visit in self._visits.items() if visit.created_at < cutoff}
            if old_visits:
                for vid in old_visits:
                    del self._visits[vid]
                    removed += 1
                for count in list(self._counts.values()):
                    updates = {}
                    if count.visit_id in old_visits:
                        updates["visit_id"] = None
                    if updates:
                        self._counts[count.id] = count.model_copy(update=updates)
                for lay_id, lay in list(self._lays.items()):
                    if lay.visit_id in old_visits:
                        self._lays[lay_id] = lay.model_copy(update={"visit_id": None})
            for count in self._counts.values():
                if count.verification_of is not None and count.verification_of not in self._counts:
                    self._counts[count.id] = count.model_copy(update={"verification_of": None})
            return removed


# --- PostgreSQL ---

_COUNT_COLUMNS = (
    "id, counted_at, eggs, confidence, hen_present, occluded, reason, error, raw, "
    "status, outcome, delta, current_before, photo_file, visit_id, verification_of, completed_at"
)
_VISIT_COLUMNS = (
    "id, frigate_event_id, camera, started_at, ended_at, photo_file, photo_attempts, "
    "photo_next_attempt_at, created_at"
)
_STATE_COLUMNS = (
    "initialized, current_eggs, laid_today, day, dirty, pending_count_id, last_count_at, "
    "last_visit_end_at, next_count_at, night_recount_day, night_attempts, night_attempt_day, "
    "event_cursor_start_at, updated_at"
)
_LAY_COLUMNS = (
    "l.id, l.laid_at, l.visit_id, l.count_id, "
    "COALESCE(l.photo_file, v.photo_file) AS photo_file, l.eggs_after, c.delta, l.created_at"
)
_DAILY_COLUMNS = "day, laid_count, final_eggs, updated_at"


def _row_to_visit(row: asyncpg.Record) -> CoopVisit:
    return CoopVisit(
        id=row["id"],
        frigate_event_id=row["frigate_event_id"],
        camera=row["camera"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        photo_file=row["photo_file"],
        photo_attempts=int(row["photo_attempts"]),
        photo_next_attempt_at=row["photo_next_attempt_at"],
        created_at=row["created_at"],
    )


def _row_to_count(row: asyncpg.Record) -> CoopEggCount:
    return CoopEggCount(
        id=row["id"],
        counted_at=row["counted_at"],
        eggs=row["eggs"],
        confidence=row["confidence"],
        hen_present=row["hen_present"],
        occluded=row["occluded"],
        reason=row["reason"],
        error=row["error"],
        raw=_parse_raw(row["raw"]),
        status=row["status"],
        outcome=row["outcome"],
        delta=row["delta"],
        current_before=row["current_before"],
        photo_file=row["photo_file"],
        visit_id=row["visit_id"],
        verification_of=row["verification_of"],
        completed_at=row["completed_at"],
    )


def _row_to_state(row: asyncpg.Record) -> CoopEggState:
    return CoopEggState(
        initialized=bool(row["initialized"]),
        current_eggs=int(row["current_eggs"]),
        laid_today=int(row["laid_today"]),
        day=row["day"],
        dirty=bool(row["dirty"]),
        pending_count_id=row["pending_count_id"],
        last_count_at=row["last_count_at"],
        last_visit_end_at=row["last_visit_end_at"],
        next_count_at=row["next_count_at"],
        night_recount_day=row["night_recount_day"],
        night_attempts=int(row["night_attempts"]),
        night_attempt_day=row["night_attempt_day"],
        event_cursor_start_at=row["event_cursor_start_at"],
        updated_at=row["updated_at"],
    )


def _row_to_lay(row: asyncpg.Record) -> CoopLayEvent:
    return CoopLayEvent(
        id=row["id"],
        laid_at=row["laid_at"],
        visit_id=row["visit_id"],
        count_id=row["count_id"],
        photo_file=row["photo_file"],
        eggs_after=row["eggs_after"],
        delta=row["delta"],
        created_at=row["created_at"],
    )


def _row_to_daily(row: asyncpg.Record) -> CoopDailyStats:
    return CoopDailyStats(
        day=row["day"],
        laid_count=int(row["laid_count"]),
        final_eggs=row["final_eggs"],
        updated_at=row["updated_at"],
    )


class PostgresEggStore:
    """Хранилище учёта яиц в PostgreSQL (миграция 0014, параметризованный SQL)."""

    def __init__(self, database: Database, *, house_timezone: tzinfo | None = None) -> None:
        self._database = database
        self._tz = house_timezone or UTC

    async def _select_state(self, conn: asyncpg.Connection) -> asyncpg.Record:
        row = await conn.fetchrow(
            f"SELECT {_STATE_COLUMNS} FROM coop_egg_state WHERE id = 1 FOR UPDATE"
        )
        if row is None:
            await conn.execute(
                "INSERT INTO coop_egg_state (id, day) VALUES (1, $1) ON CONFLICT (id) DO NOTHING",
                datetime.now(tz=self._tz).date(),
            )
            row = await conn.fetchrow(
                f"SELECT {_STATE_COLUMNS} FROM coop_egg_state WHERE id = 1 FOR UPDATE"
            )
        if row is None:  # pragma: no cover - защита инварианта
            raise DatabaseError("состояние курятника не найдено")
        return row

    async def _update_state(self, conn: asyncpg.Connection, **fields: object) -> asyncpg.Record:
        keys = list(fields)
        assignments = ", ".join(f"{key} = ${index + 1}" for index, key in enumerate(keys))
        row = await conn.fetchrow(
            f"UPDATE coop_egg_state SET {assignments} WHERE id = 1 RETURNING {_STATE_COLUMNS}",
            *[fields[key] for key in keys],
        )
        if row is None:  # pragma: no cover
            raise DatabaseError("состояние курятника не найдено после обновления")
        return row

    async def get_state(self) -> CoopEggState:
        async with db_operation("чтение состояния учёта яиц"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(f"SELECT {_STATE_COLUMNS} FROM coop_egg_state WHERE id = 1")
        if row is None:  # pragma: no cover - сид миграции
            raise DatabaseError("состояние курятника не инициализировано")
        return _row_to_state(row)

    async def _ensure_daily(
        self, conn: asyncpg.Connection, day: date, now: datetime
    ) -> asyncpg.Record:
        await conn.execute(
            "INSERT INTO coop_daily_stats (day, laid_count, final_eggs, updated_at) "
            "VALUES ($1, 0, NULL, $2) ON CONFLICT (day) DO NOTHING",
            day,
            now,
        )
        row = await conn.fetchrow(
            f"SELECT {_DAILY_COLUMNS} FROM coop_daily_stats WHERE day = $1 FOR UPDATE", day
        )
        if row is None:  # pragma: no cover
            raise DatabaseError("суточная статистика не создана")
        return row

    async def _set_daily(
        self,
        conn: asyncpg.Connection,
        day: date,
        now: datetime,
        *,
        laid_count: int | None = None,
        final_eggs: int | None | object = ...,
    ) -> None:
        await self._ensure_daily(conn, day, now)
        if laid_count is not None and final_eggs is not ...:
            await conn.execute(
                "UPDATE coop_daily_stats SET laid_count = $2, final_eggs = $3, updated_at = $4 "
                "WHERE day = $1",
                day,
                laid_count,
                final_eggs,
                now,
            )
        elif laid_count is not None:
            await conn.execute(
                "UPDATE coop_daily_stats SET laid_count = $2, updated_at = $3 WHERE day = $1",
                day,
                laid_count,
                now,
            )
        elif final_eggs is not ...:
            await conn.execute(
                "UPDATE coop_daily_stats SET final_eggs = $2, updated_at = $3 WHERE day = $1",
                day,
                final_eggs,
                now,
            )
        else:
            await conn.execute(
                "UPDATE coop_daily_stats SET updated_at = $2 WHERE day = $1", day, now
            )

    async def _add_daily_lay(
        self, conn: asyncpg.Connection, day: date, delta: int, now: datetime
    ) -> None:
        await self._ensure_daily(conn, day, now)
        await conn.execute(
            "UPDATE coop_daily_stats SET laid_count = laid_count + $2, updated_at = $3 "
            "WHERE day = $1",
            day,
            delta,
            now,
        )

    async def rollover_day(self, now: datetime, day: date) -> CoopEggState:
        async with db_operation("смена суток учёта яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    if day <= state.day:
                        return state
                    existing = await conn.fetchrow(
                        f"SELECT {_DAILY_COLUMNS} FROM coop_daily_stats WHERE day = $1 FOR UPDATE",
                        state.day,
                    )
                    await self._ensure_daily(conn, state.day, now)
                    laid_count = (
                        int(existing["laid_count"]) if existing is not None else state.laid_today
                    )
                    final_eggs = (
                        existing["final_eggs"]
                        if existing is not None and existing["final_eggs"] is not None
                        else (state.current_eggs if state.initialized else None)
                    )
                    await self._set_daily(
                        conn, state.day, now, laid_count=laid_count, final_eggs=final_eggs
                    )
                    row = await self._update_state(
                        conn,
                        day=day,
                        laid_today=0,
                        night_attempts=0,
                        night_attempt_day=None,
                        updated_at=now,
                    )
                    return _row_to_state(row)

    async def record_visit(self, draft: CoopVisitDraft, now: datetime) -> CoopVisit:
        async with db_operation("запись визита курицы"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await self._select_state(conn)
                    existing = await conn.fetchrow(
                        f"SELECT {_VISIT_COLUMNS} FROM coop_visits WHERE frigate_event_id = $1",
                        draft.frigate_event_id,
                    )
                    if existing is not None:
                        return _row_to_visit(existing)
                    row = await conn.fetchrow(
                        "INSERT INTO coop_visits "
                        "(id, frigate_event_id, camera, started_at, ended_at, photo_attempts, "
                        "created_at) VALUES ($1, $2, $3, $4, $5, $6, $7) "
                        "ON CONFLICT (frigate_event_id) DO NOTHING "
                        f"RETURNING {_VISIT_COLUMNS}",
                        uuid.uuid4(),
                        draft.frigate_event_id,
                        draft.camera,
                        draft.started_at,
                        draft.ended_at,
                        0 if draft.has_snapshot else PHOTO_ATTEMPTS_UNRETRYABLE,
                        now,
                    )
                    if row is None:
                        # Гонка вставок: визит уже создан другим процессом — не меняем состояние.
                        existing = await conn.fetchrow(
                            f"SELECT {_VISIT_COLUMNS} FROM coop_visits WHERE frigate_event_id = $1",
                            draft.frigate_event_id,
                        )
                        if existing is None:  # pragma: no cover
                            raise DatabaseError("визит не найден после конфликта вставки")
                        return _row_to_visit(existing)
                    visit = _row_to_visit(row)
                    state_row = await self._select_state(conn)
                    state = _row_to_state(state_row)
                    last_end = state.last_visit_end_at
                    if last_end is None or draft.ended_at > last_end:
                        last_end = draft.ended_at
                    await self._update_state(
                        conn,
                        dirty=True,
                        last_visit_end_at=last_end,
                        updated_at=now,
                    )
                    return visit

    async def get_last_visit(self) -> CoopVisit | None:
        async with db_operation("чтение последнего визита"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                f"SELECT {_VISIT_COLUMNS} FROM coop_visits "
                "ORDER BY ended_at DESC, created_at DESC, id DESC LIMIT 1"
            )
        return None if row is None else _row_to_visit(row)

    async def list_visits(self, limit: int = 12) -> list[CoopVisit]:
        async with db_operation("чтение последних визитов"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(
                f"SELECT {_VISIT_COLUMNS} FROM coop_visits "
                "ORDER BY ended_at DESC, created_at DESC, id DESC LIMIT $1",
                max(0, limit),
            )
        return [_row_to_visit(row) for row in rows]

    async def list_pending_visits(
        self,
        count: CoopEggCount,
        previous_counted_at: datetime | None,
        limit: int = 12,
    ) -> list[CoopVisit]:
        if limit <= 0:
            return []
        async with db_operation("чтение визитов для проверки подсчёта"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(
                "WITH linked AS ("
                f"SELECT {_VISIT_COLUMNS} FROM coop_visits WHERE id = $1::uuid"
                "), others AS ("
                f"SELECT {_VISIT_COLUMNS} FROM coop_visits "
                "WHERE ended_at <= $2 AND ($3::timestamptz IS NULL OR ended_at > $3) "
                "AND ($1::uuid IS NULL OR id <> $1) "
                "ORDER BY ended_at DESC, created_at DESC, id DESC "
                "LIMIT GREATEST($4 - (SELECT count(*) FROM linked), 0)"
                ") "
                f"SELECT {_VISIT_COLUMNS} FROM ("
                "SELECT * FROM linked UNION ALL SELECT * FROM others"
                ") AS combined "
                "ORDER BY ended_at DESC, created_at DESC, id DESC",
                count.visit_id,
                count.counted_at,
                previous_counted_at,
                limit,
            )
        return [_row_to_visit(row) for row in rows]

    async def list_visits_missing_photos(
        self,
        now: datetime | None = None,
        limit: int = 20,
        max_attempts: int = 10,
    ) -> list[CoopVisit]:
        reference = now or datetime.now(tz=UTC)
        async with db_operation("чтение визитов без фото"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(
                f"SELECT {_VISIT_COLUMNS} FROM coop_visits "
                "WHERE photo_file IS NULL AND photo_attempts < $2 "
                "AND (photo_next_attempt_at IS NULL OR photo_next_attempt_at <= $3) "
                "ORDER BY ended_at, created_at, id LIMIT $1",
                max(0, limit),
                max_attempts,
                reference,
            )
        return [_row_to_visit(row) for row in rows]

    async def mark_visit_photo_failed(self, visit_id: uuid.UUID, next_attempt_at: datetime) -> bool:
        async with db_operation("отметка неудачной загрузки фото визита"):
            pool = await self._database.get_pool()
            status = await pool.execute(
                "UPDATE coop_visits SET photo_attempts = photo_attempts + 1, "
                "photo_next_attempt_at = $2 WHERE id = $1 AND photo_file IS NULL",
                visit_id,
                next_attempt_at,
            )
        return _rowcount(status) > 0

    async def defer_visit_photo(self, visit_id: uuid.UUID, next_attempt_at: datetime) -> bool:
        async with db_operation("отсрочка загрузки фото визита"):
            pool = await self._database.get_pool()
            status = await pool.execute(
                "UPDATE coop_visits SET photo_next_attempt_at = $2 "
                "WHERE id = $1 AND photo_file IS NULL",
                visit_id,
                next_attempt_at,
            )
        return _rowcount(status) > 0

    async def set_visit_photo(self, visit_id: uuid.UUID, photo_file: str, now: datetime) -> bool:
        from ai_house.egg_photos import validate_photo_name

        try:
            validate_photo_name(photo_file)
        except ValueError as exc:
            raise EggConflictError("недопустимое имя фото") from exc
        async with db_operation("сохранение имени фото визита"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    status = await conn.execute(
                        "UPDATE coop_visits SET photo_file = $2 "
                        "WHERE id = $1 AND photo_file IS NULL",
                        visit_id,
                        photo_file,
                    )
                    if _rowcount(status) == 0:
                        return False
                    await conn.execute(
                        "UPDATE coop_lay_events SET photo_file = $2 "
                        "WHERE visit_id = $1 AND photo_file IS NULL",
                        visit_id,
                        photo_file,
                    )
        return True

    async def advance_event_cursor(self, cursor: datetime, now: datetime) -> datetime:
        async with db_operation("сдвиг курсора событий курятника"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    existing = state.event_cursor_start_at
                    if existing is not None and existing >= cursor:
                        return existing
                    await self._update_state(conn, event_cursor_start_at=cursor, updated_at=now)
                    return cursor

    async def note_bird_activity(
        self, observed_at: datetime, now: datetime, quiet_seconds: float
    ) -> datetime:
        candidate = observed_at + timedelta(seconds=quiet_seconds)
        async with db_operation("учёт активности птицы в курятнике"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    existing = state.next_count_at
                    if existing is None or candidate > existing:
                        await self._update_state(conn, next_count_at=candidate, updated_at=now)
                        return candidate
                    return existing

    async def claim_count(
        self,
        now: datetime,
        max_calls_per_hour: int,
        next_count_at: datetime,
        visit_id: uuid.UUID | None = None,
        photo_file: str | None = None,
        verification_of: uuid.UUID | None = None,
    ) -> CoopEggCount | None:
        async with db_operation("резервирование попытки подсчёта яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    if state.pending_count_id is not None:
                        return None
                    pending = await conn.fetchval(
                        "SELECT 1 FROM coop_egg_counts WHERE status = 'pending' LIMIT 1"
                    )
                    if pending is not None:
                        return None
                    if verification_of is None:
                        if state.next_count_at is not None and now < state.next_count_at:
                            return None
                    window_start = now - timedelta(hours=1)
                    attempts = int(
                        await conn.fetchval(
                            "SELECT count(*) FROM coop_egg_counts WHERE counted_at >= $1",
                            window_start,
                        )
                        or 0
                    )
                    if attempts >= max_calls_per_hour:
                        return None
                    count_id = uuid.uuid4()
                    row = await conn.fetchrow(
                        "INSERT INTO coop_egg_counts "
                        "(id, counted_at, current_before, photo_file, visit_id, "
                        "verification_of) VALUES ($1, $2, $3, $4, $5, $6) "
                        "ON CONFLICT DO NOTHING "
                        f"RETURNING {_COUNT_COLUMNS}",
                        count_id,
                        now,
                        state.current_eggs,
                        photo_file,
                        visit_id,
                        verification_of,
                    )
                    if row is None:
                        return None
                    await self._update_state(conn, next_count_at=next_count_at, updated_at=now)
                    return _row_to_count(row)

    async def complete_count(
        self,
        count_id: uuid.UUID,
        now: datetime,
        eggs: int | None = None,
        confidence: float | None = None,
        hen_present: bool | None = None,
        occluded: bool | None = None,
        reason: str | None = None,
        raw: dict[str, object] | None = None,
        error: str | None = None,
        photo_file: str | None = None,
        status: CountStatus = "ignored",
        outcome: CountOutcome = "unknown",
        delta: int | None = None,
        laid_at: datetime | None = None,
        next_count_at: datetime | None = None,
        finalize: bool = True,
    ) -> CoopEggCount:
        async with db_operation("завершение попытки подсчёта яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    row = await conn.fetchrow(
                        f"SELECT {_COUNT_COLUMNS} FROM coop_egg_counts WHERE id = $1 FOR UPDATE",
                        count_id,
                    )
                    if row is None:
                        raise EggNotFoundError("подсчёт не найден")
                    count = _row_to_count(row)
                    if count.completed_at is not None and not (
                        status == "pending" and count.status == "pending"
                    ):
                        raise EggConflictError("подсчёт уже завершён")
                    if status == "pending":
                        if eggs is None:
                            raise EggConflictError("pending без числа яиц")
                        candidate = count.model_copy(update={"eggs": eggs})
                        if state.current_eggs != candidate.current_before:
                            raise EggConflictError("устаревший подсчёт")
                        if (
                            state.pending_count_id is not None
                            and state.pending_count_id != count_id
                        ):
                            raise EggConflictError("уже есть неразрешённая проверка")
                        other = await conn.fetchval(
                            "SELECT 1 FROM coop_egg_counts WHERE status = 'pending' AND id <> $1",
                            count_id,
                        )
                        if other is not None:
                            raise EggConflictError("уже есть неразрешённая проверка")
                    raw_json = json.dumps(
                        _normalize_raw(raw) if raw is not None else count.raw,
                        ensure_ascii=False,
                    )
                    photo = photo_file if photo_file is not None else count.photo_file
                    if photo is not None:
                        from ai_house.egg_photos import validate_photo_name

                        try:
                            validate_photo_name(photo)
                        except ValueError as exc:
                            raise EggConflictError("недопустимое имя фото") from exc
                    reason_value = _truncate(reason)
                    error_value = _truncate(error)
                    outcome_value = outcome if status != "pending" else "unknown"
                    completed_at = now if status == "pending" or finalize else count.completed_at
                    try:
                        updated_row = await conn.fetchrow(
                            "UPDATE coop_egg_counts SET eggs = $2, confidence = $3, "
                            "hen_present = $4, occluded = $5, reason = $6, error = $7, "
                            "raw = $8::jsonb, status = $9, outcome = $10, delta = $11, "
                            "photo_file = $12, completed_at = $13 WHERE id = $1 "
                            f"RETURNING {_COUNT_COLUMNS}",
                            count_id,
                            eggs,
                            confidence,
                            hen_present,
                            occluded,
                            reason_value,
                            error_value,
                            raw_json,
                            status,
                            outcome_value,
                            delta,
                            photo,
                            completed_at,
                        )
                    except asyncpg.UniqueViolationError as exc:
                        raise EggConflictError("уже есть неразрешённая проверка") from exc
                    if updated_row is None:  # pragma: no cover
                        raise DatabaseError("подсчёт не найден после обновления")
                    updated = _row_to_count(updated_row)
                    if status == "pending":
                        assert updated.eggs is not None
                        updated_row = await conn.fetchrow(
                            "UPDATE coop_egg_counts SET delta = $2 WHERE id = $1 "
                            f"RETURNING {_COUNT_COLUMNS}",
                            count_id,
                            updated.eggs - updated.current_before,
                        )
                        updated = _row_to_count(updated_row)
                        await self._update_state(
                            conn,
                            pending_count_id=count_id,
                            dirty=False,
                            next_count_at=(
                                next_count_at if next_count_at is not None else state.next_count_at
                            ),
                            updated_at=now,
                        )
                    elif status == "accepted":
                        updated = await self._accept_locked(
                            conn,
                            state,
                            updated,
                            now=now,
                            laid_at=laid_at,
                            next_count_at=next_count_at,
                            clear_pending=False,
                        )
                    else:
                        if next_count_at is not None:
                            await self._update_state(
                                conn, next_count_at=next_count_at, updated_at=now
                            )
                    return updated

    async def _accept_locked(
        self,
        conn: asyncpg.Connection,
        state: CoopEggState,
        count: CoopEggCount,
        *,
        now: datetime,
        laid_at: datetime | None,
        next_count_at: datetime | None,
        clear_pending: bool,
    ) -> CoopEggCount:
        if count.eggs is None:
            raise EggConflictError("в подсчёте отсутствует число яиц")
        if state.current_eggs != count.current_before:
            raise EggConflictError("устаревший подсчёт: текущее число яиц изменилось")
        if not clear_pending and state.pending_count_id is not None:
            raise EggConflictError("есть неразрешённая проверка")
        eggs = count.eggs
        current = state.current_eggs
        initialized = state.initialized
        laid_today = state.laid_today
        if not initialized:
            outcome: CountOutcome = "unchanged"
            delta = 0
            new_current = eggs
            initialized = True
        elif eggs == current:
            outcome = "unchanged"
            delta = 0
            new_current = current
        elif eggs < current:
            outcome = "collection"
            delta = eggs - count.current_before
            new_current = eggs
            await conn.execute(
                "INSERT INTO coop_collections "
                "(id, collected_at, method, eggs_before, current_after, count_id) "
                "VALUES ($1, $2, 'auto', $3, $4, $5)",
                uuid.uuid4(),
                now,
                current,
                eggs,
                count.id,
            )
        else:
            outcome = "lay"
            delta = eggs - count.current_before
            new_current = eggs
            visit = None
            if count.visit_id is not None:
                visit = await conn.fetchrow(
                    "SELECT ended_at, photo_file FROM coop_visits WHERE id = $1",
                    count.visit_id,
                )
            lay_laid_at = laid_at or (visit["ended_at"] if visit is not None else count.counted_at)
            photo_file = visit["photo_file"] if visit is not None else None
            await conn.execute(
                "INSERT INTO coop_lay_events "
                "(id, laid_at, visit_id, count_id, photo_file, eggs_after, created_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                uuid.uuid4(),
                lay_laid_at,
                count.visit_id if visit is not None else None,
                count.id,
                photo_file,
                eggs,
                now,
            )
            lay_day = lay_laid_at.astimezone(self._tz).date()
            if lay_day == state.day:
                laid_today = state.laid_today + delta
                await self._set_daily(conn, state.day, now, laid_count=laid_today)
            else:
                await self._add_daily_lay(conn, lay_day, delta, now)
                await self._set_daily(conn, lay_day, now, final_eggs=eggs)
        updated_row = await conn.fetchrow(
            "UPDATE coop_egg_counts SET status = 'accepted', outcome = $2, delta = $3, "
            "completed_at = $4 WHERE id = $1 "
            f"RETURNING {_COUNT_COLUMNS}",
            count.id,
            outcome,
            delta,
            now,
        )
        if updated_row is None:  # pragma: no cover
            raise DatabaseError("подсчёт не найден после применения")
        updated_count = _row_to_count(updated_row)
        await self._set_daily(conn, state.day, now, final_eggs=new_current)
        if outcome == "lay" and laid_today != state.laid_today:
            await self._set_daily(conn, state.day, now, laid_count=laid_today)
        dirty = _next_after_accepted(state.dirty, state.last_visit_end_at, count.counted_at)
        fields: dict[str, object] = {
            "initialized": initialized,
            "current_eggs": new_current,
            "laid_today": laid_today,
            "dirty": dirty,
            "last_count_at": now,
            "next_count_at": next_count_at if next_count_at is not None else now,
            "updated_at": now,
        }
        if clear_pending:
            fields["pending_count_id"] = None
        await self._update_state(conn, **fields)
        return updated_count

    async def apply_count(
        self,
        count_id: uuid.UUID,
        now: datetime,
        min_confidence: float,
        laid_at: datetime | None = None,
        next_count_at: datetime | None = None,
    ) -> CoopEggCount:
        async with db_operation("применение подсчёта яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    row = await conn.fetchrow(
                        f"SELECT {_COUNT_COLUMNS} FROM coop_egg_counts WHERE id = $1 FOR UPDATE",
                        count_id,
                    )
                    if row is None:
                        raise EggNotFoundError("подсчёт не найден")
                    count = _row_to_count(row)
                    if count.status != "ignored" or count.completed_at is not None:
                        raise EggConflictError("подсчёт уже обработан")
                    if state.current_eggs != count.current_before:
                        raise EggConflictError("устаревший подсчёт")
                    if (
                        count.error is not None
                        or count.eggs is None
                        or count.confidence is None
                        or count.hen_present is None
                        or count.occluded is None
                    ):
                        updated_row = await conn.fetchrow(
                            "UPDATE coop_egg_counts SET status = 'ignored', outcome = 'unknown', "
                            "delta = NULL, completed_at = $2 WHERE id = $1 "
                            f"RETURNING {_COUNT_COLUMNS}",
                            count_id,
                            now,
                        )
                        if next_count_at is not None:
                            await self._update_state(
                                conn, next_count_at=next_count_at, updated_at=now
                            )
                        return _row_to_count(updated_row)
                    requires_review = count.hen_present is True or count.occluded is True
                    if requires_review and not (
                        count.confidence >= min_confidence and count.eggs > count.current_before
                    ):
                        updated_row = await conn.fetchrow(
                            "UPDATE coop_egg_counts SET status = 'ignored', outcome = 'unknown', "
                            "delta = NULL, completed_at = $2 WHERE id = $1 "
                            f"RETURNING {_COUNT_COLUMNS}",
                            count_id,
                            now,
                        )
                        if next_count_at is not None:
                            await self._update_state(
                                conn, next_count_at=next_count_at, updated_at=now
                            )
                        return _row_to_count(updated_row)
                    if requires_review or count.confidence < min_confidence:
                        if state.pending_count_id is not None:
                            raise EggConflictError("уже есть неразрешённая проверка")
                        updated_row = await conn.fetchrow(
                            "UPDATE coop_egg_counts SET status = 'pending', outcome = 'unknown', "
                            "delta = $2, completed_at = $3 WHERE id = $1 "
                            f"RETURNING {_COUNT_COLUMNS}",
                            count_id,
                            count.eggs - count.current_before,
                            now,
                        )
                        await self._update_state(
                            conn,
                            pending_count_id=count_id,
                            dirty=False,
                            next_count_at=(
                                next_count_at if next_count_at is not None else state.next_count_at
                            ),
                            updated_at=now,
                        )
                        return _row_to_count(updated_row)
                    return await self._accept_locked(
                        conn,
                        state,
                        count,
                        now=now,
                        laid_at=laid_at,
                        next_count_at=next_count_at,
                        clear_pending=False,
                    )

    async def resolve_pending(
        self,
        count_id: uuid.UUID,
        accept: bool,
        now: datetime,
        retry_seconds: float,
    ) -> PendingResolution:
        async with db_operation("разрешение проверки подсчёта яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    row = await conn.fetchrow(
                        f"SELECT {_COUNT_COLUMNS} FROM coop_egg_counts WHERE id = $1 FOR UPDATE",
                        count_id,
                    )
                    if row is None:
                        raise EggNotFoundError("подсчёт не найден")
                    count = _row_to_count(row)
                    if count.status == "pending":
                        if state.pending_count_id != count.id:
                            raise EggConflictError("проверка устарела")
                        if state.current_eggs != count.current_before:
                            raise EggConflictError("устаревший подсчёт")
                        if accept:
                            if count.eggs is None:
                                raise EggConflictError("в проверке нет числа яиц")
                            await self._accept_locked(
                                conn,
                                state,
                                count,
                                now=now,
                                laid_at=None,
                                next_count_at=now,
                                clear_pending=True,
                            )
                            new_state = _row_to_state(await self._select_state(conn))
                            return PendingResolution(resolution="accepted", state=new_state)
                        # Отклонение: повторный подсчёт после retry; baseline не меняется.
                        await conn.execute(
                            "UPDATE coop_egg_counts SET status = 'rejected', outcome = 'unknown', "
                            "delta = NULL, completed_at = $2 WHERE id = $1",
                            count.id,
                            now,
                        )
                        retry_at = now + timedelta(seconds=retry_seconds)
                        existing_next = state.next_count_at
                        next_count_at = (
                            retry_at if existing_next is None else max(retry_at, existing_next)
                        )
                        await self._update_state(
                            conn,
                            pending_count_id=None,
                            dirty=True,
                            next_count_at=next_count_at,
                            updated_at=now,
                        )
                        new_state = _row_to_state(await self._select_state(conn))
                        return PendingResolution(resolution="rejected", state=new_state)
                    if count.status == "accepted":
                        if accept:
                            return PendingResolution(resolution="already_resolved", state=state)
                        raise EggConflictError("проверка уже подтверждена")
                    if count.status == "rejected":
                        if not accept:
                            return PendingResolution(resolution="already_resolved", state=state)
                        raise EggConflictError("проверка уже отклонена")
                    raise EggConflictError("запись не является проверкой")

    async def collect_manual(self, now: datetime) -> CoopEggState:
        async with db_operation("ручная отметка сбора яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    if state.pending_count_id is not None:
                        await conn.execute(
                            "UPDATE coop_egg_counts SET status = 'ignored', outcome = 'unknown', "
                            "error = $2 WHERE id = $1 AND status = 'pending'",
                            state.pending_count_id,
                            "инвалидирован ручным сбором",
                        )
                    await conn.execute(
                        "INSERT INTO coop_collections "
                        "(id, collected_at, method, eggs_before, current_after, count_id) "
                        "VALUES ($1, $2, 'manual', $3, 0, NULL)",
                        uuid.uuid4(),
                        now,
                        state.current_eggs,
                    )
                    row = await self._update_state(
                        conn,
                        current_eggs=0,
                        pending_count_id=None,
                        dirty=True,
                        updated_at=now,
                    )
                    return _row_to_state(row)

    async def finalize_night_recount(self, day: date, now: datetime) -> CoopEggState:
        async with db_operation("фиксация ночного пересчёта яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    if state.initialized:
                        await self._set_daily(conn, day, now, final_eggs=state.current_eggs)
                    row = await self._update_state(
                        conn,
                        night_recount_day=day,
                        night_attempts=0,
                        night_attempt_day=day,
                        updated_at=now,
                    )
                    return _row_to_state(row)

    async def record_night_attempt(self, day: date, now: datetime) -> CoopEggState:
        async with db_operation("учёт неудачной попытки ночного пересчёта"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    attempts = state.night_attempts + 1 if state.night_attempt_day == day else 1
                    row = await self._update_state(
                        conn,
                        night_attempts=attempts,
                        night_attempt_day=day,
                        updated_at=now,
                    )
                    return _row_to_state(row)

    async def get_pending(self) -> CoopEggCount | None:
        async with db_operation("чтение проверки подсчёта яиц"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                f"SELECT {_COUNT_COLUMNS} FROM coop_egg_counts "
                "WHERE status = 'pending' ORDER BY counted_at LIMIT 1"
            )
        return None if row is None else _row_to_count(row)

    async def list_lays(self, limit: int = 50) -> list[CoopLayEvent]:
        async with db_operation("чтение событий кладки яиц"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(
                f"SELECT {_LAY_COLUMNS} FROM coop_lay_events l "
                "LEFT JOIN coop_egg_counts c ON c.id = l.count_id "
                "LEFT JOIN coop_visits v ON v.id = l.visit_id "
                "ORDER BY l.laid_at DESC, l.created_at DESC, l.id DESC LIMIT $1",
                max(0, limit),
            )
        return [_row_to_lay(row) for row in rows]

    async def list_days(self, limit: int = 60) -> list[CoopDailyStats]:
        async with db_operation("чтение суточной статистики яиц"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(
                f"SELECT {_DAILY_COLUMNS} FROM coop_daily_stats ORDER BY day DESC LIMIT $1",
                max(0, limit),
            )
        return [_row_to_daily(row) for row in rows]

    async def list_photo_references(self) -> set[str]:
        async with db_operation("чтение ссылок на фото учёта яиц"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(
                "SELECT photo_file FROM coop_visits WHERE photo_file IS NOT NULL "
                "UNION SELECT photo_file FROM coop_egg_counts WHERE photo_file IS NOT NULL "
                "UNION SELECT photo_file FROM coop_lay_events WHERE photo_file IS NOT NULL"
            )
        return {row["photo_file"] for row in rows if isinstance(row["photo_file"], str)}

    async def cleanup(self, retention_days: int, now: datetime) -> int:
        cutoff = now - timedelta(days=retention_days)
        removed = 0
        async with db_operation("очистка старых записей учёта яиц"):
            pool = await self._database.get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction():
                    state = _row_to_state(await self._select_state(conn))
                    pending_old = False
                    if state.pending_count_id is not None:
                        pending = await conn.fetchrow(
                            "SELECT counted_at FROM coop_egg_counts WHERE id = $1",
                            state.pending_count_id,
                        )
                        if pending is not None and pending["counted_at"] < cutoff:
                            pending_old = True
                    if pending_old:
                        await self._update_state(
                            conn,
                            pending_count_id=None,
                            dirty=True,
                            updated_at=now,
                        )
                    status = await conn.execute(
                        "DELETE FROM coop_lay_events WHERE created_at < $1", cutoff
                    )
                    removed += _rowcount(status)
                    status = await conn.execute(
                        "DELETE FROM coop_collections WHERE collected_at < $1", cutoff
                    )
                    removed += _rowcount(status)
                    status = await conn.execute(
                        "DELETE FROM coop_egg_counts WHERE counted_at < $1", cutoff
                    )
                    removed += _rowcount(status)
                    status = await conn.execute(
                        "DELETE FROM coop_visits WHERE created_at < $1", cutoff
                    )
                    removed += _rowcount(status)
        return removed


def _rowcount(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0
