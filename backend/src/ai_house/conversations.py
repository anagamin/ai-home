"""История диалогов в памяти: последние реплики, TTL и вытеснение (LRU)."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

_MAX_MESSAGES = 12  # последние user/assistant-сообщения на диалог
_MAX_CONVERSATIONS = 200
_TTL_SECONDS = 24 * 3600.0


@dataclass(frozen=True)
class _Conversation:
    expires_at: float
    messages: tuple[dict[str, str], ...]


class ConversationStore:
    """Хранит последние сообщения user/assistant по conversation_id.

    Только финальные реплики (без tool-сообщений). Ограничения: ``max_messages``
    на диалог, ``max_conversations`` диалогов с вытеснением давно не используемых,
    TTL ``ttl_seconds``. Асинхронно-потокобезопасно в рамках одного event loop.
    """

    def __init__(
        self,
        *,
        max_messages: int = _MAX_MESSAGES,
        max_conversations: int = _MAX_CONVERSATIONS,
        ttl_seconds: float = _TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_messages = max_messages
        self._max_conversations = max_conversations
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._conversations: OrderedDict[str, _Conversation] = OrderedDict()

    def get(self, conversation_id: str) -> list[dict[str, str]]:
        """Сообщения диалога (копия); неизвестный или просроченный — пустой список."""
        entry = self._conversations.get(conversation_id)
        if entry is None:
            return []
        if self._clock() >= entry.expires_at:
            del self._conversations[conversation_id]
            return []
        self._conversations.move_to_end(conversation_id)
        return [dict(message) for message in entry.messages]

    def append_exchange(self, conversation_id: str, user_text: str, assistant_reply: str) -> None:
        """Добавляет обмен user/assistant, продлевает TTL и вытесняет лишние диалоги."""
        entry = self._conversations.get(conversation_id)
        now = self._clock()
        if entry is not None and now >= entry.expires_at:
            entry = None  # просроченный диалог начинается заново
        messages = list(entry.messages if entry else ())
        messages.append({"role": "user", "content": user_text})
        messages.append({"role": "assistant", "content": assistant_reply})
        if len(messages) > self._max_messages:
            messages = messages[-self._max_messages :]
        self._conversations[conversation_id] = _Conversation(
            expires_at=now + self._ttl_seconds,
            messages=tuple(messages),
        )
        self._conversations.move_to_end(conversation_id)
        while len(self._conversations) > self._max_conversations:
            self._conversations.popitem(last=False)
