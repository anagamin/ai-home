"""Контрактные проверки VoiceMessageStore: одинаково для InMemory и PostgreSQL.

Запускаются из test_voice_messages.py (InMemory, всегда) и
test_voice_messages_postgres.py (PostgresVoiceMessageStore, marker postgres
при заданном TEST_POSTGRES_DSN и БД с суффиксом _test).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from ai_house.notification_events import NotificationEventStore
from ai_house.voice_messages import VoiceMessageStore

BASE = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)


@dataclass
class ContractClock:
    now: datetime = BASE

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


async def check_enqueue_and_due(store: VoiceMessageStore, clock: ContractClock) -> None:
    first = await store.enqueue("webchat", "Первый ответ", clock.now)
    assert isinstance(first.id, uuid.UUID)
    assert first.source == "webchat"
    assert first.text == "Первый ответ"
    assert first.status == "pending"
    assert first.attempts == 0
    assert first.next_attempt_at == BASE
    assert first.last_error is None
    assert first.created_at == BASE
    assert first.sent_at is None

    clock.advance(1)
    second = await store.enqueue("webchat", "Второй ответ", clock.now)
    assert second.id != first.id
    future = await store.enqueue("webchat", "Будущий", clock.now + timedelta(seconds=60))

    due = await store.due_messages(clock.now)
    assert [message.id for message in due] == [first.id, second.id]
    assert await store.due_messages(clock.now, limit=1) == [due[0]]
    due_all = await store.due_messages(clock.now + timedelta(seconds=60))
    assert [message.id for message in due_all] == [first.id, second.id, future.id]


async def check_due_ordering_and_id_tiebreak(
    store: VoiceMessageStore, clock: ContractClock
) -> None:
    first = await store.enqueue("webchat", "X", BASE)
    second = await store.enqueue("webchat", "Y", BASE)
    due = await store.due_messages(BASE)
    # Одинаковые next_attempt_at и created_at → порядок по id.
    expected = sorted([first.id, second.id], key=str)
    assert [message.id for message in due] == expected

    third = await store.enqueue("webchat", "Z", BASE + timedelta(seconds=1))
    assert await store.mark_message_retry(first.id, 1, BASE + timedelta(seconds=10), "retry")
    ordered = await store.due_messages(BASE + timedelta(seconds=10))
    assert [message.id for message in ordered] == [second.id, third.id, first.id]
    assert [
        message.id for message in await store.due_messages(BASE + timedelta(seconds=10), limit=2)
    ] == [second.id, third.id]


async def check_retry_and_sent_lifecycle(store: VoiceMessageStore, clock: ContractClock) -> None:
    message = await store.enqueue("webchat", "Текст", BASE)
    retry_at = BASE + timedelta(seconds=5)
    assert await store.mark_message_retry(message.id, 1, retry_at, "voice_agent_unavailable")
    assert await store.due_messages(BASE) == []
    later = await store.due_messages(retry_at)
    assert len(later) == 1
    stored = later[0]
    assert stored.id == message.id
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.next_attempt_at == retry_at
    assert stored.last_error == "voice_agent_unavailable"
    assert stored.text == "Текст"
    assert stored.source == "webchat"

    assert await store.mark_message_sent(message.id, retry_at) is True
    assert await store.mark_message_sent(message.id, retry_at) is False
    assert await store.mark_message_retry(message.id, 2, retry_at, "x") is False
    assert await store.mark_message_failed(message.id, "x", 2) is False
    assert await store.mark_message_cancelled(message.id, "x") is False
    assert await store.due_messages(retry_at + timedelta(seconds=100)) == []


async def check_failed_cancelled_and_unknown(
    store: VoiceMessageStore, clock: ContractClock
) -> None:
    failed = await store.enqueue("webchat", "Ошибка", BASE)
    assert await store.mark_message_failed(failed.id, "tts_error", 2) is True
    assert await store.mark_message_failed(failed.id, "x", 3) is False
    assert await store.mark_message_sent(failed.id, BASE) is False
    assert await store.mark_message_retry(failed.id, 3, BASE, "x") is False
    assert await store.mark_message_cancelled(failed.id, "x") is False

    cancelled = await store.enqueue("webchat", "Выключено", BASE)
    assert await store.mark_message_cancelled(cancelled.id, "voice_disabled") is True
    assert await store.mark_message_cancelled(cancelled.id, "again") is False
    assert await store.mark_message_sent(cancelled.id, BASE) is False
    assert await store.mark_message_failed(cancelled.id, "x", 1) is False
    assert await store.mark_message_retry(cancelled.id, 1, BASE, "x") is False

    assert await store.due_messages(BASE + timedelta(days=1)) == []

    unknown = uuid.uuid4()
    assert await store.mark_message_sent(unknown, BASE) is False
    assert await store.mark_message_retry(unknown, 1, BASE, "x") is False
    assert await store.mark_message_failed(unknown, "x", 1) is False
    assert await store.mark_message_cancelled(unknown, "x") is False


async def check_cleanup(store: VoiceMessageStore, clock: ContractClock) -> None:
    old_pending = await store.enqueue("webchat", "Старый pending", BASE)
    old_sent = await store.enqueue("webchat", "Старое sent", BASE)
    assert await store.mark_message_sent(old_sent.id, BASE + timedelta(seconds=1))
    old_failed = await store.enqueue("webchat", "Старое failed", BASE)
    assert await store.mark_message_failed(old_failed.id, "tts_error", 1)
    old_cancelled = await store.enqueue("webchat", "Старое cancelled", BASE)
    assert await store.mark_message_cancelled(old_cancelled.id, "voice_disabled")
    boundary = await store.enqueue("webchat", "Граница", BASE + timedelta(days=1))
    kept = await store.enqueue("webchat", "Новое", BASE + timedelta(days=29))
    assert boundary.id != old_pending.id and boundary.id != kept.id
    # Отметим kept/границу, чтобы проверить сохранение по due-выборке.
    assert await store.mark_message_sent(kept.id, BASE + timedelta(days=29))
    assert await store.mark_message_sent(boundary.id, BASE + timedelta(days=1))

    now = BASE + timedelta(days=31)
    # cutoff = BASE + 1 день: удаляются только терминальные старше cutoff
    # (old_sent/old_failed/old_cancelled); old_pending не удаляется молча,
    # boundary (ровно cutoff) остаётся.
    assert await store.cleanup(30, now=now) == 3
    due = await store.due_messages(now)
    assert [message.id for message in due] == [old_pending.id]
    assert await store.cleanup(30, now=now) == 0

    kept_pending = await store.enqueue("webchat", "Позже", BASE + timedelta(days=30))
    due = await store.due_messages(now)
    assert [message.id for message in due] == [old_pending.id, kept_pending.id]

    with pytest.raises(ValueError):
        await store.cleanup(0, now=now)


async def check_concurrent_mark_single_transition(
    store: VoiceMessageStore, clock: ContractClock
) -> None:
    message = await store.enqueue("webchat", "Гонка", BASE)
    results = await asyncio.wait_for(
        asyncio.gather(
            store.mark_message_sent(message.id, BASE),
            store.mark_message_cancelled(message.id, "voice_disabled"),
        ),
        timeout=10,
    )
    assert sorted(results) == [False, True]


async def check_notification_event_on_sent(
    store: VoiceMessageStore, events: NotificationEventStore, clock: ContractClock
) -> None:
    message = await store.enqueue("webchat", "Озвученный ответ", BASE)
    sent_at = BASE + timedelta(seconds=2)
    assert await store.mark_message_sent(message.id, sent_at) is True
    assert await store.mark_message_sent(message.id, BASE + timedelta(seconds=3)) is False
    listed = await events.list_recent(BASE + timedelta(hours=1), 24, 10)
    relevant = [event for event in listed if event.dedup_key == f"chat_voice:{message.id}"]
    assert len(relevant) == 1
    event = relevant[0]
    assert event.source == "chat_voice"
    assert event.channel == "voice"
    assert event.text == "Озвученный ответ"
    assert event.camera is None and event.zone is None and event.label is None
    assert event.media_kind is None
    assert event.occurred_at == BASE
    assert event.delivered_at == sent_at

    # failed/cancelled событий не создают.
    failed = await store.enqueue("webchat", "Ошибка", BASE)
    assert await store.mark_message_failed(failed.id, "tts_error", 2) is True
    cancelled = await store.enqueue("webchat", "Отмена", BASE)
    assert await store.mark_message_cancelled(cancelled.id, "voice_disabled") is True
    after = await events.list_recent(BASE + timedelta(hours=1), 24, 10)
    keys = {event.dedup_key for event in after}
    assert f"chat_voice:{failed.id}" not in keys
    assert f"chat_voice:{cancelled.id}" not in keys


CONTRACT_CHECKS = (
    ("enqueue_and_due", check_enqueue_and_due),
    ("due_ordering_and_id_tiebreak", check_due_ordering_and_id_tiebreak),
    ("retry_and_sent_lifecycle", check_retry_and_sent_lifecycle),
    ("failed_cancelled_and_unknown", check_failed_cancelled_and_unknown),
    ("cleanup", check_cleanup),
    ("concurrent_mark_single_transition", check_concurrent_mark_single_transition),
)
