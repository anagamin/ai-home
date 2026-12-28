"""Telegram-канал: клиент Bot API (long polling, sendPhoto) и логика бота поверх того же AI-мозга.

Только личный текстовый чат: allowlist по числовому user id, команды /start и /help,
ответы из `answer_with_ai` (те же инструменты, vision-allowlist и fallback, что и в веб-чате).
Голос, фото и группы в чате бота, webhook — вне этого модуля.
`TelegramAPI.send_photo` использует воркер уведомлений Frigate (`ai_house.frigate_notifier`).
Токен бота не логируется и не попадает в тексты исключений.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx

from ai_house.brain import answer_with_ai
from ai_house.config import Settings
from ai_house.conversation_service import handle_text_message
from ai_house.conversations import MAIN_CONVERSATION_KEY, ConversationStore
from ai_house.frigate import CameraGateway
from ai_house.llm import AIProvider
from ai_house.notification_events import NotificationEventStore
from ai_house.states import StateStore

logger = logging.getLogger(__name__)

_DEFAULT_API_BASE_URL = "https://api.telegram.org"
_REQUEST_TIMEOUT_SECONDS = 30.0  # getMe/sendMessage
# Медиа (sendPhoto/sendVideo) грузится дольше текста: клипы до нескольких МБ.
_MEDIA_REQUEST_TIMEOUT_SECONDS = 60.0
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
    """Telegram API недоступен: сеть, таймаут, HTTP 5xx или 429.

    При HTTP 429 `retry_after` — пауза из `parameters.retry_after` тела ответа
    (секунды), если она там есть и положительна; иначе None.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TelegramAPIError(TelegramError):
    """Telegram API отклонил запрос (HTTP 4xx или ok=false)."""

    def __init__(self, message: str, *, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class TelegramPollStatus:
    """Событие состояния long polling для диагностики (без текста исключений)."""

    state: Literal["error", "recovered"]
    error_type: str | None = None
    error_code: int | None = None


PollStatusCallback = Callable[[TelegramPollStatus], Awaitable[None]]


def _is_int(value: object) -> bool:
    """JSON-число, но не bool (в Python bool — подтип int)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_retry_after(response: httpx.Response) -> float | None:
    """`parameters.retry_after` из тела ответа 429, если это число > 0; иначе None.

    Невалидное/отсутствующее тело и некорректные значения не ломают обработку
    ошибки — просто считаем паузу неизвестной (None).
    """
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    parameters = body.get("parameters")
    if not isinstance(parameters, dict):
        return None
    value = parameters.get("retry_after")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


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

    async def send_photo(
        self,
        chat_id: int,
        image: bytes,
        caption: str,
        *,
        filename: str = "snapshot.jpg",
        mime_type: str = "image/jpeg",
    ) -> None:
        """Отправить фото с подписью (multipart/form-data, без parse_mode).

        Снимки и кадры камер Frigate владельцем разрешены; caption — короткая
        подпись нашего формата. Разбор ответа и ошибки — те же, что у `_call`.
        """
        await self._send_media(
            "sendPhoto",
            "photo",
            chat_id,
            image,
            caption,
            filename=filename,
            mime_type=mime_type,
        )

    async def send_video(
        self,
        chat_id: int,
        video: bytes,
        caption: str,
        *,
        filename: str = "video.mp4",
        mime_type: str = "video/mp4",
    ) -> None:
        """Отправить видео с подписью (multipart/form-data, без parse_mode).

        Используется воркером уведомлений Frigate для клипов эпизодов.
        """
        await self._send_media(
            "sendVideo",
            "video",
            chat_id,
            video,
            caption,
            filename=filename,
            mime_type=mime_type,
        )

    async def _send_media(
        self,
        method: str,
        field: str,
        chat_id: int,
        payload: bytes,
        caption: str,
        *,
        filename: str,
        mime_type: str,
    ) -> None:
        """Общий multipart-запрос Bot API (sendPhoto/sendVideo).

        Сеть/таймаут → TelegramUnavailableError; разбор ответа — `_interpret_response`.
        """
        try:
            response = await self._http.post(
                f"/bot{self._token}/{method}",
                data={"chat_id": str(chat_id), "caption": caption},
                files={field: (filename, payload, mime_type)},
                timeout=_MEDIA_REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Telegram API недоступен (метод=%s, ошибка=%s)", method, type(exc).__name__
            )
            raise TelegramUnavailableError("Telegram API не отвечает") from exc
        self._interpret_response(method, response)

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
        return self._interpret_response(method, response)

    @staticmethod
    def _interpret_response(method: str, response: httpx.Response) -> object:
        """Общий разбор ответа Bot API: код HTTP + `{"ok": ..., "result": ...}`.

        Без токена: в сообщения попадают только метод и код/описание ошибки.
        """
        if response.status_code == 429 or response.status_code >= 500:
            logger.warning("Telegram API: HTTP %s (метод=%s)", response.status_code, method)
            raise TelegramUnavailableError(
                f"Telegram API вернул HTTP {response.status_code}",
                retry_after=_parse_retry_after(response) if response.status_code == 429 else None,
            )
        if response.status_code >= 400:
            raise TelegramAPI._request_error(method, response)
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
    """Логика бота: только личные чаты, allowlist, команды, текст → AI-мозг.

    Общие объекты (Frigate, AI-провайдер, история, состояния) — на процесс;
    история общая с веб-чатом — ключ `main` (все разрешённые личные чаты).
    Сообщения из групп/каналов игнорируются целиком: без ответа, без LLM и
    инструментов, в логе только факт.
    """

    def __init__(
        self,
        api: SendMessageGateway,
        settings: Settings,
        frigate: CameraGateway,
        ai: AIProvider | None,
        conversations: ConversationStore,
        states: StateStore,
        *,
        notification_events: NotificationEventStore | None = None,
    ) -> None:
        self._api = api
        self._settings = settings
        self._frigate = frigate
        self._ai = ai
        self._conversations = conversations
        self._states = states
        self._notifications = notification_events
        self._allowed_user_ids = settings.telegram_allowed_user_ids

    async def handle_update(self, update: dict[str, object]) -> None:
        message = update.get("message")
        if not isinstance(message, dict):
            return  # не-сообщения (callback_query и т.п.) игнорируем
        chat = message.get("chat")
        if not isinstance(chat, dict) or chat.get("type") != "private":
            # Только личные чаты: группы/супергруппы/каналы игнорируем до любых
            # ответов и вызовов LLM. В логе только факт, без текста сообщения.
            logger.warning("Telegram: обновление не из личного чата — игнорируется")
            return
        author = message.get("from")
        author_id = author.get("id") if isinstance(author, dict) else None
        if not _is_int(author_id) or author_id not in self._allowed_user_ids:
            # Без текста и имени в логе: только факт.
            logger.warning("Telegram: сообщение от неразрешённого пользователя — игнорируется")
            return
        chat_id = chat.get("id")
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
        result = await handle_text_message(
            stripped,
            settings=self._settings,
            frigate=self._frigate,
            ai=self._ai,
            conversations=self._conversations,
            states=self._states,
            notifications=self._notifications,
            voice_messages=None,
            speak=False,
            source="telegram",
            answer_fn=answer_with_ai,
            conversation_key=MAIN_CONVERSATION_KEY,
        )
        # Статус ok/partial/error не меняет факт отправки: текст ответа уже честный.
        await self._send(chat_id, result.answer.reply)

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


async def _emit_poll_status(
    on_status: PollStatusCallback | None, status: TelegramPollStatus
) -> None:
    if on_status is None:
        return
    try:
        await on_status(status)
    except Exception as exc:  # диагностика не должна ломать polling
        logger.warning("Telegram: сбой обработчика состояния polling (%s)", type(exc).__name__)


async def poll_forever(
    api: TelegramAPI,
    handler: Callable[[dict[str, object]], Awaitable[None]],
    poll_timeout: int,
    *,
    stop_event: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_status: PollStatusCallback | None = None,
) -> None:
    """Long polling: getUpdates → обработка; сбои не останавливают цикл.

    offset сдвигается сразу после получения обновления (`update_id + 1`) — сбой
    обработчика не приводит к вечному повтору. TelegramUnavailableError —
    экспоненциальный backoff 1→2→…→30 с (сброс после успеха); TelegramAPIError
    (например, 409 при втором поллинге) — пауза 5 с. Остановка — stop_event.
    Опциональный `on_status` получает события серии ошибок для диагностики:
    первая ошибка, смена типа/кода ошибки и восстановление после успеха
    (повторы той же ошибки не дублируются).
    """
    offset: int | None = None
    backoff_seconds = 1.0
    last_error_signature: tuple[str, int | None] | None = None
    while stop_event is None or not stop_event.is_set():
        try:
            updates = await api.get_updates(offset, poll_timeout)
        except TelegramUnavailableError as exc:
            error_type = type(exc).__name__
            signature = (error_type, None)
            if signature != last_error_signature:
                last_error_signature = signature
                await _emit_poll_status(
                    on_status, TelegramPollStatus("error", error_type=error_type)
                )
            logger.warning("Telegram недоступен — повтор через %.0f с", backoff_seconds)
            await sleep(backoff_seconds)
            backoff_seconds = min(backoff_seconds * 2, _MAX_BACKOFF_SECONDS)
            continue
        except TelegramAPIError as exc:
            error_type = type(exc).__name__
            signature = (error_type, exc.error_code)
            if signature != last_error_signature:
                last_error_signature = signature
                await _emit_poll_status(
                    on_status,
                    TelegramPollStatus("error", error_type=error_type, error_code=exc.error_code),
                )
            logger.warning(
                "Telegram API ошибка (код=%s) — пауза %.0f с",
                exc.error_code,
                _API_ERROR_PAUSE_SECONDS,
            )
            await sleep(_API_ERROR_PAUSE_SECONDS)
            continue
        if last_error_signature is not None:
            last_error_signature = None
            await _emit_poll_status(on_status, TelegramPollStatus("recovered"))
        backoff_seconds = 1.0
        for update in updates:
            update_id = update.get("update_id")
            if _is_int(update_id):
                offset = update_id + 1
            try:
                await handler(update)
            except Exception as exc:  # сбой обработчика не должен ронять цикл
                logger.warning("Telegram: сбой обработки обновления (%s)", type(exc).__name__)
