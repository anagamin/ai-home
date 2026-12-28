"""Сценарии камер: модели, хранилище сценариев/инцидентов/доставок.

Схема — миграция 0006_camera_scenarios: camera_scenarios (условия сценария:
камера/зона/метки + dwell и cooldown), camera_scenario_incidents (кандидат
события со статусом dwelling → vision_pending → confirmed/rejected/unknown/
suppressed/expired/cancelled), camera_scenario_deliveries (доставка фото в
Telegram со статусами pending/sent/failed/cancelled, попытками и backoff).
PostgreSQL — продакшен; InMemoryScenarioStore — тесты и offline-запуски.
Атомарные операции (cooldown + dwell, confirmed + доставки, vision-попытка и
бюджет) выполняются в одной транзакции. Сбои БД — DatabaseError из db.py.
"""

from __future__ import annotations

import json
import logging
import math
import string
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import asyncpg
from pydantic import BaseModel, ConfigDict

from ai_house.db import Database, DatabaseError, db_operation
from ai_house.notification_events import (
    InMemoryNotificationEventStore,
    insert_notification_event,
)

logger = logging.getLogger(__name__)

ScenarioAction = Literal["notify", "counter"]
IncidentStatus = Literal[
    "dwelling",
    "vision_pending",
    "confirmed",
    "rejected",
    "unknown",
    "suppressed",
    "expired",
    "cancelled",
]
DeliveryStatus = Literal["pending", "sent", "failed", "cancelled"]
DeliveryChannel = Literal["telegram", "voice"]
DELIVERY_CHANNELS: tuple[DeliveryChannel, ...] = ("telegram", "voice")
DEFAULT_DELIVERY_CHANNELS: tuple[DeliveryChannel, ...] = ("telegram",)
Box = tuple[float, float, float, float]

ACTIVE_INCIDENT_STATUSES: frozenset[str] = frozenset({"dwelling", "vision_pending"})
ALLOWED_TEMPLATE_PLACEHOLDERS: frozenset[str] = frozenset(
    {"name", "camera", "zone", "label", "time", "confidence"}
)


def validate_template_placeholders(template: str) -> None:
    """Проверяет плейсхолдеры шаблона уведомления.

    Разрешены только name/camera/zone/label/time/confidence; неизвестный
    плейсхолдер или синтаксическая ошибка форматирования — ValueError.
    """
    formatter = string.Formatter()
    try:
        parsed = list(formatter.parse(template))
    except ValueError as exc:
        raise ValueError(f"notification_template: ошибка синтаксиса ({exc})") from exc
    for _, field_name, _, _ in parsed:
        if field_name is None:
            continue
        if field_name not in ALLOWED_TEMPLATE_PLACEHOLDERS:
            raise ValueError(f"notification_template: неизвестный плейсхолдер {{{field_name}}}")


class ScenarioDraft(BaseModel):
    """Редактируемые поля сценария (вход create/update хранилища)."""

    model_config = ConfigDict(frozen=True)

    name: str
    enabled: bool = True
    camera: str
    zone: str
    labels: tuple[str, ...]
    dwell_seconds: float
    cooldown_seconds: float
    action: ScenarioAction = "notify"
    actions: tuple[DeliveryChannel, ...] = DEFAULT_DELIVERY_CHANNELS
    vision_prompt: str | None = None
    notification_template: str | None = None


class CameraScenario(BaseModel):
    """Сценарий камеры из camera_scenarios."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name: str
    enabled: bool
    camera: str
    zone: str
    labels: tuple[str, ...]
    dwell_seconds: float
    cooldown_seconds: float
    action: ScenarioAction
    actions: tuple[DeliveryChannel, ...] = DEFAULT_DELIVERY_CHANNELS
    vision_prompt: str | None = None
    notification_template: str | None = None
    config_version: int
    last_triggered_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ScenarioIncident(BaseModel):
    """Инцидент сценария (кандидат события или его терминальный исход)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    scenario_id: uuid.UUID
    scenario_version: int
    event_id: str
    camera: str
    zone: str
    label: str
    first_seen_at: datetime
    last_seen_at: datetime
    dwell_reached_at: datetime | None = None
    status: IncidentStatus
    snapshot_box: Box | None = None
    has_snapshot: bool = True
    message_text: str | None = None
    vision_attempted_at: datetime | None = None
    vision_match: bool | None = None
    vision_confidence: float | None = None
    vision_reason: str | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class ScenarioDelivery(BaseModel):
    """Доставка уведомления сценария (с данными инцидента для отправки)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    channel: DeliveryChannel
    chat_id: int | None
    status: DeliveryStatus
    attempts: int
    next_attempt_at: datetime
    last_error: str | None
    created_at: datetime
    sent_at: datetime | None
    event_id: str
    camera: str
    zone: str
    label: str
    message_text: str | None
    snapshot_box: Box | None
    scenario_id: uuid.UUID
    scenario_version: int


class ScenarioStore(Protocol):
    """Хранилище сценариев камер (PostgreSQL в продакшене, память в тестах)."""

    async def list_scenarios(self) -> list[CameraScenario]: ...
    async def list_enabled_scenarios(self) -> list[CameraScenario]: ...
    async def get_scenario(self, scenario_id: uuid.UUID) -> CameraScenario | None: ...
    async def create_scenario(self, draft: ScenarioDraft) -> CameraScenario: ...
    async def update_scenario(
        self, scenario_id: uuid.UUID, draft: ScenarioDraft
    ) -> CameraScenario | None: ...
    async def delete_scenario(self, scenario_id: uuid.UUID) -> bool: ...
    async def observe_candidate(
        self,
        scenario_id: uuid.UUID,
        scenario_version: int,
        event_id: str,
        camera: str,
        zone: str,
        label: str,
        box: Box | None,
        seen_at: datetime,
        gap_seconds: float,
        has_snapshot: bool = True,
    ) -> ScenarioIncident | None: ...
    async def get_incident(self, incident_id: uuid.UUID) -> ScenarioIncident | None: ...
    async def get_incident_by_event(
        self, scenario_id: uuid.UUID, event_id: str
    ) -> ScenarioIncident | None: ...
    async def list_active_incidents(self) -> list[ScenarioIncident]: ...
    async def reach_dwell(
        self, incident_id: uuid.UUID, reached_at: datetime
    ) -> ScenarioIncident | None: ...
    async def set_vision_pending(
        self, incident_id: uuid.UUID, now: datetime
    ) -> ScenarioIncident | None: ...
    async def count_vision_attempts_since(self, since: datetime) -> int: ...
    async def claim_vision_attempt(
        self, incident_id: uuid.UUID, now: datetime, window_start: datetime, max_calls: int
    ) -> bool: ...
    async def mark_confirmed_with_deliveries(
        self,
        incident_id: uuid.UUID,
        message_text: str,
        chat_ids: Sequence[int],
        now: datetime,
        *,
        vision_match: bool | None = None,
        vision_confidence: float | None = None,
        vision_reason: str | None = None,
    ) -> ScenarioIncident | None: ...
    async def finish_incident(
        self,
        incident_id: uuid.UUID,
        status: IncidentStatus,
        now: datetime,
        *,
        error: str | None = None,
        vision_match: bool | None = None,
        vision_confidence: float | None = None,
        vision_reason: str | None = None,
    ) -> ScenarioIncident | None: ...
    async def cancel_incident(
        self, incident_id: uuid.UUID, now: datetime, error: str | None = None
    ) -> ScenarioIncident | None: ...
    async def due_deliveries(
        self,
        now: datetime,
        channel: DeliveryChannel | None = None,
        limit: int = 50,
    ) -> list[ScenarioDelivery]: ...
    async def mark_delivery_sent(
        self, delivery_id: uuid.UUID, now: datetime, delivered_text: str | None = None
    ) -> bool: ...
    async def mark_delivery_failed(
        self, delivery_id: uuid.UUID, error: str, attempts: int
    ) -> bool: ...
    async def mark_delivery_cancelled(self, delivery_id: uuid.UUID, error: str) -> bool: ...
    async def mark_delivery_retry(
        self,
        delivery_id: uuid.UUID,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool: ...
    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int: ...


_SCENARIO_COLUMNS = (
    "id, name, enabled, camera, zone, labels, dwell_seconds, cooldown_seconds, action, "
    "delivery_channels, vision_prompt, notification_template, config_version, "
    "last_triggered_at, created_at, updated_at"
)
_INCIDENT_COLUMNS = (
    "id, scenario_id, scenario_version, event_id, camera, zone, label, first_seen_at, "
    "last_seen_at, dwell_reached_at, status, snapshot_box, has_snapshot, message_text, "
    "vision_attempted_at, vision_match, vision_confidence, vision_reason, error, "
    "created_at, updated_at"
)
_ACTIVE_INCIDENTS_LIMIT = 100

_SELECT_SCENARIOS_SQL = f"SELECT {_SCENARIO_COLUMNS} FROM camera_scenarios ORDER BY created_at, id"
_SELECT_ENABLED_SCENARIOS_SQL = (
    f"SELECT {_SCENARIO_COLUMNS} FROM camera_scenarios WHERE enabled ORDER BY created_at, id"
)
_SELECT_SCENARIO_SQL = f"SELECT {_SCENARIO_COLUMNS} FROM camera_scenarios WHERE id = $1"
_INSERT_SCENARIO_SQL = f"""
INSERT INTO camera_scenarios
    (id, name, enabled, camera, zone, labels, dwell_seconds, cooldown_seconds, action,
     delivery_channels, vision_prompt, notification_template)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
