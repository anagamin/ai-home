"""Контрактные проверки NotificationEventStore: одинаково для InMemory и PostgreSQL.

Запускаются из test_notification_events.py (InMemory, всегда) и
test_notification_events_postgres.py (PostgresNotificationEventStore, marker
postgres при заданном TEST_POSTGRES_DSN и БД с суффиксом _test).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from ai_house.notification_events import NotificationEventStore

BASE = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)


@dataclass
class ContractClock:
    now: datetime = BASE

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


EventSeeder = Callable[..., Awaitable[None]]


async def check_empty_list(
    store: NotificationEventStore, clock: ContractClock, seed: EventSeeder
) -> None:
    assert await store.list_recent(clock.now, 24, 10) == []


async def check_recent_order_window_and_limit(
    store: NotificationEventStore, clock: ContractClock, seed: EventSeeder
) -> None:
    await seed(
        dedup_key="evt-1",
        source="scenario",
        channel="telegram",
        text="Первое уведомление",
        camera="living_room",
        zone="indoor",
        label="person",
        occurred_at=BASE - timedelta(seconds=30),
        delivered_at=BASE,
    )
    await seed(
        dedup_key="evt-2",
        source="frigate",
        channel="telegram",
        text="Второе уведомление",
        camera="outdoor",
        label="cat",
        media_kind="photo",
        occurred_at=BASE + timedelta(hours=1) - timedelta(seconds=5),
        delivered_at=BASE + timedelta(hours=1),
    )
    await seed(
        dedup_key="evt-3",
        source="chat_voice",
        channel="voice",
        text="Третье уведомление",
        occurred_at=BASE + timedelta(hours=1),
        delivered_at=BASE + timedelta(hours=1),
    )
    await seed(
        dedup_key="evt-old",
        source="scenario",
        channel="voice",
        text="Старое уведомление",
        occurred_at=BASE - timedelta(hours=25),
        delivered_at=BASE - timedelta(hours=25),
    )
    now = BASE + timedelta(hours=2)
    events = await store.list_recent(now, 24, 10)
    assert [event.dedup_key for event in events] == ["evt-3", "evt-2", "evt-1"]
    first = events[0]
    assert first.id >= 1
    assert first.source == "chat_voice"
    assert first.channel == "voice"
    assert first.text == "Третье уведомление"
    assert first.camera is None
    assert first.zone is None
    assert first.label is None
    assert first.media_kind is None
    assert first.occurred_at == BASE + timedelta(hours=1)
    assert first.delivered_at == BASE + timedelta(hours=1)
    second = events[1]
    assert (second.camera, second.label, second.media_kind) == ("outdoor", "cat", "photo")
    assert second.zone is None
    third = events[2]
    assert (third.camera, third.zone, third.label) == ("living_room", "indoor", "person")
    assert third.media_kind is None

    limited = await store.list_recent(now, 24, 2)
    assert [event.dedup_key for event in limited] == ["evt-3", "evt-2"]
    # Граница окна: событие ровно на cutoff (delivered_at == now - hours) включается.
    cutoff_events = await store.list_recent(BASE + timedelta(hours=1), 1, 10)
    assert [event.dedup_key for event in cutoff_events] == ["evt-3", "evt-2", "evt-1"]
    small_window = await store.list_recent(now, 1, 10)
    assert [event.dedup_key for event in small_window] == ["evt-3", "evt-2"]


async def check_cleanup(
    store: NotificationEventStore, clock: ContractClock, seed: EventSeeder
) -> None:
    await seed(
        dedup_key="old",
        source="scenario",
        channel="telegram",
        text="Старое",
        occurred_at=BASE,
        delivered_at=BASE,
    )
    await seed(
        dedup_key="boundary",
        source="scenario",
        channel="telegram",
        text="Граница",
        occurred_at=BASE + timedelta(days=1),
        delivered_at=BASE + timedelta(days=1),
    )
    await seed(
        dedup_key="kept",
        source="frigate",
        channel="telegram",
        text="Свежее",
        media_kind="video",
        occurred_at=BASE + timedelta(days=29),
        delivered_at=BASE + timedelta(days=29),
    )
    now = BASE + timedelta(days=31)
    # cutoff = BASE + 1 день: old удаляется, boundary (ровно cutoff) остаётся.
    assert await store.cleanup(30, now=now) == 1
    remaining = await store.list_recent(now, 24 * 365, 10)
    assert [event.dedup_key for event in remaining] == ["kept", "boundary"]
    assert await store.cleanup(30, now=now) == 0
    with pytest.raises(ValueError):
        await store.cleanup(0, now=now)


CONTRACT_CHECKS = (
    ("empty_list", check_empty_list),
    ("recent_order_window_and_limit", check_recent_order_window_and_limit),
    ("cleanup", check_cleanup),
)
