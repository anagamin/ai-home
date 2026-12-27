"""Тесты HTTP API сценариев камер: auth, валидация, options, ошибки (TestClient)."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from conftest import FakeCameraGateway, login, make_client

from ai_house.db import DatabaseUnavailableError
from ai_house.debug_log import InMemoryDebugLogStore
from ai_house.frigate import (
    FrigateCameraConfig,
    FrigateConfig,
    FrigateResponseError,
    FrigateUnavailableError,
)
from ai_house.scenarios import InMemoryScenarioStore

MISSING_UUID = "11111111-1111-1111-1111-111111111111"


def payload(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "name": "Человек в зале",
        "camera": "living_room",
        "zone": "indoor",
        "labels": ["person"],
        "dwell_seconds": 5,
        "cooldown_seconds": 60,
    }
    body.update(overrides)
    return body


def test_scenarios_without_cookie_401() -> None:
    client = make_client()
    assert client.get("/api/scenarios").status_code == 401
    assert client.get("/api/scenarios/options").status_code == 401
    assert client.post("/api/scenarios", json=payload()).status_code == 401
    assert client.put(f"/api/scenarios/{MISSING_UUID}", json=payload()).status_code == 401
    assert client.delete(f"/api/scenarios/{MISSING_UUID}").status_code == 401


def test_list_scenarios_empty() -> None:
    client = make_client()
    login(client)
    response = client.get("/api/scenarios")
    assert response.status_code == 200
    assert response.json() == {"scenarios": []}


def test_options_returns_parsed_config_and_timezone() -> None:
    config = FrigateConfig(
        cameras=(
            FrigateCameraConfig(name="living_room", zones=("indoor", "table"), labels=("person",)),
            FrigateCameraConfig(name="outdoor", zones=("yard",), labels=("person", "car")),
        ),
        labels=("person", "car"),
    )
    client = make_client(FakeCameraGateway(config=config))
    login(client)
    response = client.get("/api/scenarios/options")
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "cameras": [
            {
                "id": "living_room",
                "title": "Зал",
                "zones": [
                    {"id": "indoor", "title": "indoor"},
                    {"id": "table", "title": "table"},
                ],
                "labels": ["person"],
            },
            {
                "id": "outdoor",
                "title": "Улица",
                "zones": [{"id": "yard", "title": "yard"}],
                "labels": ["person", "car"],
            },
        ],
        "house_timezone": "Europe/Moscow",
    }
    # Никаких лишних полей сырого /api/config (rtsp-пароли и т.п.) не отдаётся.
    assert set(body) == {"cameras", "house_timezone"}
    for camera in body["cameras"]:
        assert set(camera) == {"id", "title", "zones", "labels"}
        assert "password" not in response.text.lower()
        assert "rtsp" not in response.text.lower()


def test_options_frigate_unavailable_503() -> None:
    frigate = FakeCameraGateway(config_error=FrigateUnavailableError("Frigate не отвечает"))
    client = make_client(frigate)
    login(client)
    response = client.get("/api/scenarios/options")
    assert response.status_code == 503
    assert response.json() == {"detail": "Frigate недоступен"}
    assert "не отвечает" not in response.text


def test_options_frigate_bad_response_502() -> None:
    frigate = FakeCameraGateway(config_error=FrigateResponseError("битый конфиг"))
    client = make_client(frigate)
    login(client)
    response = client.get("/api/scenarios/options")
    assert response.status_code == 502
    assert response.json() == {"detail": "Frigate вернул некорректный ответ"}
    assert "битый конфиг" not in response.text


def test_create_list_update_delete_scenario() -> None:
    client = make_client()
    login(client)

    created = client.post(
        "/api/scenarios",
        json=payload(
            name="  Человек в зале  ",
            vision_prompt="  ",
            notification_template="Сценарий {name}: {label} ({confidence}) {time}",
        ),
    )
    assert created.status_code == 201
    item = created.json()["scenario"]
    assert item["name"] == "Человек в зале"
    assert item["enabled"] is True
    assert item["camera"] == "living_room"
    assert item["zone"] == "indoor"
    assert item["labels"] == ["person"]
    assert item["dwell_seconds"] == 5.0
    assert item["cooldown_seconds"] == 60.0
    assert item["action"] == "notify"
    assert item["actions"] == ["telegram"]  # старый клиент без actions
    assert item["vision_prompt"] is None  # пустая строка → null
    assert item["notification_template"] == "Сценарий {name}: {label} ({confidence}) {time}"
    assert item["config_version"] == 1
    assert item["last_triggered_at"] is None
    scenario_id = item["id"]

    listed = client.get("/api/scenarios")
    assert listed.status_code == 200
    assert [s["id"] for s in listed.json()["scenarios"]] == [scenario_id]

    updated = client.put(
        f"/api/scenarios/{scenario_id}",
        json=payload(
            name="Новое имя",
            enabled=False,
            labels=["person", "cat"],
            dwell_seconds=12.5,
            cooldown_seconds=0,
            vision_prompt="Это кот?",
        ),
    )
    assert updated.status_code == 200
    updated_item = updated.json()["scenario"]
    assert updated_item["id"] == scenario_id
    assert updated_item["name"] == "Новое имя"
    assert updated_item["enabled"] is False
    assert updated_item["labels"] == ["person", "cat"]
    assert updated_item["dwell_seconds"] == 12.5
    assert updated_item["cooldown_seconds"] == 0.0
    assert updated_item["vision_prompt"] == "Это кот?"
    assert updated_item["config_version"] == 2

    deleted = client.delete(f"/api/scenarios/{scenario_id}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert client.get("/api/scenarios").json() == {"scenarios": []}
    assert client.delete(f"/api/scenarios/{scenario_id}").status_code == 404


def test_update_delete_unknown_scenario_404() -> None:
    client = make_client()
    login(client)
    put = client.put(f"/api/scenarios/{MISSING_UUID}", json=payload())
    assert put.status_code == 404
    assert put.json() == {"detail": "Сценарий не найден"}
    delete = client.delete(f"/api/scenarios/{MISSING_UUID}")
    assert delete.status_code == 404
    assert delete.json() == {"detail": "Сценарий не найден"}


@pytest.mark.parametrize("method", ["put", "delete"])
def test_invalid_uuid_422(method: str) -> None:
    client = make_client()
    login(client)
    if method == "put":
        response = client.put("/api/scenarios/not-a-uuid", json=payload())
    else:
        response = client.delete("/api/scenarios/not-a-uuid")
    assert response.status_code == 422


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "я" * 101},
        {"camera": "Living Room"},
        {"camera": "камера"},
        {"camera": "a" * 65},
        {"zone": "зона!"},
        {"labels": []},
        {"labels": ["person"] * 11},
        {"labels": ["person", "person"]},
        {"labels": ["person!"]},
        {
            "labels": [
                "person",
                "person2",
                "person3",
                "person4",
                "person5",
                "person6",
                "person7",
                "person8",
                "person9",
                "person10",
                "person11",
            ]
        },
        {"dwell_seconds": 0.5},
        {"dwell_seconds": 3601},
        {"cooldown_seconds": -1},
        {"cooldown_seconds": 86401},
        {"vision_prompt": "а" * 4001},
        {"notification_template": "а" * 1001},
        {"notification_template": "Привет {secret}"},
        {"notification_template": "Привет {}"},
        {"notification_template": "Привет {name"},
        {"action": "counter"},
        {"action": "unknown"},
        {"actions": []},
        {"actions": ["telegram", "telegram"]},
        {"actions": ["sms"]},
        {"actions": ["telegram", "sms"]},
        {"actions": "telegram"},
        {"actions": [1]},
        {"enabled": "true"},
        {"extra": 1},
    ],
)
def test_create_validation_422(overrides: dict[str, object]) -> None:
    client = make_client()
    login(client)
    response = client.post("/api/scenarios", json=payload(**overrides))
    assert response.status_code == 422


def test_counter_action_has_clear_message() -> None:
    client = make_client()
    login(client)
    response = client.post("/api/scenarios", json=payload(action="counter"))
    assert response.status_code == 422
    assert "Пока поддерживается только notify" in response.text
    response_with_actions = client.post(
        "/api/scenarios", json=payload(action="counter", actions=["voice"])
    )
    assert response_with_actions.status_code == 422
    assert "Пока поддерживается только notify" in response_with_actions.text


def test_scenario_actions_default_voice_and_order_normalization() -> None:
    client = make_client()
    login(client)

    default = client.post("/api/scenarios", json=payload(name="По умолчанию"))
    assert default.status_code == 201
    assert default.json()["scenario"]["actions"] == ["telegram"]

    voice_only = client.post("/api/scenarios", json=payload(name="Только голос", actions=["voice"]))
    assert voice_only.status_code == 201
    voice_item = voice_only.json()["scenario"]
    assert voice_item["actions"] == ["voice"]
    assert voice_item["action"] == "notify"

    both = client.post("/api/scenarios", json=payload(name="Оба", actions=["voice", "telegram"]))
    assert both.status_code == 201
    both_item = both.json()["scenario"]
    assert both_item["actions"] == ["telegram", "voice"]

    updated = client.put(
        f"/api/scenarios/{both_item['id']}",
        json=payload(name="Оба", actions=["voice"]),
    )
    assert updated.status_code == 200
    updated_item = updated.json()["scenario"]
    assert updated_item["actions"] == ["voice"]
    assert updated_item["config_version"] == 2

    # Старый клиент без actions при обновлении получает telegram по умолчанию.
    legacy_update = client.put(
        f"/api/scenarios/{voice_item['id']}", json=payload(name="Старый клиент")
    )
    assert legacy_update.status_code == 200
    assert legacy_update.json()["scenario"]["actions"] == ["telegram"]


def test_scenario_actions_logged_with_action_in_debug_log() -> None:
    debug_logs = InMemoryDebugLogStore()
    client = make_client(debug_logs=debug_logs)
    login(client)
    created = client.post("/api/scenarios", json=payload(name="Голос", actions=["voice"]))
    assert created.status_code == 201
    scenario_id = created.json()["scenario"]["id"]
    updated = client.put(
        f"/api/scenarios/{scenario_id}",
        json=payload(name="Оба", actions=["telegram", "voice"]),
    )
    assert updated.status_code == 200

    entries = asyncio.run(debug_logs.list(limit=50))
    by_message = {entry.message: entry for entry in entries}
    created_entry = by_message["scenario_created"]
    assert created_entry.details["action"] == "notify"
    assert created_entry.details["actions"] == ["voice"]
    updated_entry = by_message["scenario_updated"]
    assert updated_entry.details["action"] == "notify"
    assert updated_entry.details["actions"] == ["telegram", "voice"]


def test_create_frigate_target_validation_422() -> None:
    client = make_client()
    login(client)
    assert client.post("/api/scenarios", json=payload(camera="garage")).status_code == 422
    assert client.post("/api/scenarios", json=payload(zone="yard")).status_code == 422
    # car есть в общем списке, но не у living_room — комбинация невалидна
    assert client.post("/api/scenarios", json=payload(labels=["car"])).status_code == 422
    assert client.get("/api/scenarios").json() == {"scenarios": []}


def test_create_frigate_unavailable_503_and_bad_response_502() -> None:
    unavailable = FakeCameraGateway(config_error=FrigateUnavailableError("нет связи"))
    client = make_client(unavailable)
    login(client)
    response = client.post("/api/scenarios", json=payload())
    assert response.status_code == 503
    assert response.json() == {"detail": "Frigate недоступен"}

    broken = FakeCameraGateway(config_error=FrigateResponseError("битый ответ"))
    client = make_client(broken)
    login(client)
    response = client.post("/api/scenarios", json=payload())
    assert response.status_code == 502
    assert response.json() == {"detail": "Frigate вернул некорректный ответ"}


def test_update_validates_frigate_target() -> None:
    client = make_client()
    login(client)
    scenario_id = client.post("/api/scenarios", json=payload()).json()["scenario"]["id"]
    response = client.put(f"/api/scenarios/{scenario_id}", json=payload(zone="yard"))
    assert response.status_code == 422
    # сценарий не изменился
    listed = client.get("/api/scenarios").json()["scenarios"][0]
    assert listed["zone"] == "indoor"
    assert listed["config_version"] == 1


def test_scenarios_store_unavailable_503() -> None:
    store = InMemoryScenarioStore(failure=DatabaseUnavailableError("секретная причина"))
    client = make_client(scenarios=store)
    login(client)
    for response in (
        client.get("/api/scenarios"),
        client.post("/api/scenarios", json=payload()),
        client.put(f"/api/scenarios/{MISSING_UUID}", json=payload()),
        client.delete(f"/api/scenarios/{MISSING_UUID}"),
    ):
        assert response.status_code == 503
        assert response.json() == {"detail": "Хранилище сценариев недоступно"}
        assert "секретная причина" not in response.text


def test_created_scenario_can_be_fetched_after_restart_store_persists() -> None:
    store = InMemoryScenarioStore()
    client = make_client(scenarios=store)
    login(client)
    scenario_id = client.post("/api/scenarios", json=payload()).json()["scenario"]["id"]
    assert uuid4() != scenario_id
    other_client = make_client(scenarios=store)
    login(other_client)
    assert [s["id"] for s in other_client.get("/api/scenarios").json()["scenarios"]] == [
        scenario_id
    ]
