"""Тесты HTTP-клиента голосового хост-агента (httpx.MockTransport, без сети)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from ai_house.voice_client import (
    DEFAULT_PLAY_TIMEOUT_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    VoiceAgentClient,
    VoiceAgentConnectionError,
    VoiceAgentConnectionResult,
    VoiceAgentPlayResult,
    VoiceAgentProtocolError,
    VoiceAgentStatus,
    VoiceAgentUnavailableError,
)

TOKEN = "voice-agent-secret-token"


def run(coro):
    return asyncio.run(coro)


def make_client(
    handler,
    *,
    token: str = TOKEN,
    timeout_seconds: float = 1.0,
    play_timeout_seconds: float = 2.0,
) -> VoiceAgentClient:
    return VoiceAgentClient(
        "/tmp/voice-agent.sock",
        token,
        timeout_seconds=timeout_seconds,
        play_timeout_seconds=play_timeout_seconds,
        transport=httpx.MockTransport(handler),
    )


def test_status_success_headers_and_parsing() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.headers.get("authorization")))
        return httpx.Response(
            200,
            json={
                "protocol_version": 1,
                "connected": True,
                "sink_available": False,
                "busy": True,
            },
        )

    async def scenario() -> None:
        client = make_client(handler)
        try:
            result = await client.status()
        finally:
            await client.aclose()
        assert result == VoiceAgentStatus(
            protocol_version=1, connected=True, sink_available=False, busy=True
        )

    run(scenario())
    assert seen == [("GET", "http://voice-agent/v1/status", f"Bearer {TOKEN}")]


def test_set_connected_success_request_and_result() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={"connected": True, "sink_available": True, "changed": True},
        )

    async def scenario() -> None:
        client = make_client(handler)
        try:
            result = await client.set_connected(True)
        finally:
            await client.aclose()
        assert result == VoiceAgentConnectionResult(
            connected=True, sink_available=True, changed=True
        )

    run(scenario())
    assert captured == {
        "method": "POST",
        "path": "/v1/connection",
        "body": {"connected": True},
        "auth": f"Bearer {TOKEN}",
    }


def test_play_wav_success_request_headers_and_result() -> None:
    captured: dict[str, object] = {}
    wav = b"RIFF\x24\x00\x00\x00WAVEfmt "

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = request.content
        captured["content_type"] = request.headers.get("content-type")
        captured["idempotency_key"] = request.headers.get("idempotency-key")
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={"played": True, "duplicate": False, "duration_seconds": 1.25},
        )

    async def scenario() -> None:
        client = make_client(handler)
        try:
            result = await client.play_wav(wav, "delivery-uuid-1")
        finally:
            await client.aclose()
        assert result == VoiceAgentPlayResult(played=True, duplicate=False, duration_seconds=1.25)

    run(scenario())
    assert captured == {
        "method": "POST",
        "path": "/v1/play",
        "body": wav,
        "content_type": "audio/wav",
        "idempotency_key": "delivery-uuid-1",
        "auth": f"Bearer {TOKEN}",
    }


def test_separate_timeouts_for_status_and_play() -> None:
    timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        extension = request.extensions.get("timeout")
        assert isinstance(extension, dict)
        timeouts.append(float(extension["read"]))
        if request.url.path == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "protocol_version": 1,
                    "connected": False,
                    "sink_available": True,
                    "busy": False,
                },
            )
        return httpx.Response(
            200,
            json={"played": True, "duplicate": False, "duration_seconds": 0.1},
        )

    async def scenario() -> None:
        client = make_client(handler, timeout_seconds=1.5, play_timeout_seconds=7.0)
        try:
            await client.status()
            await client.play_wav(b"wav", "key-1")
        finally:
            await client.aclose()

    run(scenario())
    assert timeouts == [1.5, 7.0]


def test_default_timeout_covers_connect_and_sink_wait() -> None:
    timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        extension = request.extensions.get("timeout")
        assert isinstance(extension, dict)
        timeouts.append(float(extension["read"]))
        return httpx.Response(
            200,
            json={"connected": True, "sink_available": True, "changed": True},
        )

    assert DEFAULT_TIMEOUT_SECONDS >= 40.0

    async def scenario() -> None:
        client = VoiceAgentClient(
            "/tmp/voice-agent.sock",
            TOKEN,
            transport=httpx.MockTransport(handler),
        )
        try:
            await client.set_connected(True)
        finally:
            await client.aclose()

    run(scenario())
    assert timeouts == [DEFAULT_TIMEOUT_SECONDS]


def test_default_play_timeout_covers_connect_and_wav_duration() -> None:
    timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        extension = request.extensions.get("timeout")
        assert isinstance(extension, dict)
        timeouts.append(float(extension["read"]))
        return httpx.Response(
            200,
            json={"played": True, "duplicate": False, "duration_seconds": 0.1},
        )

    # Connect/sink (до 30 с) + WAV 120 с должны укладываться в таймаут по умолчанию.
    assert DEFAULT_PLAY_TIMEOUT_SECONDS >= 150.0

    async def scenario() -> None:
        client = VoiceAgentClient(
            "/tmp/voice-agent.sock",
            TOKEN,
            transport=httpx.MockTransport(handler),
        )
        try:
            await client.play_wav(b"wav", "key-1")
        finally:
            await client.aclose()

    run(scenario())
    assert timeouts == [DEFAULT_PLAY_TIMEOUT_SECONDS]


def test_no_authorization_header_when_token_empty() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(
            200,
            json={
                "protocol_version": 1,
                "connected": False,
                "sink_available": True,
                "busy": False,
            },
        )

    async def scenario() -> None:
        client = make_client(handler, token="")
        try:
            await client.status()
        finally:
            await client.aclose()

    run(scenario())
    assert seen == [None]


def test_timeout_maps_to_unavailable_without_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentUnavailableError) as exc_info:
                await client.status()
        finally:
            await client.aclose()
        assert TOKEN not in str(exc_info.value)

    run(scenario())


def test_connect_error_maps_to_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentUnavailableError):
                await client.set_connected(False)
        finally:
            await client.aclose()

    run(scenario())


@pytest.mark.parametrize("status_code", [429, 500, 502, 503])
def test_http_5xx_and_429_map_to_unavailable(status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "temporary"})

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentUnavailableError) as exc_info:
                await client.status()
        finally:
            await client.aclose()
        assert TOKEN not in str(exc_info.value)

    run(scenario())


def test_http_409_on_connection_maps_to_connection_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": "cannot connect"})

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentConnectionError) as exc_info:
                await client.set_connected(True)
        finally:
            await client.aclose()
        assert TOKEN not in str(exc_info.value)

    run(scenario())


def test_http_409_on_play_maps_to_connection_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": "not connected"})

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentConnectionError):
                await client.play_wav(b"wav", "key-1")
        finally:
            await client.aclose()

    run(scenario())


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
def test_unexpected_http_status_maps_to_protocol_error(status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "bad"})

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentProtocolError) as exc_info:
                await client.status()
        finally:
            await client.aclose()
        assert TOKEN not in str(exc_info.value)

    run(scenario())


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"{not json"),
        httpx.Response(200, json=["not", "object"]),
        httpx.Response(200, json={"protocol_version": 1, "connected": True}),
        httpx.Response(
            200,
            json={
                "protocol_version": 1,
                "connected": "true",
                "sink_available": True,
                "busy": False,
            },
        ),
    ],
)
def test_invalid_status_response_maps_to_protocol_error(response: httpx.Response) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentProtocolError):
                await client.status()
        finally:
            await client.aclose()

    run(scenario())


@pytest.mark.parametrize("protocol_version", [0, 2, "1", True, None])
def test_wrong_protocol_version_rejected(protocol_version: object) -> None:
    payload = {
        "protocol_version": protocol_version,
        "connected": False,
        "sink_available": True,
        "busy": False,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentProtocolError):
                await client.status()
        finally:
            await client.aclose()

    run(scenario())


def test_missing_protocol_version_rejected_for_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"connected": False, "sink_available": True, "busy": False},
        )

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentProtocolError):
                await client.status()
        finally:
            await client.aclose()

    run(scenario())


def test_connection_present_wrong_protocol_version_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "protocol_version": 2,
                "connected": True,
                "sink_available": True,
                "changed": True,
            },
        )

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentProtocolError):
                await client.set_connected(True)
        finally:
            await client.aclose()

    run(scenario())


@pytest.mark.parametrize(
    "payload",
    [
        {"played": True, "duplicate": False},
        {"played": "yes", "duplicate": False, "duration_seconds": 1.0},
        {"played": True, "duplicate": False, "duration_seconds": -1},
        {"played": True, "duplicate": False, "duration_seconds": True},
        {"played": True, "duplicate": False, "duration_seconds": "1.0"},
    ],
)
def test_invalid_play_response_maps_to_protocol_error(payload: dict[str, object]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async def scenario() -> None:
        client = make_client(handler)
        try:
            with pytest.raises(VoiceAgentProtocolError):
                await client.play_wav(b"wav", "key-1")
        finally:
            await client.aclose()

    run(scenario())


def test_play_wav_empty_idempotency_key_rejected() -> None:
    async def scenario() -> None:
        client = make_client(
            lambda request: httpx.Response(200, json={"played": True, "duplicate": False})
        )
        try:
            with pytest.raises(ValueError):
                await client.play_wav(b"wav", "")
        finally:
            await client.aclose()

    run(scenario())


def test_external_client_not_closed_by_aclose() -> None:
    async def scenario() -> None:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={
                        "protocol_version": 1,
                        "connected": False,
                        "sink_available": True,
                        "busy": False,
                    },
                )
            )
        )
        client = VoiceAgentClient("/tmp/voice-agent.sock", TOKEN, client=http)
        await client.status()
        await client.aclose()
        assert not http.is_closed
        await http.aclose()

    run(scenario())
