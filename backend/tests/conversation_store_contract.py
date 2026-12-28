"""Контрактные проверки ConversationStore: одинаково для InMemory и PostgreSQL.

Запускаются из test_conversations.py (InMemory, всегда) и
test_conversations_postgres.py (PostgresConversationStore, marker postgres при
заданном TEST_POSTGRES_DSN и БД с суффиксом _test).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ai_house.conversations import MAIN_CONVERSATION_KEY, ConversationStore

BASE = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)


@dataclass
class ContractClock:
    now: datetime = BASE

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


async def check_roundtrip_and_copy(store: ConversationStore, clock: ContractClock) -> None:
    assert await store.get("missing", clock.now) == []
    await store.append_exchange(MAIN_CONVERSATION_KEY, "Привет", "Привет! Чем помочь?", clock.now)
    messages = await store.get(MAIN_CONVERSATION_KEY, clock.now)
    assert messages == [
        {"role": "user", "content": "Привет"},
        {"role": "assistant", "content": "Привет! Чем помочь?"},
    ]
    # Возвращённые сообщения — копия: мутация не влияет на хранилище.
    messages.append({"role": "user", "content": "мутация"})
    assert isinstance(messages[0], dict)
    messages[0]["content"] = "изменено"
    assert await store.get(MAIN_CONVERSATION_KEY, clock.now) == [
        {"role": "user", "content": "Привет"},
        {"role": "assistant", "content": "Привет! Чем помочь?"},
    ]

    # Другой ключ хранится независимо.
    await store.append_exchange("other", "Другой вопрос", "Другой ответ", clock.now)
    assert await store.get("other", clock.now) == [
        {"role": "user", "content": "Другой вопрос"},
        {"role": "assistant", "content": "Другой ответ"},
    ]
    assert await store.get(MAIN_CONVERSATION_KEY, clock.now) == [
        {"role": "user", "content": "Привет"},
        {"role": "assistant", "content": "Привет! Чем помочь?"},
    ]


async def check_message_limit(store: ConversationStore, clock: ContractClock) -> None:
    for index in range(7):
        clock.advance(1)
        await store.append_exchange(
            MAIN_CONVERSATION_KEY, f"вопрос {index}", f"ответ {index}", clock.now
        )
    messages = await store.get(MAIN_CONVERSATION_KEY, clock.now)
    assert len(messages) == 12
    assert messages[0] == {"role": "user", "content": "вопрос 1"}
    assert messages[-1] == {"role": "assistant", "content": "ответ 6"}


async def check_ttl_24h(store: ConversationStore, clock: ContractClock) -> None:
    await store.append_exchange(MAIN_CONVERSATION_KEY, "Привет", "Ответ", clock.now)
    clock.advance(23 * 3600)
    assert len(await store.get(MAIN_CONVERSATION_KEY, clock.now)) == 2
    clock.advance(3601)  # больше 24 часов
    assert await store.get(MAIN_CONVERSATION_KEY, clock.now) == []
    # После истечения TTL старые сообщения не возвращаются и при новой записи.
    await store.append_exchange(MAIN_CONVERSATION_KEY, "Новый вопрос", "Новый ответ", clock.now)
    assert await store.get(MAIN_CONVERSATION_KEY, clock.now) == [
        {"role": "user", "content": "Новый вопрос"},
        {"role": "assistant", "content": "Новый ответ"},
    ]


async def check_cleanup(store: ConversationStore, clock: ContractClock) -> None:
    await store.append_exchange(MAIN_CONVERSATION_KEY, "старый вопрос", "старый ответ", clock.now)
    clock.advance(31 * 24 * 3600)
    await store.append_exchange(MAIN_CONVERSATION_KEY, "новый вопрос", "новый ответ", clock.now)
    now = clock.now
    assert await store.cleanup(30, now) == 2
    assert await store.get(MAIN_CONVERSATION_KEY, now) == [
        {"role": "user", "content": "новый вопрос"},
        {"role": "assistant", "content": "новый ответ"},
    ]
    assert await store.cleanup(30, now) == 0


async def check_concurrent_pairs(store: ConversationStore, clock: ContractClock) -> None:
    pairs = [(f"вопрос {index}", f"ответ {index}") for index in range(4)]
    await asyncio.gather(
        *(
            store.append_exchange(MAIN_CONVERSATION_KEY, question, answer, clock.now)
            for question, answer in pairs
        )
    )
    messages = await store.get(MAIN_CONVERSATION_KEY, clock.now)
    assert len(messages) == 8
    assert [message["role"] for message in messages] == ["user", "assistant"] * 4
    for index in range(0, len(messages), 2):
        user_content = messages[index]["content"]
        assistant_content = messages[index + 1]["content"]
        number = user_content.split()[-1]
        assert assistant_content == f"ответ {number}"


CONTRACT_CHECKS = (
    ("roundtrip_and_copy", check_roundtrip_and_copy),
    ("message_limit", check_message_limit),
    ("ttl_24h", check_ttl_24h),
    ("cleanup", check_cleanup),
    ("concurrent_pairs", check_concurrent_pairs),
)
