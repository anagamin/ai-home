"""Тесты ленты уведомлений: InMemory-хранилище и контракт."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from notification_event_store_contract import BASE, CONTRACT_CHECKS, ContractClock

from ai_house.db import DatabaseUnavailableError
from ai_house.notification_events import (
    InMemoryNotificationEventStore,
    truncate_notification_text,
)


def _seed_for(store: InMemoryNotificationEventStore):
    async def seed(**kwargs: object) -> None:
        store.record_event(**kwargs)  # type: ignore[arg-type]

    return seed


@pytest.mark.parametrize(("name", "check"), CONTRACT_CHECKS)
def test_in_memory_notification_event_store_contract(name, check) -> None:
    store = InMemoryNotificationEventStore()
    asyncio.run(check(store, ContractClock(), _seed_for(store)))


def test_record_event_dedup_and_fields() -> None:
    store = InMemoryNotificationEventStore()
    assert (
        store.record_event(
            dedup_key="scenario:1:telegram",
            source="scenario",
            channel="telegram",
            text="Текст",
            occurred_at=BASE - timedelta(seconds=5),
            delivered_at=BASE,
        )
        is True
    )
    assert (
        store.record_event(
            dedup_key="scenario:1:telegram",
            source="scenario",
            channel="telegram",
            text="Другой текст",
            occurred_at=BASE,
            delivered_at=BASE + timedelta(seconds=10),
        )
        is False
    )
    events = asyncio.run(store.list_recent(BASE + timedelta(seconds=10), 1, 10))
    assert len(events) == 1
    event = events[0]
    assert event.id == 1
    assert event.text == "Текст"
    assert event.occurred_at == BASE - timedelta(seconds=5)
    assert event.delivered_at == BASE


def test_record_event_truncates_text_to_5000() -> None:
    store = InMemoryNotificationEventStore()
    store.record_event(
        dedup_key="long",
        source="chat_voice",
        channel="voice",
        text="я" * 6000,
        occurred_at=BASE,
        delivered_at=BASE,
    )
    events = asyncio.run(store.list_recent(BASE, 1, 10))
    assert len(events[0].text) == 5000
    assert truncate_notification_text("abc") == "abc"


def test_list_recent_validation() -> None:
    store = InMemoryNotificationEventStore()
    with pytest.raises(ValueError):
        asyncio.run(store.list_recent(BASE, 0, 10))
    with pytest.raises(ValueError):
        asyncio.run(store.list_recent(BASE, 1, 0))


def test_cleanup_uses_clock_when_now_not_given() -> None:
    now = [BASE]
    store = InMemoryNotificationEventStore(clock=lambda: now[0])
    store.record_event(
        dedup_key="old",
        source="scenario",
        channel="telegram",
        text="Старое",
        occurred_at=BASE,
        delivered_at=BASE,
    )
    now[0] = BASE + timedelta(days=31)
    assert asyncio.run(store.cleanup(30)) == 1
    assert asyncio.run(store.list_recent(now[0], 24 * 365, 10)) == []


def test_failure_injection() -> None:
    error = DatabaseUnavailableError("БД недоступна")
    store = InMemoryNotificationEventStore(failure=error)
    with pytest.raises(DatabaseUnavailableError):
        store.record_event(
            dedup_key="x",
            source="scenario",
            channel="telegram",
            text="Текст",
            occurred_at=BASE,
            delivered_at=BASE,
        )
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.list_recent(BASE, 24, 10))
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.cleanup(30, now=BASE))
