"""Тесты Telegram-канала: клиент Bot API, логика бота, split_message и long polling.

Всё без сети: TelegramAPI — через httpx.MockTransport, боту — FakeTelegramAPI,
AI — FakeAIProvider, Frigate — FakeCameraGateway из conftest.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

import httpx
import pytest
from conftest import FakeAIProvider, FakeCameraGateway, make_settings, text_turn

from ai_house.conversations import ConversationStore
from ai_house.telegram import (
    TelegramAPI,
    TelegramAPIError,
    TelegramBot,
    TelegramUnavailableError,
    poll_forever,
    split_message,
)

TOKEN = "123456:TEST-TOKEN"
BASE_URL = "https://api.telegram.org"
ALLOWED_ID = 111
CHAT_ID = 222
ONLY_TEXT_REPLY = "Пока я понимаю только текстовые сообщения."


def ok(result: object) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


def make_api(handler, **kwargs) -> TelegramAPI:
    return TelegramAPI(TOKEN, transport=httpx.MockTransport(handler), **kwargs)


class FakeTelegramAPI:
    """Подменяет TelegramAPI в тестах бота: пишет отправленные сообщения."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append((chat_id, text))


def make_update(
    text: object = None,
    *,
    user_id: int = ALLOWED_ID,
    chat_id: int = CHAT_ID,
    update_id: int = 1,
    with_message: bool = True,
) -> dict[str, object]:
    message: dict[str, object] = {"from": {"id": user_id}, "chat": {"id": chat_id}}
    if text is not None:
        message["text"] = text
    update: dict[str, object] = {"update_id": update_id}
    if with_message:
        update["message"] = message
    return update


def make_bot(
    ai: FakeAIProvider | None = None,
    frigate: FakeCameraGateway | None = None,
    conversations: ConversationStore | None = None,
    *,
    allowed_user_ids: frozenset[int] = frozenset({ALLOWED_ID}),
) -> tuple[TelegramBot, FakeTelegramAPI]:
    api = FakeTelegramAPI()
    bot = TelegramBot(
        api,
        make_settings(telegram_allowed_user_ids=allowed_user_ids),
        frigate or FakeCameraGateway(),
        ai,
        conversations or ConversationStore(),
    )
    return bot, api


# --- TelegramAPI (raw Bot API через MockTransport) ---


def test_get_me_request_and_result() -> None:
    requests: list[httpx.Request] = []
    me = {"id": 42, "is_bot": True, "username": "ai_house_bot"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ok(me)

    api = make_api(handler)
    assert asyncio.run(api.get_me()) == me
    request = requests[0]
    # Bot API требует префикс `bot`: https://api.telegram.org/bot<token>/getMe.
    assert request.url == f"{BASE_URL}/bot{TOKEN}/getMe"
    assert request.url.path.startswith(f"/bot{TOKEN}/")
    assert request.method == "POST"
    assert json.loads(request.content) == {}


def test_get_updates_request_body() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ok([])

    api = make_api(handler)
    assert asyncio.run(api.get_updates(None, 25)) == []
    request = requests[0]
    assert request.url == f"{BASE_URL}/bot{TOKEN}/getUpdates"
    assert request.url.path.startswith(f"/bot{TOKEN}/")
    assert json.loads(request.content) == {"timeout": 25, "allowed_updates": ["message"]}


def test_get_updates_with_offset() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ok([])

    api = make_api(handler)
    asyncio.run(api.get_updates(42, 10))
    body = json.loads(requests[0].content)
    assert body == {"timeout": 10, "allowed_updates": ["message"], "offset": 42}


def test_get_updates_unexpected_result_shape() -> None:
    api = make_api(lambda _: ok({"not": "a list"}))
    with pytest.raises(TelegramAPIError):
        asyncio.run(api.get_updates(None, 25))


def test_send_message_request_body() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ok({"message_id": 1})

    api = make_api(handler)
    asyncio.run(api.send_message(CHAT_ID, "привет"))
    request = requests[0]
    assert request.url == f"{BASE_URL}/bot{TOKEN}/sendMessage"
    assert request.url.path.startswith(f"/bot{TOKEN}/")
    body = json.loads(request.content)
    assert body == {"chat_id": CHAT_ID, "text": "привет", "disable_web_page_preview": True}
    assert "parse_mode" not in body  # простой текст, без разметки


def test_ok_false_raises_api_error_without_token() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"},
        )

    api = make_api(handler)
    with pytest.raises(TelegramAPIError) as exc_info:
        asyncio.run(api.send_message(CHAT_ID, "привет"))
    assert exc_info.value.error_code == 400
    assert "chat not found" in str(exc_info.value)
    assert TOKEN not in str(exc_info.value)


