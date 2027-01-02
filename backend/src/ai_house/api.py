"""HTTP API веб-чата: фабрика приложения FastAPI и маршруты."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    field_validator,
    model_serializer,
    model_validator,
)

from ai_house.brain import answer_with_ai
from ai_house.config import Settings
from ai_house.conversation_service import handle_text_message
from ai_house.conversations import (
    ConversationStore,
    PostgresConversationStore,
)
from ai_house.db import Database, DatabaseError
from ai_house.debug_log import (
    DEBUG_LOG_SOURCE_PATTERN,
    DebugLogEntry,
    DebugLogger,
    DebugLogLevel,
    DebugLogStore,
    PostgresDebugLogStore,
)
from ai_house.egg_photos import EggPhotoStore, validate_photo_name
from ai_house.eggs import (
    CoopDailyStats,
    CoopEggCount,
    CoopEggState,
    CoopLayEvent,
    CoopVisit,
    EggConflictError,
    EggNotFoundError,
    EggStore,
    PostgresEggStore,
)
from ai_house.frigate import (
    CameraGateway,
    CameraInfo,
    CameraUnavailableError,
    FrigateClient,
    FrigateConfig,
    FrigateResponseError,
    FrigateUnavailableError,
)
from ai_house.intents import CAMERA_TITLES
from ai_house.llm import AIProvider, DeepSeekProvider
from ai_house.notification_events import (
    NotificationEventStore,
    PostgresNotificationEventStore,
)
from ai_house.scenarios import (
    DELIVERY_CHANNELS,
    CameraScenario,
    PostgresScenarioStore,
    ScenarioDraft,
    ScenarioStore,
    validate_template_placeholders,
)
from ai_house.security import COOKIE_NAME, create_session_token, verify_session_token
from ai_house.states import (
    ALICE_CONNECTED,
    STATE_DEFINITIONS,
    HomeState,
    PostgresStateStore,
    StateError,
    StateStore,
    UnknownStateError,
)
from ai_house.voice_client import (
    VoiceAgentClient,
    VoiceAgentConnectionError,
    VoiceAgentGateway,
    VoiceAgentProtocolError,
    VoiceAgentUnavailableError,
)
from ai_house.voice_messages import (
    PostgresVoiceMessageStore,
    VoiceMessageStore,
)

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"

_FAILED_LOGIN_DELAY_SECONDS = 0.3

_STORE_UNAVAILABLE_DETAIL = "Хранилище состояний недоступно"
_UNKNOWN_STATE_DETAIL = "Неизвестное состояние"
_FRIGATE_UNAVAILABLE_DETAIL = "Frigate недоступен"
_FRIGATE_BAD_RESPONSE_DETAIL = "Frigate вернул некорректный ответ"
_CAMERA_UNAVAILABLE_DETAIL = "Камера недоступна"
_SCENARIO_STORE_UNAVAILABLE_DETAIL = "Хранилище сценариев недоступно"
_SCENARIO_NOT_FOUND_DETAIL = "Сценарий не найден"
_SCENARIO_TARGET_DETAIL = "Камера, зона или метки не найдены в конфигурации Frigate"
_SCENARIO_NAME_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_SCENARIO_NAME_RE = re.compile(_SCENARIO_NAME_PATTERN)
_ACTION_UNSUPPORTED_MESSAGE = "Пока поддерживается только notify"
_DEBUG_LOG_UNAVAILABLE_DETAIL = "Журнал отладки недоступен"
_DEBUG_LOG_CLEANUP_INTERVAL_SECONDS = 3600.0
_DEBUG_LOG_CLEANUP_TIMEOUT_SECONDS = 10.0
_CONVERSATION_CLEANUP_INTERVAL_SECONDS = 3600.0
_CONVERSATION_CLEANUP_TIMEOUT_SECONDS = 10.0
_NOTIFICATION_EVENTS_CLEANUP_INTERVAL_SECONDS = 3600.0
_NOTIFICATION_EVENTS_CLEANUP_TIMEOUT_SECONDS = 10.0
_DEBUG_LOG_DEFAULT_LIMIT = 100
_DEBUG_LOG_MAX_LIMIT = 200
_VOICE_AGENT_UNAVAILABLE_DETAIL = "Голосовой агент недоступен"
_VOICE_AGENT_BAD_RESPONSE_DETAIL = "Голосовой агент вернул некорректный ответ"
_COOP_STORE_UNAVAILABLE_DETAIL = "Хранилище курятника недоступно"
_COOP_NOT_FOUND_DETAIL = "Запись проверки не найдена"
_COOP_CONFLICT_DETAIL = "Решения устарели или противоречат уже принятому"
_COOP_PHOTO_NOT_FOUND_DETAIL = "Фото не найдено"


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class LoginResponse(BaseModel):
    ok: bool


class AuthStatusResponse(BaseModel):
    authenticated: bool


class ChatRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = Field(
        default=None,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="Устаревшее поле (валидируется для совместимости, игнорируется): "
        "история общая для webchat и Telegram.",
    )
    speak: StrictBool = False


class VoiceResponse(BaseModel):
    """Результат постановки ответа ассистента в очередь озвучки."""

    status: Literal["queued", "enqueue_failed", "disabled", "not_applicable"]
    message_id: UUID | None = None
    truncated: bool | None = None


class ChatResponse(BaseModel):
    reply: str
    status: Literal["ok", "partial", "error"]
    voice: VoiceResponse | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        # Без speak=true поле voice в JSON не попадает (прежний формат ответа).
        data = handler(self)
        if data.get("voice") is None:
            data.pop("voice", None)
        return data


class StateItem(BaseModel):
    """Состояние дома: значение плюс описание из реестра."""

    key: str
    value_type: Literal["boolean"]
    value: bool
    title: str
    description: str
    updated_at: str  # ISO 8601 UTC, например 2026-12-26T12:00:00+00:00


class StatesResponse(BaseModel):
    states: list[StateItem]


class StateUpdateRequest(BaseModel):
    """Тело PATCH /api/states/{key}: строго bool, лишние поля запрещены."""

    value: StrictBool
    model_config = ConfigDict(extra="forbid")


class StateResponse(BaseModel):
    state: StateItem


class CameraItem(BaseModel):
    """Камера для вкладки «Камеры»: id, человекочитаемое название и статус."""

    id: str
    title: str
    online: bool


class CamerasResponse(BaseModel):
    cameras: list[CameraItem]


class ScenarioRequest(BaseModel):
    """Тело POST/PUT /api/scenarios: строгая валидация полей и плейсхолдеров."""

    name: str = Field(min_length=1, max_length=100)
    enabled: StrictBool = True
    camera: str = Field(min_length=1, max_length=64, pattern=_SCENARIO_NAME_PATTERN)
    zone: str = Field(min_length=1, max_length=64, pattern=_SCENARIO_NAME_PATTERN)
    labels: list[str]
    dwell_seconds: float = Field(ge=1, le=3600, allow_inf_nan=False)
    cooldown_seconds: float = Field(ge=0, le=86400, allow_inf_nan=False)
    action: Literal["notify", "counter"] = "notify"
    actions: list[Literal["telegram", "voice"]] | None = None
    vision_prompt: str | None = None
    notification_template: str | None = None
    model_config = ConfigDict(extra="forbid")

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name не должен быть пустым")
        if len(stripped) > 100:
            raise ValueError("name: не более 100 символов")
        return stripped

    @field_validator("labels")
    @classmethod
    def _validate_labels(cls, value: list[str]) -> list[str]:
        if not 1 <= len(value) <= 10:
            raise ValueError("labels: требуется от 1 до 10 меток")
        if len(set(value)) != len(value):
            raise ValueError("labels: метки должны быть уникальными")
        for label in value:
            if _SCENARIO_NAME_RE.fullmatch(label) is None:
                raise ValueError("labels: недопустимый формат метки")
        return value

    @field_validator("vision_prompt", mode="before")
    @classmethod
    def _normalize_vision_prompt(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        stripped = value.strip()
        if not stripped:
            return None
        if len(stripped) > 4000:
            raise ValueError("vision_prompt: не более 4000 символов")
        return stripped

    @field_validator("notification_template", mode="before")
    @classmethod
    def _normalize_template(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        if not value.strip():
            return None
        if len(value) > 1000:
            raise ValueError("notification_template: не более 1000 символов")
        validate_template_placeholders(value)
        return value

    @field_validator("action")
    @classmethod
    def _validate_action(cls, value: str) -> str:
        if value != "notify":
            raise ValueError(_ACTION_UNSUPPORTED_MESSAGE)
        return value

    @field_validator("actions")
    @classmethod
    def _validate_actions(
        cls, value: list[Literal["telegram", "voice"]] | None
    ) -> list[Literal["telegram", "voice"]] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("actions: укажите хотя бы один канал доставки")
        if len(set(value)) != len(value):
            raise ValueError("actions: каналы доставки не должны повторяться")
        # Канонический порядок: telegram, voice.
        return [channel for channel in DELIVERY_CHANNELS if channel in value]

    @model_validator(mode="after")
    def _apply_default_actions(self) -> ScenarioRequest:
        if self.actions is None:
            self.actions = ["telegram"]
        return self


class ScenarioItem(BaseModel):
    id: str
    name: str
    enabled: bool
    camera: str
    zone: str
    labels: list[str]
    dwell_seconds: float
    cooldown_seconds: float
    action: Literal["notify", "counter"]
    actions: list[Literal["telegram", "voice"]]
    vision_prompt: str | None
    notification_template: str | None
    config_version: int
    last_triggered_at: str | None
    created_at: str
    updated_at: str


class ScenarioResponse(BaseModel):
    scenario: ScenarioItem


class ScenariosResponse(BaseModel):
    scenarios: list[ScenarioItem]


class ScenarioZoneOption(BaseModel):
    id: str
    title: str


class ScenarioCameraOption(BaseModel):
    id: str
    title: str
    zones: list[ScenarioZoneOption]
    labels: list[str]


class ScenarioOptionsResponse(BaseModel):
    cameras: list[ScenarioCameraOption]
    house_timezone: str


class DebugLogItem(BaseModel):
    """Запись журнала отладки для вкладки «Отладка»."""

    id: int
    created_at: str
    level: DebugLogLevel
    source: str
    message: str
    details: dict[str, object]


class DebugLogsResponse(BaseModel):
    entries: list[DebugLogItem]
    next_before_id: int | None
    house_timezone: str


class CoopStateItem(BaseModel):
    initialized: bool
    current_eggs: int
    laid_today: int
    day: str
    dirty: bool
    last_count_at: str | None
    last_visit_end_at: str | None
    next_count_at: str | None


class CoopPendingItem(BaseModel):
    id: str
    counted_at: str
    eggs: int | None
    confidence: float | None
    current_before: int
    reason: str | None
    photo_url: str | None
    visits: list[CoopVisitItem]


class CoopLayItem(BaseModel):
    id: str
    laid_at: str
    visit_id: str | None
    count_id: str
    delta: int | None
    eggs_after: int | None
    photo_url: str | None


class CoopVisitItem(BaseModel):
    id: str
    started_at: str
    ended_at: str
    photo_url: str | None


class CoopDayItem(BaseModel):
    day: str
    laid_count: int
    final_eggs: int | None
    updated_at: str


class CoopOverviewResponse(BaseModel):
    state: CoopStateItem
    pending: CoopPendingItem | None
    visits: list[CoopVisitItem]
    lays: list[CoopLayItem]
    days: list[CoopDayItem]
    house_timezone: str


class CoopCollectedResponse(BaseModel):
    state: CoopStateItem


class CoopPendingConfirmRequest(BaseModel):
    accept: StrictBool
    model_config = ConfigDict(extra="forbid")


class CoopPendingConfirmResponse(BaseModel):
    state: CoopStateItem
    resolution: Literal["accepted", "rejected", "already_resolved"]


def _coop_state_item(state: CoopEggState) -> CoopStateItem:
    return CoopStateItem(
        initialized=state.initialized,
        current_eggs=state.current_eggs,
        laid_today=state.laid_today,
        day=state.day.isoformat(),
        dirty=state.dirty,
        last_count_at=_iso_or_none(state.last_count_at),
        last_visit_end_at=_iso_or_none(state.last_visit_end_at),
        next_count_at=_iso_or_none(state.next_count_at),
    )


def _coop_photo_url(name: str | None) -> str | None:
    if not name:
        return None
    return f"/api/coop/photos/{name}"


def _coop_pending_item(count: CoopEggCount, visits: list[CoopVisit]) -> CoopPendingItem:
    return CoopPendingItem(
        id=str(count.id),
        counted_at=count.counted_at.isoformat(),
        eggs=count.eggs,
        confidence=count.confidence,
        current_before=count.current_before,
        reason=count.reason,
        photo_url=_coop_photo_url(count.photo_file),
        visits=[_coop_visit_item(visit) for visit in visits],
    )


def _coop_lay_item(lay: CoopLayEvent) -> CoopLayItem:
    return CoopLayItem(
        id=str(lay.id),
        laid_at=lay.laid_at.isoformat(),
        visit_id=None if lay.visit_id is None else str(lay.visit_id),
        count_id=str(lay.count_id),
        delta=lay.delta,
        eggs_after=lay.eggs_after,
        photo_url=_coop_photo_url(lay.photo_file),
    )


def _coop_visit_item(visit: CoopVisit) -> CoopVisitItem:
    return CoopVisitItem(
        id=str(visit.id),
        started_at=visit.started_at.isoformat(),
        ended_at=visit.ended_at.isoformat(),
        photo_url=_coop_photo_url(visit.photo_file),
    )


def _coop_day_item(stats: CoopDailyStats) -> CoopDayItem:
    return CoopDayItem(
        day=stats.day.isoformat(),
        laid_count=stats.laid_count,
        final_eggs=stats.final_eggs,
        updated_at=stats.updated_at.isoformat(),
    )


def _debug_log_item(entry: DebugLogEntry) -> DebugLogItem:
    return DebugLogItem(
        id=entry.id,
        created_at=entry.created_at.isoformat(),
        level=entry.level,
        source=entry.source,
        message=entry.message,
        details=entry.details,
    )


async def _debug_log_cleanup_loop(store: DebugLogStore, retention_days: int) -> None:
    """Фоновая очистка журнала при старте и раз в час; ошибки только в stdout."""
    while True:
        try:
            removed = await asyncio.wait_for(
                store.cleanup(retention_days),
                timeout=_DEBUG_LOG_CLEANUP_TIMEOUT_SECONDS,
            )
            if removed:
                logger.info(
                    "Журнал отладки: удалено записей старше %s дней: %s",
                    retention_days,
                    removed,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # очистка не должна ломать API
            print(
                f"[debug_log] очистка журнала отладки не удалась ({type(exc).__name__})",
                flush=True,
            )
        await asyncio.sleep(_DEBUG_LOG_CLEANUP_INTERVAL_SECONDS)


async def _conversation_cleanup_loop(store: ConversationStore, retention_days: int) -> None:
    """Фоновая очистка истории диалогов при старте и раз в час; ошибки в stdout."""
    while True:
        try:
            removed = await asyncio.wait_for(
                store.cleanup(retention_days, datetime.now(tz=UTC)),
                timeout=_CONVERSATION_CLEANUP_TIMEOUT_SECONDS,
            )
            if removed:
                logger.info(
                    "История диалогов: удалено сообщений старше %s дней: %s",
                    retention_days,
                    removed,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # очистка не должна ломать API
            print(
                f"[conversations] очистка истории диалогов не удалась ({type(exc).__name__})",
                flush=True,
            )
        await asyncio.sleep(_CONVERSATION_CLEANUP_INTERVAL_SECONDS)


async def _notification_events_cleanup_loop(
    store: NotificationEventStore, retention_days: int
) -> None:
    """Фоновая очистка ленты уведомлений при старте и раз в час; ошибки в stdout."""
    while True:
        try:
            removed = await asyncio.wait_for(
                store.cleanup(retention_days, datetime.now(tz=UTC)),
                timeout=_NOTIFICATION_EVENTS_CLEANUP_TIMEOUT_SECONDS,
            )
            if removed:
                logger.info(
                    "Лента уведомлений: удалено записей старше %s дней: %s",
                    retention_days,
                    removed,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # очистка не должна ломать API
            print(
                f"[notification_events] очистка ленты уведомлений не удалась "
                f"({type(exc).__name__})",
                flush=True,
            )
        await asyncio.sleep(_NOTIFICATION_EVENTS_CLEANUP_INTERVAL_SECONDS)


def _iso_or_none(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _scenario_item(scenario: CameraScenario) -> ScenarioItem:
    return ScenarioItem(
        id=str(scenario.id),
        name=scenario.name,
        enabled=scenario.enabled,
        camera=scenario.camera,
        zone=scenario.zone,
        labels=list(scenario.labels),
        dwell_seconds=scenario.dwell_seconds,
        cooldown_seconds=scenario.cooldown_seconds,
        action=scenario.action,
        actions=list(scenario.actions),
        vision_prompt=scenario.vision_prompt,
        notification_template=scenario.notification_template,
        config_version=scenario.config_version,
        last_triggered_at=_iso_or_none(scenario.last_triggered_at),
        created_at=scenario.created_at.isoformat(),
        updated_at=scenario.updated_at.isoformat(),
    )


def _draft_from_request(body: ScenarioRequest) -> ScenarioDraft:
    return ScenarioDraft(
        name=body.name,
        enabled=body.enabled,
        camera=body.camera,
        zone=body.zone,
        labels=tuple(body.labels),
        dwell_seconds=body.dwell_seconds,
        cooldown_seconds=body.cooldown_seconds,
        action=body.action,
        actions=tuple(body.actions or ("telegram",)),
        vision_prompt=body.vision_prompt,
        notification_template=body.notification_template,
    )


def _validate_scenario_target(config: FrigateConfig, body: ScenarioRequest) -> None:
    camera = next((item for item in config.cameras if item.name == body.camera), None)
    if camera is None or body.zone not in camera.zones:
        raise HTTPException(status_code=422, detail=_SCENARIO_TARGET_DETAIL)
    available = set(camera.labels or config.labels)
    if any(label not in available for label in body.labels):
        raise HTTPException(status_code=422, detail=_SCENARIO_TARGET_DETAIL)


def _camera_item(camera: CameraInfo) -> CameraItem:
    return CameraItem(
        id=camera.name,
        title=CAMERA_TITLES.get(camera.name, camera.name),
        online=camera.online,
    )


def _alice_connection_error_detail(desired: bool) -> str:
    if desired:
        return "Не удалось подключить колонку «Алиса»"
    return "Не удалось отключить колонку «Алиса»"


def _state_item(state: HomeState) -> StateItem:
    definition = STATE_DEFINITIONS[state.key]
    return StateItem(
        key=state.key,
        value_type=definition.value_type,
        value=state.value,
        title=definition.title,
        description=definition.description,
        updated_at=state.updated_at.isoformat(),
    )


def create_app(
    settings: Settings | None = None,
    frigate: CameraGateway | None = None,
    ai: AIProvider | None = None,
    conversations: ConversationStore | None = None,
    states: StateStore | None = None,
    scenarios: ScenarioStore | None = None,
    debug_logs: DebugLogStore | None = None,
    voice_agent: VoiceAgentGateway | None = None,
    voice_messages: VoiceMessageStore | None = None,
    notification_events: NotificationEventStore | None = None,
    eggs: EggStore | None = None,
    egg_photos: EggPhotoStore | None = None,
) -> FastAPI:
    """Создаёт приложение веб-чата.

    settings, frigate, ai, conversations, states, scenarios, debug_logs,
    voice_agent, voice_messages и notification_events можно подставить явно
    (тесты). По умолчанию: настройки из окружения; FrigateClient,
    VoiceAgentClient (UDS) и — при непустом LLM_API_KEY — DeepSeekProvider
    (закрываются в lifespan); история, состояния, сценарии, журнал отладки,
    очередь голосовых сообщений и лента уведомлений — Postgres-хранилища с
    ленивым подключением (пул по первому обращению, закрывается в lifespan).
    Скрытого fallback на InMemory нет: InMemory-хранилище — только явная
    инъекция в тестах.
    """
    app_settings = settings if settings is not None else Settings.from_env()
    own_frigate: FrigateClient | None = None
    camera_gateway: CameraGateway
    if frigate is None:
        own_frigate = FrigateClient(app_settings.frigate_url, app_settings.frigate_timeout_seconds)
        camera_gateway = own_frigate
    else:
        camera_gateway = frigate

    own_ai: DeepSeekProvider | None = None
    ai_provider: AIProvider | None = ai
    if ai is None and app_settings.llm_api_key:
        own_ai = DeepSeekProvider(
            app_settings.llm_api_key,
            base_url=app_settings.llm_base_url,
            model=app_settings.llm_model,
            timeout_seconds=app_settings.llm_timeout_seconds,
            max_tokens=app_settings.llm_max_tokens,
        )
        ai_provider = own_ai

    own_database: Database | None = None
    if (
        states is None
        or scenarios is None
        or debug_logs is None
        or conversations is None
        or voice_messages is None
        or notification_events is None
        or eggs is None
    ):
        own_database = Database(app_settings)
    conversation_store: ConversationStore
    if conversations is None:
        if own_database is None:  # pragma: no cover - защита инварианта
            raise RuntimeError("хранилище истории диалогов недоступно")
        conversation_store = PostgresConversationStore(own_database)
    else:
        conversation_store = conversations
    state_store: StateStore
    if states is None:
        if own_database is None:  # pragma: no cover - защита инварианта
            raise RuntimeError("хранилище состояний недоступно")
        state_store = PostgresStateStore(own_database)
    else:
        state_store = states
    scenario_store: ScenarioStore
    if scenarios is None:
        if own_database is None:  # pragma: no cover - защита инварианта
            raise RuntimeError("хранилище сценариев недоступно")
        scenario_store = PostgresScenarioStore(own_database)
    else:
        scenario_store = scenarios
    debug_log_store: DebugLogStore
    if debug_logs is None:
        if own_database is None:  # pragma: no cover - защита инварианта
            raise RuntimeError("хранилище журнала отладки недоступно")
        debug_log_store = PostgresDebugLogStore(own_database)
    else:
        debug_log_store = debug_logs
    voice_message_store: VoiceMessageStore
    if voice_messages is None:
        if own_database is None:  # pragma: no cover - защита инварианта
            raise RuntimeError("хранилище голосовых сообщений недоступно")
        voice_message_store = PostgresVoiceMessageStore(own_database)
    else:
        voice_message_store = voice_messages
    notification_event_store: NotificationEventStore
    if notification_events is None:
        if own_database is None:  # pragma: no cover - защита инварианта
            raise RuntimeError("хранилище ленты уведомлений недоступно")
        notification_event_store = PostgresNotificationEventStore(own_database)
    else:
        notification_event_store = notification_events
    egg_store: EggStore
    if eggs is None:
        if own_database is None:  # pragma: no cover - защита инварианта
            raise RuntimeError("хранилище учёта яиц недоступно")
        egg_store = PostgresEggStore(own_database, house_timezone=app_settings.house_timezone)
    else:
        egg_store = eggs
    photo_store = (
        egg_photos if egg_photos is not None else EggPhotoStore(Path(app_settings.egg_photo_dir))
    )
    debug_logger = DebugLogger(debug_log_store, "webchat")
    own_voice_agent: VoiceAgentClient | None = None
    if voice_agent is None:
        own_voice_agent = VoiceAgentClient(
            app_settings.voice_agent_socket,
            app_settings.voice_agent_token,
            timeout_seconds=app_settings.voice_agent_timeout_seconds,
            play_timeout_seconds=app_settings.voice_agent_play_timeout_seconds,
        )
        voice_gateway: VoiceAgentGateway = own_voice_agent
    else:
        voice_gateway = voice_agent
    camera_online_state: dict[str, bool] = {}

    async def observe_camera_state(
        camera_id: str, online: bool, *, log_initial_offline: bool = False
    ) -> None:
        previous = camera_online_state.get(camera_id)
        camera_online_state[camera_id] = online
        if previous is not None and previous is online:
            return
        if previous is None and (online or not log_initial_offline):
            return
        if online:
            await debug_logger.info("camera_online", details={"camera": camera_id})
        else:
            await debug_logger.warning("camera_offline", details={"camera": camera_id})

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        cleanup_tasks: list[asyncio.Task[None]] = []
        if debug_log_store is not None:
            cleanup_tasks.append(
                asyncio.create_task(
                    _debug_log_cleanup_loop(debug_log_store, app_settings.debug_log_retention_days)
                )
            )
        cleanup_tasks.append(
            asyncio.create_task(
                _conversation_cleanup_loop(
                    conversation_store, app_settings.conversation_retention_days
                )
            )
        )
        cleanup_tasks.append(
            asyncio.create_task(
                _notification_events_cleanup_loop(
                    notification_event_store,
                    app_settings.notification_events_retention_days,
                )
            )
        )
        try:
            yield
        finally:
            for cleanup_task in cleanup_tasks:
                cleanup_task.cancel()
                try:
                    await cleanup_task
                except (asyncio.CancelledError, Exception):
                    pass
            if own_frigate is not None:
                await own_frigate.aclose()
            if own_voice_agent is not None:
                await own_voice_agent.aclose()
            if own_ai is not None:
                await own_ai.aclose()
            if own_database is not None:
                await own_database.close()

    app = FastAPI(title="AI House Web Chat", lifespan=lifespan)

    async def set_alice_connected(desired: bool) -> HomeState:
        try:
            previous = await state_store.get_state(ALICE_CONNECTED)
        except UnknownStateError:
            raise HTTPException(status_code=404, detail=_UNKNOWN_STATE_DETAIL) from None
        except StateError:
            raise HTTPException(status_code=503, detail=_STORE_UNAVAILABLE_DETAIL) from None
        try:
            result = await voice_gateway.set_connected(desired)
        except VoiceAgentUnavailableError as exc:
            logger.warning(
                "Голосовой агент недоступен при изменении alice_connected (%s)",
                type(exc).__name__,
            )
            await debug_logger.warning(
                "alice_connected_change_failed",
                details={
                    "key": ALICE_CONNECTED,
                    "alice_connected": desired,
                    "error_type": type(exc).__name__,
                    "reason": "agent_unavailable",
                },
            )
            raise HTTPException(status_code=503, detail=_VOICE_AGENT_UNAVAILABLE_DETAIL) from None
        except VoiceAgentProtocolError as exc:
            logger.warning(
                "Голосовой агент вернул некорректный ответ при изменении alice_connected (%s)",
                type(exc).__name__,
            )
            await debug_logger.warning(
                "alice_connected_change_failed",
                details={
                    "key": ALICE_CONNECTED,
                    "alice_connected": desired,
                    "error_type": type(exc).__name__,
                    "reason": "agent_protocol",
                },
            )
            raise HTTPException(status_code=502, detail=_VOICE_AGENT_BAD_RESPONSE_DETAIL) from None
        except VoiceAgentConnectionError as exc:
            logger.info(
                "Голосовой агент отклонил изменение alice_connected (%s)",
                type(exc).__name__,
            )
            await debug_logger.warning(
                "alice_connected_change_failed",
                details={
                    "key": ALICE_CONNECTED,
                    "alice_connected": desired,
                    "error_type": type(exc).__name__,
                    "reason": "agent_rejected",
                },
            )
            raise HTTPException(
                status_code=409, detail=_alice_connection_error_detail(desired)
            ) from None
        if result.connected != desired:
            logger.info("Голосовой агент не изменил подключение к запрошенному состоянию")
            await debug_logger.warning(
                "alice_connected_change_failed",
                details={
                    "key": ALICE_CONNECTED,
                    "alice_connected": desired,
                    "error_type": "VoiceAgentConnectionError",
                    "reason": "connected_mismatch",
                },
            )
            raise HTTPException(status_code=409, detail=_alice_connection_error_detail(desired))
        try:
            state = await state_store.set_boolean(ALICE_CONNECTED, desired)
        except UnknownStateError:
            raise HTTPException(status_code=404, detail=_UNKNOWN_STATE_DETAIL) from None
        except StateError as exc:
            logger.error(
                "Не удалось сохранить alice_connected после действия агента (%s)",
                type(exc).__name__,
            )
            await debug_logger.error(
                "alice_connected_store_failed",
                details={
                    "key": ALICE_CONNECTED,
                    "alice_connected": desired,
                    "error_type": type(exc).__name__,
                },
            )
            if previous.value != desired:
                try:
                    revert = await voice_gateway.set_connected(previous.value)
                except Exception as compensation_exc:
                    logger.warning(
                        "Не удалось вернуть подключение Алисы (%s)",
                        type(compensation_exc).__name__,
                    )
                    await debug_logger.warning(
                        "alice_connected_compensation_failed",
                        details={
                            "key": ALICE_CONNECTED,
                            "alice_connected": previous.value,
                            "error_type": type(compensation_exc).__name__,
                        },
                    )
                else:
                    if revert.connected == previous.value:
                        await debug_logger.info(
                            "alice_connected_compensated",
                            details={
                                "key": ALICE_CONNECTED,
                                "alice_connected": previous.value,
                            },
                        )
                    else:
                        await debug_logger.warning(
                            "alice_connected_compensation_failed",
                            details={
                                "key": ALICE_CONNECTED,
                                "alice_connected": previous.value,
                                "reason": "connected_mismatch",
                            },
                        )
            raise HTTPException(status_code=503, detail=_STORE_UNAVAILABLE_DETAIL) from None
        await debug_logger.info(
            "alice_connected_changed",
            details={"key": ALICE_CONNECTED, "alice_connected": state.value},
        )
        return state

    def require_auth(request: Request) -> None:
        token = request.cookies.get(COOKIE_NAME)
        if token is None or not verify_session_token(token, app_settings.webchat_session_secret):
            raise HTTPException(status_code=401, detail="Не авторизован")

    @app.get("/")
    async def index() -> FileResponse:
        # Страница не защищена на сервере: вход она сама согласовывает через /api/me.
        return FileResponse(_STATIC_DIR / "index.html", media_type="text/html")

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/me")
    async def me(request: Request) -> AuthStatusResponse:
        require_auth(request)
        return AuthStatusResponse(authenticated=True)

    @app.post("/api/login")
    async def login(body: LoginRequest, response: Response) -> LoginResponse:
        password_ok = secrets.compare_digest(
            body.password.encode("utf-8"),
            app_settings.webchat_password.encode("utf-8"),
        )
        if not password_ok:
            # Небольшая задержка против перебора; пароль не логируется.
            await asyncio.sleep(_FAILED_LOGIN_DELAY_SECONDS)
            raise HTTPException(status_code=401, detail="Неверный пароль")
        expires_at = int(time.time()) + app_settings.session_ttl_seconds
        token = create_session_token(app_settings.webchat_session_secret, expires_at)
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=app_settings.session_ttl_seconds,
            httponly=True,
            samesite="lax",
            path="/",
            secure=app_settings.cookie_secure,
        )
        return LoginResponse(ok=True)

    @app.post("/api/logout")
    async def logout(response: Response) -> LoginResponse:
        response.delete_cookie(COOKIE_NAME, path="/")
        return LoginResponse(ok=True)

    @app.post("/api/chat")
    async def chat(body: ChatRequest, _: None = Depends(require_auth)) -> ChatResponse:
        # conversation_id оставлен для совместимости и игнорируется: история общая.
        result = await handle_text_message(
            body.text,
            settings=app_settings,
            frigate=camera_gateway,
            ai=ai_provider,
            conversations=conversation_store,
            states=state_store,
            notifications=notification_event_store,
            voice_messages=voice_message_store,
            speak=body.speak,
            source="webchat",
            debug_log=debug_logger,
            answer_fn=answer_with_ai,
        )
        answer = result.answer
        if not body.speak or result.voice is None:
            return ChatResponse(reply=answer.reply, status=answer.status)
        voice = result.voice
        return ChatResponse(
            reply=answer.reply,
            status=answer.status,
            voice=VoiceResponse(
                status=voice.status,
                message_id=voice.message_id,
                truncated=voice.truncated,
            ),
        )

    @app.get("/api/states")
    async def list_states(_: None = Depends(require_auth)) -> StatesResponse:
        try:
            items = await state_store.list_states()
        except StateError:
            raise HTTPException(status_code=503, detail=_STORE_UNAVAILABLE_DETAIL) from None
        return StatesResponse(states=[_state_item(item) for item in items])

    @app.patch("/api/states/{key}")
    async def set_state(
        key: str, body: StateUpdateRequest, _: None = Depends(require_auth)
    ) -> StateResponse:
        # Неизвестный ключ не должен даже обращаться к хранилищу.
        if key not in STATE_DEFINITIONS:
            raise HTTPException(status_code=404, detail=_UNKNOWN_STATE_DETAIL)
        if key == ALICE_CONNECTED:
            state = await set_alice_connected(body.value)
            return StateResponse(state=_state_item(state))
        try:
            state = await state_store.set_boolean(key, body.value)
        except UnknownStateError:
            raise HTTPException(status_code=404, detail=_UNKNOWN_STATE_DETAIL) from None
        except StateError:
            raise HTTPException(status_code=503, detail=_STORE_UNAVAILABLE_DETAIL) from None
        if key == "watch_home":
            await debug_logger.info(
                "watch_home_changed",
                details={"key": key, "watch_home": state.value},
            )
        return StateResponse(state=_state_item(state))

    @app.get("/api/cameras")
    async def list_cameras(_: None = Depends(require_auth)) -> CamerasResponse:
        try:
            cameras = await camera_gateway.list_cameras()
        except FrigateUnavailableError:
            logger.warning("Список камер недоступен: Frigate не отвечает")
            await debug_logger.warning(
                "frigate_error",
                details={"endpoint": "/api/cameras", "error_type": "FrigateUnavailableError"},
                dedup_key="frigate:/api/cameras:FrigateUnavailableError",
            )
            raise HTTPException(status_code=503, detail=_FRIGATE_UNAVAILABLE_DETAIL) from None
        except FrigateResponseError:
            logger.warning("Список камер: Frigate вернул некорректный ответ")
            await debug_logger.warning(
                "frigate_error",
                details={"endpoint": "/api/cameras", "error_type": "FrigateResponseError"},
                dedup_key="frigate:/api/cameras:FrigateResponseError",
            )
            raise HTTPException(status_code=502, detail=_FRIGATE_BAD_RESPONSE_DETAIL) from None
        for camera in cameras:
            await observe_camera_state(camera.name, camera.online)
        return CamerasResponse(cameras=[_camera_item(camera) for camera in cameras])

    @app.get("/api/cameras/{camera}/frame")
    async def camera_frame(camera: str, _: None = Depends(require_auth)) -> Response:
        try:
            frame = await camera_gateway.get_latest_jpeg(camera)
        except CameraUnavailableError:
            await observe_camera_state(camera, False, log_initial_offline=True)
            raise HTTPException(status_code=404, detail=_CAMERA_UNAVAILABLE_DETAIL) from None
        except FrigateUnavailableError:
            logger.warning("Кадр камеры %s недоступен: Frigate не отвечает", camera)
            await debug_logger.warning(
                "frigate_error",
                details={
                    "endpoint": "/api/cameras/{camera}/frame",
                    "camera": camera,
                    "error_type": "FrigateUnavailableError",
                },
                dedup_key=f"frigate:/api/cameras/frame:{camera}:FrigateUnavailableError",
            )
            raise HTTPException(status_code=503, detail=_FRIGATE_UNAVAILABLE_DETAIL) from None
        except FrigateResponseError:
            logger.warning("Кадр камеры %s: Frigate вернул некорректный ответ", camera)
            await debug_logger.warning(
                "frigate_error",
                details={
                    "endpoint": "/api/cameras/{camera}/frame",
                    "camera": camera,
                    "error_type": "FrigateResponseError",
                },
                dedup_key=f"frigate:/api/cameras/frame:{camera}:FrigateResponseError",
            )
            raise HTTPException(status_code=502, detail=_FRIGATE_BAD_RESPONSE_DETAIL) from None
        await observe_camera_state(camera, True)
        return Response(
            content=frame.data,
            media_type=frame.mime_type,
            headers={"Cache-Control": "no-store"},
        )

    async def load_frigate_config(endpoint: str) -> FrigateConfig:
        try:
            return await camera_gateway.get_config()
        except FrigateUnavailableError:
            logger.warning("Конфигурация Frigate недоступна: Frigate не отвечает")
            await debug_logger.warning(
                "frigate_error",
                details={"endpoint": endpoint, "error_type": "FrigateUnavailableError"},
                dedup_key=f"frigate:{endpoint}:FrigateUnavailableError",
            )
            raise HTTPException(status_code=503, detail=_FRIGATE_UNAVAILABLE_DETAIL) from None
        except FrigateResponseError:
            logger.warning("Конфигурация Frigate: некорректный ответ")
            await debug_logger.warning(
                "frigate_error",
                details={"endpoint": endpoint, "error_type": "FrigateResponseError"},
                dedup_key=f"frigate:{endpoint}:FrigateResponseError",
            )
            raise HTTPException(status_code=502, detail=_FRIGATE_BAD_RESPONSE_DETAIL) from None

    @app.get("/api/scenarios")
    async def list_scenarios(_: None = Depends(require_auth)) -> ScenariosResponse:
        try:
            items = await scenario_store.list_scenarios()
        except DatabaseError:
            raise HTTPException(
                status_code=503, detail=_SCENARIO_STORE_UNAVAILABLE_DETAIL
            ) from None
        return ScenariosResponse(scenarios=[_scenario_item(item) for item in items])

    @app.get("/api/scenarios/options")
    async def scenario_options(_: None = Depends(require_auth)) -> ScenarioOptionsResponse:
        config = await load_frigate_config("/api/scenarios/options")
        cameras = [
            ScenarioCameraOption(
                id=camera.name,
                title=CAMERA_TITLES.get(camera.name, camera.name),
                zones=[ScenarioZoneOption(id=zone, title=zone) for zone in camera.zones],
                labels=list(camera.labels),
            )
            for camera in config.cameras
        ]
        return ScenarioOptionsResponse(
            cameras=cameras, house_timezone=app_settings.house_timezone.key
        )

    @app.post("/api/scenarios", status_code=201)
    async def create_scenario(
        body: ScenarioRequest, _: None = Depends(require_auth)
    ) -> ScenarioResponse:
        config = await load_frigate_config("/api/scenarios")
        _validate_scenario_target(config, body)
        try:
            scenario = await scenario_store.create_scenario(_draft_from_request(body))
        except DatabaseError:
            raise HTTPException(
                status_code=503, detail=_SCENARIO_STORE_UNAVAILABLE_DETAIL
            ) from None
        await debug_logger.info(
            "scenario_created",
            details={
                "scenario_id": str(scenario.id),
                "enabled": scenario.enabled,
                "camera": scenario.camera,
                "zone": scenario.zone,
                "action": scenario.action,
                "actions": list(scenario.actions),
            },
        )
        return ScenarioResponse(scenario=_scenario_item(scenario))

    @app.put("/api/scenarios/{scenario_id}")
    async def update_scenario(
        scenario_id: UUID, body: ScenarioRequest, _: None = Depends(require_auth)
    ) -> ScenarioResponse:
        try:
            existing = await scenario_store.get_scenario(scenario_id)
        except DatabaseError:
            raise HTTPException(
                status_code=503, detail=_SCENARIO_STORE_UNAVAILABLE_DETAIL
            ) from None
        if existing is None:
            raise HTTPException(status_code=404, detail=_SCENARIO_NOT_FOUND_DETAIL)
        config = await load_frigate_config("/api/scenarios/{scenario_id}")
        _validate_scenario_target(config, body)
        try:
            updated = await scenario_store.update_scenario(scenario_id, _draft_from_request(body))
        except DatabaseError:
            raise HTTPException(
                status_code=503, detail=_SCENARIO_STORE_UNAVAILABLE_DETAIL
            ) from None
        if updated is None:
            raise HTTPException(status_code=404, detail=_SCENARIO_NOT_FOUND_DETAIL)
        await debug_logger.info(
            "scenario_updated",
            details={
                "scenario_id": str(updated.id),
                "enabled": updated.enabled,
                "camera": updated.camera,
                "zone": updated.zone,
                "action": updated.action,
                "actions": list(updated.actions),
            },
        )
        return ScenarioResponse(scenario=_scenario_item(updated))

    @app.delete("/api/scenarios/{scenario_id}", status_code=204)
    async def delete_scenario(scenario_id: UUID, _: None = Depends(require_auth)) -> Response:
        try:
            deleted = await scenario_store.delete_scenario(scenario_id)
        except DatabaseError:
            raise HTTPException(
                status_code=503, detail=_SCENARIO_STORE_UNAVAILABLE_DETAIL
            ) from None
        if not deleted:
            raise HTTPException(status_code=404, detail=_SCENARIO_NOT_FOUND_DETAIL)
        await debug_logger.info("scenario_deleted", details={"scenario_id": str(scenario_id)})
        return Response(status_code=204)

    @app.get("/api/debug/logs")
    async def list_debug_logs(
        response: Response,
        limit: Annotated[int, Query(ge=1, le=_DEBUG_LOG_MAX_LIMIT)] = _DEBUG_LOG_DEFAULT_LIMIT,
        before_id: Annotated[int | None, Query(ge=1)] = None,
        level: Annotated[DebugLogLevel | None, Query()] = None,
        source: Annotated[
            str | None,
            Query(min_length=1, max_length=64, pattern=DEBUG_LOG_SOURCE_PATTERN),
        ] = None,
        _: None = Depends(require_auth),
    ) -> DebugLogsResponse:
        # Чтение журнала само себя не логирует.
        try:
            rows = await debug_log_store.list(
                limit=limit + 1,
                before_id=before_id,
                level=level,
                source=source,
            )
        except DatabaseError:
            raise HTTPException(status_code=503, detail=_DEBUG_LOG_UNAVAILABLE_DETAIL) from None
        has_more = len(rows) > limit
        entries = rows[:limit]
        next_before_id = entries[-1].id if has_more and entries else None
        response.headers["Cache-Control"] = "no-store"
        return DebugLogsResponse(
            entries=[_debug_log_item(entry) for entry in entries],
            next_before_id=next_before_id,
            house_timezone=app_settings.house_timezone.key,
        )

    @app.get("/api/coop/overview")
    async def coop_overview(
        response: Response, _: None = Depends(require_auth)
    ) -> CoopOverviewResponse:
        try:
            state = await egg_store.get_state()
            pending = await egg_store.get_pending()
            pending_visits: list[CoopVisit] = []
            if pending is not None:
                pending_visits = await egg_store.list_pending_visits(
                    pending, state.last_count_at, 12
                )
            visits = await egg_store.list_visits(12)
            lays = await egg_store.list_lays(50)
            days = await egg_store.list_days(60)
        except DatabaseError:
            raise HTTPException(status_code=503, detail=_COOP_STORE_UNAVAILABLE_DETAIL) from None
        response.headers["Cache-Control"] = "no-store"
        return CoopOverviewResponse(
            state=_coop_state_item(state),
            pending=None if pending is None else _coop_pending_item(pending, pending_visits),
            visits=[_coop_visit_item(item) for item in visits],
            lays=[_coop_lay_item(item) for item in lays],
            days=[_coop_day_item(item) for item in days],
            house_timezone=app_settings.house_timezone.key,
        )

    @app.post("/api/coop/collected")
    async def coop_collected(
        response: Response, _: None = Depends(require_auth)
    ) -> CoopCollectedResponse:
        try:
            state = await egg_store.collect_manual(datetime.now(tz=UTC))
        except DatabaseError:
            raise HTTPException(status_code=503, detail=_COOP_STORE_UNAVAILABLE_DETAIL) from None
        response.headers["Cache-Control"] = "no-store"
        return CoopCollectedResponse(state=_coop_state_item(state))

    @app.post("/api/coop/pending/{count_id}/confirm")
    async def coop_pending_confirm(
        count_id: str,
        body: CoopPendingConfirmRequest,
        response: Response,
        _: None = Depends(require_auth),
    ) -> CoopPendingConfirmResponse:
        try:
            parsed_id = UUID(count_id)
        except ValueError:
            raise HTTPException(status_code=404, detail=_COOP_NOT_FOUND_DETAIL) from None
        try:
            result = await egg_store.resolve_pending(
                parsed_id,
                accept=body.accept,
                now=datetime.now(tz=UTC),
                retry_seconds=app_settings.egg_retry_seconds,
            )
        except EggNotFoundError:
            raise HTTPException(status_code=404, detail=_COOP_NOT_FOUND_DETAIL) from None
        except EggConflictError:
            raise HTTPException(status_code=409, detail=_COOP_CONFLICT_DETAIL) from None
        except DatabaseError:
            raise HTTPException(status_code=503, detail=_COOP_STORE_UNAVAILABLE_DETAIL) from None
        response.headers["Cache-Control"] = "no-store"
        return CoopPendingConfirmResponse(
            state=_coop_state_item(result.state),
            resolution=result.resolution,
        )

    @app.get("/api/coop/photos/{name:path}")
    async def coop_photo(name: str, _: None = Depends(require_auth)) -> Response:
        try:
            validate_photo_name(name)
            data = await asyncio.to_thread(photo_store.read, name)
        except (ValueError, OSError):
            data = None
        if data is None:
            raise HTTPException(status_code=404, detail=_COOP_PHOTO_NOT_FOUND_DETAIL)
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    return app
