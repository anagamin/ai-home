"""Тесты инструментов LLM: результаты, ошибки, allowlist vision-камер."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from conftest import DEFAULT_TEST_STATES, FakeAIProvider, FakeCameraGateway

import ai_house.tools
from ai_house.frigate import CameraFrame, CameraUnavailableError, FrigateUnavailableError
from ai_house.llm import AIUnavailableError
from ai_house.states import (
    STATE_DEFINITIONS,
    WATCH_HOME,
    InMemoryStateStore,
    StatesUnavailableError,
)
from ai_house.tools import execute_tool, tool_specs

NO_VISION = frozenset()
LIVING_ROOM_ONLY = frozenset({"living_room"})


def run_tool(
    name: str,
    arguments: str,
    *,
    frigate: FakeCameraGateway | None = None,
    ai: FakeAIProvider | None = None,
    cloud_vision_cameras=frozenset(),
    states: InMemoryStateStore | None = None,
) -> str:
    return asyncio.run(
        execute_tool(
            name,
            arguments,
            frigate=frigate or FakeCameraGateway(),
            ai=ai or FakeAIProvider(),
            cloud_vision_cameras=cloud_vision_cameras,
            states=states or InMemoryStateStore(dict(DEFAULT_TEST_STATES)),
        )
    )


def test_count_people_ok() -> None:
    result = run_tool(
        "count_people",
        '{"camera": "living_room"}',
        frigate=FakeCameraGateway({"living_room": 2}),
    )
    assert json.loads(result) == {"ok": True, "camera": "living_room", "count": 2}


def test_count_people_frigate_error_is_json_error() -> None:
    result = run_tool(
        "count_people",
        '{"camera": "outdoor"}',
        frigate=FakeCameraGateway(errors={"outdoor": FrigateUnavailableError("нет связи")}),
    )
    assert json.loads(result) == {
        "ok": False,
        "camera": "outdoor",
        "error": "камера недоступна или Frigate не отвечает",
    }


def test_count_people_camera_unavailable() -> None:
    result = run_tool(
        "count_people",
        '{"camera": "outdoor"}',
        frigate=FakeCameraGateway(errors={"outdoor": CameraUnavailableError("offline")}),
    )
    assert json.loads(result)["ok"] is False


def test_count_people_unknown_camera() -> None:
    result = run_tool("count_people", '{"camera": "kitchen"}')
    assert json.loads(result)["ok"] is False


def test_unknown_tool() -> None:
    result = run_tool("execute_shell", '{"command": "rm -rf /"}')
    assert json.loads(result) == {"ok": False, "error": "неизвестный инструмент"}


def test_invalid_arguments_json() -> None:
    result = run_tool("count_people", "{битый json")
    assert json.loads(result) == {"ok": False, "error": "невалидные аргументы инструмента"}


def test_arguments_not_an_object() -> None:
    result = run_tool("count_people", '["living_room"]')
    assert json.loads(result) == {"ok": False, "error": "невалидные аргументы инструмента"}


def test_describe_camera_ok() -> None:
    frigate = FakeCameraGateway(
        frames={"living_room": CameraFrame(data=b"frame", mime_type="image/webp")}
    )
    ai = FakeAIProvider(image_reply="В зале пусто.")
    result = run_tool(
        "describe_camera",
        '{"camera": "living_room", "question": "Что в зале?"}',
        frigate=frigate,
        ai=ai,
        cloud_vision_cameras=LIVING_ROOM_ONLY,
    )
    assert json.loads(result) == {
        "ok": True,
        "camera": "living_room",
        "description": "В зале пусто.",
    }
    assert ai.image_calls == [(b"frame", "image/webp", "Что в зале?")]


def test_describe_camera_rejected_outside_allowlist() -> None:
    frigate = FakeCameraGateway()
    ai = FakeAIProvider()
    result = run_tool(
        "describe_camera",
        '{"camera": "outdoor", "question": "Что на улице?"}',
        frigate=frigate,
        ai=ai,
        cloud_vision_cameras=NO_VISION,
    )
    assert json.loads(result)["ok"] is False
    assert frigate.frame_requests == []  # кадр не запрашивался
    assert ai.image_calls == []  # в облако ничего не ушло


def test_describe_camera_frame_error() -> None:
    frigate = FakeCameraGateway(frame_errors={"living_room": CameraUnavailableError("offline")})
    ai = FakeAIProvider()
    result = run_tool(
        "describe_camera",
        '{"camera": "living_room", "question": "Что в зале?"}',
        frigate=frigate,
        ai=ai,
        cloud_vision_cameras=LIVING_ROOM_ONLY,
    )
    assert json.loads(result)["ok"] is False
    assert ai.image_calls == []


def test_describe_camera_ai_error() -> None:
    frigate = FakeCameraGateway()
    ai = FakeAIProvider(image_error=AIUnavailableError("облако недоступно"))
    result = run_tool(
        "describe_camera",
        '{"camera": "living_room", "question": "Что в зале?"}',
        frigate=frigate,
        ai=ai,
        cloud_vision_cameras=LIVING_ROOM_ONLY,
    )
    assert json.loads(result)["ok"] is False
    assert "облачная модель" in json.loads(result)["error"]


def test_describe_camera_question_validation() -> None:
    for question in ("", "   ", "q" * 501):
        result = run_tool(
            "describe_camera",
            json.dumps({"camera": "living_room", "question": question}),
            cloud_vision_cameras=LIVING_ROOM_ONLY,
        )
        assert json.loads(result)["ok"] is False
    # без question вовсе
    result = run_tool(
        "describe_camera", '{"camera": "living_room"}', cloud_vision_cameras=LIVING_ROOM_ONLY
    )
    assert json.loads(result)["ok"] is False


def test_tool_specs_respect_allowlist() -> None:
    assert [spec["function"]["name"] for spec in tool_specs(NO_VISION)] == [
        "count_people",
        "get_home_states",
        "set_watch_home",
    ]
    both = tool_specs(frozenset({"living_room", "outdoor"}))
    assert [spec["function"]["name"] for spec in both] == [
        "count_people",
        "describe_camera",
        "get_home_states",
        "set_watch_home",
    ]
    enum = both[1]["function"]["parameters"]["properties"]["camera"]["enum"]
    assert set(enum) == {"living_room", "outdoor"}


def test_tool_specs_have_no_generic_tools() -> None:
    # Только типизированные инструменты; generic-доступа (shell/sql/состояний) нет.
    for spec in tool_specs(NO_VISION):
        name = spec["function"]["name"]
        assert name in {"count_people", "describe_camera", "get_home_states", "set_watch_home"}


def test_describe_camera_enum_only_allowed_cameras() -> None:
    spec = tool_specs(LIVING_ROOM_ONLY)[1]
    enum = spec["function"]["parameters"]["properties"]["camera"]["enum"]
    assert enum == ["living_room"]


# --- Состояния дома (get_home_states / set_watch_home) ---


def test_get_home_states_ok() -> None:
    result = run_tool("get_home_states", "{}")
    body = json.loads(result)
    assert body["ok"] is True
    assert set(body["states"]) == {"watch_home", "alice_connected"}
    item = body["states"]["watch_home"]
    assert item["value"] is False
    assert body["states"]["alice_connected"]["value"] is False
    assert "T" in item["updated_at"]  # ISO 8601
    assert "error" not in body


def test_get_home_states_reflects_store_changes() -> None:
    states = InMemoryStateStore({"watch_home": True, "alice_connected": False})
    result = run_tool("get_home_states", "{}", states=states)
    assert json.loads(result)["states"]["watch_home"]["value"] is True


def test_get_home_states_store_error() -> None:
    states = InMemoryStateStore(
        dict(DEFAULT_TEST_STATES), failure=StatesUnavailableError("БД недоступна")
    )
    result = run_tool("get_home_states", "{}", states=states)
    assert json.loads(result) == {"ok": False, "error": "Хранилище состояний недоступно"}


def test_get_home_states_extra_arguments_invalid() -> None:
    result = run_tool("get_home_states", '{"key": "watch_home"}')
    assert json.loads(result)["ok"] is False


def test_set_watch_home_true_and_false() -> None:
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    result = run_tool("set_watch_home", '{"enabled": true}', states=states)
    body = json.loads(result)
    assert body["ok"] is True
    assert body["state"] == {
        "key": "watch_home",
        "value": True,
        "updated_at": body["state"]["updated_at"],
    }
    assert "T" in body["state"]["updated_at"]
    assert asyncio.run(states.get_state("watch_home")).value is True

    result = run_tool("set_watch_home", '{"enabled": false}', states=states)
    body = json.loads(result)
    assert body["ok"] is True
    assert body["state"]["key"] == "watch_home"
    assert body["state"]["value"] is False
    assert asyncio.run(states.get_state("watch_home")).value is False


def test_set_watch_home_idempotent() -> None:
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    for _ in range(2):
        result = run_tool("set_watch_home", '{"enabled": true}', states=states)
        assert json.loads(result)["state"]["value"] is True


def test_set_watch_home_invalid_arguments() -> None:
    for arguments in (
        '{"enabled": "true"}',  # строка вместо bool
        '{"enabled": 1}',  # число
        '{"enabled": null}',  # null
        "{}",  # отсутствует
        '{"enabled": true, "extra": 1}',  # лишнее поле
    ):
        result = run_tool("set_watch_home", arguments)
        assert json.loads(result)["ok"] is False, arguments


def test_set_watch_home_store_error() -> None:
    states = InMemoryStateStore(
        dict(DEFAULT_TEST_STATES), failure=StatesUnavailableError("БД недоступна")
    )
    result = run_tool("set_watch_home", '{"enabled": true}', states=states)
    assert json.loads(result) == {"ok": False, "error": "Хранилище состояний недоступно"}


def test_set_watch_home_rejected_when_llm_not_writable(monkeypatch: pytest.MonkeyPatch) -> None:
    # llm_writable=false в реестре: инструмент возвращает ok=false и не пишет
    # в хранилище. Канал человека (REST PATCH) этой проверкой не ограничен.
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    locked = replace(STATE_DEFINITIONS[WATCH_HOME], llm_writable=False)
    monkeypatch.setattr(ai_house.tools, "STATE_DEFINITIONS", {WATCH_HOME: locked})
    result = run_tool("set_watch_home", '{"enabled": true}', states=states)
    assert json.loads(result) == {"ok": False, "error": "Изменение этого состояния недоступно"}
    assert asyncio.run(states.get_state(WATCH_HOME)).value is False  # значение не тронуто


def test_set_watch_home_allowed_when_llm_writable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Явная фиксация текущего решения реестра: watch_home доступен LLM.
    states = InMemoryStateStore(dict(DEFAULT_TEST_STATES))
    monkeypatch.setattr(ai_house.tools, "STATE_DEFINITIONS", dict(STATE_DEFINITIONS))
    result = run_tool("set_watch_home", '{"enabled": true}', states=states)
    assert json.loads(result)["ok"] is True
