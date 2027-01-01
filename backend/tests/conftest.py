"""Общие фикстуры тестов: настройки, fake-шлюз камер, fake AI, TestClient — всё без сети."""

from __future__ import annotations

import copy
import tempfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from ai_house.api import create_app
from ai_house.config import Settings
from ai_house.conversations import ConversationStore, InMemoryConversationStore
from ai_house.db import DatabaseUnavailableError
from ai_house.debug_log import DebugLogStore, InMemoryDebugLogStore
from ai_house.egg_photos import EggPhotoStore
from ai_house.eggs import EggStore, InMemoryEggStore
from ai_house.frigate import CameraFrame, CameraInfo, FrigateCameraConfig, FrigateConfig
from ai_house.llm import AssistantTurn, ToolCall
from ai_house.notification_events import (
    InMemoryNotificationEventStore,
    NotificationEventStore,
)
from ai_house.scenarios import InMemoryScenarioStore
from ai_house.security import COOKIE_NAME
from ai_house.states import InMemoryStateStore
from ai_house.voice_client import (
    VoiceAgentConnectionResult,
    VoiceAgentPlayResult,
    VoiceAgentStatus,
)
from ai_house.voice_messages import InMemoryVoiceMessageStore, VoiceMessageStore

TEST_PASSWORD = "test-password-123"
TEST_SECRET = "test-session-secret-0123456789abcdef0123"  # 39 символов, >= 32

# Начальные состояния в тестах (совпадают с сид-строками миграций 0001 и 0009).
DEFAULT_TEST_STATES: Mapping[str, bool] = {"watch_home": False, "alice_connected": False}


def make_settings(**overrides: object) -> Settings:
    """Настройки для тестов; тесты не требуют env WEBCHAT_PASSWORD/WEBCHAT_SESSION_SECRET."""
    values: dict[str, object] = {
        "webchat_password": TEST_PASSWORD,
        "webchat_session_secret": TEST_SECRET,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]  # ключи совпадают с полями Settings


DEFAULT_TEST_FRIGATE_CONFIG = FrigateConfig(
    cameras=(
        FrigateCameraConfig(name="living_room", zones=("indoor",), labels=("person", "cat")),
        FrigateCameraConfig(name="outdoor", zones=("yard",), labels=("person", "car")),
    ),
    labels=("person", "cat", "car"),
)


class FakeCameraGateway:
    """Подменяет FrigateClient: счётчики, список камер, кадры, конфиг и ошибки."""

    def __init__(
        self,
        values: Mapping[str, int] | None = None,
        errors: Mapping[str, Exception] | None = None,
        frames: Mapping[str, CameraFrame] | None = None,
        frame_errors: Mapping[str, Exception] | None = None,
        cameras: Mapping[str, bool] | None = None,
        cameras_error: Exception | None = None,
        config: FrigateConfig | None = None,
        config_error: Exception | None = None,
    ) -> None:
        self.values: dict[str, int] = dict(values or {})
        self.errors: dict[str, Exception] = dict(errors or {})
        self.frames: dict[str, CameraFrame] = dict(frames or {})
        self.frame_errors: dict[str, Exception] = dict(frame_errors or {})
        self.cameras: dict[str, bool] = (
            {"living_room": True, "outdoor": True} if cameras is None else dict(cameras)
        )
        self.cameras_error = cameras_error
        self.config = config if config is not None else DEFAULT_TEST_FRIGATE_CONFIG
        self.config_error = config_error
        self.frame_requests: list[str] = []
        self.jpeg_frame_requests: list[str] = []
        self.list_cameras_requests: int = 0
        self.config_requests: int = 0

    async def count_persons(self, camera: str) -> int:
        if camera in self.errors:
            raise self.errors[camera]
        return self.values.get(camera, 0)

    async def list_cameras(self) -> list[CameraInfo]:
        self.list_cameras_requests += 1
        if self.cameras_error is not None:
            raise self.cameras_error
        return [
            CameraInfo(name=name, online=online) for name, online in sorted(self.cameras.items())
        ]

    async def get_config(self) -> FrigateConfig:
        self.config_requests += 1
        if self.config_error is not None:
            raise self.config_error
        return self.config

    async def get_latest_frame(self, camera: str) -> CameraFrame:
        self.frame_requests.append(camera)
        if camera in self.frame_errors:
            raise self.frame_errors[camera]
        if camera in self.frames:
            return self.frames[camera]
        return CameraFrame(data=f"frame:{camera}".encode(), mime_type="image/webp")

    async def get_latest_jpeg(self, camera: str) -> CameraFrame:
        self.jpeg_frame_requests.append(camera)
        if camera in self.frame_errors:
            raise self.frame_errors[camera]
        if camera in self.frames:
            return self.frames[camera]
        return CameraFrame(data=f"jpeg:{camera}".encode(), mime_type="image/jpeg")


class FakeAIProvider:
    """Подменяет DeepSeekProvider: сценарии ответов, запись сообщений и analyze_image."""

    def __init__(
        self,
        turns: list[AssistantTurn | Exception] | None = None,
        image_reply: str = "В кадре всё спокойно",
        image_error: Exception | None = None,
    ) -> None:
        self.turns: list[AssistantTurn | Exception] = list(turns or [])
        self.image_reply = image_reply
        self.image_error = image_error
        self.chat_calls: list[tuple[list[dict[str, object]], list[dict[str, object]]]] = []
        self.image_calls: list[tuple[bytes, str, str]] = []

    async def chat(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]]
    ) -> AssistantTurn:
        # Копия: оркестратор дополняет тот же список в следующих раундах.
        self.chat_calls.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        if not self.turns:
            raise AssertionError("FakeAIProvider: сценарий ответов исчерпан")
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn

    async def analyze_image(self, image: bytes, mime_type: str, question: str) -> str:
        self.image_calls.append((image, mime_type, question))
        if self.image_error is not None:
            raise self.image_error
        return self.image_reply


