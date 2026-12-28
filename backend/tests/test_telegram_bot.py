"""Тесты Telegram-канала: клиент Bot API, логика бота, split_message и long polling.

Всё без сети: TelegramAPI — через httpx.MockTransport, боту — FakeTelegramAPI,
AI — FakeAIProvider, Frigate — FakeCameraGateway из conftest.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import (
    DEFAULT_TEST_STATES,
    FailingReadConversationStore,
    FailingWriteConversationStore,
    FakeAIProvider,
    FakeCameraGateway,
    call_turn,
    login,
    make_client,
    make_settings,
    text_turn,
    tool_call,
)

import ai_house.telegram_bot as telegram_bot_module
from ai_house.config import Settings
from ai_house.conversations import (
    MAIN_CONVERSATION_KEY,
    ConversationStore,
    InMemoryConversationStore,
)
from ai_house.debug_log import DebugLogger, InMemoryDebugLogStore
from ai_house.llm import CHAT_SYSTEM_PROMPT
from ai_house.notification_events import (
    InMemoryNotificationEventStore,
    NotificationEventStore,
)
from ai_house.states import InMemoryStateStore
from ai_house.telegram import (
    TelegramAPI,
    TelegramAPIError,
    TelegramBot,
    TelegramPollStatus,
    TelegramUnavailableError,
    poll_forever,
    split_message,
)
from ai_house.telegram_bot import poll_status_logger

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
    chat_type: str = "private",
) -> dict[str, object]:
    message: dict[str, object] = {
        "from": {"id": user_id},
        "chat": {"id": chat_id, "type": chat_type},
    }
    if text is not None:
        message["text"] = text
    update: dict[str, object] = {"update_id": update_id}
    if with_message:
        update["message"] = message
    return update


def stored_messages(
    store: InMemoryConversationStore, key: str = MAIN_CONVERSATION_KEY
) -> list[dict[str, str]]:
    return asyncio.run(store.get(key, datetime.now(tz=UTC)))


def make_bot(
    ai: FakeAIProvider | None = None,
    frigate: FakeCameraGateway | None = None,
    conversations: ConversationStore | None = None,
    states: InMemoryStateStore | None = None,
    *,
    settings: Settings | None = None,
    allowed_user_ids: frozenset[int] = frozenset({ALLOWED_ID}),
    notifications: NotificationEventStore | None = None,
) -> tuple[TelegramBot, FakeTelegramAPI]:
    api = FakeTelegramAPI()
    bot = TelegramBot(
        api,
        settings or make_settings(telegram_allowed_user_ids=allowed_user_ids),
        frigate or FakeCameraGateway(),
        ai,
        conversations or InMemoryConversationStore(),
        states or InMemoryStateStore(dict(DEFAULT_TEST_STATES)),
        notification_events=notifications,
    )
    return bot, api


# --- TelegramAPI (raw Bot API через MockTransport) ---


def test_telegram_bot_exposes_recent_notifications_tool_when_store_present() -> None:
    store = InMemoryNotificationEventStore()
    now = datetime.now(tz=UTC)
    store.record_event(
        dedup_key="scenario:1:telegram",
        source="scenario",
        channel="telegram",
        text="Кот в зале",
        camera="living_room",
        zone="indoor",
        label="cat",
        occurred_at=now - timedelta(minutes=1),
        delivered_at=now - timedelta(minutes=1),
    )
    ai = FakeAIProvider(
        [
            call_turn(tool_call("get_recent_notifications", "{}")),
            text_turn("Недавно было: Кот в зале."),
        ]
    )
    bot, api = make_bot(ai=ai, notifications=store)
    asyncio.run(bot.handle_update(make_update("Что я пропустил?")))
    tool_names = [spec["function"]["name"] for spec in ai.chat_calls[0][1]]
    assert "get_recent_notifications" in tool_names
    tool_messages = [m for m in ai.chat_calls[1][0] if m.get("role") == "tool"]
    result = json.loads(str(tool_messages[0]["content"]))
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["notifications"][0]["text"] == "Кот в зале"
    assert api.sent[-1] == (CHAT_ID, "Недавно было: Кот в зале.")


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


# --- TelegramAPI.send_photo (multipart, для уведомлений Frigate) ---


def test_send_photo_multipart_request() -> None:
    requests: list[httpx.Request] = []
    image = b"\xff\xd8jpeg-bytes\xff\xd9"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ok({"message_id": 5})

    api = make_api(handler)
    asyncio.run(api.send_photo(CHAT_ID, image, "Обнаружено: человек", filename="evt-1.jpg"))

    request = requests[0]
    assert request.url == f"{BASE_URL}/bot{TOKEN}/sendPhoto"
    assert request.url.path.startswith(f"/bot{TOKEN}/")
    assert request.method == "POST"
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/form-data; boundary=")
    body = request.content
    # multipart-поля: chat_id, caption и файл photo с именем и MIME-типом
    assert b'name="chat_id"' in body and str(CHAT_ID).encode() in body
    assert b'name="caption"' in body and "Обнаружено: человек".encode() in body
    assert b'name="photo"; filename="evt-1.jpg"' in body
    assert b"image/jpeg" in body
    assert image in body
    assert b"parse_mode" not in body  # подпись — простой текст


def test_send_photo_success_does_not_raise() -> None:
    api = make_api(lambda _: ok({"message_id": 5}))
    asyncio.run(api.send_photo(CHAT_ID, b"jpg", "подпись"))  # не должно поднять


@pytest.mark.parametrize("status", (429, 500, 503))
def test_send_photo_5xx_and_429_raise_unavailable(status: int) -> None:
    api = make_api(lambda _, status=status: httpx.Response(status, json={}))
    with pytest.raises(TelegramUnavailableError):
        asyncio.run(api.send_photo(CHAT_ID, b"jpg", "подпись"))


def test_send_photo_4xx_raises_api_error_without_token() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )

    api = make_api(handler)
    with pytest.raises(TelegramAPIError) as exc_info:
        asyncio.run(api.send_photo(CHAT_ID, b"jpg", "подпись"))
    assert exc_info.value.error_code == 400
    assert "chat not found" in str(exc_info.value)
    assert TOKEN not in str(exc_info.value)


def test_send_photo_network_error_raises_unavailable_without_token() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    api = make_api(handler)
    with pytest.raises(TelegramUnavailableError) as exc_info:
        asyncio.run(api.send_photo(CHAT_ID, b"jpg", "подпись"))
    assert TOKEN not in str(exc_info.value)


# --- TelegramAPI.send_video (multipart, для видео-эпизодов Frigate) ---


def test_send_video_multipart_request() -> None:
    requests: list[httpx.Request] = []
    clip = b"\x00\x00\x00\x18ftypmp42video-bytes"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ok({"message_id": 7})

    api = make_api(handler)
    asyncio.run(api.send_video(CHAT_ID, clip, "Видео: человек", filename="evt-1:0.mp4"))

    request = requests[0]
    assert request.url == f"{BASE_URL}/bot{TOKEN}/sendVideo"
    assert request.url.path.startswith(f"/bot{TOKEN}/")
    assert request.method == "POST"
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/form-data; boundary=")
    body = request.content
    # multipart-поля: chat_id, caption и файл video с именем и MIME-типом
    assert b'name="chat_id"' in body and str(CHAT_ID).encode() in body
    assert b'name="caption"' in body and "Видео: человек".encode() in body
    assert b'name="video"; filename="evt-1:0.mp4"' in body
    assert b"video/mp4" in body
    assert clip in body
    assert b"parse_mode" not in body  # подпись — простой текст


def test_send_video_success_does_not_raise() -> None:
    api = make_api(lambda _: ok({"message_id": 7}))
    asyncio.run(api.send_video(CHAT_ID, b"mp4", "подпись"))  # не должно поднять


@pytest.mark.parametrize("status", (429, 500, 503))
def test_send_video_5xx_and_429_raise_unavailable(status: int) -> None:
    api = make_api(lambda _, status=status: httpx.Response(status, json={}))
    with pytest.raises(TelegramUnavailableError):
        asyncio.run(api.send_video(CHAT_ID, b"mp4", "подпись"))


def test_send_video_4xx_raises_api_error_without_token() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
        )

    api = make_api(handler)
    with pytest.raises(TelegramAPIError) as exc_info:
        asyncio.run(api.send_video(CHAT_ID, b"mp4", "подпись"))
    assert exc_info.value.error_code == 400
    assert "chat not found" in str(exc_info.value)
    assert TOKEN not in str(exc_info.value)


def test_send_video_network_error_raises_unavailable_without_token() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    api = make_api(handler)
    with pytest.raises(TelegramUnavailableError) as exc_info:
        asyncio.run(api.send_video(CHAT_ID, b"mp4", "подпись"))
    assert TOKEN not in str(exc_info.value)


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


def test_http_429_parses_retry_after() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"ok": False, "error_code": 429, "parameters": {"retry_after": 7}},
        )

    api = make_api(handler)
    with pytest.raises(TelegramUnavailableError) as exc_info:
        asyncio.run(api.get_me())
    assert exc_info.value.retry_after == 7.0


@pytest.mark.parametrize(
    "body",
    (
        {},  # без parameters
        {"parameters": {}},  # без retry_after
        {"parameters": {"retry_after": 0}},  # неположительное значение
        {"parameters": {"retry_after": -5}},
        {"parameters": {"retry_after": True}},  # bool — не число
        {"parameters": {"retry_after": "7"}},  # строка
        {"parameters": {"retry_after": None}},
        "не словарь",
    ),
)
def test_http_429_invalid_body_retry_after_none(body: object) -> None:
    api = make_api(lambda _, body=body: httpx.Response(429, json=body))
    with pytest.raises(TelegramUnavailableError) as exc_info:
        asyncio.run(api.get_me())
    assert exc_info.value.retry_after is None


def test_http_429_non_json_body_retry_after_none() -> None:
    api = make_api(lambda _: httpx.Response(429, text="Too Many Requests"))
    with pytest.raises(TelegramUnavailableError) as exc_info:
        asyncio.run(api.get_me())
    assert exc_info.value.retry_after is None


def test_http_5xx_retry_after_is_none_even_with_parameters() -> None:
    # retry_after имеет смысл только для 429; для 5xx — всегда None.
    api = make_api(lambda _: httpx.Response(500, json={"parameters": {"retry_after": 7}}))
    with pytest.raises(TelegramUnavailableError) as exc_info:
        asyncio.run(api.get_me())
    assert exc_info.value.retry_after is None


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
    conversations = InMemoryConversationStore()
    bot, api = make_bot(ai=ai, conversations=conversations)

    asyncio.run(bot.handle_update(make_update("Сколько человек в зале?")))

    assert api.sent == [(CHAT_ID, "Ответ мозга.")]
    # AI получил сообщение пользователя.
    messages = ai.chat_calls[0][0]
    assert {"role": "user", "content": "Сколько человек в зале?"} in messages
    # Обмен сохранён в общую историю под ключом main.
    stored = stored_messages(conversations)
    assert {"role": "user", "content": "Сколько человек в зале?"} in stored
    assert {"role": "assistant", "content": "Ответ мозга."} in stored


@pytest.mark.parametrize("chat_type", ("group", "supergroup", "channel"))
def test_handle_update_non_private_chat_ignored(chat_type: str) -> None:
    # Группы/супергруппы/каналы: бот молчит, LLM не вызывается, состояния
    # не меняются — независимо от текста (/start, /help, команды, фразы).
    ai = FakeAIProvider()
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    bot, api = make_bot(ai=ai, states=states)

    for text in ("/start", "/help", "Следи за домом", "Сколько человек в зале?"):
        asyncio.run(bot.handle_update(make_update(text, chat_type=chat_type)))

    assert api.sent == []
    assert ai.chat_calls == []
    assert states._values["watch_home"] is False  # состояние не менялось


def test_handle_update_chat_type_missing_ignored() -> None:
    # Без поля type чат не считается личным — сообщение игнорируется.
    bot, api = make_bot()
    update: dict[str, object] = {
        "update_id": 1,
        "message": {"from": {"id": ALLOWED_ID}, "chat": {"id": CHAT_ID}, "text": "привет"},
    }
    asyncio.run(bot.handle_update(update))
    assert api.sent == []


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
            "message": {
                "from": {"id": bad},
                "chat": {"id": CHAT_ID, "type": "private"},
                "text": "привет",
            },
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
    conversations = InMemoryConversationStore()
    bot, api = make_bot(ai=ai, conversations=conversations)

    asyncio.run(bot.handle_update(make_update("/start")))
    asyncio.run(bot.handle_update(make_update("/help")))

    assert ai.chat_calls == []  # без LLM
    assert stored_messages(conversations) == []  # и без записи в историю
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


def test_handle_update_different_chats_share_history() -> None:
    ai = FakeAIProvider([text_turn("Первый."), text_turn("Второй.")])
    conversations = InMemoryConversationStore()
    bot, api = make_bot(ai=ai, conversations=conversations)

    asyncio.run(bot.handle_update(make_update("вопрос из чата 222", chat_id=222)))
    asyncio.run(bot.handle_update(make_update("вопрос из чата 333", chat_id=333)))

    second_messages = ai.chat_calls[1][0]
    assert {"role": "user", "content": "вопрос из чата 222"} in second_messages
    assert {"role": "assistant", "content": "Первый."} in second_messages
    assert api.sent == [(222, "Первый."), (333, "Второй.")]
    stored = stored_messages(conversations)
    assert len(stored) == 4


def test_handle_update_shared_history_with_webchat() -> None:
    conversations = InMemoryConversationStore()
    ai = FakeAIProvider(
        [
            text_turn("Ответ из веба."),
            text_turn("Ответ из Telegram."),
            text_turn("Ещё из веба."),
        ]
    )
    client = make_client(ai=ai, conversations=conversations)
    login(client)
    web_first = client.post(
        "/api/chat", json={"text": "Вопрос из веба", "conversation_id": "web-local-1"}
    )
    assert web_first.status_code == 200
    assert web_first.json() == {"reply": "Ответ из веба.", "status": "ok"}

    bot, api = make_bot(ai=ai, conversations=conversations)
    asyncio.run(bot.handle_update(make_update("Вопрос из Telegram")))
    telegram_messages = ai.chat_calls[1][0]
    assert {"role": "user", "content": "Вопрос из веба"} in telegram_messages
    assert {"role": "assistant", "content": "Ответ из веба."} in telegram_messages

    web_second = client.post(
        "/api/chat", json={"text": "Ещё из веба", "conversation_id": "web-local-2"}
    )
    assert web_second.status_code == 200
    web_messages = ai.chat_calls[2][0]
    assert {"role": "user", "content": "Вопрос из Telegram"} in web_messages
    assert {"role": "assistant", "content": "Ответ из Telegram."} in web_messages
    assert api.sent == [(CHAT_ID, "Ответ из Telegram.")]


def test_handle_update_history_read_error_still_answers() -> None:
    ai = FakeAIProvider([text_turn("Ответ без истории.")])
    bot, api = make_bot(ai=ai, conversations=FailingReadConversationStore())
    asyncio.run(bot.handle_update(make_update("привет")))
    assert api.sent == [(CHAT_ID, "Ответ без истории.")]
    messages = ai.chat_calls[0][0]
    assert [message["role"] for message in messages] == ["system", "user"]


def test_handle_update_history_write_error_still_answers() -> None:
    ai = FakeAIProvider([text_turn("Ответ модели.")])
    bot, api = make_bot(ai=ai, conversations=FailingWriteConversationStore())
    asyncio.run(bot.handle_update(make_update("привет")))
    assert api.sent == [(CHAT_ID, "Ответ модели.")]


def test_handle_update_applies_system_prompt_extra_and_not_logs_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    extra = "Персонализация Telegram\n\tстрока два"
    settings = make_settings(
        telegram_allowed_user_ids=frozenset({ALLOWED_ID}),
        llm_system_prompt_extra=extra,
    )
    ai = FakeAIProvider([text_turn("Ответ.")])
    bot, api = make_bot(ai=ai, settings=settings)
    with caplog.at_level(logging.DEBUG, logger="ai_house"):
        asyncio.run(bot.handle_update(make_update("привет")))
    assert api.sent == [(CHAT_ID, "Ответ.")]
    content = str(ai.chat_calls[0][0][0]["content"])
    assert content.startswith(CHAT_SYSTEM_PROMPT)
    assert extra in content
    assert (
        content.index(CHAT_SYSTEM_PROMPT)
        < content.index(extra)
        < content.index("Текущие дата и время: ")
    )
    assert extra not in caplog.text


def test_handle_update_without_ai_deterministic_answer() -> None:
    frigate = FakeCameraGateway(values={"living_room": 2})
    bot, api = make_bot(ai=None, frigate=frigate)

    asyncio.run(bot.handle_update(make_update("Сколько человек в зале?")))

    assert api.sent == [(CHAT_ID, "Сейчас в зале: 2 человека.")]


def test_handle_update_watch_home_phrase_changes_store_without_ai() -> None:
    # «Следи за домом» через бота: детерминированный fallback (LLM нет) меняет store.
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    bot, api = make_bot(ai=None, states=states)

    asyncio.run(bot.handle_update(make_update("Следи за домом")))

    assert states._values["watch_home"] is True
    assert api.sent == [
        (
            CHAT_ID,
            "Да, слежение за домом включено: уведомления о детекциях Frigate "
            "будут приходить в Telegram.",
        )
    ]

    # И выключение через бота
    asyncio.run(bot.handle_update(make_update("Перестань следить")))
    assert states._values["watch_home"] is False
    assert api.sent[-1] == (CHAT_ID, "Слежение за домом выключено: уведомления приходить не будут.")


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
    on_status: Callable[[TelegramPollStatus], Awaitable[None]] | None = None,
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
            on_status=on_status,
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


def test_poll_forever_reports_error_changes_and_recovery_once() -> None:
    statuses: list[TelegramPollStatus] = []

    async def on_status(status: TelegramPollStatus) -> None:
        statuses.append(status)

    run_poll(
        [
            TelegramUnavailableError("сеть"),
            TelegramUnavailableError("сеть"),  # повтор того же типа — без события
            TelegramAPIError("конфликт поллинга", error_code=409),
            TelegramAPIError("конфликт поллинга", error_code=409),  # тот же код
            TelegramUnavailableError("сеть"),  # смена типа — событие
            [],  # успех — восстановление
            TelegramAPIError("плохой запрос", error_code=400),  # новая серия
            [],  # восстановление
        ],
        on_status=on_status,
    )
    assert statuses == [
        TelegramPollStatus("error", error_type="TelegramUnavailableError"),
        TelegramPollStatus("error", error_type="TelegramAPIError", error_code=409),
        TelegramPollStatus("error", error_type="TelegramUnavailableError"),
        TelegramPollStatus("recovered"),
        TelegramPollStatus("error", error_type="TelegramAPIError", error_code=400),
        TelegramPollStatus("recovered"),
    ]


def test_poll_forever_status_callback_failure_does_not_stop_loop() -> None:
    async def broken(_: TelegramPollStatus) -> None:
        raise RuntimeError("сбой диагностики")

    api, sleeps = run_poll(
        [TelegramUnavailableError("сеть"), []],
        on_status=broken,
    )
    assert len(api.offsets) >= 2
    assert sleeps == [1.0]


def test_poll_status_logger_writes_debug_logs_without_exception_text() -> None:
    store = InMemoryDebugLogStore()
    logger = DebugLogger(store, "telegram-bot")
    on_status = poll_status_logger(logger)

    async def scenario() -> None:
        await on_status(TelegramPollStatus("error", error_type="TelegramUnavailableError"))
        await on_status(TelegramPollStatus("error", error_type="TelegramAPIError", error_code=409))
        await on_status(TelegramPollStatus("recovered"))

    asyncio.run(scenario())
    entries = sorted(asyncio.run(store.list()), key=lambda entry: entry.id)
    assert [entry.level for entry in entries] == ["warning", "warning", "info"]
    assert entries[0].source == "telegram-bot"
    assert entries[0].message == "Ошибка long polling Telegram"
    assert entries[0].details == {
        "stage": "polling",
        "error_type": "TelegramUnavailableError",
    }
    assert entries[1].details == {
        "stage": "polling",
        "error_type": "TelegramAPIError",
        "error_code": 409,
    }
    assert entries[2].message == "Long polling Telegram восстановлен"
    assert entries[2].details == {"stage": "polling"}


def test_run_passes_postgres_notification_events_to_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeDatabase:
        instances: list[FakeDatabase] = []

        def __init__(self, settings: object) -> None:
            self.settings = settings
            self.closed = False
            FakeDatabase.instances.append(self)

        async def close(self) -> None:
            self.closed = True

    class FakeFrigate:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    class FakeNotificationEvents:
        def __init__(self, database: object) -> None:
            self.database = database

    class FakeAPI:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.closed = False

        async def get_me(self) -> dict[str, object]:
            return {"username": "ai_house_test_bot"}

        async def aclose(self) -> None:
            self.closed = True

    captured: dict[str, object] = {}

    class FakeBot:
        def __init__(self, *args: object, **kwargs: object) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

        async def handle_update(self, update: dict[str, object]) -> None:
            return None

    async def fake_poll_forever(*args: object, **kwargs: object) -> None:
        captured["poll_called"] = True

    settings = make_settings(
        telegram_bot_token="123456:TEST-TOKEN",
        telegram_allowed_user_ids=frozenset({111}),
        postgres_password="pg-secret",
    )
    monkeypatch.setattr(
        telegram_bot_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )
    monkeypatch.setattr(telegram_bot_module, "Database", FakeDatabase)
    monkeypatch.setattr(telegram_bot_module, "FrigateClient", FakeFrigate)
    monkeypatch.setattr(
        telegram_bot_module, "PostgresDebugLogStore", lambda database: InMemoryDebugLogStore()
    )
    monkeypatch.setattr(telegram_bot_module, "PostgresConversationStore", lambda database: object())
    monkeypatch.setattr(telegram_bot_module, "PostgresStateStore", lambda database: object())
    monkeypatch.setattr(
        telegram_bot_module, "PostgresNotificationEventStore", FakeNotificationEvents
    )
    monkeypatch.setattr(telegram_bot_module, "TelegramAPI", FakeAPI)
    monkeypatch.setattr(telegram_bot_module, "TelegramBot", FakeBot)
    monkeypatch.setattr(telegram_bot_module, "poll_forever", fake_poll_forever)

    assert asyncio.run(telegram_bot_module.run()) == 0
    assert captured["poll_called"] is True
    notifications = captured["kwargs"]["notification_events"]
    assert isinstance(notifications, FakeNotificationEvents)
    assert notifications.database is FakeDatabase.instances[-1]
    assert FakeDatabase.instances[-1].closed is True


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
