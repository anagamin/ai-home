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
    ) -> None:
        self.clock = FakeClock()
        self.settings = settings or notifier_settings()
        self.store = store or InMemoryScenarioStore(clock=self.clock.dt)
        self.tts = tts or FakeSynthesizer()
        self.agent = agent or FakeAgent()
        if state_store is None:
            state_store = InMemoryStateStore(
                {"watch_home": False, "alice_connected": alice_connected},
                clock=self.clock.dt,
            )
        self.state_store = state_store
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
            clock=self.clock,
            debug_log=self.debug_log,
        )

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
