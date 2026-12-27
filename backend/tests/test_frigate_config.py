"""Тесты FrigateClient.get_config: безопасный парсинг камер/зон/меток без секретов."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ai_house.frigate import (
    FrigateCameraConfig,
    FrigateClient,
    FrigateConfig,
    FrigateResponseError,
    FrigateUnavailableError,
)

BASE_URL = "http://frigate:5000"
CONFIG_PAYLOAD = {
    "cameras": {
        "outdoor": {
            "name": "outdoor",
            "ffmpeg": {"inputs": [{"path": "rtsp://admin:secret-pass@10.0.0.5/stream"}]},
            "zones": {"yard": {"coordinates": "0,0,1,1"}, "gate": {"coordinates": "0,0,1,1"}},
        },
        "living_room": {
            "name": "living_room",
            "rtsp_user": "admin",
            "rtsp_password": "super-secret-password",
            "zones": {"indoor": {"coordinates": "0,0,1,1"}, "table": {}},
        },
    },
    "objects": {
        "track": ["person", "cat", "car", "person"],
        "filters": {"person": {"min_area": 10}},
    },
    "mqtt": {"password": "mqtt-secret-password"},
    "database": {"password": "db-secret-password"},
}


def client(handler) -> FrigateClient:
    return FrigateClient(BASE_URL, 3.0, transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


def test_get_config_parses_safe_slice() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=CONFIG_PAYLOAD)

    config = run(client(handler).get_config())
    assert requests[0].url.path == "/api/config"
    assert config == FrigateConfig(
        cameras=(
            FrigateCameraConfig(
                name="living_room", zones=("indoor", "table"), labels=("person", "cat", "car")
            ),
            FrigateCameraConfig(
                name="outdoor", zones=("gate", "yard"), labels=("person", "cat", "car")
            ),
        ),
        labels=("person", "cat", "car"),
    )
    # Секреты из сырого конфига не попадают в результат.
    rendered = repr(config)
    for secret in ("secret-pass", "super-secret-password", "mqtt-secret", "db-secret", "rtsp://"):
        assert secret not in rendered


def test_get_config_per_camera_labels_override() -> None:
    payload = {
        "cameras": {
            "living_room": {"zones": {}, "objects": {"track": ["person", "dog"]}},
        },
        "objects": {"track": ["person", "cat"]},
    }
    config = run(client(lambda _: httpx.Response(200, json=payload)).get_config())
    assert config.labels == ("person", "cat")
    assert config.cameras == (
        FrigateCameraConfig(name="living_room", zones=(), labels=("person", "dog")),
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"cameras": [], "objects": {"track": ["person"]}},
        {"cameras": {}, "objects": {}},
        {"cameras": {}, "objects": {"track": "person"}},
        {"cameras": {}, "objects": None},
    ],
)
def test_get_config_bad_structure_raises_response_error(payload: object) -> None:
    frigate = client(lambda _, payload=payload: httpx.Response(200, json=payload))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_config())


def test_get_config_invalid_json_raises_response_error() -> None:
    with pytest.raises(FrigateResponseError):
        run(client(lambda _: httpx.Response(200, text="not-json")).get_config())


@pytest.mark.parametrize("status", (400, 404, 500, 503))
def test_get_config_http_error_raises_unavailable(status: int) -> None:
    with pytest.raises(FrigateUnavailableError):
        run(client(lambda _, status=status: httpx.Response(status, json={})).get_config())


def test_get_config_network_error_raises_unavailable() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(FrigateUnavailableError):
        run(client(handler).get_config())
