"""Интеграционные тесты HTTP API через TestClient: без сети и реального Frigate/LLM."""

from __future__ import annotations

from conftest import (
    TEST_PASSWORD,
    FakeAIProvider,
    FakeCameraGateway,
    call_turn,
    login,
    make_client,
    make_settings,
    text_turn,
    tool_call,
)

from ai_house.conversations import ConversationStore
from ai_house.frigate import CameraUnavailableError, FrigateUnavailableError
from ai_house.security import COOKIE_NAME


def test_health() -> None:
    response = make_client().get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_index_page() -> None:
    response = make_client().get("/")
    assert response.status_code == 200
    assert "AI House" in response.text
    # Страница не содержит секретов
    assert "sk-" not in response.text
    assert "Bearer" not in response.text


def test_me_without_cookie_401() -> None:
    assert make_client().get("/api/me").status_code == 401


def test_chat_without_cookie_401() -> None:
    response = make_client().post("/api/chat", json={"text": "Сколько человек в зале?"})
    assert response.status_code == 401


def test_login_wrong_password_401() -> None:
    client = make_client()
    response = client.post("/api/login", json={"password": "wrong-password"})
    assert response.status_code == 401
    assert response.json() == {"detail": "Неверный пароль"}
    assert COOKIE_NAME not in response.cookies


def test_login_success_sets_cookie_and_me_ok() -> None:
    client = make_client()
    login(client)
    assert client.get("/api/me").status_code == 200
    assert client.get("/api/me").json() == {"authenticated": True}


def test_tampered_cookie_rejected() -> None:
    client = make_client()
    login(client)
    client.cookies.set(COOKIE_NAME, "9999999999.deadbeef")
    assert client.get("/api/me").status_code == 401


# --- Чат без LLM (ключ пуст): детерминированный fallback ---


def test_chat_living_room() -> None:
    client = make_client(FakeCameraGateway({"living_room": 1, "outdoor": 5}))
    login(client)
    response = client.post("/api/chat", json={"text": "Сколько человек в зале?"})
    assert response.status_code == 200
    assert response.json() == {"reply": "Сейчас в зале: 1 человек.", "status": "ok"}


def test_chat_outdoor() -> None:
    client = make_client(FakeCameraGateway({"living_room": 0, "outdoor": 2}))
    login(client)
    response = client.post("/api/chat", json={"text": "Сколько человек на улице?"})
    assert response.status_code == 200
    assert response.json() == {"reply": "Сейчас на улице: 2 человека.", "status": "ok"}


def test_chat_both_cameras() -> None:
    client = make_client(FakeCameraGateway({"living_room": 1, "outdoor": 0}))
    login(client)
    response = client.post("/api/chat", json={"text": "сколько человек?"})
    assert response.status_code == 200
    assert response.json() == {
        "reply": "Сейчас в зале: 1 человек. На улице: 0 человек.",
        "status": "ok",
    }


def test_chat_unknown_text_without_ai_returns_hint_error() -> None:
    client = make_client()
    login(client)
    response = client.post("/api/chat", json={"text": "включи свет в зале"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert "считать людей" in body["reply"]


def test_chat_camera_unavailable_error_status() -> None:
    client = make_client(
        FakeCameraGateway(errors={"outdoor": CameraUnavailableError("нет камеры")})
    )
    login(client)
    response = client.post("/api/chat", json={"text": "Сколько человек на улице?"})
    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert "0" not in response.json()["reply"]


def test_chat_partial_status() -> None:
    client = make_client(
        FakeCameraGateway(
            {"living_room": 2},
            {"outdoor": FrigateUnavailableError("Frigate не отвечает")},
        )
    )
    login(client)
    response = client.post("/api/chat", json={"text": "Сколько человек в зале и на улице?"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partial"
    assert body["reply"] == "Сейчас в зале: 2 человека. Данные по улице сейчас недоступны."


def test_logout_clears_session() -> None:
    client = make_client()
    login(client)
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/me").status_code == 401


def test_chat_text_too_long_422() -> None:
    client = make_client()
    login(client)
    response = client.post("/api/chat", json={"text": "а" * 2001})
    assert response.status_code == 422


def test_chat_empty_text_422() -> None:
    client = make_client()
    login(client)
    response = client.post("/api/chat", json={"text": ""})
    assert response.status_code == 422


def test_login_wrong_password_does_not_reveal_settings() -> None:
    # Пароль из ответа/логов не возвращается; проверяем только деталь ошибки.
    client = make_client()
    response = client.post("/api/login", json={"password": "another-wrong"})
    assert TEST_PASSWORD not in response.text


# --- Чат с LLM (fake-провайдер) ---


def test_chat_general_question_with_ai_ok() -> None:
    ai = FakeAIProvider([text_turn("Привет! Чем помочь?")])
    client = make_client(ai=ai)
    login(client)
    response = client.post("/api/chat", json={"text": "Привет", "conversation_id": "conv-1"})
    assert response.status_code == 200
    assert response.json() == {"reply": "Привет! Чем помочь?", "status": "ok"}


def test_chat_history_between_requests() -> None:
    conversations = ConversationStore()
    ai = FakeAIProvider([text_turn("Привет!"), text_turn("Ещё раз привет.")])
    client = make_client(ai=ai, conversations=conversations)
    login(client)
    client.post("/api/chat", json={"text": "Привет", "conversation_id": "conv-1"})
    response = client.post(
        "/api/chat", json={"text": "Привет ещё раз", "conversation_id": "conv-1"}
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    roles = [m["role"] for m in ai.chat_calls[1][0]]
    assert roles == ["system", "user", "assistant", "user"]


def test_chat_invalid_conversation_id_422() -> None:
    client = make_client(ai=FakeAIProvider([text_turn("Ответ.")]))
    login(client)
    response = client.post("/api/chat", json={"text": "привет", "conversation_id": "привет!"})
    assert response.status_code == 422


def test_chat_conversation_id_too_long_422() -> None:
    client = make_client(ai=FakeAIProvider([text_turn("Ответ.")]))
    login(client)
    response = client.post("/api/chat", json={"text": "привет", "conversation_id": "a" * 65})
    assert response.status_code == 422


def test_chat_without_conversation_id_ok() -> None:
    ai = FakeAIProvider([text_turn("Ответ.")])
    client = make_client(ai=ai)
    login(client)
    response = client.post("/api/chat", json={"text": "привет"})
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_chat_describe_camera_not_called_for_disallowed_camera() -> None:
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
    client = make_client(frigate=frigate, settings=settings, ai=ai)
    login(client)
    response = client.post("/api/chat", json={"text": "Что на улице?", "conversation_id": "conv-1"})
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert frigate.frame_requests == []  # кадр не запрашивался
    assert ai.image_calls == []  # в облако ничего не ушло
