"""Тесты инструментов LLM: результаты, ошибки, allowlist vision-камер."""

from __future__ import annotations

import asyncio
import json

from conftest import FakeAIProvider, FakeCameraGateway

from ai_house.frigate import CameraFrame, CameraUnavailableError, FrigateUnavailableError
from ai_house.llm import AIUnavailableError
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
) -> str:
    return asyncio.run(
        execute_tool(
            name,
            arguments,
            frigate=frigate or FakeCameraGateway(),
            ai=ai or FakeAIProvider(),
            cloud_vision_cameras=cloud_vision_cameras,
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
    assert [spec["function"]["name"] for spec in tool_specs(NO_VISION)] == ["count_people"]
    both = tool_specs(frozenset({"living_room", "outdoor"}))
    assert [spec["function"]["name"] for spec in both] == ["count_people", "describe_camera"]
    enum = both[1]["function"]["parameters"]["properties"]["camera"]["enum"]
    assert set(enum) == {"living_room", "outdoor"}


def test_describe_camera_enum_only_allowed_cameras() -> None:
    spec = tool_specs(LIVING_ROOM_ONLY)[1]
    enum = spec["function"]["parameters"]["properties"]["camera"]["enum"]
    assert enum == ["living_room"]