RETURNING {_SCENARIO_COLUMNS}
"""
_UPDATE_SCENARIO_SQL = f"""
UPDATE camera_scenarios
SET name = $2, enabled = $3, camera = $4, zone = $5, labels = $6, dwell_seconds = $7,
    cooldown_seconds = $8, action = $9, delivery_channels = $10, vision_prompt = $11,
    notification_template = $12, config_version = config_version + 1, updated_at = now()
WHERE id = $1
RETURNING {_SCENARIO_COLUMNS}
"""
_DELETE_SCENARIO_SQL = "DELETE FROM camera_scenarios WHERE id = $1"

_SELECT_INCIDENT_SQL = f"SELECT {_INCIDENT_COLUMNS} FROM camera_scenario_incidents WHERE id = $1"
_SELECT_INCIDENT_FOR_UPDATE_SQL = (
    f"SELECT {_INCIDENT_COLUMNS} FROM camera_scenario_incidents WHERE id = $1 FOR UPDATE"
)
_SELECT_INCIDENT_BY_EVENT_SQL = f"""
SELECT {_INCIDENT_COLUMNS} FROM camera_scenario_incidents
WHERE scenario_id = $1 AND event_id = $2
"""
_SELECT_INCIDENT_BY_EVENT_FOR_UPDATE_SQL = f"""
SELECT {_INCIDENT_COLUMNS} FROM camera_scenario_incidents
WHERE scenario_id = $1 AND event_id = $2
FOR UPDATE
"""
_SELECT_ACTIVE_INCIDENTS_SQL = f"""
SELECT {_INCIDENT_COLUMNS} FROM camera_scenario_incidents
WHERE status IN ('dwelling','vision_pending')
ORDER BY created_at, id
LIMIT {_ACTIVE_INCIDENTS_LIMIT}
"""
_SELECT_SCENARIO_FOR_INCIDENT_FOR_UPDATE_SQL = """
SELECT s.id, s.config_version, s.enabled, s.cooldown_seconds, s.last_triggered_at,
       s.delivery_channels
FROM camera_scenario_incidents i
JOIN camera_scenarios s ON s.id = i.scenario_id
WHERE i.id = $1
FOR UPDATE OF s
"""
_INSERT_INCIDENT_SQL = f"""
INSERT INTO camera_scenario_incidents
    (id, scenario_id, scenario_version, event_id, camera, zone, label, first_seen_at,
     last_seen_at, status, snapshot_box, has_snapshot)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'dwelling', $10::jsonb, $11)
ON CONFLICT (scenario_id, event_id) DO NOTHING
RETURNING {_INCIDENT_COLUMNS}
"""
_OBSERVE_UPDATE_INCIDENT_SQL = f"""
UPDATE camera_scenario_incidents
SET first_seen_at = $2, last_seen_at = $3,
    snapshot_box = CASE WHEN dwell_reached_at IS NULL
        THEN COALESCE($4::jsonb, snapshot_box) ELSE snapshot_box END,
    has_snapshot = has_snapshot OR $5::boolean,
    updated_at = $3
