"""Интеграционные тесты HTTP API через TestClient: без сети и реального Frigate/LLM."""

from __future__ import annotations

from datetime import datetime

from conftest import (
    DEFAULT_TEST_STATES,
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
from ai_house.frigate import (
    CameraFrame,
    CameraUnavailableError,
    FrigateResponseError,
    FrigateUnavailableError,
)
from ai_house.security import COOKIE_NAME
from ai_house.states import InMemoryStateStore, StatesUnavailableError


def test_health() -> None:
    response = make_client().get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_index_page() -> None:
    response = make_client().get("/")
    assert response.status_code == 200
    assert "AI House" in response.text
    # Вкладка «Камеры» и элементы страницы на месте
    assert 'data-page="cameras"' in response.text
    assert 'id="cameras-page"' in response.text
    assert "Камеры" in response.text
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


# --- Состояния дома: GET/PATCH /api/states ---


def test_states_without_cookie_401() -> None:
    assert make_client().get("/api/states").status_code == 401
    response = make_client().patch("/api/states/watch_home", json={"value": True})
    assert response.status_code == 401


def test_get_states_ok() -> None:
    client = make_client()
    login(client)
    response = client.get("/api/states")
    assert response.status_code == 200
    body = response.json()
    assert len(body["states"]) == 1
    item = body["states"][0]
    assert item["key"] == "watch_home"
    assert item["value_type"] == "boolean"
    assert item["value"] is False
    assert item["title"] == "Слежение за домом"
    assert "Frigate" in item["description"]
    # updated_at — ISO 8601 с UTC-смещением
    assert datetime.fromisoformat(item["updated_at"]).utcoffset() is not None
    assert item["updated_at"].endswith("+00:00")


def test_patch_state_true_and_false() -> None:
    store = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    client = make_client(states=store)
    login(client)
    response = client.patch("/api/states/watch_home", json={"value": True})
    assert response.status_code == 200
    item = response.json()["state"]
    assert item["key"] == "watch_home"
    assert item["value"] is True
    assert item["value_type"] == "boolean"
    response = client.patch("/api/states/watch_home", json={"value": False})
    assert response.status_code == 200
    assert response.json()["state"]["value"] is False


def test_patch_state_idempotent() -> None:
    store = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    client = make_client(states=store)
    login(client)
    for _ in range(2):
        response = client.patch("/api/states/watch_home", json={"value": True})
        assert response.status_code == 200
        assert response.json()["state"]["value"] is True


def test_patch_state_string_true_422() -> None:
    client = make_client()
    login(client)
    response = client.patch("/api/states/watch_home", json={"value": "true"})
    assert response.status_code == 422


def test_patch_state_int_422() -> None:
    client = make_client()
    login(client)
    response = client.patch("/api/states/watch_home", json={"value": 1})
    assert response.status_code == 422


def test_patch_state_null_422() -> None:
    client = make_client()
    login(client)
    response = client.patch("/api/states/watch_home", json={"value": None})
    assert response.status_code == 422


def test_patch_state_missing_value_422() -> None:
    client = make_client()
    login(client)
    response = client.patch("/api/states/watch_home", json={})
    assert response.status_code == 422


def test_patch_state_extra_field_422() -> None:
    client = make_client()
    login(client)
    response = client.patch("/api/states/watch_home", json={"value": True, "force": True})
    assert response.status_code == 422


def test_patch_state_unknown_key_404() -> None:
    client = make_client()
    login(client)
    response = client.patch("/api/states/alarm", json={"value": True})
    assert response.status_code == 404
    assert response.json() == {"detail": "Неизвестное состояние"}


def test_states_store_unavailable_503() -> None:
    store = InMemoryStateStore(
        dict(DEFAULT_TEST_STATES), failure=StatesUnavailableError("БД недоступна")
    )
    client = make_client(states=store)
    login(client)
    response = client.get("/api/states")
    assert response.status_code == 503
    assert response.json() == {"detail": "Хранилище состояний недоступно"}
    response = client.patch("/api/states/watch_home", json={"value": True})
    assert response.status_code == 503
    assert response.json() == {"detail": "Хранилище состояний недоступно"}
    # Детали ошибки хранилища наружу не отдаются
    assert "БД недоступна" not in response.text


def test_patch_unknown_key_with_broken_store_still_404() -> None:
    # Неизвестный ключ не должен обращаться к хранилищу — 404 даже при сбое БД.
    store = InMemoryStateStore(
        dict(DEFAULT_TEST_STATES), failure=StatesUnavailableError("БД недоступна")
    )
    client = make_client(states=store)
    login(client)
    response = client.patch("/api/states/unknown", json={"value": True})
    assert response.status_code == 404


def test_health_independent_of_store() -> None:
    store = InMemoryStateStore(
        dict(DEFAULT_TEST_STATES), failure=StatesUnavailableError("БД недоступна")
    )
    client = make_client(states=store)
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health").json() == {"status": "ok"}


# --- Камеры: GET /api/cameras и кадр камеры ---


def test_cameras_without_cookie_401() -> None:
    frigate = FakeCameraGateway()
    client = make_client(frigate)
    assert client.get("/api/cameras").status_code == 401
    assert client.get("/api/cameras/living_room/frame").status_code == 401
    assert frigate.list_cameras_requests == 0
    assert frigate.jpeg_frame_requests == []


def test_get_cameras_ok_titles_and_online() -> None:
    frigate = FakeCameraGateway(cameras={"living_room": True, "outdoor": False, "garage": True})
    client = make_client(frigate)
    login(client)
    response = client.get("/api/cameras")
    assert response.status_code == 200
    assert response.json() == {
        "cameras": [
            {"id": "garage", "title": "garage", "online": True},
            {"id": "living_room", "title": "Зал", "online": True},
            {"id": "outdoor", "title": "Улица", "online": False},
        ]
    }


def test_get_cameras_unavailable_503() -> None:
    frigate = FakeCameraGateway(cameras_error=FrigateUnavailableError("Frigate не отвечает"))
    client = make_client(frigate)
    login(client)
    response = client.get("/api/cameras")
    assert response.status_code == 503
    assert response.json() == {"detail": "Frigate недоступен"}
    assert "не отвечает" not in response.text


def test_get_cameras_response_error_502() -> None:
    frigate = FakeCameraGateway(cameras_error=FrigateResponseError("битый stats"))
    client = make_client(frigate)
    login(client)
    response = client.get("/api/cameras")
    assert response.status_code == 502
    assert response.json() == {"detail": "Frigate вернул некорректный ответ"}
    assert "битый stats" not in response.text


def test_camera_frame_ok() -> None:
    frame = CameraFrame(data=b"\xff\xd8jpeg-bytes", mime_type="image/jpeg")
    frigate = FakeCameraGateway(frames={"living_room": frame})
    client = make_client(frigate)
    login(client)
    response = client.get("/api/cameras/living_room/frame")
    assert response.status_code == 200
    assert response.content == b"\xff\xd8jpeg-bytes"
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "no-store"
    assert frigate.jpeg_frame_requests == ["living_room"]

    # Камера без явного кадра: fake отдаёт JPEG по умолчанию.
    default = client.get("/api/cameras/outdoor/frame")
    assert default.status_code == 200
    assert default.headers["content-type"] == "image/jpeg"


def test_camera_frame_camera_unavailable_404() -> None:
    frigate = FakeCameraGateway(frame_errors={"outdoor": CameraUnavailableError("камера offline")})
    client = make_client(frigate)
    login(client)
    response = client.get("/api/cameras/outdoor/frame")
    assert response.status_code == 404
    assert response.json() == {"detail": "Камера недоступна"}
    assert "offline" not in response.text


def test_camera_frame_frigate_unavailable_503() -> None:
    frigate = FakeCameraGateway(
        frame_errors={"living_room": FrigateUnavailableError("Frigate не отвечает")}
    )
    client = make_client(frigate)
    login(client)
    response = client.get("/api/cameras/living_room/frame")
    assert response.status_code == 503
    assert response.json() == {"detail": "Frigate недоступен"}


def test_camera_frame_response_error_502() -> None:
    frigate = FakeCameraGateway(
        frame_errors={"living_room": FrigateResponseError("пустое тело кадра")}
    )
    client = make_client(frigate)
    login(client)
    response = client.get("/api/cameras/living_room/frame")
    assert response.status_code == 502
    assert response.json() == {"detail": "Frigate вернул некорректный ответ"}