def test_http_409_conflict_raises_api_error() -> None:
    api = make_api(lambda _: httpx.Response(409, json={"ok": False, "error_code": 409}))
    with pytest.raises(TelegramAPIError) as exc_info:
        asyncio.run(api.get_updates(None, 25))
    assert exc_info.value.error_code == 409


def test_http_404_raises_api_error_without_token() -> None:
    # Регрессия: без префикса `bot` в URL Telegram отвечает 404.
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"ok": False, "description": "Not Found"})

    api = make_api(handler)
    with pytest.raises(TelegramAPIError) as exc_info:
        asyncio.run(api.get_me())
    assert exc_info.value.error_code == 404
    assert TOKEN not in str(exc_info.value)


def test_http_5xx_and_429_raise_unavailable() -> None:
    for status in (429, 500, 503):
        api = make_api(lambda _, status=status: httpx.Response(status, json={}))
        with pytest.raises(TelegramUnavailableError):
            asyncio.run(api.get_updates(None, 25))


def test_network_error_raises_unavailable_without_token() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    api = make_api(handler)
    with pytest.raises(TelegramUnavailableError) as exc_info:
        asyncio.run(api.get_me())
    assert TOKEN not in str(exc_info.value)


def test_invalid_json_raises_api_error() -> None:
    api = make_api(lambda _: httpx.Response(200, text="не json"))
    with pytest.raises(TelegramAPIError):
        asyncio.run(api.get_me())


def test_custom_base_url() -> None:
    requests: list[httpx.Request] = []
    api = make_api(
        lambda request: (requests.append(request), ok({}))[1],
        base_url="http://localhost:8081",
    )
    asyncio.run(api.get_me())
    assert str(requests[0].url).startswith("http://localhost:8081/")


def test_proxy_url_client_closes_cleanly() -> None:
    # Прокси проверяется только на уровне конструктора: реальное соединение в тестах не нужно.
    api = TelegramAPI(TOKEN, proxy_url="http://10.77.0.1:8888")
    asyncio.run(api.aclose())


# --- TelegramBot: handle_update ---


def test_handle_update_allowed_user_gets_ai_answer() -> None:
    ai = FakeAIProvider([text_turn("Ответ мозга.")])
    conversations = ConversationStore()
    bot, api = make_bot(ai=ai, conversations=conversations)

    asyncio.run(bot.handle_update(make_update("Сколько человек в зале?")))

    assert api.sent == [(CHAT_ID, "Ответ мозга.")]
    # AI получил сообщение пользователя.
    messages = ai.chat_calls[0][0]
    assert {"role": "user", "content": "Сколько человек в зале?"} in messages
    # Обмен сохранён в историю под ключом tg_<chat_id>.
    stored = conversations.get(f"tg_{CHAT_ID}")
    assert {"role": "user", "content": "Сколько человек в зале?"} in stored
    assert {"role": "assistant", "content": "Ответ мозга."} in stored


def test_handle_update_denied_user_gets_nothing() -> None:
    ai = FakeAIProvider()
    bot, api = make_bot(ai=ai)

    asyncio.run(bot.handle_update(make_update("привет", user_id=999)))

    assert api.sent == []
    assert ai.chat_calls == []


def test_handle_update_author_id_not_int_ignored() -> None:
    bot, api = make_bot()
    for bad in ("111", None, True):
        update: dict[str, object] = {
            "update_id": 1,
            "message": {"from": {"id": bad}, "chat": {"id": CHAT_ID}, "text": "привет"},
        }
        asyncio.run(bot.handle_update(update))
    assert api.sent == []


def test_handle_update_without_message_ignored() -> None:
    bot, api = make_bot()
    asyncio.run(bot.handle_update({"update_id": 1}))  # нет message
    asyncio.run(bot.handle_update(make_update(with_message=False)))
    asyncio.run(bot.handle_update({"update_id": 2, "message": "не словарь"}))
    assert api.sent == []