WHERE id = $1
RETURNING {_INCIDENT_COLUMNS}
"""
_CANCEL_INCIDENT_SQL = f"""
UPDATE camera_scenario_incidents
SET status = 'cancelled', error = COALESCE($3::text, error), updated_at = $2
WHERE id = $1 AND status IN ('dwelling','vision_pending')
RETURNING {_INCIDENT_COLUMNS}
"""
_SUPPRESS_INCIDENT_SQL = f"""
UPDATE camera_scenario_incidents
SET status = 'suppressed', error = $3, updated_at = $2
WHERE id = $1 AND status IN ('dwelling','vision_pending')
RETURNING {_INCIDENT_COLUMNS}
"""
_SET_DWELL_REACHED_SQL = f"""
UPDATE camera_scenario_incidents
SET dwell_reached_at = $2, updated_at = $2
WHERE id = $1 AND status = 'dwelling' AND dwell_reached_at IS NULL
RETURNING {_INCIDENT_COLUMNS}
"""
_RESERVE_SCENARIO_TRIGGER_SQL = """
UPDATE camera_scenarios
SET last_triggered_at = $2, updated_at = $2
WHERE id = $1
"""
_SET_VISION_PENDING_SQL = f"""
UPDATE camera_scenario_incidents
SET status = 'vision_pending', updated_at = $2
WHERE id = $1 AND status = 'dwelling' AND dwell_reached_at IS NOT NULL
RETURNING {_INCIDENT_COLUMNS}
"""
_SET_VISION_ATTEMPT_SQL = """
UPDATE camera_scenario_incidents
SET vision_attempted_at = $2, updated_at = $2
WHERE id = $1
"""
_COUNT_VISION_ATTEMPTS_SQL = (
    "SELECT count(*) FROM camera_scenario_incidents WHERE vision_attempted_at >= $1"
)
_CONFIRM_INCIDENT_SQL = f"""
UPDATE camera_scenario_incidents
SET status = 'confirmed', message_text = $2, updated_at = $3, error = NULL,
    vision_match = COALESCE($4::boolean, vision_match),
    vision_confidence = COALESCE($5::double precision, vision_confidence),
    vision_reason = COALESCE($6::text, vision_reason)
WHERE id = $1 AND status IN ('dwelling','vision_pending')
RETURNING {_INCIDENT_COLUMNS}
"""
_INSERT_DELIVERY_SQL = """
INSERT INTO camera_scenario_deliveries (incident_id, channel, chat_id, next_attempt_at)
VALUES ($1, $2, $3, $4)
ON CONFLICT DO NOTHING
"""
_FINISH_INCIDENT_SQL = f"""
UPDATE camera_scenario_incidents
SET status = $2, updated_at = $3,
    error = COALESCE($4::text, error),
    vision_match = COALESCE($5::boolean, vision_match),
    vision_confidence = COALESCE($6::double precision, vision_confidence),
    vision_reason = COALESCE($7::text, vision_reason)
WHERE id = $1 AND status IN ('dwelling','vision_pending')
RETURNING {_INCIDENT_COLUMNS}
"""
_DUE_DELIVERIES_SQL = """
SELECT d.id, d.incident_id, d.channel, d.chat_id, d.status, d.attempts, d.next_attempt_at,
       d.last_error, d.created_at, d.sent_at,
       i.event_id, i.camera, i.zone, i.label, i.message_text, i.snapshot_box,
       i.scenario_id, i.scenario_version
FROM camera_scenario_deliveries d
JOIN camera_scenario_incidents i ON i.id = d.incident_id
WHERE d.status = 'pending' AND d.next_attempt_at <= $1
  AND ($3::text IS NULL OR d.channel = $3::text)
ORDER BY d.next_attempt_at, d.created_at, d.incident_id, d.channel, d.chat_id, d.id
LIMIT $2
"""
_MARK_DELIVERY_SENT_SQL = """
UPDATE camera_scenario_deliveries
SET status = 'sent', sent_at = $2, last_error = NULL
WHERE id = $1 AND status = 'pending'
RETURNING incident_id, channel
"""
_SELECT_INCIDENT_EVENT_DATA_SQL = """
SELECT first_seen_at, camera, zone, label, message_text
FROM camera_scenario_incidents
WHERE id = $1
"""
_MARK_DELIVERY_FAILED_SQL = """
UPDATE camera_scenario_deliveries
SET status = 'failed', last_error = $2, attempts = $3
WHERE id = $1 AND status = 'pending'
"""
_MARK_DELIVERY_CANCELLED_SQL = """
UPDATE camera_scenario_deliveries
SET status = 'cancelled', last_error = $2
WHERE id = $1 AND status = 'pending'
"""
_MARK_DELIVERY_RETRY_SQL = """
UPDATE camera_scenario_deliveries
SET attempts = $2, next_attempt_at = $3, last_error = $4
WHERE id = $1 AND status = 'pending'
"""
_CLEANUP_INCIDENTS_SQL = (
    "DELETE FROM camera_scenario_incidents "
    "WHERE created_at < COALESCE($2::timestamptz, now() - make_interval(days => $1))"
)


def parse_snapshot_box(value: object) -> Box | None:
    """JSONB snapshot_box (список из 4 чисел) → кортеж; битое значение → None."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, list | tuple) or len(value) != 4:
        return None
    coords: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int | float):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        coords.append(number)
    return (coords[0], coords[1], coords[2], coords[3])


def _box_to_json(box: Box | None) -> str | None:
    if box is None:
        return None
    return json.dumps(list(box))


