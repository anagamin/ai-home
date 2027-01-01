"""Тесты conversation_service: единый путь текста, ответа мозга и озвучки."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from conftest import (
    FakeAIProvider,
    FakeCameraGateway,
    call_turn,
    make_settings,
    text_turn,
    tool_call,
)

from ai_house.conversation_service import handle_text_message
from ai_house.conversations import InMemoryConversationStore
from ai_house.db import DatabaseUnavailableError
from ai_house.debug_log import DebugLogger, InMemoryDebugLogStore
from ai_house.service import ChatAnswer
from ai_house.states import InMemoryStateStore, StatesUnavailableError
from ai_house.voice_messages import InMemoryVoiceMessageStore

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


def _run(coro):
    return asyncio.run(coro)


class RecordingAnswer:
    def __init__(self, answer: ChatAnswer) -> None:
        self.answer = answer
        self.calls: list[dict[str, object]] = []

    async def __call__(
        self,
        text: str,
        conversation_key: str,
        settings: object,
        frigate: object,
        ai: object,
        conversations: object,
        states: object,
        *,
        notifications: object = None,
    ) -> ChatAnswer:
        self.calls.append(
            {
                "text": text,
                "key": conversation_key,
                "settings": settings,
                "frigate": frigate,
                "ai": ai,
                "conversations": conversations,
                "states": states,
                "notifications": notifications,
            }
        )
        return self.answer


def _handle(
    text: str,
    *,
    answer: ChatAnswer,
    speak: bool,
    voice_enabled: bool = True,
    voice_messages: InMemoryVoiceMessageStore | None = None,
    debug_logs: InMemoryDebugLogStore | None = None,
    source: str = "speech",
    answer_error: Exception | None = None,
):
    settings = make_settings(voice_notify_enabled=voice_enabled)
    store = voice_messages if voice_messages is not None else InMemoryVoiceMessageStore()
    recorder = RecordingAnswer(answer)
    call = recorder
    if answer_error is not None:

        class FailingAnswer:
            async def __call__(self, *args: object, **kwargs: object) -> ChatAnswer:
                raise answer_error

        call = FailingAnswer()  # type: ignore[assignment]
    result = _run(
        handle_text_message(
            text,
            settings=settings,
            frigate=FakeCameraGateway(),
            ai=None,
            conversations=InMemoryConversationStore(),
            states=InMemoryStateStore(),
            notifications=None,
            voice_messages=store,
            speak=speak,
            source=source,
            debug_log=None,
            answer_fn=call,  # type: ignore[arg-type]
            now=NOW,
        )
    )
    return result, recorder, store


def test_text_goes_to_brain_with_main_key_without_voice() -> None:
    result, recorder, store = _handle("Привет", answer=ChatAnswer("Ответ", "ok"), speak=False)
    assert result.answer == ChatAnswer("Ответ", "ok")
    assert result.voice is None
    assert recorder.calls[0]["text"] == "Привет"
    assert recorder.calls[0]["key"] == "main"
    assert asyncio.run(store.due_messages(NOW)) == []


def test_speak_queues_voice_message_for_ok_and_partial() -> None:
    result, _, store = _handle(
        "Проверь", answer=ChatAnswer("Ответ ассистента", "ok"), speak=True, source="speech"
    )
    assert result.voice is not None
    assert result.voice.status == "queued"
    assert result.voice.truncated is False
    due = asyncio.run(store.due_messages(NOW))
    assert len(due) == 1
    assert due[0].id == result.voice.message_id
    assert due[0].source == "speech"
    assert due[0].text == "Ответ ассистента"

    partial, _, store2 = _handle(
        "Проверь", answer=ChatAnswer("Частичный ответ", "partial"), speak=True
    )
    assert partial.voice is not None and partial.voice.status == "queued"
    assert len(asyncio.run(store2.due_messages(NOW))) == 1


def test_speak_error_and_empty_reply_not_applicable() -> None:
    error, _, store = _handle("x", answer=ChatAnswer("Ошибка", "error"), speak=True)
    assert error.voice is not None
    assert error.voice.status == "not_applicable"
    assert error.voice.message_id is None
    assert error.voice.truncated is None
    assert asyncio.run(store.due_messages(NOW)) == []

    empty, _, store2 = _handle("x", answer=ChatAnswer("   ", "partial"), speak=True)
    assert empty.voice is not None and empty.voice.status == "not_applicable"
    assert asyncio.run(store2.due_messages(NOW)) == []


def test_speak_disabled_when_voice_notify_disabled() -> None:
    result, _, store = _handle(
        "x",
        answer=ChatAnswer("Ответ", "ok"),
        speak=True,
        voice_enabled=False,
    )
    assert result.voice is not None
    assert result.voice.status == "disabled"
    assert result.voice.message_id is None
    assert result.voice.truncated is None
    assert asyncio.run(store.due_messages(NOW)) == []


def test_speak_truncates_to_chat_limit() -> None:
    result, _, store = _handle(
        "x",
        answer=ChatAnswer("длинный ответ " * 100, "ok"),
        speak=True,
    )
    assert result.voice is not None
    assert result.voice.status == "queued"
    assert result.voice.truncated is True
    due = asyncio.run(store.due_messages(NOW))
    assert len(due[0].text) <= 1000


def test_speak_enqueue_db_failure_returns_enqueue_failed_and_debug_log() -> None:
    debug = InMemoryDebugLogStore()
    store = InMemoryVoiceMessageStore(failure=DatabaseUnavailableError("секрет БД"))
    settings = make_settings(voice_notify_enabled=True)
    result = _run(
        handle_text_message(
            "секретный вопрос",
            settings=settings,
            frigate=FakeCameraGateway(),
            ai=None,
            conversations=InMemoryConversationStore(),
            states=InMemoryStateStore(),
            notifications=None,
            voice_messages=store,
            speak=True,
            source="speech",
            debug_log=DebugLogger(debug, "speech-worker"),
            answer_fn=RecordingAnswer(ChatAnswer("секретный ответ", "ok")),
            now=NOW,
        )
    )
    assert result.answer.reply == "секретный ответ"
    assert result.voice is not None
    assert result.voice.status == "enqueue_failed"
    assert result.voice.message_id is None
    assert result.voice.truncated is False
    entries = _run(debug.list(limit=10))
    assert len(entries) == 1
    assert entries[0].message == "chat_voice_enqueue_failed"
    assert entries[0].details["error_type"] == "DatabaseUnavailableError"
    assert "секрет" not in str(entries[0].details)


def test_watch_home_tool_failure_is_not_spoken() -> None:
    store = InMemoryVoiceMessageStore()
    states = InMemoryStateStore(
        {"watch_home": True}, failure=StatesUnavailableError("БД недоступна")
    )
    ai = FakeAIProvider(
        [
            call_turn(tool_call("set_watch_home", '{"enabled": false}')),
            text_turn("Слежение за домом выключено."),
        ]
    )
    result = _run(
        handle_text_message(
            "выключить слежение за домом",
            settings=make_settings(voice_notify_enabled=True),
            frigate=FakeCameraGateway(),
            ai=ai,
            conversations=InMemoryConversationStore(),
            states=states,
            notifications=None,
            voice_messages=store,
            speak=True,
            source="speech",
            now=NOW,
        )
    )
    assert result.answer.status == "error"
    assert result.answer.reply == "Не удалось изменить состояние: хранилище состояний недоступно."
    assert result.voice is not None
    assert result.voice.status == "not_applicable"
    assert asyncio.run(store.due_messages(NOW)) == []


def test_answer_fn_error_propagates() -> None:
    with pytest.raises(RuntimeError):
        _handle(
            "x",
            answer=ChatAnswer("", "error"),
            speak=False,
            answer_error=RuntimeError("boom"),
        )
