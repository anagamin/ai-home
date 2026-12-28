"""Тесты воркера голосовых уведомлений (без сети, БД, TTS и реального агента)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import make_settings
from voice_test_utils import make_wav

import ai_house.voice_notifier as voice_notifier
from ai_house.config import Settings
from ai_house.db import DatabaseError
from ai_house.debug_log import DebugLogger, InMemoryDebugLogStore
from ai_house.notification_events import InMemoryNotificationEventStore
from ai_house.scenarios import (
    InMemoryScenarioStore,
    ScenarioDelivery,
    ScenarioDraft,
    ScenarioIncident,
)
from ai_house.states import InMemoryStateStore, StatesUnavailableError, UnknownStateError
from ai_house.voice_client import (
    VoiceAgentConnectionError,
    VoiceAgentConnectionResult,
    VoiceAgentPlayResult,
    VoiceAgentProtocolError,
    VoiceAgentStatus,
    VoiceAgentUnavailableError,
)
from ai_house.voice_messages import InMemoryVoiceMessageStore, VoiceMessage
from ai_house.voice_notifier import VoiceScenarioWorker
from ai_house.voice_tts import (
    TTSConfigurationError,
    TTSError,
    TTSTextError,
)

T0 = 1_800_000_000.0  # 2027-01-15 08:00:00 UTC
DEFAULT_WAV = make_wav(0.1, sample_rate=16000)


class FakeClock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def dt(self) -> datetime:
        return datetime.fromtimestamp(self.now, tz=UTC)

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSynthesizer:
    def __init__(
        self, *, wav: bytes | None = None, errors: list[Exception | None] | None = None
    ) -> None:
        self.wav = DEFAULT_WAV if wav is None else wav
        self.errors = list(errors or [])
        self.calls: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.calls.append(text)
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        return self.wav


class FakeAgent:
    def __init__(self, script: list[object] | None = None) -> None:
        self.script = list(script or [])
        self.play_calls: list[tuple[bytes, str]] = []
        self.status_calls = 0

    async def status(self) -> VoiceAgentStatus:
        self.status_calls += 1
        return VoiceAgentStatus(
            protocol_version=1, connected=False, sink_available=True, busy=False
        )

    async def set_connected(self, connected: bool) -> VoiceAgentConnectionResult:
        return VoiceAgentConnectionResult(connected=connected, sink_available=True, changed=True)

    async def play_wav(self, wav: bytes, idempotency_key: str) -> VoiceAgentPlayResult:
        self.play_calls.append((wav, idempotency_key))
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            if item is not None:
                assert isinstance(item, VoiceAgentPlayResult)
                return item
        return VoiceAgentPlayResult(played=True, duplicate=False, duration_seconds=0.1)


class SlowAgent(FakeAgent):
    async def play_wav(self, wav: bytes, idempotency_key: str) -> VoiceAgentPlayResult:
        self.play_calls.append((wav, idempotency_key))
        await asyncio.sleep(1.0)
        return VoiceAgentPlayResult(played=True, duplicate=False, duration_seconds=0.1)


def notifier_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "voice_tts_max_text_length": 500,
        "voice_delivery_max_attempts": 3,
        "voice_delivery_max_age_seconds": 300.0,
        "voice_agent_play_timeout_seconds": 1.0,
        "voice_notify_poll_seconds": 2.0,
    }
    values.update(overrides)
    return make_settings(**values)


class Env:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        store: InMemoryScenarioStore | None = None,
        tts: FakeSynthesizer | None = None,
        agent: FakeAgent | None = None,
        state_store: InMemoryStateStore | None = None,
        alice_connected: bool = True,
        voice_messages: InMemoryVoiceMessageStore | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.settings = settings or notifier_settings()
        self.events = InMemoryNotificationEventStore(clock=self.clock.dt)
        self.store = store or InMemoryScenarioStore(
            clock=self.clock.dt, notification_events=self.events
        )
        self.tts = tts or FakeSynthesizer()
        self.agent = agent or FakeAgent()
        if state_store is None:
            state_store = InMemoryStateStore(
                {"watch_home": False, "alice_connected": alice_connected},
                clock=self.clock.dt,
            )
        self.state_store = state_store
        self.voice_messages = voice_messages or InMemoryVoiceMessageStore(
            clock=self.clock.dt, notification_events=self.events
        )
        self.debug_store = InMemoryDebugLogStore(clock=self.clock.dt)
        self.debug_log = DebugLogger(
            self.debug_store, "voice-notifier", clock=lambda: self.clock.now
        )
        self.worker = self.make_worker()

    def make_worker(self) -> VoiceScenarioWorker:
        return VoiceScenarioWorker(
            settings=self.settings,
            store=self.store,
            tts=self.tts,
            agent=self.agent,
            state_store=self.state_store,
            voice_messages=self.voice_messages,
            clock=self.clock,
            debug_log=self.debug_log,
        )

    def enqueue_chat(
        self, text: str = "Привет из чата", *, at: datetime | None = None
    ) -> VoiceMessage:
        return asyncio.run(self.voice_messages.enqueue("webchat", text, at or self.clock.dt()))

    def voice_message(self, message_id) -> VoiceMessage:
        return self.voice_messages._messages[message_id]

    def confirm(
        self,
        *,
        message: str | None = "Кот в зале",
        event_id: str = "evt-1",
        actions: tuple[str, ...] = ("voice",),
    ) -> tuple[ScenarioDelivery, ScenarioIncident]:
        scenario = asyncio.run(
            self.store.create_scenario(
                ScenarioDraft(
                    name="Сценарий",
                    camera="living_room",
                    zone="indoor",
                    labels=("person",),
                    dwell_seconds=1.0,
                    cooldown_seconds=0.0,
                    actions=actions,  # type: ignore[arg-type]
                )
            )
        )
        incident = asyncio.run(
            self.store.observe_candidate(
                scenario.id,
                1,
                event_id,
                "living_room",
                "indoor",
                "person",
                None,
                self.clock.dt(),
                10.0,
            )
        )
        assert incident is not None
        asyncio.run(self.store.reach_dwell(incident.id, self.clock.dt()))
        confirmed = asyncio.run(
            self.store.mark_confirmed_with_deliveries(
                incident.id, message if message is not None else "", [], self.clock.dt()
            )
        )
        assert confirmed is not None
        delivery = next(
            d
            for d in self.store._deliveries.values()
            if d.incident_id == incident.id and d.channel == "voice"
        )
        return delivery, incident

    def run_cycle(self) -> None:
        asyncio.run(self.worker.run_once())

    def delivery(self, delivery_id) -> ScenarioDelivery:
        return self.store._deliveries[delivery_id]

    def debug_entries(self):
        return list(reversed(asyncio.run(self.debug_store.list(limit=200))))

    def debug_messages(self) -> list[str]:
        return [entry.message for entry in self.debug_entries()]


def _debug_by_message(env: Env, message: str):
    return [entry for entry in env.debug_entries() if entry.message == message]


# --- Успешный сценарий и отмена ---


def test_voice_delivery_success_marks_sent() -> None:
    env = Env()
    delivery, _ = env.confirm(message="Кот в зале")
    env.run_cycle()
    assert env.tts.calls == ["Кот в зале"]
    assert len(env.agent.play_calls) == 1
    wav, key = env.agent.play_calls[0]
    assert wav == env.tts.wav
    assert key == str(delivery.id)
    stored = env.delivery(delivery.id)
    assert stored.status == "sent"
    assert stored.sent_at == env.clock.dt()
    sent = _debug_by_message(env, "Голосовая доставка воспроизведена")
    assert len(sent) == 1
    assert sent[0].level == "info"
    assert sent[0].details["channel"] == "voice"
    assert sent[0].details["status"] == "sent"
    assert sent[0].details["reason"] == "played"
    assert sent[0].details["duration_seconds"] == 0.1
    assert "Кот в зале" not in json.dumps(
        [entry.details for entry in env.debug_entries()], ensure_ascii=False
    )


def test_voice_delivery_success_writes_feed_event_with_spoken_text() -> None:
    env = Env(settings=notifier_settings(voice_tts_max_text_length=10))
    delivery, incident = env.confirm(message="Очень длинное голосовое уведомление")
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"
    spoken = env.tts.calls[0]
    assert len(spoken) <= 10
    events = asyncio.run(env.events.list_recent(env.clock.dt() + timedelta(hours=1), 24, 10))
    assert len(events) == 1
    event = events[0]
    assert event.dedup_key == f"scenario:{incident.id}"
    assert event.source == "scenario"
    assert event.channel == "voice"
    assert event.text == spoken
    assert (event.camera, event.zone, event.label) == ("living_room", "indoor", "person")
    assert event.occurred_at == incident.first_seen_at
    assert event.delivered_at == env.clock.dt()


def test_chat_voice_success_writes_feed_event() -> None:
    env = Env()
    message = env.enqueue_chat("Голосовой ответ чата")
    env.run_cycle()
    assert env.voice_message(message.id).status == "sent"
    events = asyncio.run(env.events.list_recent(env.clock.dt() + timedelta(hours=1), 24, 10))
    assert len(events) == 1
    event = events[0]
    assert event.dedup_key == f"chat_voice:{message.id}"
    assert event.source == "chat_voice"
    assert event.channel == "voice"
    assert event.text == "Голосовой ответ чата"
    assert event.occurred_at == message.created_at
    assert event.delivered_at == env.clock.dt()


def test_chat_voice_uses_chat_limit_even_when_scenario_limit_is_lower() -> None:
    env = Env(settings=notifier_settings(voice_tts_max_text_length=500))
    long_text = "Д" * 900
    message = env.enqueue_chat(long_text)
    env.run_cycle()
    assert env.voice_message(message.id).status == "sent"
    assert env.tts.calls == [long_text]

    # Сценарный текст по-прежнему ограничен VOICE_TTS_MAX_TEXT_LENGTH.
    delivery, _ = env.confirm(message="С" * 900, event_id="evt-limit")
    env.clock.advance(1)
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"
    assert env.tts.calls[-1] == "С" * 500


def test_cancelled_voice_does_not_write_feed_event() -> None:
    env = Env(alice_connected=False)
    env.confirm(message="Кот в зале")
    env.run_cycle()
    events = asyncio.run(env.events.list_recent(env.clock.dt() + timedelta(hours=1), 24, 10))
    assert events == []


def test_alice_disconnected_cancels_delivery_without_tts_or_agent() -> None:
    env = Env(alice_connected=False)
    delivery, _ = env.confirm(message="Кот в зале")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert env.tts.calls == []
    assert env.agent.play_calls == []
    cancelled = _debug_by_message(env, "Голосовая доставка отменена")
    assert len(cancelled) == 1
    assert cancelled[0].details["reason"] == "voice_disabled"
    assert cancelled[0].details["status"] == "cancelled"
    env.clock.advance(600)
    env.run_cycle()
    assert env.tts.calls == []
    assert env.agent.play_calls == []


def test_expired_delivery_fails_without_tts_or_agent() -> None:
    env = Env(settings=notifier_settings(voice_delivery_max_age_seconds=10.0))
    delivery, _ = env.confirm(message="Кот в зале")
    env.clock.advance(10.0)  # ровно на границе — ещё не устарела
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"

    env2 = Env(settings=notifier_settings(voice_delivery_max_age_seconds=10.0))
    delivery2, _ = env2.confirm(message="Кот в зале")
    env2.clock.advance(10.1)
    env2.run_cycle()
    stored = env2.delivery(delivery2.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_delivery_expired"
    assert stored.attempts == 0
    assert env2.tts.calls == []
    assert env2.agent.play_calls == []
    entries = _debug_by_message(env2, "Голосовая доставка устарела")
    assert len(entries) == 1
    assert entries[0].details["reason"] == "voice_delivery_expired"


def test_alice_disconnected_cancels_expired_delivery_not_failed() -> None:
    env = Env(
        alice_connected=False, settings=notifier_settings(voice_delivery_max_age_seconds=10.0)
    )
    delivery, _ = env.confirm(message="Кот в зале")
    env.clock.advance(60.0)
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert env.tts.calls == []
    assert env.agent.play_calls == []
    assert _debug_by_message(env, "Голосовая доставка устарела") == []
    cancelled = _debug_by_message(env, "Голосовая доставка отменена")
    assert len(cancelled) == 1 and cancelled[0].details["reason"] == "voice_disabled"


# --- Постоянные и временные ошибки TTS ---


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (TTSConfigurationError("нет модели"), "tts_configuration_error"),
        (TTSTextError("пусто"), "voice_invalid_text"),
    ],
)
def test_tts_configuration_and_text_errors_fail_without_retry(
    error: Exception, expected_code: str
) -> None:
    env = Env(tts=FakeSynthesizer(errors=[error]))
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "failed"
    assert stored.last_error == expected_code
    assert stored.attempts == 1
    assert env.agent.play_calls == []
    env.clock.advance(3600)
    env.run_cycle()
    assert len(env.tts.calls) == 1  # без ретраев


def test_tts_transient_error_retries_with_backoff_until_max_attempts() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=2),
        tts=FakeSynthesizer(errors=[TTSError("сбой1"), TTSError("сбой2")]),
    )
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.last_error == "tts_error"
    assert stored.next_attempt_at == env.clock.dt() + timedelta(seconds=5)
    assert len(env.tts.calls) == 1
    assert len(_debug_by_message(env, "Повтор голосовой доставки")) == 1

    env.clock.advance(4)
    env.run_cycle()
    assert len(env.tts.calls) == 1  # ещё не due

    env.clock.advance(1)
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "failed"
    assert stored.attempts == 2
    assert stored.last_error == "tts_error"
    assert len(env.tts.calls) == 2
    assert env.agent.play_calls == []
    failed = _debug_by_message(env, "Голосовая доставка не удалась")
    assert failed and failed[0].level == "error"
    assert failed[0].details["reason"] == "tts_error"


# --- Ошибки агента: retry/failed, duplicate, timeout ---


def test_agent_unavailable_retries_then_succeeds() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=3),
        agent=FakeAgent([VoiceAgentUnavailableError("агент недоступен"), None]),
    )
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.last_error == "voice_agent_unavailable"
    assert stored.next_attempt_at == env.clock.dt() + timedelta(seconds=5)
    first_key = env.agent.play_calls[0][1]
    assert first_key == str(delivery.id)

    env.clock.advance(5)
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "sent"
    assert len(env.agent.play_calls) == 2
    assert {key for _, key in env.agent.play_calls} == {str(delivery.id)}
    assert len(env.tts.calls) == 2


def test_agent_unavailable_exhausts_max_attempts() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=2),
        agent=FakeAgent([VoiceAgentUnavailableError("x"), VoiceAgentUnavailableError("y")]),
    )
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    assert env.delivery(delivery.id).status == "pending"
    env.clock.advance(5)
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "failed"
    assert stored.attempts == 2
    assert stored.last_error == "voice_agent_unavailable"
    assert len(env.agent.play_calls) == 2


def test_agent_connection_error_retries_and_protocol_error_fails_without_retry() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=3),
        agent=FakeAgent([VoiceAgentConnectionError("409"), None]),
    )
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "pending" and stored.last_error == "voice_connection_failed"
    env.clock.advance(5)
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"

    env2 = Env(
        settings=notifier_settings(voice_delivery_max_attempts=5),
        agent=FakeAgent([VoiceAgentProtocolError("несовместимый протокол")]),
    )
    delivery2, _ = env2.confirm(message="Текст")
    env2.run_cycle()
    stored2 = env2.delivery(delivery2.id)
    assert stored2.status == "failed"
    assert stored2.last_error == "voice_agent_protocol_error"
    assert stored2.attempts == 1
    env2.clock.advance(3600)
    env2.run_cycle()
    assert len(env2.agent.play_calls) == 1


def test_agent_timeout_retries() -> None:
    agent = SlowAgent()
    env = Env(
        settings=notifier_settings(voice_agent_play_timeout_seconds=0.05),
        agent=agent,
    )
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.last_error == "voice_agent_timeout"
    assert stored.next_attempt_at == env.clock.dt() + timedelta(seconds=5)
    assert len(agent.play_calls) == 1


def test_duplicate_play_result_marks_sent() -> None:
    env = Env(
        agent=FakeAgent([VoiceAgentPlayResult(played=True, duplicate=True, duration_seconds=0.3)])
    )
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "sent"
    sent = _debug_by_message(env, "Голосовая доставка воспроизведена")
    assert sent and sent[0].details["reason"] == "duplicate"
    assert sent[0].details["duration_seconds"] == 0.3


def test_worker_restart_retry_uses_same_idempotency_key_and_accepts_duplicate() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=3),
        agent=FakeAgent(
            [
                VoiceAgentUnavailableError("агент недоступен"),
                VoiceAgentPlayResult(played=True, duplicate=True, duration_seconds=0.2),
            ]
        ),
    )
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    assert env.delivery(delivery.id).status == "pending"
    env.clock.advance(5)
    env.worker = env.make_worker()  # имитация рестарта процесса
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "sent"
    assert [key for _, key in env.agent.play_calls] == [str(delivery.id), str(delivery.id)]


# --- Текст и WAV ---


def test_empty_text_fails_without_tts_or_agent() -> None:
    env = Env()
    delivery, _ = env.confirm(message="   \n ")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_empty_text"
    assert stored.attempts == 1
    assert env.tts.calls == []
    assert env.agent.play_calls == []


def test_text_is_truncated_to_configured_limit() -> None:
    env = Env(settings=notifier_settings(voice_tts_max_text_length=5))
    delivery, _ = env.confirm(message="Очень длинный текст уведомления")
    env.run_cycle()
    assert env.tts.calls == ["Очень"]
    assert env.delivery(delivery.id).status == "sent"


def test_invalid_wav_from_tts_fails_without_agent_and_retry() -> None:
    env = Env(tts=FakeSynthesizer(wav=b"not a wav"))
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_invalid_wav"
    assert stored.attempts == 1
    assert env.agent.play_calls == []
    env.clock.advance(3600)
    env.run_cycle()
    assert len(env.tts.calls) == 1


def test_worker_wav_limits_come_from_settings() -> None:
    too_long = Env(settings=notifier_settings(voice_max_wav_duration_seconds=0.05))
    delivery, _ = too_long.confirm(message="Текст")
    too_long.run_cycle()
    stored = too_long.delivery(delivery.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_invalid_wav"
    assert too_long.agent.play_calls == []

    too_big = Env(settings=notifier_settings(voice_max_wav_bytes=10))
    delivery2, _ = too_big.confirm(message="Текст")
    too_big.run_cycle()
    stored2 = too_big.delivery(delivery2.id)
    assert stored2.status == "failed"
    assert stored2.last_error == "voice_invalid_wav"
    assert too_big.agent.play_calls == []

    allowed = Env(settings=notifier_settings(voice_max_wav_bytes=len(DEFAULT_WAV) + 1))
    delivery3, _ = allowed.confirm(message="Текст")
    allowed.run_cycle()
    assert allowed.delivery(delivery3.id).status == "sent"


# --- Состояние alice_connected и независимость доставок ---


def test_state_store_unavailable_retries_then_recovers() -> None:
    state_store = InMemoryStateStore(
        {"watch_home": False, "alice_connected": True},
        failure=StatesUnavailableError("БД недоступна"),
    )
    env = Env(state_store=state_store)
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "pending"
    assert stored.last_error == "voice_state_unavailable"
    assert stored.attempts == 1
    assert env.tts.calls == []
    state_store._failure = None
    env.clock.advance(5)
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"


def test_unknown_state_error_fails_without_retry() -> None:
    state_store = InMemoryStateStore(
        {"watch_home": False, "alice_connected": True},
        failure=UnknownStateError("неизвестный ключ"),
    )
    env = Env(state_store=state_store)
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_state_error"
    assert env.tts.calls == []


class _FlipOnReadStateStore(InMemoryStateStore):
    """Переключает alice_connected в false на указанном чтении."""

    def __init__(self, flip_at_read: int) -> None:
        super().__init__({"watch_home": False, "alice_connected": True})
        self._flip_at_read = flip_at_read
        self._reads = 0

    async def get_state(self, key: str):
        self._reads += 1
        if self._reads == self._flip_at_read:
            self._values["alice_connected"] = False
        return await super().get_state(key)


def test_alice_disabled_before_tts_cancels_without_synthesis_or_agent() -> None:
    state_store = _FlipOnReadStateStore(flip_at_read=2)
    env = Env(state_store=state_store)
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert env.tts.calls == []
    assert env.agent.play_calls == []
    assert _debug_by_message(env, "Голосовая доставка отменена")[0].details["reason"] == (
        "voice_disabled"
    )


class _DisableAfterSynthesize(FakeSynthesizer):
    def __init__(self, state_store: InMemoryStateStore) -> None:
        super().__init__()
        self._state_store = state_store

    def synthesize(self, text: str) -> bytes:
        wav = super().synthesize(text)
        self._state_store._values["alice_connected"] = False
        return wav


def test_alice_disabled_after_tts_cancels_without_agent_call() -> None:
    state_store = InMemoryStateStore({"watch_home": False, "alice_connected": True})
    tts = _DisableAfterSynthesize(state_store)
    env = Env(state_store=state_store, tts=tts)
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert env.tts.calls == ["Текст"]
    assert env.agent.play_calls == []
    assert _debug_by_message(env, "Голосовая доставка отменена")[0].details["reason"] == (
        "voice_disabled"
    )


class _DisconnectingAgent(FakeAgent):
    def __init__(self, state_store: InMemoryStateStore) -> None:
        super().__init__()
        self._state_store = state_store

    async def play_wav(self, wav: bytes, idempotency_key: str) -> VoiceAgentPlayResult:
        self.play_calls.append((wav, idempotency_key))
        self._state_store._values["alice_connected"] = False
        raise VoiceAgentUnavailableError("playback_cancelled")


def test_play_failure_after_alice_disabled_cancels_instead_of_retry() -> None:
    state_store = InMemoryStateStore({"watch_home": False, "alice_connected": True})
    env = Env(state_store=state_store, agent=_DisconnectingAgent(state_store))
    delivery, _ = env.confirm(message="Текст")
    env.run_cycle()
    stored = env.delivery(delivery.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert stored.attempts == 0
    assert len(env.agent.play_calls) == 1
    assert _debug_by_message(env, "Повтор голосовой доставки") == []
    env.clock.advance(600)
    env.run_cycle()
    assert env.delivery(delivery.id).status == "cancelled"
    assert len(env.agent.play_calls) == 1


def test_multiple_deliveries_processed_and_permanent_failure_does_not_block_other() -> None:
    env = Env(tts=FakeSynthesizer(errors=[TTSConfigurationError("нет модели"), None]))
    first, _ = env.confirm(message="Первый", event_id="evt-1")
    second, _ = env.confirm(message="Второй", event_id="evt-2")
    env.run_cycle()
    statuses = sorted([env.delivery(first.id).status, env.delivery(second.id).status])
    assert statuses == ["failed", "sent"]
    assert len(env.tts.calls) == 2
    assert len(env.agent.play_calls) == 1


def test_database_error_in_cycle_does_not_raise_and_logs_stage() -> None:
    store = InMemoryScenarioStore(clock=FakeClock().dt, failure=DatabaseError("секрет БД"))
    env = Env(store=store)
    env.worker = env.make_worker()
    env.run_cycle()
    entries = _debug_by_message(env, "Сбой хранилища голосовых доставок")
    assert len(entries) == 1
    assert entries[0].level == "warning"
    assert entries[0].details == {
        "stage": "due_deliveries",
        "error_type": "DatabaseError",
    }
    assert "секрет БД" not in json.dumps(entries[0].details, ensure_ascii=False)


def test_no_message_text_or_secrets_in_logs_and_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_message = "секретный текст голосового уведомления"
    secret_token = "voice-agent-secret-token"
    env = Env(
        settings=notifier_settings(voice_agent_token=secret_token),
        agent=FakeAgent([VoiceAgentUnavailableError("секрет агента")]),
    )
    delivery, _ = env.confirm(message=secret_message)
    with caplog.at_level("DEBUG"):
        env.run_cycle()
    assert delivery.id is not None
    assert secret_message not in caplog.text
    assert secret_token not in caplog.text
    assert "секрет агента" not in caplog.text
    dumped = json.dumps([entry.details for entry in env.debug_entries()], ensure_ascii=False)
    assert secret_message not in dumped
    assert secret_token not in dumped
    assert "секрет агента" not in dumped
    assert "message_text" not in dumped


def test_run_forever_stops_and_survives_unexpected_error() -> None:
    env = Env()
    runs = {"count": 0}
    original_run_once = env.worker.run_once

    async def broken_run_once() -> None:
        runs["count"] += 1
        if runs["count"] == 1:
            raise ValueError("неожиданный сбой")
        await original_run_once()

    env.worker.run_once = broken_run_once  # type: ignore[method-assign]

    async def scenario() -> list[float]:
        stop_event = asyncio.Event()
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                stop_event.set()

        await env.worker.run_forever(stop_event=stop_event, sleep=fake_sleep)
        return sleeps

    sleeps = asyncio.run(scenario())
    assert sleeps == [2.0, 2.0, 2.0]
    assert runs["count"] >= 2
    assert any(
        entry.message == "Неожиданная ошибка цикла голосовых уведомлений"
        for entry in env.debug_entries()
    )


# --- Точка входа run() ---


def test_run_disabled_and_without_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = make_settings(voice_notify_enabled=False)
    monkeypatch.setattr(
        voice_notifier.Settings,
        "from_env",
        classmethod(lambda cls, env=None: disabled),
    )
    assert asyncio.run(voice_notifier.run()) == 0

    no_pg = make_settings(voice_notify_enabled=True, postgres_password="")
    monkeypatch.setattr(
        voice_notifier.Settings,
        "from_env",
        classmethod(lambda cls, env=None: no_pg),
    )
    assert asyncio.run(voice_notifier.run()) == 1


def test_run_missing_tts_model_returns_1_and_closes_resources(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    class FakeDatabase:
        instances: list[FakeDatabase] = []

        def __init__(self, settings: Settings) -> None:
            self.closed = False
            FakeDatabase.instances.append(self)

        async def close(self) -> None:
            self.closed = True

    class FakeAgentClient:
        instances: list[FakeAgentClient] = []

        def __init__(self, *args: object, **kwargs: object) -> None:
            self.closed = False
            FakeAgentClient.instances.append(self)

        async def aclose(self) -> None:
            self.closed = True

    settings = make_settings(
        voice_notify_enabled=True,
        postgres_password="pg-secret",
        voice_agent_token="token-123",
        voice_bluetooth_mac="AA:BB:CC:DD:EE:FF",
        voice_tts_model_path=str(tmp_path / "missing.pt"),
    )
    monkeypatch.setattr(
        voice_notifier.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )
    monkeypatch.setattr(voice_notifier, "Database", FakeDatabase)
    monkeypatch.setattr(voice_notifier, "VoiceAgentClient", FakeAgentClient)
    monkeypatch.setattr(
        voice_notifier, "PostgresDebugLogStore", lambda database: InMemoryDebugLogStore()
    )
    assert asyncio.run(voice_notifier.run()) == 1
    assert FakeDatabase.instances[-1].closed is True
    assert FakeAgentClient.instances[-1].closed is True


# --- Сообщения чата (voice_messages) ---


def test_chat_message_success_marks_sent() -> None:
    env = Env()
    message = env.enqueue_chat("Привет из чата")
    env.run_cycle()
    assert env.tts.calls == ["Привет из чата"]
    assert len(env.agent.play_calls) == 1
    wav, key = env.agent.play_calls[0]
    assert wav == env.tts.wav
    assert key == str(message.id)
    stored = env.voice_message(message.id)
    assert stored.status == "sent"
    assert stored.sent_at == env.clock.dt()
    sent = _debug_by_message(env, "Голосовое сообщение воспроизведено")
    assert len(sent) == 1
    assert sent[0].level == "info"
    assert sent[0].details == {
        "voice_message_id": str(message.id),
        "voice_status": "sent",
        "attempts": 1,
        "duration_seconds": 0.1,
        "reason": "played",
    }
    dumped = json.dumps([entry.details for entry in env.debug_entries()], ensure_ascii=False)
    assert "Привет из чата" not in dumped


def test_chat_alice_disconnected_cancels_without_tts_or_agent() -> None:
    env = Env(alice_connected=False)
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert env.tts.calls == []
    assert env.agent.play_calls == []
    cancelled = _debug_by_message(env, "Голосовое сообщение отменено")
    assert len(cancelled) == 1
    assert cancelled[0].details == {
        "voice_message_id": str(message.id),
        "voice_status": "cancelled",
        "reason": "voice_disabled",
    }


def test_chat_alice_disabled_before_tts_cancels_without_synthesis_or_agent() -> None:
    state_store = _FlipOnReadStateStore(flip_at_read=2)
    env = Env(state_store=state_store)
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert env.tts.calls == []
    assert env.agent.play_calls == []


def test_chat_alice_disabled_after_tts_cancels_without_agent_call() -> None:
    state_store = InMemoryStateStore({"watch_home": False, "alice_connected": True})
    tts = _DisableAfterSynthesize(state_store)
    env = Env(state_store=state_store, tts=tts)
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert env.tts.calls == ["Текст"]
    assert env.agent.play_calls == []


def test_chat_play_failure_after_alice_disabled_cancels_instead_of_retry() -> None:
    state_store = InMemoryStateStore({"watch_home": False, "alice_connected": True})
    env = Env(state_store=state_store, agent=_DisconnectingAgent(state_store))
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert stored.attempts == 0
    assert len(env.agent.play_calls) == 1
    assert _debug_by_message(env, "Повтор голосового сообщения") == []
    env.clock.advance(600)
    env.run_cycle()
    assert env.voice_message(message.id).status == "cancelled"
    assert len(env.agent.play_calls) == 1


def test_chat_expiry_after_120_seconds_fails_without_tts_or_agent() -> None:
    env = Env(settings=notifier_settings(voice_chat_max_age_seconds=120.0))
    ok_message = env.enqueue_chat("Успею")
    env.clock.advance(120.0)  # ровно на границе — ещё не устарело
    env.run_cycle()
    assert env.voice_message(ok_message.id).status == "sent"

    env2 = Env(settings=notifier_settings(voice_chat_max_age_seconds=120.0))
    expired = env2.enqueue_chat("Опоздало")
    env2.clock.advance(120.1)
    env2.run_cycle()
    stored = env2.voice_message(expired.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_chat_expired"
    assert stored.attempts == 0
    assert env2.tts.calls == []
    assert env2.agent.play_calls == []
    entries = _debug_by_message(env2, "Голосовое сообщение устарело")
    assert len(entries) == 1
    assert entries[0].details == {
        "voice_message_id": str(expired.id),
        "voice_status": "failed",
        "reason": "voice_chat_expired",
        "attempts": 0,
    }


def test_chat_alice_disconnected_cancels_expired_message_not_failed() -> None:
    env = Env(alice_connected=False)
    message = env.enqueue_chat("Текст")
    env.clock.advance(600.0)
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "cancelled"
    assert stored.last_error == "voice_disabled"
    assert _debug_by_message(env, "Голосовое сообщение устарело") == []


def test_chat_empty_text_fails_without_tts_or_agent() -> None:
    env = Env()
    message = env.enqueue_chat("   \n ")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_empty_text"
    assert stored.attempts == 1
    assert env.tts.calls == []
    assert env.agent.play_calls == []


def test_chat_text_uses_chat_normalization_limit() -> None:
    env = Env(settings=notifier_settings(voice_chat_max_text_length=5))
    env.enqueue_chat("Очень длинный текст")
    env.run_cycle()
    assert env.tts.calls == ["Очень"]
    assert len(env.agent.play_calls) == 1


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (TTSConfigurationError("нет модели"), "tts_configuration_error"),
        (TTSTextError("пусто"), "voice_invalid_text"),
    ],
)
def test_chat_tts_permanent_errors_fail_without_retry(error: Exception, expected_code: str) -> None:
    env = Env(tts=FakeSynthesizer(errors=[error]))
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "failed"
    assert stored.last_error == expected_code
    assert stored.attempts == 1
    assert env.agent.play_calls == []
    env.clock.advance(3600)
    env.run_cycle()
    assert len(env.tts.calls) == 1


def test_chat_tts_transient_error_retries_with_backoff_until_max_attempts() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=2),
        tts=FakeSynthesizer(errors=[TTSError("сбой1"), TTSError("сбой2")]),
    )
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.last_error == "tts_error"
    assert stored.next_attempt_at == env.clock.dt() + timedelta(seconds=5)
    assert len(_debug_by_message(env, "Повтор голосового сообщения")) == 1

    env.clock.advance(4)
    env.run_cycle()
    assert len(env.tts.calls) == 1
    env.clock.advance(1)
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "failed"
    assert stored.attempts == 2
    assert stored.last_error == "tts_error"
    assert len(env.tts.calls) == 2
    assert env.agent.play_calls == []


def test_chat_invalid_wav_fails_without_agent_and_retry() -> None:
    env = Env(tts=FakeSynthesizer(wav=b"not a wav"))
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "failed"
    assert stored.last_error == "voice_invalid_wav"
    assert stored.attempts == 1
    assert env.agent.play_calls == []
    env.clock.advance(3600)
    env.run_cycle()
    assert len(env.tts.calls) == 1


def test_chat_agent_unavailable_retries_to_max_with_same_idempotency_key() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=2),
        agent=FakeAgent([VoiceAgentUnavailableError("x"), VoiceAgentUnavailableError("y")]),
    )
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.last_error == "voice_agent_unavailable"
    assert env.agent.play_calls[0][1] == str(message.id)
    env.clock.advance(5)
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "failed"
    assert stored.attempts == 2
    assert stored.last_error == "voice_agent_unavailable"
    assert [key for _, key in env.agent.play_calls] == [str(message.id), str(message.id)]


def test_chat_duplicate_play_marks_sent() -> None:
    env = Env(
        agent=FakeAgent([VoiceAgentPlayResult(played=True, duplicate=True, duration_seconds=0.4)])
    )
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "sent"
    sent = _debug_by_message(env, "Голосовое сообщение воспроизведено")
    assert sent and sent[0].details["reason"] == "duplicate"
    assert sent[0].details["duration_seconds"] == 0.4


def test_chat_worker_restart_reuses_message_id_and_accepts_duplicate() -> None:
    env = Env(
        settings=notifier_settings(voice_delivery_max_attempts=3),
        agent=FakeAgent(
            [
                VoiceAgentUnavailableError("агент недоступен"),
                VoiceAgentPlayResult(played=True, duplicate=True, duration_seconds=0.2),
            ]
        ),
    )
    message = env.enqueue_chat("Текст")
    env.run_cycle()
    assert env.voice_message(message.id).status == "pending"
    env.clock.advance(5)
    env.worker = env.make_worker()  # имитация рестарта процесса
    env.run_cycle()
    stored = env.voice_message(message.id)
    assert stored.status == "sent"
    assert [key for _, key in env.agent.play_calls] == [str(message.id), str(message.id)]


class _ConcurrencyTrackingAgent(FakeAgent):
    def __init__(self) -> None:
        super().__init__()
        self.active = 0
        self.max_active = 0

    async def play_wav(self, wav: bytes, idempotency_key: str) -> VoiceAgentPlayResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            return await super().play_wav(wav, idempotency_key)
        finally:
            self.active -= 1


def test_chat_and_scenario_interleave_chat_first_without_parallel_play() -> None:
    agent = _ConcurrencyTrackingAgent()
    env = Env(agent=agent)
    env.enqueue_chat("C1")
    env.confirm(message="S1", event_id="evt-s1")
    env.clock.advance(1)
    env.enqueue_chat("C2")
    env.confirm(message="S2", event_id="evt-s2")
    env.clock.advance(1)
    env.enqueue_chat("C3")
    env.run_cycle()
    assert env.tts.calls == ["C1", "S1", "C2", "S2", "C3"]
    assert len(agent.play_calls) == 5
    assert agent.max_active == 1


def test_cycle_limits_chat_5_and_scenarios_10() -> None:
    env = Env()
    for index in range(7):
        env.enqueue_chat(f"Чат {index}")
    for index in range(12):
        env.confirm(message=f"Сценарий {index}", event_id=f"evt-limit-{index}")
    env.run_cycle()
    chat_sent = [m for m in env.voice_messages._messages.values() if m.status == "sent"]
    chat_pending = [m for m in env.voice_messages._messages.values() if m.status == "pending"]
    scenario_sent = [d for d in env.store._deliveries.values() if d.status == "sent"]
    scenario_pending = [d for d in env.store._deliveries.values() if d.status == "pending"]
    assert len(chat_sent) == 5 and len(chat_pending) == 2
    assert len(scenario_sent) == 10 and len(scenario_pending) == 2
    assert len(env.tts.calls) == 15

    env.run_cycle()
    assert all(m.status == "sent" for m in env.voice_messages._messages.values())
    assert all(d.status == "sent" for d in env.store._deliveries.values())
    assert len(env.tts.calls) == 19


def test_scenario_fetch_failure_does_not_block_chat_message() -> None:
    env = Env()
    delivery, _ = env.confirm(message="Сценарий")
    message = env.enqueue_chat("Чат")
    env.store._failure = DatabaseError("секрет БД")
    env.run_cycle()
    assert env.voice_message(message.id).status == "sent"
    assert env.delivery(delivery.id).status == "pending"
    entries = _debug_by_message(env, "Сбой хранилища голосовых доставок")
    assert entries and entries[0].details == {
        "stage": "due_deliveries",
        "error_type": "DatabaseError",
    }
    env.store._failure = None
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"


def test_chat_fetch_failure_does_not_block_scenario_delivery() -> None:
    env = Env()
    delivery, _ = env.confirm(message="Сценарий")
    message = env.enqueue_chat("Чат")
    env.voice_messages._failure = DatabaseError("секрет БД")
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"
    assert env.voice_message(message.id).status == "pending"
    entries = [
        entry
        for entry in _debug_by_message(env, "Сбой хранилища голосовых доставок")
        if entry.details.get("stage") == "due_messages"
    ]
    assert entries and entries[0].details == {
        "stage": "due_messages",
        "error_type": "DatabaseError",
    }
    env.voice_messages._failure = None
    env.run_cycle()
    assert env.voice_message(message.id).status == "sent"


class _FailOnceSentStore(InMemoryVoiceMessageStore):
    def __init__(self) -> None:
        super().__init__()
        self.fail_once = True

    async def mark_message_sent(self, message_id, now):
        if self.fail_once:
            self.fail_once = False
            raise DatabaseError("сбой записи")
        return await super().mark_message_sent(message_id, now)


def test_chat_db_error_stops_only_chat_source_for_cycle() -> None:
    store = _FailOnceSentStore()
    env = Env(voice_messages=store)
    first = env.enqueue_chat("Первый")
    second = env.enqueue_chat("Второй")
    env.run_cycle()
    # Первое сообщение синтезировано/воспроизведено, но mark_sent упал;
    # второе в этом цикле не обрабатывается.
    assert len(env.tts.calls) == 1
    assert len(env.agent.play_calls) == 1
    assert env.voice_message(first.id).status == "pending"
    assert env.voice_message(second.id).status == "pending"
    entries = [
        entry
        for entry in _debug_by_message(env, "Сбой хранилища голосовых доставок")
        if entry.details.get("stage") == "message_one"
    ]
    assert len(entries) == 1
    env.run_cycle()
    assert env.voice_message(first.id).status == "sent"
    assert env.voice_message(second.id).status == "sent"


class _FailOnceScenarioSentStore(InMemoryScenarioStore):
    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.fail_once = True

    async def mark_delivery_sent(self, delivery_id, now, delivered_text=None):
        if self.fail_once:
            self.fail_once = False
            raise DatabaseError("сбой записи")
        return await super().mark_delivery_sent(delivery_id, now, delivered_text)


def test_scenario_db_error_stops_only_scenario_source_for_cycle() -> None:
    clock = FakeClock()
    store = _FailOnceScenarioSentStore(clock=clock.dt)
    env = Env(store=store)
    env.clock = clock  # Env создаёт свой clock; синхронизируем хранилище.
    env.worker = env.make_worker()
    first, _ = env.confirm(message="Первый", event_id="evt-db-1")
    second, _ = env.confirm(message="Второй", event_id="evt-db-2")
    message = env.enqueue_chat("Чат")
    env.run_cycle()
    # Сценарий остановлен после ошибки mark_sent; чат обработан.
    assert env.voice_message(message.id).status == "sent"
    assert env.delivery(first.id).status == "pending"
    assert env.delivery(second.id).status == "pending"
    entries = [
        entry
        for entry in _debug_by_message(env, "Сбой хранилища голосовых доставок")
        if entry.details.get("stage") == "deliver_one"
    ]
    assert len(entries) == 1
    env.run_cycle()
    assert env.delivery(first.id).status == "sent"
    assert env.delivery(second.id).status == "sent"


class _CleanupFailingStore(InMemoryVoiceMessageStore):
    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.cleanup_calls = 0

    async def cleanup(self, retention_days, now=None):
        self.cleanup_calls += 1
        raise DatabaseError("сбой очистки")


def test_cleanup_failure_does_not_stop_deliveries() -> None:
    store = _CleanupFailingStore()
    env = Env(voice_messages=store)
    delivery, _ = env.confirm(message="Сценарий")
    env.run_cycle()
    assert env.delivery(delivery.id).status == "sent"
    entries = [
        entry
        for entry in _debug_by_message(env, "Сбой хранилища голосовых доставок")
        if entry.details.get("stage") == "cleanup_voice_messages"
    ]
    assert len(entries) == 1
    # При постоянной ошибке очистка не повторяется каждый цикл — не чаще раза в 60 с.
    env.clock.advance(2)
    env.run_cycle()
    assert store.cleanup_calls == 1
    env.clock.advance(58)
    env.run_cycle()
    assert store.cleanup_calls == 2


class _CleanupFailOnceThenOkStore(InMemoryVoiceMessageStore):
    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.cleanup_calls = 0
        self.fail_next = True

    async def cleanup(self, retention_days, now=None):
        self.cleanup_calls += 1
        if self.fail_next:
            self.fail_next = False
            raise DatabaseError("сбой очистки")
        return await super().cleanup(retention_days, now)


def test_cleanup_success_updates_last_cleanup_only_after_success() -> None:
    store = _CleanupFailOnceThenOkStore()
    env = Env(voice_messages=store)
    env.run_cycle()
    assert store.cleanup_calls == 1
    assert env.worker._last_cleanup is None
    env.clock.advance(10)
    env.run_cycle()
    assert store.cleanup_calls == 1  # повтор не раньше 60 с
    env.clock.advance(50)
    env.run_cycle()
    assert store.cleanup_calls == 2
    assert env.worker._last_cleanup == env.clock.now  # type: ignore[attr-defined]
    env.clock.advance(3599)
    env.run_cycle()
    assert store.cleanup_calls == 2  # после успеха — снова раз в час
    env.clock.advance(1)
    env.run_cycle()
    assert store.cleanup_calls == 3


def test_cleanup_voice_messages_runs_at_start_and_hourly() -> None:
    env = Env()
    old_time = datetime(2026, 12, 1, tzinfo=UTC)  # старше 30 дней от T0 (2027-01-15)
    stale_terminal = env.enqueue_chat("Просроченное", at=old_time)
    assert asyncio.run(
        env.voice_messages.mark_message_failed(stale_terminal.id, "voice_chat_expired", 1)
    )
    stale_pending = env.enqueue_chat("Просроченное pending", at=old_time)
    env.run_cycle()
    cleanup_entries = _debug_by_message(env, "Очистка старых голосовых сообщений")
    assert len(cleanup_entries) == 1
    assert cleanup_entries[0].details == {"removed": 1, "retention_days": 30}
    assert stale_terminal.id not in env.voice_messages._messages
    # pending не удаляется молча: воркер обработал его как просроченное (failed).
    assert stale_pending.id in env.voice_messages._messages
    assert env.voice_message(stale_pending.id).status == "failed"

    # В пределах часа очистка не повторяется (даже если появилось старое terminal-сообщение).
    stale_terminal2 = env.enqueue_chat("Ещё старое", at=old_time)
    assert asyncio.run(env.voice_messages.mark_message_cancelled(stale_terminal2.id, "old"))
    env.clock.advance(10)
    env.run_cycle()
    assert len(_debug_by_message(env, "Очистка старых голосовых сообщений")) == 1
    assert stale_terminal2.id in env.voice_messages._messages

    # Ещё один старый pending перед следующей очисткой — не должен удалиться молча.
    old_pending2 = env.enqueue_chat("Старое pending 2", at=old_time)
    env.clock.advance(3600)
    env.run_cycle()
    cleanup_entries = _debug_by_message(env, "Очистка старых голосовых сообщений")
    assert len(cleanup_entries) == 2
    # Удалены 2 терминальных (stale_pending после failed в первом цикле + stale_terminal2).
    assert cleanup_entries[1].details == {"removed": 2, "retention_days": 30}
    assert stale_pending.id not in env.voice_messages._messages
    assert stale_terminal2.id not in env.voice_messages._messages
    assert old_pending2.id in env.voice_messages._messages
    assert env.voice_message(old_pending2.id).status == "failed"


def test_chat_no_message_text_or_secrets_in_logs_and_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_message = "секретный текст ответа веб-чата"
    secret_token = "voice-agent-secret-token"
    env = Env(
        settings=notifier_settings(voice_agent_token=secret_token),
        agent=FakeAgent([VoiceAgentUnavailableError("секрет агента")]),
    )
    message = env.enqueue_chat(secret_message)
    with caplog.at_level("DEBUG"):
        env.run_cycle()
    assert secret_message not in caplog.text
    assert secret_token not in caplog.text
    assert "секрет агента" not in caplog.text
    dumped = json.dumps([entry.details for entry in env.debug_entries()], ensure_ascii=False)
    assert secret_message not in dumped
    assert secret_token not in dumped
    assert str(message.id) in dumped  # id допустим, текст — нет


def test_run_creates_postgres_voice_message_store_and_passes_to_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    model_path = tmp_path / "model.pt"
    model_path.write_bytes(b"fake-model")

    class FakeDatabase:
        instances: list[FakeDatabase] = []

        def __init__(self, settings: Settings) -> None:
            self.closed = False
            FakeDatabase.instances.append(self)

        async def close(self) -> None:
            self.closed = True

    class FakeAgentClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    class FakeTTS:
        instances: list[FakeTTS] = []

        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs
            FakeTTS.instances.append(self)

        def check_available(self) -> None:
            return None

    class FakeVoiceMessageStore:
        def __init__(self, database: object) -> None:
            self.database = database

    captured: dict[str, object] = {}

    class FakeWorker:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        async def run_forever(self) -> None:
            captured["ran"] = True

    settings = make_settings(
        voice_notify_enabled=True,
        postgres_password="pg-secret",
        voice_agent_token="token-123",
        voice_bluetooth_mac="AA:BB:CC:DD:EE:FF",
        voice_tts_model_path=str(model_path),
    )
    monkeypatch.setattr(
        voice_notifier.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )
    monkeypatch.setattr(voice_notifier, "Database", FakeDatabase)
    monkeypatch.setattr(voice_notifier, "VoiceAgentClient", FakeAgentClient)
    monkeypatch.setattr(
        voice_notifier, "PostgresDebugLogStore", lambda database: InMemoryDebugLogStore()
    )
    monkeypatch.setattr(voice_notifier, "SileroSynthesizer", FakeTTS)
    monkeypatch.setattr(voice_notifier, "PostgresScenarioStore", lambda database: object())
    monkeypatch.setattr(voice_notifier, "PostgresStateStore", lambda database: object())
    monkeypatch.setattr(voice_notifier, "PostgresVoiceMessageStore", FakeVoiceMessageStore)
    monkeypatch.setattr(voice_notifier, "VoiceScenarioWorker", FakeWorker)

    assert asyncio.run(voice_notifier.run()) == 0
    assert captured["ran"] is True
    # TTS принимает максимум из лимитов сценариев (500) и чата (1000).
    assert FakeTTS.instances[-1].kwargs["max_text_length"] == 1000
    store = captured["voice_messages"]
    assert isinstance(store, FakeVoiceMessageStore)
    assert store.database is FakeDatabase.instances[-1]
    assert FakeDatabase.instances[-1].closed is True