class FakeVoiceAgentGateway:
    """Подменяет VoiceAgentClient: запись вызовов, ошибки и результат подключения."""

    def __init__(
        self,
        connected: bool = False,
        *,
        sink_available: bool = True,
        busy: bool = False,
        status_error: Exception | None = None,
        set_connected_error: Exception | None = None,
        set_connected_errors: list[Exception | None] | None = None,
        result_connected: bool | None = None,
        result_changed: bool | None = None,
        play_error: Exception | None = None,
    ) -> None:
        self.connected = connected
        self.sink_available = sink_available
        self.busy = busy
        self.status_error = status_error
        self.set_connected_error = set_connected_error
        self.set_connected_errors = (
            list(set_connected_errors) if set_connected_errors is not None else None
        )
        self.result_connected = result_connected
        self.result_changed = result_changed
        self.play_error = play_error
        self.status_calls = 0
        self.set_connected_calls: list[bool] = []
        self.play_calls: list[tuple[bytes, str]] = []

    async def status(self) -> VoiceAgentStatus:
        self.status_calls += 1
        if self.status_error is not None:
            raise self.status_error
        return VoiceAgentStatus(
            protocol_version=1,
            connected=self.connected,
            sink_available=self.sink_available,
            busy=self.busy,
        )

    async def set_connected(self, connected: bool) -> VoiceAgentConnectionResult:
        self.set_connected_calls.append(connected)
        error: Exception | None = None
        if self.set_connected_errors is not None:
            if self.set_connected_errors:
                error = self.set_connected_errors.pop(0)
        else:
            error = self.set_connected_error
        if error is not None:
            raise error
        changed = self.connected != connected
        actual = connected if self.result_connected is None else self.result_connected
        self.connected = actual
        if self.result_changed is not None:
            changed = self.result_changed
        return VoiceAgentConnectionResult(
            connected=actual,
            sink_available=self.sink_available,
            changed=changed,
        )

    async def play_wav(self, wav: bytes, idempotency_key: str) -> VoiceAgentPlayResult:
        self.play_calls.append((wav, idempotency_key))
        if self.play_error is not None:
            raise self.play_error
        return VoiceAgentPlayResult(played=True, duplicate=False, duration_seconds=0.5)


class FailingReadConversationStore(InMemoryConversationStore):
    """Имитация сбоя чтения истории диалога (БД недоступна)."""

    async def get(self, conversation_key: str, now: datetime) -> list[dict[str, str]]:
        raise DatabaseUnavailableError("БД недоступна")


class FailingWriteConversationStore(InMemoryConversationStore):
    """Имитация сбоя записи истории диалога (БД недоступна)."""

    async def append_exchange(
        self,
        conversation_key: str,
        user_text: str,
        assistant_reply: str,
        now: datetime,
    ) -> None:
        raise DatabaseUnavailableError("БД недоступна")


def text_turn(content: str) -> AssistantTurn:
    """Ответ модели обычным текстом."""
    return AssistantTurn(content=content, tool_calls=())


def call_turn(*calls: ToolCall, content: str | None = None) -> AssistantTurn:
    """Ответ модели с вызовами инструментов."""
    return AssistantTurn(content=content, tool_calls=calls)


def tool_call(name: str, arguments: str, call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments_json=arguments)


DEFAULT_EGG_PHOTO_ROOT = Path(tempfile.mkdtemp(prefix="aihouse-eggs-tests-"))


def make_client(
    frigate: FakeCameraGateway | None = None,
    settings: Settings | None = None,
    ai: FakeAIProvider | None = None,
    conversations: ConversationStore | None = None,
    states: InMemoryStateStore | None = None,
    scenarios: InMemoryScenarioStore | None = None,
    debug_logs: DebugLogStore | None = None,
    voice_agent: FakeVoiceAgentGateway | None = None,
    voice_messages: VoiceMessageStore | None = None,
    notification_events: NotificationEventStore | None = None,
    eggs: EggStore | None = None,
    egg_photos: EggPhotoStore | None = None,
) -> TestClient:
    app_settings = settings or make_settings()
    events = notification_events or InMemoryNotificationEventStore()
    shared_events = events if isinstance(events, InMemoryNotificationEventStore) else None
    scenario_store = scenarios or InMemoryScenarioStore(notification_events=shared_events)
    voice_store = voice_messages or InMemoryVoiceMessageStore(notification_events=shared_events)
    egg_store = eggs or InMemoryEggStore(house_timezone=app_settings.house_timezone)
    photo_store = egg_photos or EggPhotoStore(DEFAULT_EGG_PHOTO_ROOT)
    return TestClient(
        create_app(
            app_settings,
            frigate or FakeCameraGateway(),
            ai=ai,
            conversations=conversations or InMemoryConversationStore(),
            # InMemory-хранилища по умолчанию — тесты не ходят в реальную БД.
            states=states or InMemoryStateStore(dict(DEFAULT_TEST_STATES)),
            scenarios=scenario_store,
            debug_logs=debug_logs or InMemoryDebugLogStore(),
            voice_agent=voice_agent or FakeVoiceAgentGateway(),
            voice_messages=voice_store,
            notification_events=events,
            eggs=egg_store,
            egg_photos=photo_store,
        )
    )


def login(client: TestClient) -> None:
    response = client.post("/api/login", json={"password": TEST_PASSWORD})
    assert response.status_code == 200
    assert COOKIE_NAME in response.cookies
