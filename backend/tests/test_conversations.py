"""Тесты хранилища истории диалогов: лимит сообщений, TTL, LRU-вытеснение."""

from __future__ import annotations

from ai_house.conversations import ConversationStore


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_get_unknown_conversation() -> None:
    assert ConversationStore().get("missing") == []


def test_append_and_get_roundtrip() -> None:
    store = ConversationStore()
    store.append_exchange("c1", "Привет", "Привет! Чем помочь?")
    assert store.get("c1") == [
        {"role": "user", "content": "Привет"},
        {"role": "assistant", "content": "Привет! Чем помочь?"},
    ]


def test_get_returns_copy() -> None:
    store = ConversationStore()
    store.append_exchange("c1", "Привет", "Ответ")
    messages = store.get("c1")
    messages.append({"role": "user", "content": "мутация"})
    assert len(store.get("c1")) == 2


def test_message_limit_keeps_last_messages() -> None:
    store = ConversationStore(max_messages=4)
    for i in range(5):
        store.append_exchange("c1", f"вопрос {i}", f"ответ {i}")
    messages = store.get("c1")
    assert len(messages) == 4
    assert messages[0] == {"role": "user", "content": "вопрос 3"}
    assert messages[-1] == {"role": "assistant", "content": "ответ 4"}


def test_ttl_expiry() -> None:
    clock = FakeClock()
    store = ConversationStore(ttl_seconds=60.0, clock=clock)
    store.append_exchange("c1", "Привет", "Ответ")
    clock.now += 59.0
    assert store.get("c1") != []
    clock.now += 2.0  # за пределами TTL
    assert store.get("c1") == []
    # после истечения диалог начинается заново, а не «воскрешает» старые сообщения
    store.append_exchange("c1", "Новый вопрос", "Новый ответ")
    assert store.get("c1") == [
        {"role": "user", "content": "Новый вопрос"},
        {"role": "assistant", "content": "Новый ответ"},
    ]


def test_lru_eviction_of_stale_conversations() -> None:
    store = ConversationStore(max_conversations=2)
    store.append_exchange("c1", "q1", "a1")
    store.append_exchange("c2", "q2", "a2")
    store.get("c1")  # c1 актуален → вытесняется c2
    store.append_exchange("c3", "q3", "a3")
    assert store.get("c1") != []
    assert store.get("c2") == []
    assert store.get("c3") != []
