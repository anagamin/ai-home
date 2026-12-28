"""Тесты озвучки ответов веб-чата (POST /api/chat, speak, voice_messages)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest
from conftest import (
    FakeAIProvider,
    FakeCameraGateway,
    login,
    make_client,
    make_settings,
    text_turn,
)

import ai_house.api as api_module
from ai_house.db import DatabaseUnavailableError
from ai_house.debug_log import InMemoryDebugLogStore
from ai_house.frigate import FrigateUnavailableError
from ai_house.service import ChatAnswer
from ai_house.voice_messages import InMemoryVoiceMessageStore


def api_now() -> datetime:
    return datetime.now(tz=UTC)


def _client_with_voice(
    *,
    voice_enabled: bool = True,
    voice_messages: InMemoryVoiceMessageStore | None = None,
    debug_logs: InMemoryDebugLogStore | None = None,
    ai: FakeAIProvider | None = None,
    frigate: FakeCameraGateway | None = None,
    **settings_overrides: object,
):
    store = voice_messages if voice_messages is not None else InMemoryVoiceMessageStore()
    settings = make_settings(voice_notify_enabled=voice_enabled, **settings_overrides)
    client = make_client(
        frigate=frigate,
        ai=ai,
        settings=settings,
        voice_messages=store,
        debug_logs=debug_logs,
    )
    login(client)
    return client, store


def test_chat_without_speak_keeps_previous_json_format() -> None:
    client, store = _client_with_voice(
        ai=FakeAIProvider([text_turn("Привет!"), text_turn("Привет!")])
    )
    response = client.post("/api/chat", json={"text": "Привет"})
    assert response.status_code == 200
    body = response.json()
    assert body == {"reply": "Привет!", "status": "ok"}
    assert "voice" not in body
    response_false = client.post("/api/chat", json={"text": "Привет", "speak": False})
    assert response_false.status_code == 200
    assert response_false.json() == {"reply": "Привет!", "status": "ok"}
    assert asyncio.run(store.due_messages(api_now())) == []


def test_chat_speak_true_queues_voice_message_for_ok_reply() -> None:
    client, store = _client_with_voice(ai=FakeAIProvider([text_turn("Привет! Чем помочь?")]))
    response = client.post("/api/chat", json={"text": "Привет", "speak": True})
    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "Привет! Чем помочь?"
    assert body["status"] == "ok"
    voice = body["voice"]
    assert voice["status"] == "queued"
    assert voice["truncated"] is False
    message_id = uuid.UUID(voice["message_id"])
    messages = asyncio.run(store.due_messages(api_now()))
    assert [message.id for message in messages] == [message_id]
    message = messages[0]
    assert message.source == "webchat"
    assert message.text == "Привет! Чем помочь?"
    assert message.status == "pending"
    assert message.attempts == 0
    assert message.next_attempt_at == message.created_at
    assert message.last_error is None
    assert message.sent_at is None


def test_chat_speak_true_queues_for_partial_reply() -> None:
    frigate = FakeCameraGateway(
        {"living_room": 2},
        {"outdoor": FrigateUnavailableError("нет")},
    )
    client, store = _client_with_voice(frigate=frigate)
    response = client.post(
        "/api/chat", json={"text": "Сколько человек в зале и на улице?", "speak": True}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partial"
    assert body["voice"]["status"] == "queued"
    assert body["voice"]["truncated"] is False
    messages = asyncio.run(store.due_messages(api_now()))
    assert len(messages) == 1
    assert messages[0].source == "webchat"
    assert messages[0].text == body["reply"]


def test_chat_speak_true_error_reply_is_not_applicable_and_not_queued() -> None:
    client, store = _client_with_voice()
    response = client.post("/api/chat", json={"text": "включи свет в зале", "speak": True})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert body["voice"] == {
        "status": "not_applicable",
        "message_id": None,
        "truncated": None,
    }
    assert asyncio.run(store.due_messages(api_now())) == []


def test_chat_speak_true_empty_reply_is_not_applicable_and_not_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_answer(*args: object, **kwargs: object) -> ChatAnswer:
        return ChatAnswer("   ", "partial")

    monkeypatch.setattr(api_module, "answer_with_ai", fake_answer)
    client, store = _client_with_voice()
    response = client.post("/api/chat", json={"text": "Привет", "speak": True})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partial"
    assert body["voice"] == {
        "status": "not_applicable",
        "message_id": None,
        "truncated": None,
    }
    assert asyncio.run(store.due_messages(api_now())) == []


def test_chat_speak_true_disabled_on_server_does_not_queue() -> None:
    client, store = _client_with_voice(
        voice_enabled=False, ai=FakeAIProvider([text_turn("Привет!")])
    )
    response = client.post("/api/chat", json={"text": "Привет", "speak": True})
    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "Привет!"
    assert body["status"] == "ok"
    assert body["voice"] == {
        "status": "disabled",
        "message_id": None,
        "truncated": None,
    }
    assert asyncio.run(store.due_messages(api_now())) == []


def test_chat_speak_true_long_reply_is_truncated_to_1000() -> None:
    long_reply = "а" * 1500
    client, store = _client_with_voice(ai=FakeAIProvider([text_turn(long_reply)]))
    response = client.post("/api/chat", json={"text": "Расскажи", "speak": True})
    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == long_reply
    assert body["status"] == "ok"
    voice = body["voice"]
    assert voice["status"] == "queued"
    assert voice["truncated"] is True
    messages = asyncio.run(store.due_messages(api_now()))
    assert len(messages) == 1
    assert messages[0].id == uuid.UUID(voice["message_id"])
    assert len(messages[0].text) == 1000
    assert messages[0].text == "а" * 1000


def test_chat_speak_uses_chat_limit_independent_of_tts_scenario_limit() -> None:
    # Серверный .env может держать VOICE_TTS_MAX_TEXT_LENGTH=500 для сценариев:
    # ответ чата до 1000 символов озвучивается без обрезки.
    reply = "б" * 900
    client, store = _client_with_voice(
        ai=FakeAIProvider([text_turn(reply)]),
        voice_tts_max_text_length=500,
        voice_chat_max_text_length=1000,
    )
    response = client.post("/api/chat", json={"text": "Расскажи", "speak": True})
    assert response.status_code == 200
    voice = response.json()["voice"]
    assert voice["status"] == "queued"
    assert voice["truncated"] is False
    messages = asyncio.run(store.due_messages(api_now()))
    assert messages[0].text == reply


def test_chat_speak_truncates_by_voice_chat_max_text_length() -> None:
    client, store = _client_with_voice(
        ai=FakeAIProvider([text_turn("в" * 50)]),
        voice_tts_max_text_length=500,
        voice_chat_max_text_length=20,
    )
    response = client.post("/api/chat", json={"text": "Расскажи", "speak": True})
    assert response.status_code == 200
    voice = response.json()["voice"]
    assert voice["status"] == "queued"
    assert voice["truncated"] is True
    messages = asyncio.run(store.due_messages(api_now()))
    assert messages[0].text == "в" * 20


def test_chat_speak_true_enqueue_db_failure_returns_answer_and_enqueue_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_reply = "Секретный ответ API 42"
    store = InMemoryVoiceMessageStore(failure=DatabaseUnavailableError("секрет БД"))
    debug_logs = InMemoryDebugLogStore()
    client, store = _client_with_voice(
        voice_messages=store,
        debug_logs=debug_logs,
        ai=FakeAIProvider([text_turn(secret_reply)]),
    )
    with caplog.at_level("DEBUG"):
        response = client.post("/api/chat", json={"text": "Секретный вопрос", "speak": True})
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "reply": secret_reply,
        "status": "ok",
        "voice": {"status": "enqueue_failed", "message_id": None, "truncated": False},
    }
    assert secret_reply not in caplog.text
    assert "Секретный вопрос" not in caplog.text
    assert "секрет БД" not in caplog.text
    entries = asyncio.run(debug_logs.list(limit=50))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.level == "warning"
    assert entry.message == "chat_voice_enqueue_failed"
    assert entry.details == {
        "voice_status": "enqueue_failed",
        "error_type": "DatabaseUnavailableError",
        "truncated": False,
    }
    dumped = json.dumps([item.details for item in entries], ensure_ascii=False)
    assert secret_reply not in dumped
    assert "Секретный вопрос" not in dumped
    assert "секрет БД" not in dumped


def test_chat_speak_true_does_not_check_alice_connected() -> None:
    # По умолчанию в тестах alice_connected=false; постановка в очередь не зависит от флага.
    client, store = _client_with_voice(ai=FakeAIProvider([text_turn("Привет!")]))
    response = client.post("/api/chat", json={"text": "Привет", "speak": True})
    assert response.status_code == 200
    assert response.json()["voice"]["status"] == "queued"
    messages = asyncio.run(store.due_messages(api_now()))
    assert len(messages) == 1


@pytest.mark.parametrize("speak", ["true", "false", 1, 0, None, "yes"])
def test_chat_speak_strict_bool_invalid_values_422(speak: object) -> None:
    client, store = _client_with_voice(ai=FakeAIProvider([text_turn("Ответ")]))
    response = client.post("/api/chat", json={"text": "Привет", "speak": speak})
    assert response.status_code == 422
    assert asyncio.run(store.due_messages(api_now())) == []