def _rowcount(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0


def _row_to_scenario(row: asyncpg.Record) -> CameraScenario:
    return CameraScenario(
        id=row["id"],
        name=row["name"],
        enabled=row["enabled"],
        camera=row["camera"],
        zone=row["zone"],
        labels=tuple(row["labels"]),
        dwell_seconds=float(row["dwell_seconds"]),
        cooldown_seconds=float(row["cooldown_seconds"]),
        action=row["action"],
        actions=tuple(row["delivery_channels"]),
        vision_prompt=row["vision_prompt"],
        notification_template=row["notification_template"],
        config_version=row["config_version"],
        last_triggered_at=row["last_triggered_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_incident(row: asyncpg.Record) -> ScenarioIncident:
    return ScenarioIncident(
        id=row["id"],
        scenario_id=row["scenario_id"],
        scenario_version=row["scenario_version"],
        event_id=row["event_id"],
        camera=row["camera"],
        zone=row["zone"],
        label=row["label"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        dwell_reached_at=row["dwell_reached_at"],
        status=row["status"],
        snapshot_box=parse_snapshot_box(row["snapshot_box"]),
        has_snapshot=bool(row["has_snapshot"]),
        message_text=row["message_text"],
        vision_attempted_at=row["vision_attempted_at"],
        vision_match=row["vision_match"],
        vision_confidence=row["vision_confidence"],
        vision_reason=row["vision_reason"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_delivery(row: asyncpg.Record) -> ScenarioDelivery:
    return ScenarioDelivery(
        id=row["id"],
        incident_id=row["incident_id"],
        channel=row["channel"],
        chat_id=row["chat_id"],
        status=row["status"],
        attempts=row["attempts"],
        next_attempt_at=row["next_attempt_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        sent_at=row["sent_at"],
        event_id=row["event_id"],
        camera=row["camera"],
        zone=row["zone"],
        label=row["label"],
        message_text=row["message_text"],
        snapshot_box=parse_snapshot_box(row["snapshot_box"]),
        scenario_id=row["scenario_id"],
        scenario_version=row["scenario_version"],
    )


class PostgresScenarioStore:
    """Хранилище сценариев камер в PostgreSQL (миграция 0006, параметризованный SQL)."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_scenarios(self) -> list[CameraScenario]:
        async with db_operation("чтение списка сценариев камер"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_SCENARIOS_SQL)
        return [_row_to_scenario(row) for row in rows]

    async def list_enabled_scenarios(self) -> list[CameraScenario]:
        async with db_operation("чтение включённых сценариев камер"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_ENABLED_SCENARIOS_SQL)
        return [_row_to_scenario(row) for row in rows]

    async def get_scenario(self, scenario_id: uuid.UUID) -> CameraScenario | None:
        async with db_operation("чтение сценария камеры"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_SELECT_SCENARIO_SQL, scenario_id)
        return None if row is None else _row_to_scenario(row)

    async def create_scenario(self, draft: ScenarioDraft) -> CameraScenario:
        scenario_id = uuid.uuid4()
        async with db_operation("создание сценария камеры"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                _INSERT_SCENARIO_SQL,
                scenario_id,
                draft.name,
                draft.enabled,
                draft.camera,
                draft.zone,
                list(draft.labels),
                draft.dwell_seconds,
                draft.cooldown_seconds,
                draft.action,
                list(draft.actions),
                draft.vision_prompt,
                draft.notification_template,
            )
        if row is None:  # pragma: no cover - INSERT RETURNING всегда возвращает строку
            raise DatabaseError("сценарий не найден после создания")
        return _row_to_scenario(row)

    async def update_scenario(
        self, scenario_id: uuid.UUID, draft: ScenarioDraft
    ) -> CameraScenario | None:
        async with db_operation("обновление сценария камеры"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                _UPDATE_SCENARIO_SQL,
                scenario_id,
                draft.name,
                draft.enabled,
                draft.camera,
                draft.zone,
                list(draft.labels),
                draft.dwell_seconds,
                draft.cooldown_seconds,
                draft.action,
                list(draft.actions),
                draft.vision_prompt,
                draft.notification_template,
            )
        return None if row is None else _row_to_scenario(row)

    async def delete_scenario(self, scenario_id: uuid.UUID) -> bool:
        async with db_operation("удаление сценария камеры"):
            pool = await self._database.get_pool()
            status = await pool.execute(_DELETE_SCENARIO_SQL, scenario_id)
        return _rowcount(status) > 0

    async def observe_candidate(
        self,
        scenario_id: uuid.UUID,
        scenario_version: int,
        event_id: str,
        camera: str,
        zone: str,
        label: str,
        box: Box | None,
        seen_at: datetime,
        gap_seconds: float,
        has_snapshot: bool = True,
    ) -> ScenarioIncident | None:
        box_json = _box_to_json(box)
        async with db_operation("наблюдение кандидата сценария"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    # Единый порядок блокировок: всегда сценарий → инцидент.
                    scenario_row = await connection.fetchrow(
                        "SELECT config_version, enabled FROM camera_scenarios "
                        "WHERE id = $1 FOR UPDATE",
                        scenario_id,
                    )
                    if (
                        scenario_row is None
                        or not scenario_row["enabled"]
                        or scenario_row["config_version"] != scenario_version
                    ):
                        return None
                    row = await connection.fetchrow(
                        _SELECT_INCIDENT_BY_EVENT_FOR_UPDATE_SQL, scenario_id, event_id
                    )
                    if row is None:
                        created = await connection.fetchrow(
                            _INSERT_INCIDENT_SQL,
                            uuid.uuid4(),
                            scenario_id,
                            scenario_version,
                            event_id,
                            camera,
                            zone,
                            label,
                            seen_at,
                            seen_at,
                            box_json,
                            has_snapshot,
                        )
                        if created is not None:
                            return _row_to_incident(created)
                        # Гонка вставок: другой процесс вставил инцидент первым —
                        # повторно читаем существующую строку под блокировкой.
                        row = await connection.fetchrow(
                            _SELECT_INCIDENT_BY_EVENT_FOR_UPDATE_SQL, scenario_id, event_id
                        )
                        if row is None:  # pragma: no cover - строка только что вставлена
                            raise DatabaseError("инцидент не найден после конфликта вставки")
                    existing = _row_to_incident(row)
                    if existing.status not in ACTIVE_INCIDENT_STATUSES:
                        return existing
                    if existing.scenario_version != scenario_version:
                        cancelled = await connection.fetchrow(
                            _CANCEL_INCIDENT_SQL,
                            existing.id,
                            seen_at,
                            "версия сценария изменена",
                        )
                        return None if cancelled is None else _row_to_incident(cancelled)
                    first_seen = existing.first_seen_at
                    if (
                        existing.status == "dwelling"
                        and existing.dwell_reached_at is None
                        and (seen_at - existing.last_seen_at).total_seconds() > gap_seconds
                    ):
                        first_seen = seen_at
                    updated = await connection.fetchrow(
                        _OBSERVE_UPDATE_INCIDENT_SQL,
                        existing.id,
                        first_seen,
                        seen_at,
                        box_json,
                        has_snapshot,
                    )
                    if updated is None:  # pragma: no cover - UPDATE RETURNING
                        raise DatabaseError("инцидент не найден после обновления")
                    return _row_to_incident(updated)

    async def get_incident(self, incident_id: uuid.UUID) -> ScenarioIncident | None:
        async with db_operation("чтение инцидента сценария"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_SELECT_INCIDENT_SQL, incident_id)
        return None if row is None else _row_to_incident(row)

    async def get_incident_by_event(
        self, scenario_id: uuid.UUID, event_id: str
    ) -> ScenarioIncident | None:
        async with db_operation("чтение инцидента сценария по событию"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_SELECT_INCIDENT_BY_EVENT_SQL, scenario_id, event_id)
        return None if row is None else _row_to_incident(row)

    async def list_active_incidents(self) -> list[ScenarioIncident]:
        async with db_operation("чтение активных инцидентов сценариев"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_SELECT_ACTIVE_INCIDENTS_SQL)
        return [_row_to_incident(row) for row in rows]

    async def reach_dwell(
        self, incident_id: uuid.UUID, reached_at: datetime
    ) -> ScenarioIncident | None:
        """Фиксирует момент достижения dwell (без проверки cooldown).

        Cooldown проверяется и фиксируется атомарно только при подтверждении
        (mark_confirmed_with_deliveries), чтобы rejected/unknown vision не
        блокировали следующий реальный инцидент.
        """
        async with db_operation("фиксация dwell инцидента сценария"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    # Единый порядок блокировок: сценарий → инцидент.
                    scenario_row = await connection.fetchrow(
                        _SELECT_SCENARIO_FOR_INCIDENT_FOR_UPDATE_SQL, incident_id
                    )
                    if scenario_row is None:
                        return None
                    row = await connection.fetchrow(_SELECT_INCIDENT_FOR_UPDATE_SQL, incident_id)
                    if row is None:
                        return None
                    incident = _row_to_incident(row)
                    if incident.status != "dwelling" or incident.dwell_reached_at is not None:
                        return incident
                    if (
                        not scenario_row["enabled"]
                        or scenario_row["config_version"] != incident.scenario_version
                    ):
                        cancelled = await connection.fetchrow(
                            _CANCEL_INCIDENT_SQL,
                            incident_id,
                            reached_at,
                            "сценарий изменён или отключён",
                        )
                        return None if cancelled is None else _row_to_incident(cancelled)
                    reached = await connection.fetchrow(
                        _SET_DWELL_REACHED_SQL, incident_id, reached_at
                    )
                    return None if reached is None else _row_to_incident(reached)

    async def set_vision_pending(
        self, incident_id: uuid.UUID, now: datetime
    ) -> ScenarioIncident | None:
        async with db_operation("перевод инцидента в vision_pending"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_SET_VISION_PENDING_SQL, incident_id, now)
        return None if row is None else _row_to_incident(row)

    async def count_vision_attempts_since(self, since: datetime) -> int:
        async with db_operation("подсчёт vision-попыток за период"):
            pool = await self._database.get_pool()
            count = await pool.fetchval(_COUNT_VISION_ATTEMPTS_SQL, since)
        return int(count or 0)

    async def claim_vision_attempt(
        self, incident_id: uuid.UUID, now: datetime, window_start: datetime, max_calls: int
    ) -> bool:
        async with db_operation("резервирование vision-попытки"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    row = await connection.fetchrow(_SELECT_INCIDENT_FOR_UPDATE_SQL, incident_id)
                    if row is None:
                        return False
                    incident = _row_to_incident(row)
                    if incident.status != "vision_pending":
                        return False
                    if incident.vision_attempted_at is not None:
                        return False
                    count = await connection.fetchval(_COUNT_VISION_ATTEMPTS_SQL, window_start)
                    if int(count or 0) >= max_calls:
                        return False
                    await connection.execute(_SET_VISION_ATTEMPT_SQL, incident_id, now)
                    return True

    async def mark_confirmed_with_deliveries(
        self,
        incident_id: uuid.UUID,
        message_text: str,
        chat_ids: Sequence[int],
        now: datetime,
        *,
        vision_match: bool | None = None,
        vision_confidence: float | None = None,
        vision_reason: str | None = None,
    ) -> ScenarioIncident | None:
        async with db_operation("подтверждение инцидента с доставками"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    # Единый порядок блокировок: сценарий → инцидент.
                    scenario_row = await connection.fetchrow(
                        _SELECT_SCENARIO_FOR_INCIDENT_FOR_UPDATE_SQL, incident_id
                    )
                    if scenario_row is None:
                        return None
                    incident_row = await connection.fetchrow(
                        _SELECT_INCIDENT_FOR_UPDATE_SQL, incident_id
                    )
                    if incident_row is None:
                        return None
                    incident = _row_to_incident(incident_row)
                    if incident.status not in ACTIVE_INCIDENT_STATUSES:
                        return None
                    if (
                        not scenario_row["enabled"]
                        or scenario_row["config_version"] != incident.scenario_version
                    ):
                        cancelled = await connection.fetchrow(
                            _CANCEL_INCIDENT_SQL,
                            incident_id,
                            now,
                            "сценарий изменён или отключён",
                        )
                        return None if cancelled is None else _row_to_incident(cancelled)
                    cooldown = float(scenario_row["cooldown_seconds"])
                    last_triggered = scenario_row["last_triggered_at"]
                    if (
                        cooldown > 0
                        and last_triggered is not None
                        and (now - last_triggered).total_seconds() < cooldown
                    ):
                        suppressed = await connection.fetchrow(
                            _SUPPRESS_INCIDENT_SQL, incident_id, now, "кулдаун активен"
                        )
                        return None if suppressed is None else _row_to_incident(suppressed)
                    row = await connection.fetchrow(
                        _CONFIRM_INCIDENT_SQL,
                        incident_id,
                        message_text,
                        now,
                        vision_match,
                        vision_confidence,
                        vision_reason,
                    )
                    if row is None:
                        return None
                    await connection.execute(
                        _RESERVE_SCENARIO_TRIGGER_SQL, incident.scenario_id, now
                    )
                    delivery_channels = tuple(scenario_row["delivery_channels"])
                    if "telegram" in delivery_channels:
                        for chat_id in chat_ids:
                            await connection.execute(
                                _INSERT_DELIVERY_SQL, incident_id, "telegram", chat_id, now
                            )
                    if "voice" in delivery_channels:
                        await connection.execute(
                            _INSERT_DELIVERY_SQL, incident_id, "voice", None, now
                        )
                    return _row_to_incident(row)

    async def finish_incident(
        self,
        incident_id: uuid.UUID,
        status: IncidentStatus,
        now: datetime,
        *,
        error: str | None = None,
        vision_match: bool | None = None,
        vision_confidence: float | None = None,
        vision_reason: str | None = None,
    ) -> ScenarioIncident | None:
        async with db_operation("завершение инцидента сценария"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(
                _FINISH_INCIDENT_SQL,
                incident_id,
                status,
                now,
                error,
                vision_match,
                vision_confidence,
                vision_reason,
            )
        return None if row is None else _row_to_incident(row)

    async def cancel_incident(
        self, incident_id: uuid.UUID, now: datetime, error: str | None = None
    ) -> ScenarioIncident | None:
        async with db_operation("отмена инцидента сценария"):
            pool = await self._database.get_pool()
            row = await pool.fetchrow(_CANCEL_INCIDENT_SQL, incident_id, now, error)
        return None if row is None else _row_to_incident(row)

    async def due_deliveries(
        self,
        now: datetime,
        channel: DeliveryChannel | None = None,
        limit: int = 50,
    ) -> list[ScenarioDelivery]:
        async with db_operation("выборка доставок сценариев"):
            pool = await self._database.get_pool()
            rows = await pool.fetch(_DUE_DELIVERIES_SQL, now, limit, channel)
        return [_row_to_delivery(row) for row in rows]

    async def mark_delivery_sent(
        self, delivery_id: uuid.UUID, now: datetime, delivered_text: str | None = None
    ) -> bool:
        async with db_operation("отметка доставки сценария sent"):
            pool = await self._database.get_pool()
            async with pool.acquire() as connection:
                async with connection.transaction():
                    row = await connection.fetchrow(_MARK_DELIVERY_SENT_SQL, delivery_id, now)
                    if row is None:
                        return False
                    incident = await connection.fetchrow(
                        _SELECT_INCIDENT_EVENT_DATA_SQL, row["incident_id"]
                    )
                    if incident is None:  # pragma: no cover - FK гарантирует строку
                        raise DatabaseError("инцидент сценария не найден для события доставки")
                    # Одно логическое уведомление сценария = одна запись ленты:
                    # канал и текст фиксируются первой успешной доставкой.
                    await insert_notification_event(
                        connection,
                        dedup_key=f"scenario:{row['incident_id']}",
                        source="scenario",
                        channel=row["channel"],
                        text=delivered_text or incident["message_text"] or "",
                        camera=incident["camera"],
                        zone=incident["zone"],
                        label=incident["label"],
                        media_kind=None,
                        occurred_at=incident["first_seen_at"],
                        delivered_at=now,
                    )
        return True

    async def mark_delivery_failed(self, delivery_id: uuid.UUID, error: str, attempts: int) -> bool:
        async with db_operation("отметка доставки сценария failed"):
            pool = await self._database.get_pool()
            status = await pool.execute(_MARK_DELIVERY_FAILED_SQL, delivery_id, error, attempts)
        return _rowcount(status) > 0

    async def mark_delivery_cancelled(self, delivery_id: uuid.UUID, error: str) -> bool:
        async with db_operation("отмена доставки сценария"):
            pool = await self._database.get_pool()
            status = await pool.execute(_MARK_DELIVERY_CANCELLED_SQL, delivery_id, error)
        return _rowcount(status) > 0

    async def mark_delivery_retry(
        self,
        delivery_id: uuid.UUID,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool:
        async with db_operation("перенос доставки сценария (retry)"):
            pool = await self._database.get_pool()
            status = await pool.execute(
                _MARK_DELIVERY_RETRY_SQL,
                delivery_id,
                attempts,
                next_attempt_at,
                error,
            )
        return _rowcount(status) > 0

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        async with db_operation("очистка старых записей сценариев камер"):
            pool = await self._database.get_pool()
            status = await pool.execute(_CLEANUP_INCIDENTS_SQL, retention_days, now)
        return _rowcount(status)


class InMemoryScenarioStore:
    """Хранилище сценариев в памяти — тесты и offline-запуски. Не для продакшена.

    Семантика повторяет PostgreSQL: CRUD сценариев с config_version+1,
    уникальность инцидента по (scenario_id, event_id), терминальные статусы
    не переоткрываются, dwell/cooldown атомарны, vision-попытка резервируется
    с учётом почасового бюджета, confirmed и доставки создаются вместе по
    каналам сценария (telegram/voice), доставки имеют id и уникальны по
    (incident_id, channel, chat_id), меняются только из pending по id.
    `failure` имитирует сбой БД (DatabaseError) во всех операциях;
    `clock` задаёт «сейчас» для дат.
    """

    def __init__(
        self,
        *,
        failure: DatabaseError | None = None,
        clock: Callable[[], datetime] | None = None,
        notification_events: InMemoryNotificationEventStore | None = None,
    ) -> None:
        self._scenarios: dict[uuid.UUID, CameraScenario] = {}
        self._incidents: dict[uuid.UUID, ScenarioIncident] = {}
        self._deliveries: dict[uuid.UUID, ScenarioDelivery] = {}
        self._failure = failure
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._notification_events = notification_events or InMemoryNotificationEventStore(
            clock=self._clock
        )

    @property
    def notification_events(self) -> InMemoryNotificationEventStore:
        return self._notification_events

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise self._failure

    async def list_scenarios(self) -> list[CameraScenario]:
        self._raise_failure()
        return sorted(self._scenarios.values(), key=lambda s: (s.created_at, str(s.id)))

    async def list_enabled_scenarios(self) -> list[CameraScenario]:
        self._raise_failure()
        return [scenario for scenario in await self.list_scenarios() if scenario.enabled]

    async def get_scenario(self, scenario_id: uuid.UUID) -> CameraScenario | None:
        self._raise_failure()
        return self._scenarios.get(scenario_id)

    async def create_scenario(self, draft: ScenarioDraft) -> CameraScenario:
        self._raise_failure()
        now = self._clock()
        scenario = CameraScenario(
            id=uuid.uuid4(),
            name=draft.name,
            enabled=draft.enabled,
            camera=draft.camera,
            zone=draft.zone,
            labels=tuple(draft.labels),
            dwell_seconds=draft.dwell_seconds,
            cooldown_seconds=draft.cooldown_seconds,
            action=draft.action,
            actions=tuple(draft.actions),
            vision_prompt=draft.vision_prompt,
            notification_template=draft.notification_template,
            config_version=1,
            last_triggered_at=None,
            created_at=now,
            updated_at=now,
        )
        self._scenarios[scenario.id] = scenario
        return scenario

    async def update_scenario(
        self, scenario_id: uuid.UUID, draft: ScenarioDraft
    ) -> CameraScenario | None:
        self._raise_failure()
        scenario = self._scenarios.get(scenario_id)
        if scenario is None:
            return None
        updated = scenario.model_copy(
            update={
                "name": draft.name,
                "enabled": draft.enabled,
                "camera": draft.camera,
                "zone": draft.zone,
                "labels": tuple(draft.labels),
                "dwell_seconds": draft.dwell_seconds,
                "cooldown_seconds": draft.cooldown_seconds,
                "action": draft.action,
                "actions": tuple(draft.actions),
                "vision_prompt": draft.vision_prompt,
                "notification_template": draft.notification_template,
                "config_version": scenario.config_version + 1,
                "updated_at": self._clock(),
            }
        )
        self._scenarios[scenario_id] = updated
        return updated

    async def delete_scenario(self, scenario_id: uuid.UUID) -> bool:
        self._raise_failure()
        if scenario_id not in self._scenarios:
            return False
        del self._scenarios[scenario_id]
        incident_ids = [
            incident.id
            for incident in self._incidents.values()
            if incident.scenario_id == scenario_id
        ]
        for incident_id in incident_ids:
            del self._incidents[incident_id]
            for delivery_id in [
                delivery_id
                for delivery_id, delivery in self._deliveries.items()
                if delivery.incident_id == incident_id
            ]:
                del self._deliveries[delivery_id]
        return True

    def _get_incident_locked(self, incident_id: uuid.UUID) -> ScenarioIncident | None:
        return self._incidents.get(incident_id)

    async def observe_candidate(
        self,
        scenario_id: uuid.UUID,
        scenario_version: int,
        event_id: str,
        camera: str,
        zone: str,
        label: str,
        box: Box | None,
        seen_at: datetime,
        gap_seconds: float,
        has_snapshot: bool = True,
    ) -> ScenarioIncident | None:
        self._raise_failure()
        scenario = self._scenarios.get(scenario_id)
        if scenario is None or not scenario.enabled or scenario.config_version != scenario_version:
            return None
        existing = next(
            (
                incident
                for incident in self._incidents.values()
                if incident.scenario_id == scenario_id and incident.event_id == event_id
            ),
            None,
        )
        if existing is None:
            incident = ScenarioIncident(
                id=uuid.uuid4(),
                scenario_id=scenario_id,
                scenario_version=scenario_version,
                event_id=event_id,
                camera=camera,
                zone=zone,
                label=label,
                first_seen_at=seen_at,
                last_seen_at=seen_at,
                status="dwelling",
                snapshot_box=box,
                has_snapshot=has_snapshot,
                created_at=self._clock(),
                updated_at=seen_at,
            )
            self._incidents[incident.id] = incident
            return incident
        if existing.status not in ACTIVE_INCIDENT_STATUSES:
            return existing
        if existing.scenario_version != scenario_version:
            cancelled = existing.model_copy(
                update={
                    "status": "cancelled",
                    "error": "версия сценария изменена",
                    "updated_at": seen_at,
                }
            )
            self._incidents[existing.id] = cancelled
            return cancelled
        first_seen = existing.first_seen_at
        if (
            existing.status == "dwelling"
            and existing.dwell_reached_at is None
            and (seen_at - existing.last_seen_at).total_seconds() > gap_seconds
        ):
            first_seen = seen_at
        updated = existing.model_copy(
            update={
                "first_seen_at": first_seen,
                "last_seen_at": seen_at,
                # После достижения dwell bbox замораживается (соответствует
                # проверенному/подтверждённому кадру).
                "snapshot_box": (
                    (box if box is not None else existing.snapshot_box)
                    if existing.dwell_reached_at is None
                    else existing.snapshot_box
                ),
                "has_snapshot": existing.has_snapshot or has_snapshot,
                "updated_at": seen_at,
            }
        )
        self._incidents[updated.id] = updated
        return updated

    async def get_incident(self, incident_id: uuid.UUID) -> ScenarioIncident | None:
        self._raise_failure()
        return self._incidents.get(incident_id)

    async def get_incident_by_event(
        self, scenario_id: uuid.UUID, event_id: str
    ) -> ScenarioIncident | None:
        self._raise_failure()
        for incident in self._incidents.values():
            if incident.scenario_id == scenario_id and incident.event_id == event_id:
                return incident
        return None

    async def list_active_incidents(self) -> list[ScenarioIncident]:
        self._raise_failure()
        active = [
            incident
            for incident in self._incidents.values()
            if incident.status in ACTIVE_INCIDENT_STATUSES
        ]
        active.sort(key=lambda i: (i.created_at, str(i.id)))
        return active[:_ACTIVE_INCIDENTS_LIMIT]

    async def reach_dwell(
        self, incident_id: uuid.UUID, reached_at: datetime
    ) -> ScenarioIncident | None:
        self._raise_failure()
        incident = self._get_incident_locked(incident_id)
        if incident is None:
            return None
        if incident.status != "dwelling" or incident.dwell_reached_at is not None:
            return incident
        scenario = self._scenarios.get(incident.scenario_id)
        if scenario is None:
            return None
        if not scenario.enabled or scenario.config_version != incident.scenario_version:
            cancelled = incident.model_copy(
                update={
                    "status": "cancelled",
                    "error": "сценарий изменён или отключён",
                    "updated_at": reached_at,
                }
            )
            self._incidents[incident_id] = cancelled
            return cancelled
        reached = incident.model_copy(
            update={"dwell_reached_at": reached_at, "updated_at": reached_at}
        )
        self._incidents[incident_id] = reached
        return reached

    async def set_vision_pending(
        self, incident_id: uuid.UUID, now: datetime
    ) -> ScenarioIncident | None:
        self._raise_failure()
        incident = self._incidents.get(incident_id)
        if incident is None or incident.status != "dwelling" or incident.dwell_reached_at is None:
            return None
        updated = incident.model_copy(update={"status": "vision_pending", "updated_at": now})
        self._incidents[incident_id] = updated
        return updated

    async def count_vision_attempts_since(self, since: datetime) -> int:
        self._raise_failure()
        return sum(
            1
            for incident in self._incidents.values()
            if incident.vision_attempted_at is not None and incident.vision_attempted_at >= since
        )

    async def claim_vision_attempt(
        self, incident_id: uuid.UUID, now: datetime, window_start: datetime, max_calls: int
    ) -> bool:
        self._raise_failure()
        incident = self._incidents.get(incident_id)
        if incident is None or incident.status != "vision_pending":
            return False
        if incident.vision_attempted_at is not None:
            return False
        attempts = await self.count_vision_attempts_since(window_start)
        if attempts >= max_calls:
            return False
        self._incidents[incident_id] = incident.model_copy(
            update={"vision_attempted_at": now, "updated_at": now}
        )
        return True

    async def mark_confirmed_with_deliveries(
        self,
        incident_id: uuid.UUID,
        message_text: str,
        chat_ids: Sequence[int],
        now: datetime,
        *,
        vision_match: bool | None = None,
        vision_confidence: float | None = None,
        vision_reason: str | None = None,
    ) -> ScenarioIncident | None:
        self._raise_failure()
        incident = self._incidents.get(incident_id)
        if incident is None or incident.status not in ACTIVE_INCIDENT_STATUSES:
            return None
        scenario = self._scenarios.get(incident.scenario_id)
        if scenario is None:
            return None
        if not scenario.enabled or scenario.config_version != incident.scenario_version:
            cancelled = incident.model_copy(
                update={
                    "status": "cancelled",
                    "error": "сценарий изменён или отключён",
                    "updated_at": now,
                }
            )
            self._incidents[incident_id] = cancelled
            return cancelled
        if (
            scenario.cooldown_seconds > 0
            and scenario.last_triggered_at is not None
            and (now - scenario.last_triggered_at).total_seconds() < scenario.cooldown_seconds
        ):
            suppressed = incident.model_copy(
                update={"status": "suppressed", "error": "кулдаун активен", "updated_at": now}
            )
            self._incidents[incident_id] = suppressed
            return suppressed
        update: dict[str, object] = {
            "status": "confirmed",
            "message_text": message_text,
            "updated_at": now,
            "error": None,
        }
        if vision_match is not None:
            update["vision_match"] = vision_match
        if vision_confidence is not None:
            update["vision_confidence"] = vision_confidence
        if vision_reason is not None:
            update["vision_reason"] = vision_reason
        confirmed = incident.model_copy(update=update)
        self._incidents[incident_id] = confirmed
        self._scenarios[scenario.id] = scenario.model_copy(
            update={"last_triggered_at": now, "updated_at": now}
        )
        created_at = self._clock()

        def add_delivery(channel: DeliveryChannel, chat_id: int | None) -> None:
            if any(
                delivery.incident_id == incident_id
                and delivery.channel == channel
                and delivery.chat_id == chat_id
                for delivery in self._deliveries.values()
            ):
                return
            delivery_id = uuid.uuid4()
            self._deliveries[delivery_id] = ScenarioDelivery(
                id=delivery_id,
                incident_id=incident_id,
                channel=channel,
                chat_id=chat_id,
                status="pending",
                attempts=0,
                next_attempt_at=now,
                last_error=None,
                created_at=created_at,
                sent_at=None,
                event_id=confirmed.event_id,
                camera=confirmed.camera,
                zone=confirmed.zone,
                label=confirmed.label,
                message_text=confirmed.message_text,
                snapshot_box=confirmed.snapshot_box,
                scenario_id=confirmed.scenario_id,
                scenario_version=confirmed.scenario_version,
            )

        if "telegram" in scenario.actions:
            for chat_id in chat_ids:
                add_delivery("telegram", chat_id)
        if "voice" in scenario.actions:
            add_delivery("voice", None)
        return confirmed

    async def finish_incident(
        self,
        incident_id: uuid.UUID,
        status: IncidentStatus,
        now: datetime,
        *,
        error: str | None = None,
        vision_match: bool | None = None,
        vision_confidence: float | None = None,
        vision_reason: str | None = None,
    ) -> ScenarioIncident | None:
        self._raise_failure()
        incident = self._incidents.get(incident_id)
        if incident is None or incident.status not in ACTIVE_INCIDENT_STATUSES:
            return None
        update: dict[str, object] = {"status": status, "updated_at": now}
        if error is not None:
            update["error"] = error
        if vision_match is not None:
            update["vision_match"] = vision_match
        if vision_confidence is not None:
            update["vision_confidence"] = vision_confidence
        if vision_reason is not None:
            update["vision_reason"] = vision_reason
        finished = incident.model_copy(update=update)
        self._incidents[incident_id] = finished
        return finished

    async def cancel_incident(
        self, incident_id: uuid.UUID, now: datetime, error: str | None = None
    ) -> ScenarioIncident | None:
        return await self.finish_incident(incident_id, "cancelled", now, error=error)

    async def due_deliveries(
        self,
        now: datetime,
        channel: DeliveryChannel | None = None,
        limit: int = 50,
    ) -> list[ScenarioDelivery]:
        self._raise_failure()
        due = [
            delivery
            for delivery in self._deliveries.values()
            if delivery.status == "pending"
            and delivery.next_attempt_at <= now
            and (channel is None or delivery.channel == channel)
        ]
        due.sort(
            key=lambda d: (
                d.next_attempt_at,
                d.created_at,
                str(d.incident_id),
                d.channel,
                d.chat_id is None,
                d.chat_id if d.chat_id is not None else 0,
                str(d.id),
            )
        )
        return due[:limit]

    async def mark_delivery_sent(
        self, delivery_id: uuid.UUID, now: datetime, delivered_text: str | None = None
    ) -> bool:
        self._raise_failure()
        delivery = self._deliveries.get(delivery_id)
        if delivery is None or delivery.status != "pending":
            return False
        incident = self._incidents.get(delivery.incident_id)
        if incident is None:
            raise DatabaseError("инцидент сценария не найден для события доставки")
        # Запись в ленту идёт до смены статуса: сбой ленты оставляет pending.
        # Одно логическое уведомление = одна запись; канал/текст — первой доставки.
        self._notification_events.record_event(
            dedup_key=f"scenario:{delivery.incident_id}",
            source="scenario",
            channel=delivery.channel,
            text=delivered_text or incident.message_text or "",
            camera=incident.camera,
            zone=incident.zone,
            label=incident.label,
            media_kind=None,
            occurred_at=incident.first_seen_at,
            delivered_at=now,
        )
        self._deliveries[delivery_id] = delivery.model_copy(
            update={"status": "sent", "sent_at": now, "last_error": None}
        )
        return True

    async def mark_delivery_failed(self, delivery_id: uuid.UUID, error: str, attempts: int) -> bool:
        self._raise_failure()
        delivery = self._deliveries.get(delivery_id)
        if delivery is None or delivery.status != "pending":
            return False
        self._deliveries[delivery_id] = delivery.model_copy(
            update={"status": "failed", "last_error": error, "attempts": attempts}
        )
        return True

    async def mark_delivery_cancelled(self, delivery_id: uuid.UUID, error: str) -> bool:
        self._raise_failure()
        delivery = self._deliveries.get(delivery_id)
        if delivery is None or delivery.status != "pending":
            return False
        self._deliveries[delivery_id] = delivery.model_copy(
            update={"status": "cancelled", "last_error": error}
        )
        return True

    async def mark_delivery_retry(
        self,
        delivery_id: uuid.UUID,
        attempts: int,
        next_attempt_at: datetime,
        error: str,
    ) -> bool:
        self._raise_failure()
        delivery = self._deliveries.get(delivery_id)
        if delivery is None or delivery.status != "pending":
            return False
        self._deliveries[delivery_id] = delivery.model_copy(
            update={
                "attempts": attempts,
                "next_attempt_at": next_attempt_at,
                "last_error": error,
            }
        )
        return True

    async def cleanup(self, retention_days: int, now: datetime | None = None) -> int:
        self._raise_failure()
        before = (now or self._clock()) - timedelta(days=retention_days)
        stale_ids = [
            incident_id
            for incident_id, incident in self._incidents.items()
            if incident.created_at < before
        ]
        for incident_id in stale_ids:
            del self._incidents[incident_id]
            for delivery_id in [
                delivery_id
                for delivery_id, delivery in self._deliveries.items()
                if delivery.incident_id == incident_id
            ]:
                del self._deliveries[delivery_id]
        return len(stale_ids)
