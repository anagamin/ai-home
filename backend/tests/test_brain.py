"""Тесты оркестратора: LLM с инструментами, fallback, история, лимиты."""

from __future__ import annotations

import asyncio
import json
import re

from conftest import (
    DEFAULT_TEST_STATES,
    FakeAIProvider,
    FakeCameraGateway,
    call_turn,
    make_settings,
    text_turn,
    tool_call,
)

from ai_house.brain import answer_with_ai
from ai_house.conversations import ConversationStore
from ai_house.frigate import CameraUnavailableError
from ai_house.llm import AIUnavailableError
from ai_house.states import InMemoryStateStore, StatesUnavailableError


def brain_answer(
    text: str,
    *,
    ai: FakeAIProvider | None = None,
    frigate: FakeCameraGateway | None = None,
    settings=None,
    conversation_id: str | None = None,
    conversations: ConversationStore | None = None,
    states: InMemoryStateStore | None = None,
):
    return asyncio.run(
        answer_with_ai(
            text,
            conversation_id,
            settings or make_settings(),
            frigate or FakeCameraGateway(),
            ai,
            conversations or ConversationStore(),
            states or InMemoryStateStore(dict(DEFAULT_TEST_STATES)),
        )
    )


def tool_messages(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    return [m for m in messages if m.get("role") == "tool"]


def assistant_messages(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    return [m for m in messages if m.get("role") == "assistant"]


def test_general_question_answered_by_llm() -> None:
    ai = FakeAIProvider([text_turn("Столица Франции — Париж.")])
    answer = brain_answer("Какова столица Франции?", ai=ai)
    assert answer.status == "ok"
    assert answer.reply == "Столица Франции — Париж."
    messages = ai.chat_calls[0][0]
    assert messages[0]["role"] == "system"
    assert "AI House" in str(messages[0]["content"])
    assert re.search(
        r"Текущие дата и время: \d{2}\.\d{2}\.\d{4}, \d{2}:\d{2}", str(messages[0]["content"])
    )
    assert messages[-1] == {"role": "user", "content": "Какова столица Франции?"}


def test_people_question_uses_count_people_tool() -> None:
    frigate = FakeCameraGateway({"living_room": 2})
    ai = FakeAIProvider(
        [
            call_turn(tool_call("count_people", '{"camera": "living_room"}')),
            text_turn("Сейчас в зале 2 человека."),
        ]
    )
    answer = brain_answer("Сколько человек в зале?", ai=ai, frigate=frigate)
    assert answer.status == "ok"
    assert answer.reply == "Сейчас в зале 2 человека."
    # assistant-сообщение с tool_calls и результат role=tool ушли обратно провайдеру
    second_messages = ai.chat_calls[1][0]
    assistant = assistant_messages(second_messages)
    assert assistant and assistant[0]["tool_calls"][0]["function"]["name"] == "count_people"
    tools_sent = tool_messages(second_messages)
    assert len(tools_sent) == 1
    assert tools_sent[0]["tool_call_id"] == "call-1"
    assert json.loads(str(tools_sent[0]["content"])) == {
        "ok": True,
        "camera": "living_room",
        "count": 2,
    }


def test_describe_camera_for_allowed_camera() -> None:
    settings = make_settings(cloud_vision_cameras=frozenset({"living_room"}))
    frigate = FakeCameraGateway()
    ai = FakeAIProvider(
        [
            call_turn(
                tool_call(
                    "describe_camera",
                    '{"camera": "living_room", "question": "Что происходит в зале?"}',
                )
            ),
            text_turn("В зале никого не видно."),
        ]
    )
    answer = brain_answer("Что сейчас в зале?", ai=ai, frigate=frigate, settings=settings)
    assert answer.status == "ok"
    assert frigate.frame_requests == ["living_room"]
    assert ai.image_calls == [(b"frame:living_room", "image/webp", "Что происходит в зале?")]
    tool_names = [spec["function"]["name"] for spec in ai.chat_calls[0][1]]
    assert tool_names == ["count_people", "describe_camera", "get_home_states", "set_watch_home"]


def test_describe_camera_not_offered_when_allowlist_empty() -> None:
    ai = FakeAIProvider([text_turn("Не знаю, что в зале.")])
    answer = brain_answer("Что сейчас в зале?", ai=ai)
    assert answer.status == "ok"
    tool_names = [spec["function"]["name"] for spec in ai.chat_calls[0][1]]  # type: ignore[index]
    assert tool_names == ["count_people", "get_home_states", "set_watch_home"]
    assert ai.image_calls == []


def test_describe_camera_rejected_for_disallowed_camera() -> None:
    settings = make_settings(cloud_vision_cameras=frozenset({"living_room"}))
    frigate = FakeCameraGateway()
    ai = FakeAIProvider(
        [
            call_turn(
                tool_call("describe_camera", '{"camera": "outdoor", "question": "Что на улице?"}')
            ),
            text_turn("Не удалось посмотреть на улицу."),
        ]
    )
    answer = brain_answer("Что на улице?", ai=ai, frigate=frigate, settings=settings)
    assert answer.status == "ok"
    assert frigate.frame_requests == []  # кадр даже не запрашивался
    assert ai.image_calls == []  # в облако ничего не ушло
    result = json.loads(str(tool_messages(ai.chat_calls[1][0])[0]["content"]))
    assert result["ok"] is False


def test_ai_unavailable_falls_back_to_deterministic_count() -> None:
    frigate = FakeCameraGateway({"living_room": 1})
    ai = FakeAIProvider([AIUnavailableError("нет сети")])
    answer = brain_answer("Сколько человек в зале?", ai=ai, frigate=frigate)
    assert answer.status == "ok"
    assert answer.reply == "Сейчас в зале: 1 человек."


def test_ai_unavailable_general_question_is_honest_error() -> None:
    ai = FakeAIProvider([AIUnavailableError("нет сети")])
    answer = brain_answer("Расскажи анекдот", ai=ai)
    assert answer.status == "error"
    assert "недоступен" in answer.reply


def test_max_tool_rounds_exhausted() -> None:
    settings = make_settings(llm_max_tool_rounds=2)
    ai = FakeAIProvider(
        [
            call_turn(tool_call("count_people", '{"camera": "living_room"}', call_id=f"c{i}"))
            for i in range(5)
        ]
    )
    answer = brain_answer("Сколько человек в зале?", ai=ai, settings=settings)
    assert answer.status == "error"
    assert "слишком много шагов" in answer.reply
    assert len(ai.chat_calls) == 2  # цикл ограничен, без зависания


def test_unknown_tool_returns_error_result_and_continues() -> None:
    ai = FakeAIProvider(
        [
            call_turn(tool_call("open_the_door", "{}")),
            text_turn("Я не могу открывать двери."),
        ]
    )
    answer = brain_answer("Открой дверь", ai=ai)
    assert answer.status == "ok"
    assert answer.reply == "Я не могу открывать двери."
    result = json.loads(str(tool_messages(ai.chat_calls[1][0])[0]["content"]))
    assert result["ok"] is False


def test_broken_arguments_json_returns_error_result() -> None:
    ai = FakeAIProvider(
        [
            call_turn(tool_call("count_people", "{битый json")),
            text_turn("Данные недоступны."),
        ]
    )
    answer = brain_answer("Сколько человек в зале?", ai=ai)
    assert answer.status == "ok"
    result = json.loads(str(tool_messages(ai.chat_calls[1][0])[0]["content"]))
    assert result["ok"] is False


def test_multiple_tool_calls_in_single_turn() -> None:
    frigate = FakeCameraGateway({"living_room": 1, "outdoor": 0})
    ai = FakeAIProvider(
        [
            call_turn(
                tool_call("count_people", '{"camera": "living_room"}', call_id="c1"),
                tool_call("count_people", '{"camera": "outdoor"}', call_id="c2"),
            ),
            text_turn("В зале 1 человек, на улице никого."),
        ]
    )
    answer = brain_answer("Сколько человек в зале и на улице?", ai=ai, frigate=frigate)
    assert answer.status == "ok"
    tools_sent = tool_messages(ai.chat_calls[1][0])
    assert len(tools_sent) == 2
    assert [t["tool_call_id"] for t in tools_sent] == ["c1", "c2"]
    assert json.loads(str(tools_sent[1]["content"]))["count"] == 0


def test_no_ai_general_question_returns_hint_error() -> None:
    answer = brain_answer("Расскажи анекдот", ai=None)
    assert answer.status == "error"
    assert "считать людей" in answer.reply


def test_no_ai_count_question_still_works() -> None:
    frigate = FakeCameraGateway({"living_room": 3})
    answer = brain_answer("Сколько человек в зале?", ai=None, frigate=frigate)
    assert answer.status == "ok"
    assert answer.reply == "Сейчас в зале: 3 человека."


def test_history_shared_within_same_conversation() -> None:
    conversations = ConversationStore()
    ai = FakeAIProvider([text_turn("Привет! Чем помочь?"), text_turn("Повторяю: привет.")])
    brain_answer("Привет", ai=ai, conversations=conversations, conversation_id="conv-1")
    brain_answer("Ещё раз привет", ai=ai, conversations=conversations, conversation_id="conv-1")
    second_messages = ai.chat_calls[1][0]
    assert [m["role"] for m in second_messages] == ["system", "user", "assistant", "user"]
    assert second_messages[1]["content"] == "Привет"
    assert second_messages[2]["content"] == "Привет! Чем помочь?"
    assert second_messages[3]["content"] == "Ещё раз привет"


def test_history_not_shared_between_conversations() -> None:
    conversations = ConversationStore()
    ai = FakeAIProvider([text_turn("Ответ 1"), text_turn("Ответ 2")])
    brain_answer("Вопрос 1", ai=ai, conversations=conversations, conversation_id="conv-1")
    brain_answer("Вопрос 2", ai=ai, conversations=conversations, conversation_id="conv-2")
    second_messages = ai.chat_calls[1][0]
    assert [m["role"] for m in second_messages] == ["system", "user"]
    assert second_messages[1]["content"] == "Вопрос 2"


def test_error_answers_not_saved_to_history() -> None:
    conversations = ConversationStore()
    ai = FakeAIProvider([AIUnavailableError("нет сети")])
    brain_answer("Расскажи анекдот", ai=ai, conversations=conversations, conversation_id="conv-1")
    assert conversations.get("conv-1") == []


def test_deterministic_fallback_saved_to_history() -> None:
    conversations = ConversationStore()
    frigate = FakeCameraGateway({"living_room": 1})
    ai = FakeAIProvider([AIUnavailableError("нет сети")])
    answer = brain_answer(
        "Сколько человек в зале?",
        ai=ai,
        frigate=frigate,
        conversations=conversations,
        conversation_id="conv-1",
    )
    assert answer.status == "ok"
    assert conversations.get("conv-1") == [
        {"role": "user", "content": "Сколько человек в зале?"},
        {"role": "assistant", "content": "Сейчас в зале: 1 человек."},
    ]


def test_tool_frigate_error_reported_to_model() -> None:
    frigate = FakeCameraGateway(errors={"outdoor": CameraUnavailableError("нет камеры")})
    ai = FakeAIProvider(
        [
            call_turn(tool_call("count_people", '{"camera": "outdoor"}')),
            text_turn("Данные по улице сейчас недоступны."),
        ]
    )
    answer = brain_answer("Сколько человек на улице?", ai=ai, frigate=frigate)
    assert answer.status == "ok"
    result = json.loads(str(tool_messages(ai.chat_calls[1][0])[0]["content"]))
    assert result == {
        "ok": False,
        "camera": "outdoor",
        "error": "камера недоступна или Frigate не отвечает",
    }


# --- Состояния дома: LLM-путь через инструменты и детерминированный fallback ---


def test_llm_set_watch_home_enables() -> None:
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    ai = FakeAIProvider(
        [
            call_turn(tool_call("set_watch_home", '{"enabled": true}')),
            text_turn("Слежение за домом включено."),
        ]
    )
    answer = brain_answer("Следи за домом", ai=ai, states=states)
    assert answer.status == "ok"
    assert answer.reply == "Слежение за домом включено."
    assert asyncio.run(states.get_state("watch_home")).value is True
    result = json.loads(str(tool_messages(ai.chat_calls[1][0])[0]["content"]))
    assert result["ok"] is True
    assert result["state"]["key"] == "watch_home"
    assert result["state"]["value"] is True


def test_llm_set_watch_home_disables() -> None:
    states = InMemoryStateStore({"watch_home": True})
    ai = FakeAIProvider(
        [
            call_turn(tool_call("set_watch_home", '{"enabled": false}')),
            text_turn("Слежение за домом выключено."),
        ]
    )
    answer = brain_answer("Перестань следить за домом", ai=ai, states=states)
    assert answer.status == "ok"
    assert asyncio.run(states.get_state("watch_home")).value is False
    result = json.loads(str(tool_messages(ai.chat_calls[1][0])[0]["content"]))
    assert result["state"]["value"] is False


def test_llm_get_home_states_answers_question() -> None:
    states = InMemoryStateStore({"watch_home": True, "alice_connected": False})
    ai = FakeAIProvider(
        [
            call_turn(tool_call("get_home_states", "{}")),
            text_turn("Да, слежение за домом включено."),
        ]
    )
    answer = brain_answer("Ты следишь за домом?", ai=ai, states=states)
    assert answer.status == "ok"
    result = json.loads(str(tool_messages(ai.chat_calls[1][0])[0]["content"]))
    assert result["ok"] is True
    assert result["states"]["watch_home"]["value"] is True


def test_no_ai_enable_watch_home() -> None:
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    answer = brain_answer("Следи за домом", ai=None, states=states)
    assert answer.status == "ok"
    assert answer.reply == (
        "Да, слежение за домом включено: уведомления о детекциях Frigate "
        "будут приходить в Telegram."
    )
    assert asyncio.run(states.get_state("watch_home")).value is True


def test_ai_error_falls_back_to_disable_watch_home() -> None:
    states = InMemoryStateStore({"watch_home": True})
    ai = FakeAIProvider([AIUnavailableError("нет сети")])
    answer = brain_answer("Перестань следить", ai=ai, states=states)
    assert answer.status == "ok"
    assert answer.reply == "Слежение за домом выключено: уведомления приходить не будут."
    assert asyncio.run(states.get_state("watch_home")).value is False


def test_no_ai_watch_home_status_question_on() -> None:
    states = InMemoryStateStore({"watch_home": True})
    answer = brain_answer("Ты следишь за домом?", ai=None, states=states)
    assert answer.status == "ok"
    assert answer.reply == "Да, слежение за домом включено."


def test_no_ai_watch_home_status_question_off() -> None:
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    answer = brain_answer("Включена ли сигнализация?", ai=None, states=states)
    assert answer.status == "ok"
    assert answer.reply == "Нет, слежение за домом выключено."


def test_no_ai_watch_home_action_store_error() -> None:
    states = InMemoryStateStore(
        dict(DEFAULT_TEST_STATES), failure=StatesUnavailableError("БД недоступна")
    )
    answer = brain_answer("Включи охрану", ai=None, states=states)
    assert answer.status == "error"
    assert answer.reply == ("Не удалось изменить состояние: хранилище состояний недоступно.")


def test_no_ai_watch_home_status_store_error() -> None:
    states = InMemoryStateStore(
        dict(DEFAULT_TEST_STATES), failure=StatesUnavailableError("БД недоступна")
    )
    answer = brain_answer("Слежение включено?", ai=None, states=states)
    assert answer.status == "error"
    assert answer.reply == (
        "Не удалось проверить состояние: хранилище состояний недоступно. "
        "Текущее состояние неизвестно."
    )


def test_fallback_watch_home_answer_saved_to_history() -> None:
    conversations = ConversationStore()
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    ai = FakeAIProvider([AIUnavailableError("нет сети")])
    answer = brain_answer(
        "Следи за домом",
        ai=ai,
        states=states,
        conversations=conversations,
        conversation_id="conv-1",
    )
    assert answer.status == "ok"
    assert conversations.get("conv-1") == [
        {"role": "user", "content": "Следи за домом"},
        {
            "role": "assistant",
            "content": (
                "Да, слежение за домом включено: уведомления о детекциях Frigate "
                "будут приходить в Telegram."
            ),
        },
    ]
