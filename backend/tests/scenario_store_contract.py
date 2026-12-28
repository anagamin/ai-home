"""Контрактные проверки ScenarioStore: одинаково для InMemory и PostgreSQL.

Запускаются из test_scenarios.py (InMemory, всегда) и
test_scenarios_postgres.py (PostgresScenarioStore, marker postgres при
заданном TEST_POSTGRES_DSN и БД с суффиксом _test).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from ai_house.notification_events import NotificationEventStore
from ai_house.scenarios import (
    ScenarioDelivery,
    ScenarioDraft,
    ScenarioIncident,
    ScenarioStore,
)

BASE = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)


@dataclass
class ContractClock:
    now: datetime = BASE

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


async def check_crud(store: ScenarioStore, clock: ContractClock) -> None:
    created = await store.create_scenario(draft())
    assert created.config_version == 1
    assert created.last_triggered_at is None
    assert created.created_at.tzinfo is not None
    assert await store.get_scenario(created.id) == created

    clock.advance(1)
    updated = await store.update_scenario(
        created.id, draft(name="Новое имя", enabled=False, labels=("person", "cat"))
    )
    assert updated is not None
    assert updated.config_version == 2
    assert updated.name == "Новое имя"
    assert updated.enabled is False
    assert updated.labels == ("person", "cat")
    assert updated.updated_at.tzinfo is not None
    assert await store.list_enabled_scenarios() == []
    assert [item.id for item in await store.list_scenarios()] == [created.id]

    assert await store.delete_scenario(created.id) is True
    assert await store.delete_scenario(created.id) is False
    assert await store.get_scenario(created.id) is None
    assert await store.list_scenarios() == []


async def check_observe_dwell_and_freeze(store: ScenarioStore, clock: ContractClock) -> None:
    created = await store.create_scenario(draft(cooldown_seconds=0.0))
    first = await store.observe_candidate(
        created.id,
        1,
        "evt-1",
        "living_room",
        "indoor",
        "person",
        (0.4, 0.3, 0.6, 0.7),
        BASE,
        10.0,
    )
    assert first is not None and first.status == "dwelling"
    assert first.first_seen_at == BASE
    assert first.last_seen_at == BASE
    assert first.snapshot_box == (0.4, 0.3, 0.6, 0.7)
    assert first.has_snapshot is True

    clock.advance(5)
    second_box = (0.1, 0.1, 0.2, 0.2)
    observed = await store.observe_candidate(
        created.id, 1, "evt-1", "living_room", "indoor", "person", second_box, clock.now, 10.0
    )
    assert observed is not None
    assert observed.first_seen_at == BASE
    assert observed.last_seen_at == clock.now
    assert observed.snapshot_box == second_box

    clock.advance(1)  # BASE+6
    reached_at = clock.now
    reached = await store.reach_dwell(observed.id, reached_at)
    assert reached is not None
    assert reached.status == "dwelling"
    assert reached.dwell_reached_at == reached_at
    # cooldown/last_triggered_at фиксируются только при подтверждении
    stored = await store.get_scenario(created.id)
    assert stored is not None and stored.last_triggered_at is None
    # повторный reach_dwell идемпотентен
    again_reached = await store.reach_dwell(observed.id, reached_at + timedelta(seconds=5))
    assert again_reached is not None
    assert again_reached.dwell_reached_at == reached_at

    # После dwell bbox заморожен и не меняется новыми наблюдениями (m1)
    clock.advance(1)
    frozen = await store.observe_candidate(
        created.id,
        1,
        "evt-1",
        "living_room",
        "indoor",
        "person",
        (0.3, 0.3, 0.4, 0.4),
        clock.now,
        10.0,
    )
    assert frozen is not None
    assert frozen.snapshot_box == second_box
    assert frozen.last_seen_at == clock.now

    # Разрыв > gap до dwell сбрасывает first_seen_at
    inc2 = await store.observe_candidate(
        created.id,
        1,
        "evt-2",
        "living_room",
        "indoor",
        "person",
        second_box,
        BASE,
        10.0,
    )
    assert inc2 is not None
    reset = await store.observe_candidate(
        created.id,
        1,
        "evt-2",
        "living_room",
        "indoor",
        "person",
        second_box,
        BASE + timedelta(seconds=11),
        10.0,
    )
    assert reset is not None
    assert reset.first_seen_at == BASE + timedelta(seconds=11)

    # Конкурентное наблюдение одного события не создаёт дубль
    race_results = await asyncio.gather(
        store.observe_candidate(
            created.id, 1, "evt-race", "living_room", "indoor", "person", second_box, BASE, 10.0
        ),
        store.observe_candidate(
            created.id, 1, "evt-race", "living_room", "indoor", "person", second_box, BASE, 10.0
        ),
    )
    assert all(result is not None for result in race_results)
    assert race_results[0].id == race_results[1].id  # type: ignore[union-attr]
    assert (await store.get_incident_by_event(created.id, "evt-race")).id == race_results[0].id  # type: ignore[union-attr]


async def check_cooldown_confirm_suppressed(store: ScenarioStore, clock: ContractClock) -> None:
    created = await store.create_scenario(draft(cooldown_seconds=50.0))
    inc1 = await store.observe_candidate(
        created.id, 1, "evt-1", "living_room", "indoor", "person", None, BASE, 10.0
    )
    inc2 = await store.observe_candidate(
        created.id, 1, "evt-2", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc1 is not None and inc2 is not None
    clock.advance(10)
    assert await store.reach_dwell(inc1.id, clock.now) is not None
    assert await store.reach_dwell(inc2.id, clock.now) is not None

    confirmed = await store.mark_confirmed_with_deliveries(inc1.id, "Текст", [111, 222], clock.now)
    assert confirmed is not None and confirmed.status == "confirmed"
    stored = await store.get_scenario(created.id)
    assert stored is not None and stored.last_triggered_at == clock.now

    clock.advance(10)
    suppressed = await store.mark_confirmed_with_deliveries(
        inc2.id, "Второй", [111, 222], clock.now
    )
    assert suppressed is not None
    assert suppressed.status == "suppressed"
    assert suppressed.error == "кулдаун активен"
    assert suppressed.dwell_reached_at == BASE + timedelta(seconds=10)
    stored = await store.get_scenario(created.id)
    assert stored is not None and stored.last_triggered_at == BASE + timedelta(seconds=10)
    due = await store.due_deliveries(BASE + timedelta(seconds=20), channel="telegram")
    assert [(d.incident_id, d.chat_id) for d in due] == [(inc1.id, 111), (inc1.id, 222)]
    assert await store.due_deliveries(BASE + timedelta(seconds=20), channel="voice") == []

    # rejected/unknown не занимают cooldown: второй сценарий
    other = await store.create_scenario(draft(name="Другой", cooldown_seconds=100.0))
    inc3 = await store.observe_candidate(
        other.id, 1, "evt-3", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc3 is not None
    await store.reach_dwell(inc3.id, BASE)
    rejected = await store.finish_incident(inc3.id, "rejected", BASE, vision_match=False)
    assert rejected is not None and rejected.status == "rejected"
    stored_other = await store.get_scenario(other.id)
    assert stored_other is not None and stored_other.last_triggered_at is None
    inc4 = await store.observe_candidate(
        other.id, 1, "evt-4", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc4 is not None
    await store.reach_dwell(inc4.id, BASE)
    confirmed_after_reject = await store.mark_confirmed_with_deliveries(
        inc4.id, "Ок", [111], BASE + timedelta(seconds=1)
    )
    assert confirmed_after_reject is not None
    assert confirmed_after_reject.status == "confirmed"
    stored_other = await store.get_scenario(other.id)
    assert stored_other is not None
    assert stored_other.last_triggered_at == BASE + timedelta(seconds=1)


async def check_deliveries_lifecycle(store: ScenarioStore, clock: ContractClock) -> None:
    created = await store.create_scenario(draft(cooldown_seconds=0.0))
    inc = await store.observe_candidate(
        created.id, 1, "evt-1", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc is not None
    confirmed = await store.mark_confirmed_with_deliveries(inc.id, "Текст", [222, 111, 222], BASE)
    assert confirmed is not None and confirmed.status == "confirmed"
    assert await store.mark_confirmed_with_deliveries(inc.id, "Повтор", [111], BASE) is None
    due = await store.due_deliveries(BASE, channel="telegram")
    assert [(d.chat_id, d.status, d.attempts) for d in due] == [
        (111, "pending", 0),
        (222, "pending", 0),
    ]
    assert all(d.channel == "telegram" and d.chat_id is not None for d in due)
    assert len({d.id for d in due}) == 2
    assert due[0].message_text == "Текст"
    assert await store.due_deliveries(BASE, channel="voice") == []
    first, second = due

    assert await store.mark_delivery_sent(first.id, BASE) is True
    assert await store.mark_delivery_sent(first.id, BASE) is False
    assert await store.mark_delivery_failed(first.id, "ошибка", 1) is False
    assert await store.mark_delivery_retry(first.id, 1, BASE, "ошибка") is False

    assert await store.mark_delivery_retry(second.id, 1, BASE + timedelta(seconds=5), "сбой")
    assert await store.due_deliveries(BASE) == []
    due_later = await store.due_deliveries(BASE + timedelta(seconds=5))
    assert len(due_later) == 1 and due_later[0].id == second.id
    assert due_later[0].attempts == 1
    assert await store.mark_delivery_failed(second.id, "сбой", 2) is True
    assert await store.mark_delivery_sent(second.id, BASE) is False
    assert await store.due_deliveries(BASE + timedelta(seconds=100)) == []


async def check_actions_and_voice_deliveries(store: ScenarioStore, clock: ContractClock) -> None:
    # actions по умолчанию — только telegram; для обоих каналов создаются
    # telegram-строки по chat_id и одна voice-строка с chat_id=NULL.
    created = await store.create_scenario(
        draft(name="Оба канала", actions=("telegram", "voice"), cooldown_seconds=0.0)
    )
    assert created.actions == ("telegram", "voice")
    inc = await store.observe_candidate(
        created.id, 1, "evt-voice-1", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc is not None
    await store.reach_dwell(inc.id, BASE)
    confirmed = await store.mark_confirmed_with_deliveries(inc.id, "Текст", [111, 222, 222], BASE)
    assert confirmed is not None and confirmed.status == "confirmed"
    all_due = [d for d in await store.due_deliveries(BASE) if d.incident_id == inc.id]
    assert sorted((d.channel, d.chat_id) for d in all_due) == [
        ("telegram", 111),
        ("telegram", 222),
        ("voice", None),
    ]
    assert len({d.id for d in all_due}) == 3
    voice = next(d for d in all_due if d.channel == "voice")
    assert voice.chat_id is None
    assert voice.message_text == "Текст"
    assert voice.event_id == "evt-voice-1"
    assert all(
        d.channel == "telegram" for d in await store.due_deliveries(BASE, channel="telegram")
    )
    voice_due = await store.due_deliveries(BASE, channel="voice")
    assert [d.id for d in voice_due if d.incident_id == inc.id] == [voice.id]

    # Статусы voice-доставки меняются по id; терминальные не перезаписываются.
    retry_at = BASE + timedelta(seconds=5)
    assert await store.mark_delivery_retry(voice.id, 1, retry_at, "сбой") is True
    assert await store.due_deliveries(BASE, channel="voice") == []
    later_voice = await store.due_deliveries(retry_at, channel="voice")
    assert len(later_voice) == 1 and later_voice[0].id == voice.id
    assert later_voice[0].attempts == 1 and later_voice[0].last_error == "сбой"
    assert await store.mark_delivery_sent(voice.id, retry_at) is True
    assert await store.mark_delivery_sent(voice.id, retry_at) is False
    assert await store.mark_delivery_failed(voice.id, "поздно", 2) is False
    assert await store.mark_delivery_retry(voice.id, 2, retry_at, "поздно") is False

    # Только voice: telegram-строки не создаются даже при переданных chat_ids.
    voice_only = await store.create_scenario(
        draft(name="Только голос", actions=("voice",), cooldown_seconds=0.0)
    )
    assert voice_only.actions == ("voice",)
    inc_v = await store.observe_candidate(
        voice_only.id, 1, "evt-voice-2", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc_v is not None
    await store.reach_dwell(inc_v.id, BASE)
    confirmed_v = await store.mark_confirmed_with_deliveries(inc_v.id, "Голос", [111], BASE)
    assert confirmed_v is not None and confirmed_v.status == "confirmed"
    due_v = [d for d in await store.due_deliveries(BASE) if d.incident_id == inc_v.id]
    assert [(d.channel, d.chat_id) for d in due_v] == [("voice", None)]

    # Отмена voice-доставки (alice_connected=false): только из pending.
    voice_v = due_v[0]
    assert await store.mark_delivery_cancelled(voice_v.id, "voice_disabled") is True
    assert await store.mark_delivery_cancelled(voice_v.id, "again") is False
    assert await store.mark_delivery_sent(voice_v.id, BASE) is False
    assert await store.mark_delivery_failed(voice_v.id, "x", 1) is False
    assert await store.mark_delivery_retry(voice_v.id, 1, BASE, "x") is False
    assert await store.due_deliveries(BASE, channel="voice") == []

    # Обновление сценария меняет сохранённые каналы для следующих инцидентов.
    updated = await store.update_scenario(
        voice_only.id,
        draft(name="Только голос", actions=("telegram",), cooldown_seconds=0.0),
    )
    assert updated is not None
    assert updated.actions == ("telegram",)
    assert updated.config_version == 2
    inc_v2 = await store.observe_candidate(
        voice_only.id, 2, "evt-voice-3", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc_v2 is not None
    await store.reach_dwell(inc_v2.id, BASE)
    confirmed_v2 = await store.mark_confirmed_with_deliveries(inc_v2.id, "Телеграм", [111], BASE)
    assert confirmed_v2 is not None and confirmed_v2.status == "confirmed"
    due_v2 = [d for d in await store.due_deliveries(BASE) if d.incident_id == inc_v2.id]
    assert [(d.channel, d.chat_id) for d in due_v2] == [("telegram", 111)]


async def check_vision_budget(store: ScenarioStore, clock: ContractClock) -> None:
    created = await store.create_scenario(draft(vision_prompt="Проверь", cooldown_seconds=0.0))
    inc1 = await store.observe_candidate(
        created.id, 1, "evt-1", "living_room", "indoor", "person", None, BASE, 10.0
    )
    inc2 = await store.observe_candidate(
        created.id, 1, "evt-2", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc1 is not None and inc2 is not None
    await store.reach_dwell(inc1.id, BASE)
    await store.reach_dwell(inc2.id, BASE)
    p1 = await store.set_vision_pending(inc1.id, BASE)
    p2 = await store.set_vision_pending(inc2.id, BASE)
    assert p1 is not None and p1.status == "vision_pending"
    assert p2 is not None and p2.status == "vision_pending"

    assert await store.claim_vision_attempt(inc1.id, BASE, BASE - timedelta(hours=1), 1) is True
    assert await store.claim_vision_attempt(inc1.id, BASE, BASE - timedelta(hours=1), 5) is False
    assert await store.claim_vision_attempt(inc2.id, BASE, BASE - timedelta(hours=1), 1) is False
    assert await store.count_vision_attempts_since(BASE - timedelta(hours=1)) == 1
    assert await store.count_vision_attempts_since(BASE + timedelta(hours=1)) == 0
    clock.advance(3601)
    assert (
        await store.claim_vision_attempt(inc2.id, clock.now, clock.now - timedelta(hours=1), 1)
        is True
    )
    stored = await store.get_incident(inc1.id)
    assert stored is not None and stored.vision_attempted_at == BASE


async def check_cleanup(store: ScenarioStore, clock: ContractClock) -> None:
    created = await store.create_scenario(draft(cooldown_seconds=0.0))
    inc = await store.observe_candidate(
        created.id, 1, "evt-1", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc is not None
    await store.mark_confirmed_with_deliveries(inc.id, "Текст", [111], BASE)
    now = max(datetime.now(tz=UTC), BASE) + timedelta(days=31)
    assert await store.cleanup(30, now=now) == 1
    assert await store.get_incident(inc.id) is None
    assert await store.due_deliveries(now) == []
    assert await store.cleanup(30, now=now) == 0


async def check_concurrent_confirmation(store: ScenarioStore, clock: ContractClock) -> None:
    created = await store.create_scenario(draft(cooldown_seconds=60.0))
    inc1 = await store.observe_candidate(
        created.id, 1, "evt-1", "living_room", "indoor", "person", None, BASE, 10.0
    )
    inc2 = await store.observe_candidate(
        created.id, 1, "evt-2", "living_room", "indoor", "person", None, BASE, 10.0
    )
    assert inc1 is not None and inc2 is not None
    # Конкурентные reach_dwell: идемпотентно, без задвоения
    reached = await asyncio.wait_for(
        asyncio.gather(store.reach_dwell(inc1.id, BASE), store.reach_dwell(inc1.id, BASE)),
        timeout=10,
    )
    assert all(item is not None and item.dwell_reached_at == BASE for item in reached)
    await store.reach_dwell(inc2.id, BASE)
    # Конкурентные подтверждения двух инцидентов одного сценария: ровно одна доставка
    results = await asyncio.wait_for(
        asyncio.gather(
            store.mark_confirmed_with_deliveries(inc1.id, "Первый", [111], BASE),
            store.mark_confirmed_with_deliveries(inc2.id, "Второй", [111], BASE),
        ),
        timeout=10,
    )
    statuses = sorted(item.status for item in results if item is not None)  # type: ignore[union-attr]
    assert statuses == ["confirmed", "suppressed"]
    confirmed = next(item for item in results if item is not None and item.status == "confirmed")  # type: ignore[union-attr]
    due = await store.due_deliveries(BASE, channel="telegram")
    assert len(due) == 1
    assert due[0].incident_id == confirmed.id
    stored = await store.get_scenario(created.id)
    assert stored is not None and stored.last_triggered_at == BASE


async def check_delete_parallel_reach_dwell(store: ScenarioStore, clock: ContractClock) -> None:
    for index in range(5):
        created = await store.create_scenario(
            draft(name=f"Параллель {index}", cooldown_seconds=0.0)
        )
        inc = await store.observe_candidate(
            created.id,
            1,
            f"evt-par-{index}",
            "living_room",
            "indoor",
            "person",
            None,
            BASE,
            10.0,
        )
        assert inc is not None
        deleted, reach_result = await asyncio.wait_for(
            asyncio.gather(store.delete_scenario(created.id), store.reach_dwell(inc.id, BASE)),
            timeout=10,
        )
        assert deleted is True
        if reach_result is not None:
            assert reach_result.status in ("dwelling", "cancelled")
        assert await store.get_scenario(created.id) is None
        assert await store.get_incident(inc.id) is None


async def _confirm_and_due(
    store: ScenarioStore,
    *,
    scenario_name: str,
    actions: tuple[Literal["telegram", "voice"], ...],
    event_id: str,
    message: str,
    chat_ids: list[int],
    at: datetime,
) -> tuple[ScenarioIncident, list[ScenarioDelivery]]:
    scenario = await store.create_scenario(
        draft(name=scenario_name, actions=actions, cooldown_seconds=0.0)
    )
    inc = await store.observe_candidate(
        scenario.id,
        1,
        event_id,
        "living_room",
        "indoor",
        "person",
        None,
        BASE,
        10.0,
    )
    assert inc is not None
    confirmed = await store.mark_confirmed_with_deliveries(inc.id, message, chat_ids, at)
    assert confirmed is not None and confirmed.status == "confirmed"
    due = [
        delivery for delivery in await store.due_deliveries(at) if delivery.incident_id == inc.id
    ]
    return inc, due


async def check_delivery_notification_events(
    store: ScenarioStore,
    events: NotificationEventStore,
    clock: ContractClock,
) -> None:
    # Оба канала + несколько Telegram-получателей → одна запись на инцидент;
    # канал и текст фиксируются первой успешной доставкой.
    inc, due = await _confirm_and_due(
        store,
        scenario_name="События ленты",
        actions=("telegram", "voice"),
        event_id="evt-feed-1",
        message="Исходный текст",
        chat_ids=[111, 222],
        at=BASE + timedelta(seconds=1),
    )
    telegram = [delivery for delivery in due if delivery.channel == "telegram"]
    voice = next(delivery for delivery in due if delivery.channel == "voice")
    assert len(telegram) == 2
    for delivery in telegram:
        assert (
            await store.mark_delivery_sent(
                delivery.id,
                BASE + timedelta(seconds=3),
                delivered_text="Подпись Telegram",
            )
            is True
        )
    assert (
        await store.mark_delivery_sent(
            voice.id,
            BASE + timedelta(seconds=4),
            delivered_text="Озвученный текст",
        )
        is True
    )
    assert await store.mark_delivery_sent(voice.id, BASE + timedelta(seconds=5), "Повтор") is False

    listed = await events.list_recent(BASE + timedelta(hours=1), 24, 20)
    incident_events = [event for event in listed if event.dedup_key == f"scenario:{inc.id}"]
    assert len(incident_events) == 1
    event = incident_events[0]
    assert event.source == "scenario"
    assert event.channel == "telegram"  # канал первой успешной доставки
    assert event.text == "Подпись Telegram"
    assert (event.camera, event.zone, event.label) == ("living_room", "indoor", "person")
    assert event.media_kind is None
    assert event.occurred_at == inc.first_seen_at
    assert event.delivered_at == BASE + timedelta(seconds=3)
    # Записей по второму каналу/другим получателям нет.
    assert not [ev for ev in listed if ev.dedup_key.startswith(f"scenario:{inc.id}:")]

    # Только voice → одна запись с channel=voice и озвученным текстом.
    inc_voice, due_voice = await _confirm_and_due(
        store,
        scenario_name="Только голос",
        actions=("voice",),
        event_id="evt-feed-voice",
        message="Только голос",
        chat_ids=[],
        at=BASE + timedelta(seconds=1),
    )
    assert [delivery.channel for delivery in due_voice] == ["voice"]
    assert (
        await store.mark_delivery_sent(due_voice[0].id, BASE + timedelta(seconds=6), "Озвучено")
        is True
    )
    listed = await events.list_recent(BASE + timedelta(hours=1), 24, 20)
    voice_events = [event for event in listed if event.dedup_key == f"scenario:{inc_voice.id}"]
    assert len(voice_events) == 1
    assert voice_events[0].channel == "voice"
    assert voice_events[0].text == "Озвучено"
    assert voice_events[0].delivered_at == BASE + timedelta(seconds=6)

    # Только telegram + несколько получателей → одна запись с channel=telegram.
    inc_tg, due_tg = await _confirm_and_due(
        store,
        scenario_name="Только Telegram",
        actions=("telegram",),
        event_id="evt-feed-tg",
        message="Только Telegram",
        chat_ids=[333, 444],
        at=BASE + timedelta(seconds=1),
    )
    assert [delivery.channel for delivery in due_tg] == ["telegram", "telegram"]
    for delivery in due_tg:
        assert (
            await store.mark_delivery_sent(
                delivery.id,
                BASE + timedelta(seconds=7),
                delivered_text="Подпись всем",
            )
            is True
        )
    listed = await events.list_recent(BASE + timedelta(hours=1), 24, 20)
    tg_events = [event for event in listed if event.dedup_key == f"scenario:{inc_tg.id}"]
    assert len(tg_events) == 1
    assert tg_events[0].channel == "telegram"
    assert tg_events[0].text == "Подпись всем"

    # failed/cancelled/retry событий не создают.
    failed_scenario = await store.create_scenario(
        draft(name="Ошибки", actions=("telegram",), cooldown_seconds=0.0)
    )
    inc_failed = await store.observe_candidate(
        failed_scenario.id,
        1,
        "evt-feed-2",
        "living_room",
        "indoor",
        "person",
        None,
        BASE,
        10.0,
    )
    assert inc_failed is not None
    await store.mark_confirmed_with_deliveries(
        inc_failed.id, "Ошибка", [111], BASE + timedelta(seconds=1)
    )
    failed_due = [
        delivery
        for delivery in await store.due_deliveries(BASE + timedelta(seconds=1))
        if delivery.incident_id == inc_failed.id
    ]
    assert len(failed_due) == 1
    assert await store.mark_delivery_retry(failed_due[0].id, 1, BASE + timedelta(seconds=2), "x")
    assert await store.mark_delivery_failed(failed_due[0].id, "x", 2)
    assert await store.mark_delivery_sent(failed_due[0].id, BASE + timedelta(seconds=8)) is False
    after = await events.list_recent(BASE + timedelta(hours=1), 24, 20)
    assert not [event for event in after if event.dedup_key == f"scenario:{inc_failed.id}"]


CONTRACT_CHECKS = (
    ("crud", check_crud),
    ("observe_dwell_freeze", check_observe_dwell_and_freeze),
    ("cooldown_confirm_suppressed", check_cooldown_confirm_suppressed),
    ("deliveries_lifecycle", check_deliveries_lifecycle),
    ("actions_and_voice_deliveries", check_actions_and_voice_deliveries),
    ("vision_budget", check_vision_budget),
    ("cleanup", check_cleanup),
    ("concurrent_confirmation", check_concurrent_confirmation),
    ("delete_parallel_reach_dwell", check_delete_parallel_reach_dwell),
)
