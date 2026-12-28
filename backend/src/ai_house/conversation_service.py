"""Общий сценарий «текст → ответ мозга → опциональная озвучка».

Используется webchat, Telegram и speech-worker: без HTTP к собственному
webchat. Общая история диалога — ключ `main` в PostgreSQL. Ответы со
статусом ok/partial при `speak=True` ставятся в существующую очередь
`voice_messages` (проверки и коды статусов — как в прежнем API чата).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from ai_house.config import Settings
from ai_house.conversations import MAIN_CONVERSATION_KEY, ConversationStore
from ai_house.db import DatabaseError
from ai_house.debug_log import DebugLogger
from ai_house.frigate import CameraGateway
from ai_house.llm import AIProvider
from ai_house.notification_events import NotificationEventStore
from ai_house.service import ChatAnswer
from ai_house.states import StateStore
from ai_house.voice_messages import VoiceMessageStore
from ai_house.voice_tts import normalize_voice_text

logger = logging.getLogger(__name__)

VoiceQueueStatus = Literal["queued", "enqueue_failed", "disabled", "not_applicable"]


class AnswerFn(Protocol):
    """Сигнатура `brain.answer_with_ai` (для инъекции/тестов)."""

    async def __call__(
        self,
        text: str,
        conversation_key: str,
        settings: Settings,
        frigate: CameraGateway,
        ai: AIProvider | None,
        conversations: ConversationStore,
        states: StateStore,
        *,
        notifications: NotificationEventStore | None = None,
    ) -> ChatAnswer: ...


@dataclass(frozen=True)
class VoiceQueueResult:
    """Результат постановки ответа ассистента в очередь озвучки."""

    status: VoiceQueueStatus
    message_id: uuid.UUID | None = None
    truncated: bool | None = None


@dataclass(frozen=True)
class ConversationResult:
    """Ответ мозга и (если запрошено) результат постановки в voice_messages."""

    answer: ChatAnswer
    voice: VoiceQueueResult | None = None


async def handle_text_message(
    text: str,
    *,
    settings: Settings,
    frigate: CameraGateway,
    ai: AIProvider | None,
    conversations: ConversationStore,
    states: StateStore,
    notifications: NotificationEventStore | None,
    voice_messages: VoiceMessageStore | None,
    speak: bool = False,
    source: str = "webchat",
    conversation_key: str = MAIN_CONVERSATION_KEY,
    debug_log: DebugLogger | None = None,
    answer_fn: AnswerFn | None = None,
    now: datetime | None = None,
) -> ConversationResult:
    """Текст → ответ мозга (ключ main) → опционально очередь voice_messages."""
    if answer_fn is None:
        from ai_house.brain import answer_with_ai

        answer_fn = answer_with_ai
    answer = await answer_fn(
        text,
        conversation_key,
        settings,
        frigate,
        ai,
        conversations,
        states,
        notifications=notifications,
    )
    if not speak:
        return ConversationResult(answer=answer)
    return ConversationResult(
        answer=answer,
        voice=await enqueue_voice_reply(
            answer,
            settings=settings,
            voice_messages=voice_messages,
            source=source,
            debug_log=debug_log,
            now=now,
        ),
    )


async def enqueue_voice_reply(
    answer: ChatAnswer,
    *,
    settings: Settings,
    voice_messages: VoiceMessageStore | None,
    source: str,
    debug_log: DebugLogger | None = None,
    now: datetime | None = None,
) -> VoiceQueueResult:
    """Поставить ответ ассистента в voice_messages по тем же правилам, что webchat."""
    # Озвучиваются только ответы ассистента со статусом ok/partial.
    if answer.status == "error" or not answer.reply.strip():
        return VoiceQueueResult(status="not_applicable")
    if not settings.voice_notify_enabled:
        return VoiceQueueResult(status="disabled")
    normalized, truncated = normalize_voice_text(answer.reply, settings.voice_chat_max_text_length)
    if not normalized:
        return VoiceQueueResult(status="not_applicable")
    if voice_messages is None:
        logger.warning("Очередь голосовых сообщений не настроена")
        return VoiceQueueResult(status="enqueue_failed", truncated=truncated)
    try:
        message = await voice_messages.enqueue(source, normalized, now or datetime.now(tz=UTC))
    except DatabaseError as exc:
        logger.warning("Не удалось поставить озвучку ответа в очередь (%s)", type(exc).__name__)
        if debug_log is not None:
            await debug_log.warning(
                "chat_voice_enqueue_failed",
                details={
                    "voice_status": "enqueue_failed",
                    "error_type": type(exc).__name__,
                    "truncated": truncated,
                },
                dedup_key=f"chat_voice_enqueue:{type(exc).__name__}",
            )
        return VoiceQueueResult(status="enqueue_failed", truncated=truncated)
    return VoiceQueueResult(status="queued", message_id=message.id, truncated=truncated)
