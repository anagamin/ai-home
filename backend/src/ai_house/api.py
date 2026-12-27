"""HTTP API веб-чата: фабрика приложения FastAPI и маршруты."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from ai_house.brain import answer_with_ai
from ai_house.config import Settings
from ai_house.conversations import ConversationStore
from ai_house.db import Database, DatabaseError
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
from ai_house.scenarios import (
    CameraScenario,
    PostgresScenarioStore,
    ScenarioDraft,
    ScenarioStore,
    validate_template_placeholders,
)
from ai_house.security import COOKIE_NAME, create_session_token, verify_session_token
from ai_house.states import (
    STATE_DEFINITIONS,
    HomeState,
    PostgresStateStore,
    StateError,
    StateStore,
    UnknownStateError,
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
        description="Идентификатор диалога для истории (опционально).",
    )


class ChatResponse(BaseModel):
    reply: str
    status: Literal["ok", "partial", "error"]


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
) -> FastAPI:
    """Создаёт приложение веб-чата.

    settings, frigate, ai, conversations, states и scenarios можно подставить явно
    (тесты). По умолчанию: настройки из окружения; FrigateClient и — при непустом
    LLM_API_KEY — DeepSeekProvider (оба закрываются в lifespan); история — новый
    ConversationStore в памяти; состояния и сценарии — Postgres-хранилища с ленивым
    подключением (пул по первому обращению, закрывается в lifespan).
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

    store = ConversationStore() if conversations is None else conversations

    own_database: Database | None = None
    if states is None or scenarios is None:
        own_database = Database(app_settings)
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

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if own_frigate is not None:
            await own_frigate.aclose()
        if own_ai is not None:
            await own_ai.aclose()
        if own_database is not None:
            await own_database.close()

    app = FastAPI(title="AI House Web Chat", lifespan=lifespan)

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
        answer = await answer_with_ai(
            body.text,
            body.conversation_id,
            app_settings,
            camera_gateway,
            ai_provider,
            store,
            state_store,
        )
        return ChatResponse(reply=answer.reply, status=answer.status)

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
        try:
            state = await state_store.set_boolean(key, body.value)
        except UnknownStateError:
            raise HTTPException(status_code=404, detail=_UNKNOWN_STATE_DETAIL) from None
        except StateError:
            raise HTTPException(status_code=503, detail=_STORE_UNAVAILABLE_DETAIL) from None
        return StateResponse(state=_state_item(state))

    @app.get("/api/cameras")
    async def list_cameras(_: None = Depends(require_auth)) -> CamerasResponse:
        try:
            cameras = await camera_gateway.list_cameras()
        except FrigateUnavailableError:
            logger.warning("Список камер недоступен: Frigate не отвечает")
            raise HTTPException(status_code=503, detail=_FRIGATE_UNAVAILABLE_DETAIL) from None
        except FrigateResponseError:
            logger.warning("Список камер: Frigate вернул некорректный ответ")
            raise HTTPException(status_code=502, detail=_FRIGATE_BAD_RESPONSE_DETAIL) from None
        return CamerasResponse(cameras=[_camera_item(camera) for camera in cameras])

    @app.get("/api/cameras/{camera}/frame")
    async def camera_frame(camera: str, _: None = Depends(require_auth)) -> Response:
        try:
            frame = await camera_gateway.get_latest_jpeg(camera)
        except CameraUnavailableError:
            raise HTTPException(status_code=404, detail=_CAMERA_UNAVAILABLE_DETAIL) from None
        except FrigateUnavailableError:
            logger.warning("Кадр камеры %s недоступен: Frigate не отвечает", camera)
            raise HTTPException(status_code=503, detail=_FRIGATE_UNAVAILABLE_DETAIL) from None
        except FrigateResponseError:
            logger.warning("Кадр камеры %s: Frigate вернул некорректный ответ", camera)
            raise HTTPException(status_code=502, detail=_FRIGATE_BAD_RESPONSE_DETAIL) from None
        return Response(
            content=frame.data,
            media_type=frame.mime_type,
            headers={"Cache-Control": "no-store"},
        )

    async def load_frigate_config() -> FrigateConfig:
        try:
            return await camera_gateway.get_config()
        except FrigateUnavailableError:
            logger.warning("Конфигурация Frigate недоступна: Frigate не отвечает")
            raise HTTPException(status_code=503, detail=_FRIGATE_UNAVAILABLE_DETAIL) from None
        except FrigateResponseError:
            logger.warning("Конфигурация Frigate: некорректный ответ")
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
        config = await load_frigate_config()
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
        config = await load_frigate_config()
        _validate_scenario_target(config, body)
        try:
            scenario = await scenario_store.create_scenario(_draft_from_request(body))
        except DatabaseError:
            raise HTTPException(
                status_code=503, detail=_SCENARIO_STORE_UNAVAILABLE_DETAIL
            ) from None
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
        config = await load_frigate_config()
        _validate_scenario_target(config, body)
        try:
            updated = await scenario_store.update_scenario(scenario_id, _draft_from_request(body))
        except DatabaseError:
            raise HTTPException(
                status_code=503, detail=_SCENARIO_STORE_UNAVAILABLE_DETAIL
            ) from None
        if updated is None:
            raise HTTPException(status_code=404, detail=_SCENARIO_NOT_FOUND_DETAIL)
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
        return Response(status_code=204)

    return app
