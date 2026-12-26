"""Telegram-канал: клиент Bot API (long polling) и логика бота поверх того же AI-мозга.

Только личный текстовый чат: allowlist по числовому user id, команды /start и /help,
ответы из `answer_with_ai` (те же инструменты, vision-allowlist и fallback, что и в веб-чате).
Голос, фото, группы и webhook — вне этого модуля. Токен бота не логируется
и не попадает в тексты исключений.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import httpx

from ai_house.brain import answer_with_ai
from ai_house.config import Settings
from ai_house.conversations import ConversationStore
from ai_house.frigate import CameraGateway
from ai_house.llm import AIProvider

logger = logging.getLogger(__name__)

_DEFAULT_API_BASE_URL = "https://api.telegram.org"
_REQUEST_TIMEOUT_SECONDS = 30.0  # getMe/sendMessage
_POLL_TIMEOUT_MARGIN_SECONDS = 15  # запас поверх long polling timeout
_MESSAGE_LIMIT = 4000  # лимит Telegram — 4096, режем с запасом
_MAX_BACKOFF_SECONDS = 30.0
_API_ERROR_PAUSE_SECONDS = 5.0

_HELP_REPLY = (
    "Я AI House — домашний помощник. Спросите, например: «Сколько человек в зале?» "
    "или «Что сейчас на улице?». Можно задавать и общие вопросы. "
    "Пока я понимаю только текстовые сообщения."
)
_ONLY_TEXT_REPLY = "Пока я понимаю только текстовые сообщения."


class TelegramError(Exception):
    """Базовая ошибка Telegram-канала. Токен бота в сообщение не попадает."""


class TelegramUnavailableError(TelegramError):
    """Telegram API недоступен: сеть, таймаут, HTTP 5xx или 429."""


class TelegramAPIError(TelegramError):
    """Telegram API отклонил запрос (HTTP 4xx или ok=false)."""

    def __init__(self, message: str, *, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


def _is_int(value: object) -> bool:
    """JSON-число, но не bool (в Python bool — подтип int)."""
    return isinstance(value, int) and not isinstance(value, bool)


class TelegramAPI:
    """Клиент Telegram Bot API (raw HTTP через httpx, без SDK).

    URL методов — `/bot<token>/<method>` (стандарт Bot API: префикс `bot` обязателен).
    httpx-клиент можно подменить (client/transport) — для тестов без сети.
    """

    def __init__(
        self,
        bot_token: str,
        *,
        base_url: str = _DEFAULT_API_BASE_URL,
        proxy_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = bot_token
        self._owns_client = client is None
        self._http = client or httpx.AsyncClient(
            base_url=base_url,
            proxy=proxy_url,
            transport=transport,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def get_me(self) -> dict[str, object]:
        """Информация о боте (getMe) — проверка токена при старте."""
        result = await self._call("getMe", {}, timeout=_REQUEST_TIMEOUT_SECONDS)
        if not isinstance(result, dict):
            raise TelegramAPIError("getMe вернул неожиданный формат ответа")
        return result

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, object]]:
        """Новые обновления (getUpdates, long polling); только сообщения."""
        payload: dict[str, object] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        result = await self._call(
            "getUpdates", payload, timeout=timeout + _POLL_TIMEOUT_MARGIN_SECONDS
        )
        if not isinstance(result, list) or not all(isinstance(u, dict) for u in result):
            raise TelegramAPIError("getUpdates вернул неожиданный формат ответа")
        return result

    async def send_message(self, chat_id: int, text: str) -> None:
        """Отправить текстовое сообщение (без parse_mode — простой текст, безопасно)."""
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        await self._call("sendMessage", payload, timeout=_REQUEST_TIMEOUT_SECONDS)

    async def _call(self, method: str, payload: dict[str, object], *, timeout: float) -> object:
        """POST `/bot<token>/<method>` → result из `{"ok": true, "result": ...}`.

        Сеть/таймаут/5xx/429 → TelegramUnavailableError; HTTP 4xx и ok=false →
        TelegramAPIError. В логи и исключения токен не попадает.
        """
        try:
            response = await self._http.post(
                f"/bot{self._token}/{method}", json=payload, timeout=timeout
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Telegram API недоступен (метод=%s, ошибка=%s)", method, type(exc).__name__
            )
            raise TelegramUnavailableError("Telegram API не отвечает") from exc
        if response.status_code == 429 or response.status_code >= 500:
            logger.warning("Telegram API: HTTP %s (метод=%s)", response.status_code, method)
            raise TelegramUnavailableError(f"Telegram API вернул HTTP {response.status_code}")
        if response.status_code >= 400:
            raise self._request_error(method, response)
        try:
            body = response.json()
        except ValueError as exc:
            raise TelegramAPIError("Telegram API вернул невалидный JSON") from exc
        if not isinstance(body, dict):
            raise TelegramAPIError("Telegram API вернул неожиданный формат ответа")
        if body.get("ok") is not True:
            error_code = body.get("error_code")
            description = body.get("description")
            message = f"Telegram API отклонил запрос {method}"
            if isinstance(description, str) and description:
                message = f"{message}: {description}"
            raise TelegramAPIError(message, error_code=error_code if _is_int(error_code) else None)
        return body.get("result")

    @staticmethod
    def _request_error(method: str, response: httpx.Response) -> TelegramAPIError:
        """HTTP 4xx: код и краткое описание из тела, если оно читается. Токена здесь нет."""
        message = f"Telegram API вернул HTTP {response.status_code} на {method}"
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            description = body.get("description")
            if isinstance(description, str) and description:
                message = f"{message}: {description}"
        return TelegramAPIError(message, error_code=response.status_code)


class SendMessageGateway(Protocol):
    """Минимальный интерфейс отправки — позволяет подменять TelegramAPI в тестах."""

    async def send_message(self, chat_id: int, text: str) -> None: ...


class TelegramBot:
    """Логика бота: allowlist, команды, текст → тот же AI-мозг, история по чату.

    Общие объекты (Frigate, AI-провайдер, история) — на процесс; ключ истории —
    `tg_<chat_id>`.
    """

    def __init__(
        self,
        api: SendMessageGateway,
        settings: Settings,
        frigate: CameraGateway,
        ai: AIProvider | None,
        conversations: ConversationStore,
    ) -> None:
        self._api = api
        self._settings = settings
        self._frigate = frigate
        self._ai = ai
        self._conversations = conversations
        self._allowed_user_ids = settings.telegram_allowed_user_ids

    async def handle_update(self, update: dict[str, object]) -> None:
        message = update.get("message")
        if not isinstance(message, dict):
            return  # не-сообщения (callback_query и т.п.) игнорируем
        author = message.get("from")
        author_id = author.get("id") if isinstance(author, dict) else None
        if not _is_int(author_id) or author_id not in self._allowed_user_ids:
            # Без текста и имени в логе: только факт.
            logger.warning("Telegram: сообщение от неразрешённого пользователя — игнорируется")
            return
        chat = message.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if not _is_int(chat_id):
            return
        text = message.get("text")
        if not isinstance(text, str):
            await self._send(chat_id, _ONLY_TEXT_REPLY)  # стикеры, фото, голос
            return
        stripped = text.strip()
        if not stripped:
            await self._send(chat_id, _ONLY_TEXT_REPLY)
            return
        if stripped.split(None, 1)[0].lower() in ("/start", "/help"):
            await self._send(chat_id, _HELP_REPLY)  # подсказка без LLM и без истории
            return
        conversation_id = f"tg_{chat_id}"
        answer = await answer_with_ai(
            stripped,
            conversation_id,
            self._settings,
            self._frigate,
            self._ai,
            self._conversations,
        )
        # Статус ok/partial/error не меняет факт отправки: текст ответа уже честный.
        await self._send(chat_id, answer.reply)

    async def _send(self, chat_id: int, text: str) -> None:
        for part in split_message(text):
            await self._api.send_message(chat_id, part)


def split_message(text: str, limit: int = _MESSAGE_LIMIT) -> list[str]:
    """Разбивает текст на части длиной не более `limit` символов (без пустых).

    Режет по последнему переносу строки, затем по последнему пробелу в пределах
    лимита, иначе — жёстко. Точное разбиение: `"".join(parts) == text`.
    """
    if limit < 1:
        raise ValueError("limit должен быть положительным")
    if not text:
        return []
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[: limit + 1]
        cut = window.rfind("\n")
        if cut < 1:
            # Пробел ищем без символа на позиции limit: он откроет следующую часть.
            cut = window[:-1].rfind(" ") + 1
            if cut < 1:
                cut = limit
        parts.append(rest[:cut])
        rest = rest[cut:]
    parts.append(rest)
    return parts


async def poll_forever(
    api: TelegramAPI,
    handler: Callable[[dict[str, object]], Awaitable[None]],
    poll_timeout: int,
    *,
    stop_event: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Long polling: getUpdates → обработка; сбои не останавливают цикл.

    offset сдвигается сразу после получения обновления (`update_id + 1`) — сбой
    обработчика не приводит к вечному повтору. TelegramUnavailableError —
    экспоненциальный backoff 1→2→…→30 с (сброс после успеха); TelegramAPIError
    (например, 409 при втором поллинге) — пауза 5 с. Остановка — stop_event.
    """
    offset: int | None = None
    backoff_seconds = 1.0
    while stop_event is None or not stop_event.is_set():
        try:
            updates = await api.get_updates(offset, poll_timeout)
        except TelegramUnavailableError:
            logger.warning("Telegram недоступен — повтор через %.0f с", backoff_seconds)
            await sleep(backoff_seconds)
            backoff_seconds = min(backoff_seconds * 2, _MAX_BACKOFF_SECONDS)
            continue
        except TelegramAPIError as exc:
            logger.warning(
                "Telegram API ошибка (код=%s) — пауза %.0f с",
                exc.error_code,
                _API_ERROR_PAUSE_SECONDS,
            )
            await sleep(_API_ERROR_PAUSE_SECONDS)
            continue
        backoff_seconds = 1.0
        for update in updates:
            update_id = update.get("update_id")
            if _is_int(update_id):
                offset = update_id + 1
            try:
                await handler(update)
            except Exception as exc:  # сбой обработчика не должен ронять цикл
                logger.warning("Telegram: сбой обработки обновления (%s)", type(exc).__name__)
