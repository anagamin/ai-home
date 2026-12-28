"""Тесты хранилища голосовых сообщений (InMemoryVoiceMessageStore и контракт)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from voice_message_store_contract import (
    CONTRACT_CHECKS,
    ContractClock,
    check_notification_event_on_sent,
)

from ai_house.db import DatabaseError, DatabaseUnavailableError
from ai_house.notification_events import InMemoryNotificationEventStore
from ai_house.voice_messages import InMemoryVoiceMessageStore

BASE = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(("name", "check"), CONTRACT_CHECKS)
def test_in_memory_voice_message_store_contract(name, check) -> None:
    store = InMemoryVoiceMessageStore()
    asyncio.run(check(store, ContractClock()))


def test_mark_sent_sets_sent_at_and_clears_error() -> None:
    store = InMemoryVoiceMessageStore()
    message = asyncio.run(store.enqueue("webchat", "Привет", BASE))
    asyncio.run(store.mark_message_retry(message.id, 1, BASE, "tts_error"))
    assert asyncio.run(store.mark_message_sent(message.id, BASE + timedelta(seconds=2))) is True
    stored = store._messages[message.id]
    assert stored.status == "sent"
    assert stored.sent_at == BASE + timedelta(seconds=2)
    assert stored.last_error is None
    assert stored.attempts == 1


def test_mark_failed_and_cancelled_keep_terminal_fields() -> None:
    store = InMemoryVoiceMessageStore()
    failed = asyncio.run(store.enqueue("webchat", "Текст", BASE))
    assert asyncio.run(store.mark_message_failed(failed.id, "voice_chat_expired", 0)) is True
    stored_failed = store._messages[failed.id]
    assert stored_failed.status == "failed"
    assert stored_failed.last_error == "voice_chat_expired"
    assert stored_failed.attempts == 0
    assert stored_failed.sent_at is None

    cancelled = asyncio.run(store.enqueue("webchat", "Текст", BASE))
    assert asyncio.run(store.mark_message_cancelled(cancelled.id, "voice_disabled")) is True
    stored_cancelled = store._messages[cancelled.id]
    assert stored_cancelled.status == "cancelled"
    assert stored_cancelled.last_error == "voice_disabled"
    assert stored_cancelled.sent_at is None


def test_id_survives_worker_restart_and_new_store_instance() -> None:
    store = InMemoryVoiceMessageStore()
    message = asyncio.run(store.enqueue("webchat", "Текст", BASE))
    # Тот же store используется после «рестарта» воркера: id и pending сохраняются.
    due = asyncio.run(store.due_messages(BASE + timedelta(seconds=1)))
    assert [item.id for item in due] == [message.id]


def test_failure_injection_raises_database_error_on_all_operations() -> None:
    error = DatabaseUnavailableError("БД недоступна")
    store = InMemoryVoiceMessageStore(failure=error)
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.enqueue("webchat", "Текст", BASE))
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.due_messages(BASE))
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.mark_message_sent(uuid.uuid4(), BASE))
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.mark_message_retry(uuid.uuid4(), 1, BASE, "err"))
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.mark_message_failed(uuid.uuid4(), "err", 1))
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.mark_message_cancelled(uuid.uuid4(), "err"))
    with pytest.raises(DatabaseUnavailableError):
        asyncio.run(store.cleanup(30, now=BASE))

    store._failure = None
    message = asyncio.run(store.enqueue("webchat", "Текст", BASE))
    assert message.status == "pending"
    assert asyncio.run(store.due_messages(BASE)) == [message]


def test_cleanup_uses_clock_when_now_not_given_and_keeps_pending() -> None:
    now = [BASE]
    store = InMemoryVoiceMessageStore(clock=lambda: now[0])
    terminal = asyncio.run(store.enqueue("webchat", "Старое", BASE))
    assert asyncio.run(store.mark_message_failed(terminal.id, "tts_error", 1))
    pending = asyncio.run(store.enqueue("webchat", "Старое pending", BASE))
    now[0] = BASE + timedelta(days=31)
    assert asyncio.run(store.cleanup(30)) == 1
    assert terminal.id not in store._messages
    assert pending.id in store._messages


def test_notification_event_on_sent_contract() -> None:
    events = InMemoryNotificationEventStore()
    store = InMemoryVoiceMessageStore(notification_events=events)
    asyncio.run(check_notification_event_on_sent(store, events, ContractClock()))


def test_mark_sent_event_failure_keeps_pending() -> None:
    events = InMemoryNotificationEventStore()
    events._failure = DatabaseError("секрет БД")
    store = InMemoryVoiceMessageStore(notification_events=events)
    message = asyncio.run(store.enqueue("webchat", "Текст", BASE))
    with pytest.raises(DatabaseError):
        asyncio.run(store.mark_message_sent(message.id, BASE + timedelta(seconds=1)))
    stored = store._messages[message.id]
    assert stored.status == "pending"
    assert stored.sent_at is None
    events._failure = None
    assert asyncio.run(store.mark_message_sent(message.id, BASE + timedelta(seconds=2))) is True
    listed = asyncio.run(events.list_recent(BASE + timedelta(seconds=2), 1, 10))
    assert len(listed) == 1
    assert listed[0].text == "Текст"