def test_handle_update_chat_id_missing_ignored() -> None:
    bot, api = make_bot()
    update: dict[str, object] = {
        "update_id": 1,
        "message": {"from": {"id": ALLOWED_ID}, "text": "привет"},
    }
    asyncio.run(bot.handle_update(update))
    assert api.sent == []


def test_handle_update_non_text_gets_hint() -> None:
    ai = FakeAIProvider()
    bot, api = make_bot(ai=ai)
    for text in (None, 123, True):  # None = стикер/фото/голос без поля text
        asyncio.run(bot.handle_update(make_update(text=text)))
    assert api.sent == [(CHAT_ID, ONLY_TEXT_REPLY)] * 3
    assert ai.chat_calls == []


def test_handle_update_empty_text_gets_hint() -> None:
    ai = FakeAIProvider()
    bot, api = make_bot(ai=ai)
    asyncio.run(bot.handle_update(make_update("   ")))
    assert api.sent == [(CHAT_ID, ONLY_TEXT_REPLY)]
    assert ai.chat_calls == []


def test_handle_update_start_and_help_reply_without_ai() -> None:
    ai = FakeAIProvider()
    conversations = ConversationStore()
    bot, api = make_bot(ai=ai, conversations=conversations)

    asyncio.run(bot.handle_update(make_update("/start")))
    asyncio.run(bot.handle_update(make_update("/help")))

    assert ai.chat_calls == []  # без LLM
    assert conversations.get(f"tg_{CHAT_ID}") == []  # и без записи в историю
    assert len(api.sent) == 2
    for _, text in api.sent:
        assert "AI House" in text


def test_handle_update_same_chat_shares_history() -> None:
    ai = FakeAIProvider([text_turn("Ответ один."), text_turn("Ответ два.")])
    bot, api = make_bot(ai=ai)

    asyncio.run(bot.handle_update(make_update("вопрос один", update_id=1)))
    asyncio.run(bot.handle_update(make_update("вопрос два", update_id=2)))

    second_messages = ai.chat_calls[1][0]
    assert {"role": "user", "content": "вопрос один"} in second_messages
    assert {"role": "assistant", "content": "Ответ один."} in second_messages
    assert api.sent == [(CHAT_ID, "Ответ один."), (CHAT_ID, "Ответ два.")]


def test_handle_update_different_chats_have_separate_history() -> None:
    ai = FakeAIProvider([text_turn("Первый."), text_turn("Второй.")])
    bot, api = make_bot(ai=ai)

    asyncio.run(bot.handle_update(make_update("вопрос из чата 222", chat_id=222)))
    asyncio.run(bot.handle_update(make_update("вопрос из чата 333", chat_id=333)))

    second_messages = ai.chat_calls[1][0]
    assert not any(message["role"] == "assistant" for message in second_messages)
    assert api.sent == [(222, "Первый."), (333, "Второй.")]


def test_handle_update_without_ai_deterministic_answer() -> None:
    frigate = FakeCameraGateway(values={"living_room": 2})
    bot, api = make_bot(ai=None, frigate=frigate)

    asyncio.run(bot.handle_update(make_update("Сколько человек в зале?")))

    assert api.sent == [(CHAT_ID, "Сейчас в зале: 2 человека.")]


def test_handle_update_long_reply_is_split() -> None:
    ai = FakeAIProvider([text_turn("д" * 9000)])
    bot, api = make_bot(ai=ai)

    asyncio.run(bot.handle_update(make_update("вопрос")))

    assert len(api.sent) == 3
    parts = [text for _, text in api.sent]
    assert all(len(part) <= 4000 for part in parts)
    assert all(parts)
    assert "".join(parts) == "д" * 9000


# --- split_message ---


def test_split_message_short_text_single_part() -> None:
    assert split_message("короткий текст") == ["короткий текст"]


def test_split_message_empty_text_no_parts() -> None:
    assert split_message("") == []


def test_split_message_hard_cut_without_separators() -> None:
    text = "а" * 9000
    parts = split_message(text)
    assert all(len(part) <= 4000 for part in parts)
    assert all(parts)
    assert "".join(parts) == text


def test_split_message_prefers_newline_boundary() -> None:
    line = "с" * 2000
    text = "\n".join([line, line, line, line, line])
    parts = split_message(text)
    assert "".join(parts) == text
    assert all(len(part) <= 4000 for part in parts)
    # Части заканчиваются на границе строки, а не посреди строки текста.
    assert parts[0].endswith(line)


