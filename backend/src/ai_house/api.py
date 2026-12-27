"""HTTP API веб-чата: фабрика приложения FastAPI и маршруты."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ai_house.brain import answer_with_ai
from ai_house.config import Settings
from ai_house.conversations import ConversationStore
from ai_house.db import Database
from ai_house.frigate import (
    CameraGateway,
    CameraInfo,
    CameraUnavailableError,
    FrigateClient,
    FrigateResponseError,
    FrigateUnavailableError,
)
from ai_house.intents import CAMERA_TITLES
from ai_house.llm import AIProvider, DeepSeekProvider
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
) -> FastAPI:
    """Создаёт приложение веб-чата.

    settings, frigate, ai, conversations и states можно подставить явно (тесты).
    По умолчанию: настройки из окружения; FrigateClient и — при непустом
    LLM_API_KEY — DeepSeekProvider (оба закрываются в lifespan); история — новый
    ConversationStore в памяти; состояния — PostgresStateStore с ленивым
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
    state_store: StateStore
    if states is None:
        own_database = Database(app_settings)
        state_store = PostgresStateStore(own_database)
    else:
        state_store = states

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

    return app
