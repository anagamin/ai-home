"""Тесты FrigateClient.list_cameras (httpx.MockTransport, без сети)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ai_house.frigate import (
    CameraInfo,
    FrigateClient,
    FrigateResponseError,
    FrigateUnavailableError,
)

BASE_URL = "http://frigate:5000"


def client(handler) -> FrigateClient:
    return FrigateClient(BASE_URL, 3.0, transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


def test_list_cameras_parses_online_and_sorts() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "cameras": {
                    "outdoor": {"camera_fps": 0},
                    "living_room": {"camera_fps": 5},
                    "garage": {"camera_fps": 12.5},
                    "bool_fps": {"camera_fps": True},
                    "string_fps": {"camera_fps": "5"},
                    "missing_fps": {},
                    "not_object": "broken",
                }
            },
        )

    frigate = client(handler)
    cameras = run(frigate.list_cameras())
    assert cameras == [
        CameraInfo(name="bool_fps", online=False),
        CameraInfo(name="garage", online=True),
        CameraInfo(name="living_room", online=True),
        CameraInfo(name="missing_fps", online=False),
        CameraInfo(name="not_object", online=False),
        CameraInfo(name="outdoor", online=False),
        CameraInfo(name="string_fps", online=False),
    ]
    assert [request.url.path for request in requests] == ["/api/stats"]


def test_list_cameras_empty() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"cameras": {}})

    assert run(client(handler).list_cameras()) == []


@pytest.mark.parametrize("status", (400, 500, 503))
def test_list_cameras_http_error_raises_unavailable(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={})

    with pytest.raises(FrigateUnavailableError):
        run(client(handler).list_cameras())


def test_list_cameras_network_error_raises_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(FrigateUnavailableError):
        run(client(handler).list_cameras())


def test_list_cameras_invalid_json_raises_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    with pytest.raises(FrigateResponseError):
        run(client(handler).list_cameras())


@pytest.mark.parametrize(
    "payload",
    (
        {},
        {"cameras": []},
        {"cameras": "living_room"},
        {"cameras": None},
    ),
)
def test_list_cameras_bad_structure_raises_response_error(payload: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(FrigateResponseError):
        run(client(handler).list_cameras())


def test_list_cameras_non_object_stats_raises_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"cameras": {}}])

    with pytest.raises(FrigateResponseError):
        run(client(handler).list_cameras())