def test_split_message_prefers_space_boundary() -> None:
    text = ("слово " * 1500).strip()  # ~9000 символов с пробелами, без переносов
    parts = split_message(text)
    assert len(parts) >= 3
    assert "".join(parts) == text
    assert all(len(part) <= 4000 for part in parts)


def test_split_message_custom_limit() -> None:
    parts = split_message("abcdef", limit=3)
    assert "".join(parts) == "abcdef"
    assert all(len(part) <= 3 for part in parts)

    with pytest.raises(ValueError):
        split_message("текст", limit=0)


# --- poll_forever ---


class FakePollAPI:
    """Подменяет TelegramAPI для poll_forever: сценарий пакетов обновлений/ошибок.

    Когда сценарий исчерпан, устанавливает stop_event и возвращает пустой список.
    """

    def __init__(
        self,
        batches: list[list[dict[str, object]] | Exception],
        stop_event: asyncio.Event,
    ) -> None:
        self._batches = list(batches)
        self._stop_event = stop_event
        self.offsets: list[int | None] = []
        self.timeouts: list[int] = []

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, object]]:
        self.offsets.append(offset)
        self.timeouts.append(timeout)
        if not self._batches:
            self._stop_event.set()
            return []
        batch = self._batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch


UpdateHandler = Callable[[dict[str, object]], Awaitable[None]]


def run_poll(
    batches: list[list[dict[str, object]] | Exception],
    handler: UpdateHandler | None = None,
) -> tuple[FakePollAPI, list[float]]:
    """Запускает poll_forever на сценарии; возвращает API (offset'ы) и паузы sleep."""

    async def scenario() -> tuple[FakePollAPI, list[float]]:
        stop_event = asyncio.Event()
        api = FakePollAPI(batches, stop_event)
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        async def noop(_: dict[str, object]) -> None:
            pass

        await poll_forever(
            api,  # type: ignore[arg-type]
            handler or noop,
            25,
            stop_event=stop_event,
            sleep=fake_sleep,
        )
        return api, sleeps

    return asyncio.run(scenario())


def test_poll_forever_shifts_offset_and_processes_updates() -> None:
    handled: list[int] = []

    async def handler(update: dict[str, object]) -> None:
        handled.append(update["update_id"])  # type: ignore[arg-type]

    api, _ = run_poll([[{"update_id": 10}, {"update_id": 11}]], handler)
    assert handled == [10, 11]
    # Первый запрос без offset, второй — со сдвинутым (max update_id + 1).
    assert api.offsets == [None, 12]


def test_poll_forever_passes_poll_timeout() -> None:
    api, _ = run_poll([[]])
    assert api.timeouts == [25, 25]


def test_poll_forever_backoff_grows_and_resets_after_success() -> None:
    _, sleeps = run_poll(
        [
            TelegramUnavailableError("недоступен"),
            TelegramUnavailableError("недоступен"),
            [],  # успех — backoff сбрасывается
            TelegramUnavailableError("недоступен"),
        ]
    )
    assert sleeps == [1.0, 2.0, 1.0]


def test_poll_forever_backoff_capped_at_thirty_seconds() -> None:
    _, sleeps = run_poll([TelegramUnavailableError("недоступен")] * 6)
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


def test_poll_forever_api_error_pauses_five_seconds() -> None:
    _, sleeps = run_poll([TelegramAPIError("конфликт поллинга", error_code=409)])
    assert sleeps == [5.0]


def test_poll_forever_handler_failure_does_not_stop_loop() -> None:
    handled: list[int] = []

    async def failing_handler(update: dict[str, object]) -> None:
        handled.append(update["update_id"])  # type: ignore[arg-type]
        if len(handled) == 1:
            raise ValueError("сбой обработчика")

    api, _ = run_poll([[{"update_id": 10}, {"update_id": 11}]], failing_handler)
    assert handled == [10, 11]  # первый вызов упал, но оба обновления обработаны
    assert api.offsets == [None, 12]


def test_poll_forever_stops_immediately_when_event_set() -> None:
    class NoCallAPI:
        async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, object]]:
            raise AssertionError("get_updates не должен вызываться при установленном stop_event")

    async def scenario() -> None:
        stop_event = asyncio.Event()
        stop_event.set()
        await poll_forever(
            NoCallAPI(),  # type: ignore[arg-type]
            lambda _: None,  # type: ignore[arg-type]
            25,
            stop_event=stop_event,
        )

    asyncio.run(scenario())
