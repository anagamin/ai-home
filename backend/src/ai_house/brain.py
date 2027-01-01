"""Оркестратор чата: LLM с инструментами, история диалога и детерминированный fallback."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from ai_house.config import Settings
from ai_house.conversations import ConversationStore
from ai_house.db import DatabaseError
from ai_house.frigate import CameraGateway
from ai_house.intents import WatchHomeAction, parse_count_request, parse_watch_home_request
from ai_house.llm import CHAT_SYSTEM_PROMPT, AIError, AIProvider, AssistantTurn, ToolCall
from ai_house.notification_events import NotificationEventStore
from ai_house.service import ChatAnswer, answer_chat, answer_watch_home
from ai_house.states import WATCH_HOME, StateStore
from ai_house.tools import SET_WATCH_HOME_NAME, execute_tool, tool_specs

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


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


def _degrade_history_status(answer: ChatAnswer, history_failed: bool) -> ChatAnswer:
    """Сбой чтения истории понижает ok → partial; partial/error не меняются."""
    if history_failed and answer.status == "ok":
        return ChatAnswer(answer.reply, "partial")
    return answer


def _system_message(settings: Settings) -> dict[str, str]:
    """Системный промпт: базовые правила, дополнение из env (если есть), дата/время дома."""
    now = datetime.now(tz=settings.house_timezone)
    parts = [CHAT_SYSTEM_PROMPT]
    if settings.llm_system_prompt_extra:
        parts.append(settings.llm_system_prompt_extra)
    parts.append(f"Текущие дата и время: {now:%d.%m.%Y, %H:%M}.")
    return {"role": "system", "content": "\n\n".join(parts)}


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
    notifications: NotificationEventStore | None = None,
    house_timezone: ZoneInfo | None = None,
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
            notifications=notifications,
            house_timezone=house_timezone,
        )
    except Exception as exc:  # сбой инструмента не должен ронять весь запрос
        logger.warning("Инструмент %s завершился сбоем (%s)", call.name, type(exc).__name__)
        return json.dumps(
            {"ok": False, "error": "внутренняя ошибка инструмента"}, ensure_ascii=False
        )


def _watch_home_change_confirmed(result_json: str, action: WatchHomeAction) -> bool:
    """Результат set_watch_home подтверждает намерение действия enable/disable."""
    try:
        result: object = json.loads(result_json)
    except ValueError:
        return False
    if not isinstance(result, dict) or result.get("ok") is not True:
        return False
    state = result.get("state")
    if not isinstance(state, dict) or state.get("key") != WATCH_HOME:
        return False
    value = state.get("value")
    if not isinstance(value, bool):
        return False
    return value is (action == "enable")


async def answer_with_ai(
    text: str,
    conversation_key: str,
    settings: Settings,
    frigate: CameraGateway,
    ai: AIProvider | None,
    conversations: ConversationStore,
    states: StateStore,
    notifications: NotificationEventStore | None = None,
) -> ChatAnswer:
    """Ответ на сообщение пользователя.

    Основной путь — LLM с инструментами; при её отсутствии или сбое —
    детерминированные ответы (подсчёт людей, слежение за домом) или честное
    сообщение об ограничении. Обмен сохраняется в историю при статусе
    ok/partial (включая fallback). Сбой чтения истории не мешает ответу
    (ответ формируется без истории), но понижает статус ok → partial;
    сбой записи также переводит статус ok → partial; ответ пользователю
    отдаётся, partial остаётся partial, error не меняется.
    """
    started = time.monotonic()
    if ai is None:
        answer = await _answer_without_ai(text, frigate, states)
    else:
        answer = await _answer_with_llm(
            text,
            conversation_key,
            settings,
            frigate,
            ai,
            conversations,
            states,
            started,
            notifications=notifications,
        )
    if answer.status in ("ok", "partial"):
        try:
            await conversations.append_exchange(conversation_key, text, answer.reply, _utcnow())
        except DatabaseError as exc:
            logger.warning("Не удалось сохранить историю диалога (%s)", type(exc).__name__)
            if answer.status == "ok":
                answer = ChatAnswer(answer.reply, "partial")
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
    conversation_key: str,
    settings: Settings,
    frigate: CameraGateway,
    ai: AIProvider,
    conversations: ConversationStore,
    states: StateStore,
    started: float,
    *,
    notifications: NotificationEventStore | None = None,
) -> ChatAnswer:
    messages: list[dict[str, object]] = [_system_message(settings)]
    history_failed = False
    try:
        # История — только финальные реплики user/assistant, без tool-сообщений.
        history = await conversations.get(conversation_key, _utcnow())
    except DatabaseError as exc:
        logger.warning("Не удалось прочитать историю диалога (%s)", type(exc).__name__)
        history_failed = True
        history = []
    messages.extend(history)
    messages.append({"role": "user", "content": text})
    tools = tool_specs(settings.cloud_vision_cameras, notifications=notifications)
    watch_action = parse_watch_home_request(text)
    watch_intent: WatchHomeAction | None = (
        watch_action if watch_action in ("enable", "disable") else None
    )
    watch_confirmed = False

    def finalize(answer: ChatAnswer) -> ChatAnswer:
        return _degrade_history_status(answer, history_failed)

    rounds = 0
    while True:
        rounds += 1
        if rounds == settings.llm_max_tool_rounds + 1:
            logger.warning("Превышен лимит раундов LLM (лимит=%s)", settings.llm_max_tool_rounds)
            if watch_intent is not None and watch_confirmed:
                return finalize(await answer_watch_home(watch_intent, states))
            return finalize(ChatAnswer(_TOO_MANY_ROUNDS_REPLY, "error"))
        try:
            turn = await ai.chat(messages, tools)
        except AIError as exc:
            logger.warning("Сбой AI-провайдера (%s, раундов=%s)", type(exc).__name__, rounds)
            return finalize(await _fallback_answer(text, frigate, states))
        if not turn.tool_calls:
            content = (turn.content or "").strip()
            if watch_intent is not None and not watch_confirmed:
                logger.warning(
                    "LLM-ответ не подтверждён изменением %s (действие=%s)",
                    WATCH_HOME,
                    watch_intent,
                )
                return finalize(await answer_watch_home(watch_intent, states))
            if not content:
                logger.warning("AI-провайдер вернул пустой ответ (раундов=%s)", rounds)
                return finalize(ChatAnswer(_EMPTY_CONTENT_REPLY, "error"))
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.info("AI-ответ готов (раундов=%s, мс=%s)", rounds, elapsed_ms)
            return finalize(ChatAnswer(content, "ok"))
        messages.append(_assistant_tool_message(turn))
        for call in turn.tool_calls:
            result = await _run_tool(
                call,
                frigate=frigate,
                ai=ai,
                cloud_vision_cameras=settings.cloud_vision_cameras,
                states=states,
                notifications=notifications,
                house_timezone=settings.house_timezone,
            )
            logger.info("Инструмент %s выполнен (раунд=%s)", call.name, rounds)
            if call.name == SET_WATCH_HOME_NAME and watch_intent is not None:
                watch_confirmed = _watch_home_change_confirmed(result, watch_intent)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
