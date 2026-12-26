"""Оркестратор чата: LLM с инструментами, история диалога и детерминированный fallback."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from ai_house.config import Settings
from ai_house.conversations import ConversationStore
from ai_house.frigate import CameraGateway
from ai_house.intents import parse_count_request, parse_watch_home_request
from ai_house.llm import CHAT_SYSTEM_PROMPT, AIError, AIProvider, AssistantTurn, ToolCall
from ai_house.service import ChatAnswer, answer_chat, answer_watch_home
from ai_house.states import StateStore
from ai_house.tools import execute_tool, tool_specs

logger = logging.getLogger(__name__)

_AI_UNAVAILABLE_REPLY = "AI-мозг сейчас недоступен. Попробуйте позже."
_NO_AI_HINT = (
    "AI-мозг сейчас недоступен. Пока я могу считать людей и управлять слежением "
    "за домом: спросите, например, «Сколько человек в зале?», или скажите "
    "«Следи за домом» / «Перестань следить»."
)
_TOO_MANY_ROUNDS_REPLY = (
    "Не получилось завершить ответ: слишком много шагов. Попробуйте переформулировать вопрос."
)
_EMPTY_CONTENT_REPLY = "AI-мозг вернул пустой ответ. Попробуйте ещё раз."


def _system_message(settings: Settings) -> dict[str, str]:
    """Системный промпт с текущими датой и временем в часовом поясе дома."""
    now = datetime.now(tz=settings.house_timezone)
    return {
        "role": "system",
        "content": f"{CHAT_SYSTEM_PROMPT}\n\nТекущие дата и время: {now:%d.%m.%Y, %H:%M}.",
    }


def _assistant_tool_message(turn: AssistantTurn) -> dict[str, object]:
    """assistant-сообщение с tool_calls — должно идти перед tool-сообщениями."""
    return {
        "role": "assistant",
        "content": turn.content,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments_json},
            }
            for call in turn.tool_calls
        ],
    }


async def _run_tool(
    call: ToolCall,
    *,
    frigate: CameraGateway,
    ai: AIProvider,
    cloud_vision_cameras: frozenset[str],
    states: StateStore,
) -> str:
    """Выполняет инструмент; сбой не роняет запрос — модель получает честную ошибку."""
    try:
        return await execute_tool(
            call.name,
            call.arguments_json,
            frigate=frigate,
            ai=ai,
            cloud_vision_cameras=cloud_vision_cameras,
            states=states,
        )
    except Exception as exc:  # сбой инструмента не должен ронять весь запрос
        logger.warning("Инструмент %s завершился сбоем (%s)", call.name, type(exc).__name__)
        return json.dumps(
            {"ok": False, "error": "внутренняя ошибка инструмента"}, ensure_ascii=False
        )


async def answer_with_ai(
    text: str,
    conversation_id: str | None,
    settings: Settings,
    frigate: CameraGateway,
    ai: AIProvider | None,
    conversations: ConversationStore,
    states: StateStore,
) -> ChatAnswer:
    """Ответ на сообщение пользователя.

    Основной путь — LLM с инструментами; при её отсутствии или сбое —
    детерминированные ответы (подсчёт людей, слежение за домом) или честное
    сообщение об ограничении. Обмен сохраняется в историю при статусе
    ok/partial (включая fallback).
    """
    started = time.monotonic()
    if ai is None:
        answer = await _answer_without_ai(text, frigate, states)
    else:
        answer = await _answer_with_llm(
            text, conversation_id, settings, frigate, ai, conversations, states, started
        )
    if conversation_id is not None and answer.status in ("ok", "partial"):
        conversations.append_exchange(conversation_id, text, answer.reply)
    return answer


async def _answer_without_ai(text: str, frigate: CameraGateway, states: StateStore) -> ChatAnswer:
    """LLM не настроена: детерминированные ответы или честная подсказка об ограничении."""
    deterministic = await _deterministic_answer(text, frigate, states)
    if deterministic is not None:
        return deterministic
    return ChatAnswer(_NO_AI_HINT, "error")


async def _fallback_answer(text: str, frigate: CameraGateway, states: StateStore) -> ChatAnswer:
    """Fallback при сбое LLM: детерминированные ответы, если фраза распознана."""
    deterministic = await _deterministic_answer(text, frigate, states)
    if deterministic is not None:
        return deterministic
    return ChatAnswer(_AI_UNAVAILABLE_REPLY, "error")


async def _deterministic_answer(
    text: str, frigate: CameraGateway, states: StateStore
) -> ChatAnswer | None:
    """Детерминированные интенты без LLM: подсчёт людей и слежение за домом."""
    if parse_count_request(text) is not None:
        return await answer_chat(frigate, text)
    watch_home = parse_watch_home_request(text)
    if watch_home is not None:
        return await answer_watch_home(watch_home, states)
    return None


async def _answer_with_llm(
    text: str,
    conversation_id: str | None,
    settings: Settings,
    frigate: CameraGateway,
    ai: AIProvider,
    conversations: ConversationStore,
    states: StateStore,
    started: float,
) -> ChatAnswer:
    messages: list[dict[str, object]] = [_system_message(settings)]
    if conversation_id is not None:
        # История — только финальные реплики user/assistant, без tool-сообщений.
        messages.extend(conversations.get(conversation_id))
    messages.append({"role": "user", "content": text})
    tools = tool_specs(settings.cloud_vision_cameras)

    rounds = 0
    while True:
        rounds += 1
        if rounds == settings.llm_max_tool_rounds + 1:
            logger.warning("Превышен лимит раундов LLM (лимит=%s)", settings.llm_max_tool_rounds)
            return ChatAnswer(_TOO_MANY_ROUNDS_REPLY, "error")
        try:
            turn = await ai.chat(messages, tools)
        except AIError as exc:
            logger.warning("Сбой AI-провайдера (%s, раундов=%s)", type(exc).__name__, rounds)
            return await _fallback_answer(text, frigate, states)
        if not turn.tool_calls:
            content = (turn.content or "").strip()
            if not content:
                logger.warning("AI-провайдер вернул пустой ответ (раундов=%s)", rounds)
                return ChatAnswer(_EMPTY_CONTENT_REPLY, "error")
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info("AI-ответ готов (раундов=%s, мс=%s)", rounds, elapsed_ms)
            return ChatAnswer(content, "ok")
        messages.append(_assistant_tool_message(turn))
        for call in turn.tool_calls:
            result = await _run_tool(
                call,
                frigate=frigate,
                ai=ai,
                cloud_vision_cameras=settings.cloud_vision_cameras,
                states=states,
            )
            logger.info("Инструмент %s выполнен (раунд=%s)", call.name, rounds)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
