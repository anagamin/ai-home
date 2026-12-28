"""Тесты хранилища сценариев камер (InMemoryScenarioStore, без БД/сети)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from scenario_store_contract import (
    CONTRACT_CHECKS,
    ContractClock,
    check_delivery_notification_events,
)

from ai_house.db import DatabaseError, DatabaseUnavailableError
from ai_house.notification_events import InMemoryNotificationEventStore
from ai_house.scenarios import (
    InMemoryScenarioStore,
    ScenarioDraft,
    validate_template_placeholders,
)

T0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def draft(**overrides: object) -> ScenarioDraft:
    values: dict[str, object] = {
        "name": "Человек в зале",
        "camera": "living_room",
        "zone": "indoor",
        "labels": ("person",),
        "dwell_seconds": 10.0,
        "cooldown_seconds": 60.0,
    }
    values.update(overrides)
    return ScenarioDraft(**values)  # type: ignore[arg-type]


def run(coro):
    return asyncio.run(coro)


def store(clock: Clock | None = None) -> tuple[InMemoryScenarioStore, Clock]:
    clk = clock or Clock()
    return InMemoryScenarioStore(clock=clk), clk


def test_validate_template_placeholders() -> None:
    validate_template_placeholders("{name} {camera} {zone} {label} {time} {confidence:.2f}")
    with pytest.raises(ValueError, match="неизвестный плейсхолдер"):
        validate_template_placeholders("{name} {secret}")
    with pytest.raises(ValueError, match="неизвестный плейсхолдер"):
        validate_template_placeholders("{}")
    with pytest.raises(ValueError, match="синтаксис"):
        validate_template_placeholders("{name")


def test_scenario_crud_and_config_version() -> None:
    s, clk = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft())
        assert created.config_version == 1
        assert created.last_triggered_at is None
        assert created.created_at == T0
        assert await s.get_scenario(created.id) == created

        clk.advance(1)
        updated = await s.update_scenario(
            created.id, draft(name="Новое имя", enabled=False, labels=("person", "cat"))
        )
        assert updated is not None
        assert updated.config_version == 2
        assert updated.name == "Новое имя"
        assert updated.enabled is False
        assert updated.labels == ("person", "cat")
        assert updated.updated_at == T0 + timedelta(seconds=1)
        assert await s.list_enabled_scenarios() == []
        assert [x.id for x in await s.list_scenarios()] == [created.id]

        assert await s.delete_scenario(created.id) is True
        assert await s.delete_scenario(created.id) is False
        assert await s.get_scenario(created.id) is None
        assert await s.list_scenarios() == []

    run(scenario())


def test_delete_scenario_cascades_incidents_and_deliveries() -> None:
    s, _ = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft(vision_prompt=None))
        incident = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", (1, 1, 5, 5), T0, 10.0
        )
        assert incident is not None
        confirmed = await s.mark_confirmed_with_deliveries(incident.id, "текст", [111, 222], T0)
        assert confirmed is not None
        assert len(await s.due_deliveries(T0)) == 2

        assert await s.delete_scenario(created.id) is True
        assert await s.get_incident(incident.id) is None
        assert await s.due_deliveries(T0) == []

    run(scenario())


def test_scenario_actions_and_voice_deliveries_in_memory() -> None:
    s, _ = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft(actions=("telegram", "voice")))
        assert created.actions == ("telegram", "voice")
        inc = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc is not None
        confirmed = await s.mark_confirmed_with_deliveries(inc.id, "Текст", [111, 222], T0)
        assert confirmed is not None and confirmed.status == "confirmed"
        deliveries = list(s._deliveries.values())
        assert sorted((d.channel, d.chat_id) for d in deliveries) == [
            ("telegram", 111),
            ("telegram", 222),
            ("voice", None),
        ]
        voice = next(d for d in deliveries if d.channel == "voice")
        assert voice.id in s._deliveries
        assert await s.due_deliveries(T0, channel="voice") == [voice]
        assert len(await s.due_deliveries(T0, channel="telegram")) == 2
        assert await s.mark_delivery_sent(voice.id, T0) is True
        assert await s.mark_delivery_sent(voice.id, T0) is False
        assert await s.due_deliveries(T0, channel="voice") == []

        # Голос без Telegram: telegram-строки не создаются.
        voice_only = await s.create_scenario(draft(name="Голос", actions=("voice",)))
        inc2 = await s.observe_candidate(
            voice_only.id, 1, "evt-2", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc2 is not None
        await s.mark_confirmed_with_deliveries(inc2.id, "Голос", [111], T0)
        second = [d for d in await s.due_deliveries(T0) if d.incident_id == inc2.id]
        assert [(d.channel, d.chat_id) for d in second] == [("voice", None)]

        # Отмена voice-доставки (alice_connected=false): только из pending.
        second_voice = second[0]
        assert await s.mark_delivery_cancelled(second_voice.id, "voice_disabled") is True
        assert s._deliveries[second_voice.id].status == "cancelled"
        assert s._deliveries[second_voice.id].last_error == "voice_disabled"
        assert await s.mark_delivery_cancelled(second_voice.id, "again") is False
        assert await s.mark_delivery_sent(second_voice.id, T0) is False
        assert await s.mark_delivery_failed(second_voice.id, "x", 1) is False
        assert await s.due_deliveries(T0, channel="voice") == []

    run(scenario())


def test_observe_candidate_gap_reset_and_terminal_not_reopened() -> None:
    s, clk = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft())
        first = await s.observe_candidate(
            created.id,
            1,
            "evt-1",
            "living_room",
            "indoor",
            "person",
            (10.0, 10.0, 20.0, 20.0),
            T0,
            10.0,
        )
        assert first is not None
        assert first.status == "dwelling"
        assert first.first_seen_at == T0
        assert first.last_seen_at == T0
        assert first.snapshot_box == (10.0, 10.0, 20.0, 20.0)

        clk.advance(5)
        observed = await s.observe_candidate(
            created.id,
            1,
            "evt-1",
            "living_room",
            "indoor",
            "person",
            (11.0, 11.0, 21.0, 21.0),
            clk.now,
            10.0,
        )
        assert observed is not None
        assert observed.first_seen_at == T0  # пауза 5 с <= gap 10 — dwell не сброшен
        assert observed.last_seen_at == clk.now
        assert observed.snapshot_box == (11.0, 11.0, 21.0, 21.0)

        clk.advance(11)  # пауза 11 с > gap 10 — сброс на now
        reset = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, clk.now, 10.0
        )
        assert reset is not None
        assert reset.first_seen_at == clk.now
        assert reset.snapshot_box == (11.0, 11.0, 21.0, 21.0)

        reached = await s.reach_dwell(reset.id, clk.now)
        assert reached is not None and reached.dwell_reached_at == clk.now
        confirmed = await s.mark_confirmed_with_deliveries(reset.id, "Сообщение", [111], clk.now)
        assert confirmed is not None and confirmed.status == "confirmed"
        # терминальный статус не переоткрывается повторным наблюдением
        again = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, clk.now, 10.0
        )
        assert again is not None
        assert again.status == "confirmed"
        assert again.message_text == "Сообщение"

    run(scenario())


def test_observe_rejects_disabled_or_old_version_scenario() -> None:
    s, _ = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft())
        await s.update_scenario(created.id, draft(name="v2"))
        assert (
            await s.observe_candidate(
                created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
            )
            is None
        )
        await s.update_scenario(created.id, draft(enabled=False))
        assert (
            await s.observe_candidate(
                created.id, 3, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
            )
            is None
        )

    run(scenario())


def test_reach_dwell_cooldown_and_suppressed() -> None:
    s, clk = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft(cooldown_seconds=50.0))
        inc1 = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        inc2 = await s.observe_candidate(
            created.id, 1, "evt-2", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc1 is not None and inc2 is not None

        clk.advance(10)
        # reach_dwell только фиксирует dwell и не занимает cooldown (M2)
        reached = await s.reach_dwell(inc1.id, clk.now)
        assert reached is not None
        assert reached.status == "dwelling"
        assert reached.dwell_reached_at == clk.now
        stored = await s.get_scenario(created.id)
        assert stored is not None and stored.last_triggered_at is None

        confirmed = await s.mark_confirmed_with_deliveries(inc1.id, "Текст", [111], clk.now)
        assert confirmed is not None and confirmed.status == "confirmed"
        stored = await s.get_scenario(created.id)
        assert stored is not None and stored.last_triggered_at == clk.now

        clk.advance(10)  # прошло 10 с из 50 — cooldown активен
        reached2 = await s.reach_dwell(inc2.id, clk.now)
        assert reached2 is not None
        assert reached2.status == "dwelling"
        assert reached2.dwell_reached_at == clk.now
        suppressed = await s.mark_confirmed_with_deliveries(inc2.id, "Второй", [111], clk.now)
        assert suppressed is not None
        assert suppressed.status == "suppressed"
        assert suppressed.error == "кулдаун активен"
        stored = await s.get_scenario(created.id)
        assert stored is not None and stored.last_triggered_at == T0 + timedelta(seconds=10)

        inc3 = await s.observe_candidate(
            created.id, 1, "evt-3", "living_room", "indoor", "person", None, clk.now, 10.0
        )
        assert inc3 is not None
        clk.advance(40)  # с последнего подтверждения прошло 50 с — cooldown истёк
        reached3 = await s.reach_dwell(inc3.id, clk.now)
        assert reached3 is not None
        assert reached3.status == "dwelling"
        confirmed3 = await s.mark_confirmed_with_deliveries(inc3.id, "Третий", [111], clk.now)
        assert confirmed3 is not None and confirmed3.status == "confirmed"
        stored = await s.get_scenario(created.id)
        assert stored is not None and stored.last_triggered_at == clk.now

    run(scenario())


def test_reach_dwell_does_not_consume_cooldown_on_rejected() -> None:
    s, clk = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft(cooldown_seconds=50.0))
        inc1 = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc1 is not None
        await s.reach_dwell(inc1.id, T0)
        await s.finish_incident(inc1.id, "rejected", T0, vision_match=False)
        stored = await s.get_scenario(created.id)
        assert stored is not None and stored.last_triggered_at is None

        inc2 = await s.observe_candidate(
            created.id, 1, "evt-2", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc2 is not None
        await s.reach_dwell(inc2.id, T0)
        confirmed = await s.mark_confirmed_with_deliveries(inc2.id, "Текст", [111], T0)
        assert confirmed is not None and confirmed.status == "confirmed"

    run(scenario())


def test_reach_dwell_cancels_on_version_mismatch() -> None:
    s, _ = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft())
        inc = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc is not None
        await s.update_scenario(created.id, draft(name="v2"))
        cancelled = await s.reach_dwell(inc.id, T0)
        assert cancelled is not None
        assert cancelled.status == "cancelled"
        assert cancelled.dwell_reached_at is None

    run(scenario())


def test_vision_attempt_claim_and_hourly_budget() -> None:
    s, clk = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft(vision_prompt="Проверь"))
        inc1 = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        inc2 = await s.observe_candidate(
            created.id, 1, "evt-2", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc1 is not None and inc2 is not None
        await s.reach_dwell(inc1.id, T0)
        await s.reach_dwell(inc2.id, T0)
        p1 = await s.set_vision_pending(inc1.id, T0)
        p2 = await s.set_vision_pending(inc2.id, T0)
        assert p1 is not None and p1.status == "vision_pending"
        assert p2 is not None and p2.status == "vision_pending"

        assert await s.claim_vision_attempt(inc1.id, T0, T0 - timedelta(hours=1), 1) is True
        # та же попытка повторно не резервируется
        assert await s.claim_vision_attempt(inc1.id, T0, T0 - timedelta(hours=1), 5) is False
        # бюджет 1/час исчерпан
        assert await s.claim_vision_attempt(inc2.id, T0, T0 - timedelta(hours=1), 1) is False
        assert await s.count_vision_attempts_since(T0 - timedelta(hours=1)) == 1
        # скользящее окно: через час попытка вне окна
        assert await s.count_vision_attempts_since(T0 + timedelta(hours=1)) == 0
        clk.advance(3601)
        assert (
            await s.claim_vision_attempt(inc2.id, clk.now, clk.now - timedelta(hours=1), 1) is True
        )
        stored = await s.get_incident(inc1.id)
        assert stored is not None and stored.vision_attempted_at == T0

    run(scenario())


def test_confirmed_deliveries_and_retry_lifecycle() -> None:
    s, clk = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft())
        inc = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc is not None
        confirmed = await s.mark_confirmed_with_deliveries(inc.id, "Текст", [222, 111, 222], T0)
        assert confirmed is not None and confirmed.status == "confirmed"
        # повторное подтверждение терминального инцидента не меняет и не дублирует
        assert await s.mark_confirmed_with_deliveries(inc.id, "Другой", [111], T0) is None

        due = await s.due_deliveries(T0, channel="telegram")
        assert [(d.chat_id, d.status, d.attempts) for d in due] == [
            (111, "pending", 0),
            (222, "pending", 0),
        ]
        assert due[0].message_text == "Текст"
        assert due[0].event_id == "evt-1"
        assert all(d.channel == "telegram" and d.id is not None for d in due)
        assert await s.due_deliveries(T0, channel="voice") == []
        first, second = due

        assert await s.mark_delivery_sent(first.id, T0) is True
        assert await s.mark_delivery_sent(first.id, T0) is False
        assert await s.mark_delivery_failed(first.id, "ошибка", 1) is False
        assert await s.mark_delivery_retry(first.id, 1, T0, "ошибка") is False

        assert await s.mark_delivery_retry(second.id, 1, T0 + timedelta(seconds=5), "сбой")
        assert await s.due_deliveries(T0) == []
        due_later = await s.due_deliveries(T0 + timedelta(seconds=5))
        assert len(due_later) == 1 and due_later[0].attempts == 1
        assert await s.mark_delivery_failed(second.id, "сбой", 2) is True
        assert await s.due_deliveries(T0 + timedelta(seconds=100)) == []
        detail = s._deliveries[second.id]
        assert detail.status == "failed" and detail.last_error == "сбой"

    run(scenario())


def test_finish_incident_terminal_once_and_vision_fields() -> None:
    s, _ = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft(vision_prompt="Проверь"))
        inc = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc is not None
        await s.reach_dwell(inc.id, T0)
        await s.set_vision_pending(inc.id, T0)
        rejected = await s.finish_incident(
            inc.id,
            "rejected",
            T0,
            vision_match=False,
            vision_confidence=0.95,
            vision_reason="не тот объект",
        )
        assert rejected is not None
        assert rejected.status == "rejected"
        assert rejected.vision_match is False
        assert rejected.vision_confidence == 0.95
        assert rejected.vision_reason == "не тот объект"
        # повторный finish терминального статуса — None, статус не меняется
        assert await s.finish_incident(inc.id, "unknown", T0, error="поздно") is None
        stored = await s.get_incident(inc.id)
        assert stored is not None and stored.status == "rejected"

    run(scenario())


def test_cleanup_old_incidents_and_deliveries() -> None:
    s, clk = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft())
        inc = await s.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc is not None
        await s.mark_confirmed_with_deliveries(inc.id, "Текст", [111], T0)
        clk.advance(31 * 24 * 3600)
        assert await s.cleanup(30) == 1
        assert await s.get_incident(inc.id) is None
        assert await s.due_deliveries(clk.now) == []
        assert await s.cleanup(30) == 0

    run(scenario())


def test_list_active_incidents_is_limited() -> None:
    s, _ = store()

    async def scenario() -> None:
        created = await s.create_scenario(draft())
        for index in range(105):
            incident = await s.observe_candidate(
                created.id,
                1,
                f"evt-{index}",
                "living_room",
                "indoor",
                "person",
                None,
                T0,
                10.0,
            )
            assert incident is not None
        active = await s.list_active_incidents()
        assert len(active) == 100

    run(scenario())


def test_store_failure_raises_database_error() -> None:
    s = InMemoryScenarioStore(failure=DatabaseUnavailableError("нет БД"))

    async def scenario() -> None:
        with pytest.raises(DatabaseUnavailableError):
            await s.list_scenarios()
        with pytest.raises(DatabaseUnavailableError):
            await s.create_scenario(draft())
        with pytest.raises(DatabaseUnavailableError):
            await s.due_deliveries(T0)
        with pytest.raises(DatabaseUnavailableError):
            await s.cleanup(30)

    run(scenario())


@pytest.mark.parametrize(
    ("name", "check"),
    CONTRACT_CHECKS,
    ids=[item[0] for item in CONTRACT_CHECKS],
)
def test_inmemory_store_contract(name: str, check) -> None:
    async def scenario() -> None:
        clock = ContractClock()
        store = InMemoryScenarioStore(clock=clock)
        await check(store, clock)

    run(scenario())


def test_inmemory_delivery_notification_events_contract() -> None:
    async def scenario() -> None:
        clock = ContractClock()
        events = InMemoryNotificationEventStore(clock=clock)
        store = InMemoryScenarioStore(clock=clock, notification_events=events)
        await check_delivery_notification_events(store, events, clock)

    run(scenario())


def test_mark_delivery_sent_event_failure_keeps_pending() -> None:
    async def scenario() -> None:
        event_error = DatabaseError("секрет БД")
        events = InMemoryNotificationEventStore()
        events._failure = event_error
        store = InMemoryScenarioStore(clock=Clock(), notification_events=events)
        created = await store.create_scenario(draft(actions=("telegram",)))
        inc = await store.observe_candidate(
            created.id, 1, "evt-1", "living_room", "indoor", "person", None, T0, 10.0
        )
        assert inc is not None
        await store.mark_confirmed_with_deliveries(inc.id, "Текст", [111], T0)
        delivery = (await store.due_deliveries(T0))[0]
        with pytest.raises(DatabaseError):
            await store.mark_delivery_sent(delivery.id, T0 + timedelta(seconds=1))
        assert store._deliveries[delivery.id].status == "pending"
        assert store._deliveries[delivery.id].sent_at is None
        # Повтор после восстановления ленты — успешен, событие появляется.
        events._failure = None
        assert await events.list_recent(T0 + timedelta(seconds=1), 1, 10) == []
        assert await store.mark_delivery_sent(
            delivery.id, T0 + timedelta(seconds=2), delivered_text="Подпись"
        )
        stored = await events.list_recent(T0 + timedelta(seconds=2), 1, 10)
        assert len(stored) == 1
        assert stored[0].text == "Подпись"

    run(scenario())
