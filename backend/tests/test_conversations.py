"""Тесты истории диалогов: контракт InMemory, лимит сообщений, TTL, LRU, очистка."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from conftest import make_settings
from conversation_store_contract import BASE, CONTRACT_CHECKS, ContractClock

from ai_house.conversations import (
    MAIN_CONVERSATION_KEY,
    InMemoryConversationStore,
    PostgresConversationStore,
)
from ai_house.db import Database, DatabaseError, DatabaseNotConfiguredError


def test_main_conversation_key_is_main() -> None:
    assert MAIN_CONVERSATION_KEY == "main"


@pytest.mark.parametrize(
    ("name", "check"),
    CONTRACT_CHECKS,
    ids=[name for name, _ in CONTRACT_CHECKS],
)
def test_in_memory_store_contract(name: str, check) -> None:
    store = InMemoryConversationStore()
    asyncio.run(check(store, ContractClock()))


def test_get_unknown_conversation() -> None:
    store = InMemoryConversationStore()
    assert asyncio.run(store.get("missing", BASE)) == []


def test_append_and_get_roundtrip() -> None:
    store = InMemoryConversationStore()
    asyncio.run(store.append_exchange("c1", "Привет", "Привет! Чем помочь?", BASE))
    assert asyncio.run(store.get("c1", BASE)) == [
        {"role": "user", "content": "Привет"},
        {"role": "assistant", "content": "Привет! Чем помочь?"},
    ]


def test_get_returns_copy() -> None:
    store = InMemoryConversationStore()
    asyncio.run(store.append_exchange("c1", "Привет", "Ответ", BASE))
    messages = asyncio.run(store.get("c1", BASE))
    messages.append({"role": "user", "content": "мутация"})
    messages[0]["content"] = "изменено"
    assert asyncio.run(store.get("c1", BASE)) == [
        {"role": "user", "content": "Привет"},
        {"role": "assistant", "content": "Ответ"},
    ]


def test_message_limit_keeps_last_messages() -> None:
    store = InMemoryConversationStore(max_messages=4)
    for index in range(5):
        asyncio.run(store.append_exchange("c1", f"вопрос {index}", f"ответ {index}", BASE))
    messages = asyncio.run(store.get("c1", BASE))
    assert len(messages) == 4
    assert messages[0] == {"role": "user", "content": "вопрос 3"}
    assert messages[-1] == {"role": "assistant", "content": "ответ 4"}


def test_ttl_expiry() -> None:
    store = InMemoryConversationStore(ttl_seconds=60.0)
    asyncio.run(store.append_exchange("c1", "Привет", "Ответ", BASE))
    assert asyncio.run(store.get("c1", BASE + timedelta(seconds=59))) != []
    assert asyncio.run(store.get("c1", BASE + timedelta(seconds=61))) == []
    # Просроченный диалог удалён из внутренней структуры при чтении.
    assert "c1" not in store._conversations
    # после истечения диалог начинается заново, а не «воскрешает» старые сообщения
    later = BASE + timedelta(seconds=61)
    asyncio.run(store.append_exchange("c1", "Новый вопрос", "Новый ответ", later))
    assert asyncio.run(store.get("c1", later)) == [
        {"role": "user", "content": "Новый вопрос"},
        {"role": "assistant", "content": "Новый ответ"},
    ]


def test_get_drops_only_expired_messages_from_internal_storage() -> None:
    store = InMemoryConversationStore(ttl_seconds=60.0)
    asyncio.run(store.append_exchange("c1", "Старый вопрос", "Старый ответ", BASE))
    fresh_at = BASE + timedelta(seconds=59)
    asyncio.run(store.append_exchange("c1", "Новый вопрос", "Новый ответ", fresh_at))
    later = BASE + timedelta(seconds=61)
    messages = asyncio.run(store.get("c1", later))
    assert messages == [
        {"role": "user", "content": "Новый вопрос"},
        {"role": "assistant", "content": "Новый ответ"},
    ]
    stored = store._conversations["c1"]
    assert [message.content for message in stored] == ["Новый вопрос", "Новый ответ"]


def test_lru_eviction_of_stale_conversations() -> None:
    store = InMemoryConversationStore(max_conversations=2)
    asyncio.run(store.append_exchange("c1", "q1", "a1", BASE))
    asyncio.run(store.append_exchange("c2", "q2", "a2", BASE))
    asyncio.run(store.get("c1", BASE))  # c1 актуален → вытесняется c2
    asyncio.run(store.append_exchange("c3", "q3", "a3", BASE))
    assert asyncio.run(store.get("c1", BASE)) != []
    assert asyncio.run(store.get("c2", BASE)) == []
    assert asyncio.run(store.get("c3", BASE)) != []


def test_naive_now_is_treated_as_utc() -> None:
    store = InMemoryConversationStore()
    naive = datetime(2026, 12, 28, 10, 0, 0)
    asyncio.run(store.append_exchange("main", "вопрос", "ответ", naive))
    assert len(asyncio.run(store.get("main", BASE))) == 2


@pytest.mark.parametrize("retention_days", (0, -1))
def test_cleanup_rejects_non_positive_retention(retention_days: int) -> None:
    store = InMemoryConversationStore()
    with pytest.raises(ValueError):
        asyncio.run(store.cleanup(retention_days, BASE))


def test_postgres_store_raises_database_error_when_not_configured() -> None:
    store = PostgresConversationStore(Database(make_settings()))

    async def scenario() -> None:
        with pytest.raises(DatabaseNotConfiguredError):
            await store.get(MAIN_CONVERSATION_KEY, BASE)
        with pytest.raises(DatabaseError):
            await store.append_exchange(MAIN_CONVERSATION_KEY, "вопрос", "ответ", BASE)
        with pytest.raises(DatabaseError):
            await store.cleanup(30, BASE)
        with pytest.raises(ValueError):
            await store.cleanup(0, BASE)

    asyncio.run(scenario())
