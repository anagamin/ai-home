"""Клиент локального голосового хост-агента (HTTP поверх Unix-сокета).

Протокол v1:
- `GET /v1/status` → `{protocol_version: 1, connected, sink_available, busy}`;
- `POST /v1/connection` `{connected: bool}` → `{connected, sink_available, changed}`;
- `POST /v1/play` (тело — WAV, `Content-Type: audio/wav`, `Idempotency-Key`) →
  `{played, duplicate, duration_seconds}`.

Токен передаётся в заголовке `Authorization: Bearer ...` и не попадает в тексты
исключений и логи. Ошибки типизированы: недоступность/таймаут — 503 на верхнем
уровне, некорректный ответ или чужая версия протокола — 502, отказ агента
подключить/отключить колонку (HTTP 409) — 409.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

import httpx

PROTOCOL_VERSION = 1
# Должен покрывать bluetoothctl connect (15 с) + ожидание sink (15 с) хост-агента.
DEFAULT_TIMEOUT_SECONDS = 45.0
# Должен покрывать connect/sink (до 30 с) + длинный WAV (до 120 с).
DEFAULT_PLAY_TIMEOUT_SECONDS = 180.0
_BASE_URL = "http://voice-agent"


class VoiceAgentError(Exception):
    """Базовая ошибка голосового хост-агента (без секретов в сообщении)."""


class VoiceAgentUnavailableError(VoiceAgentError):
    """Агент недоступен: сеть, таймаут, HTTP 5xx/429."""


class VoiceAgentProtocolError(VoiceAgentError):
    """Некорректный ответ агента или несовместимая версия протокола."""


class VoiceAgentConnectionError(VoiceAgentError):
    """Агент отклонил изменение подключения колонки (HTTP 409)."""


@dataclass(frozen=True)
class VoiceAgentStatus:
    """Статус агента и Bluetooth-колонки (`GET /v1/status`)."""

    protocol_version: int
    connected: bool
    sink_available: bool
    busy: bool


@dataclass(frozen=True)
class VoiceAgentConnectionResult:
    """Результат `POST /v1/connection`."""

    connected: bool
    sink_available: bool
    changed: bool


@dataclass(frozen=True)
class VoiceAgentPlayResult:
    """Результат `POST /v1/play`."""

    played: bool
    duplicate: bool
    duration_seconds: float


class VoiceAgentGateway(Protocol):
    """Интерфейс голосового хост-агента (реальный клиент или fake в тестах)."""

    async def status(self) -> VoiceAgentStatus: ...

    async def set_connected(self, connected: bool) -> VoiceAgentConnectionResult: ...

    async def play_wav(self, wav: bytes, idempotency_key: str) -> VoiceAgentPlayResult: ...


def _require_bool(payload: dict[str, object], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise VoiceAgentProtocolError(f"поле {key} должно быть boolean")
    return value


def _require_non_negative_number(payload: dict[str, object], key: str) -> float:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise VoiceAgentProtocolError(f"поле {key} должно быть числом")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise VoiceAgentProtocolError(f"поле {key} должно быть неотрицательным числом")
    return number


def _validate_protocol_version(payload: dict[str, object], *, required: bool) -> int | None:
    """Проверяет protocol_version == 1; отсутствие допустимо там, где не обязательно."""
    if "protocol_version" not in payload:
        if required:
            raise VoiceAgentProtocolError("в ответе агента отсутствует protocol_version")
        return None
    value = payload["protocol_version"]
    if isinstance(value, bool) or not isinstance(value, int) or value != PROTOCOL_VERSION:
        raise VoiceAgentProtocolError("несовместимая версия протокола голосового агента")
    return value


class VoiceAgentClient:
    """HTTP-клиент агента поверх Unix-сокета (httpx, без сетевого стека TCP).

    httpx-клиент/транспорт можно подменить (client/transport) — для тестов без
    реального агента. Секретный токен в сообщения ошибок не попадает.
    """

    def __init__(
        self,
        socket_path: str,
        token: str = "",
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        play_timeout_seconds: float = DEFAULT_PLAY_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = token
        self._timeout = httpx.Timeout(timeout_seconds)
        self._play_timeout = httpx.Timeout(play_timeout_seconds)
        self._owns_client = client is None
        if client is not None:
            self._http = client
        else:
            if transport is None:
                transport = httpx.AsyncHTTPTransport(uds=socket_path)
            # trust_env=False: UDS-запросы не должны уходить через системный прокси.
            self._http = httpx.AsyncClient(transport=transport, trust_env=False)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: httpx.Timeout,
        json_body: dict[str, object] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            return await self._http.request(
                method,
                f"{_BASE_URL}{path}",
                content=content,
                json=json_body,
                headers=self._headers(headers),
                timeout=timeout,
            )
        except (httpx.HTTPError, TimeoutError) as exc:
            raise VoiceAgentUnavailableError("Голосовой агент недоступен") from exc

    @staticmethod
    def _parse_json(response: httpx.Response, *, allow_conflict: bool) -> dict[str, object]:
        status = response.status_code
        if status == 200:
            try:
                payload = response.json()
            except ValueError as exc:
                raise VoiceAgentProtocolError("агент вернул невалидный JSON") from exc
            if not isinstance(payload, dict):
                raise VoiceAgentProtocolError("агент вернул не JSON-объект")
            return payload
        if status == 409 and allow_conflict:
            raise VoiceAgentConnectionError("агент отклонил операцию (HTTP 409)")
        if status == 429 or status >= 500:
            raise VoiceAgentUnavailableError(f"агент недоступен (HTTP {status})")
        raise VoiceAgentProtocolError(f"агент вернул неожиданный HTTP {status}")

    async def status(self) -> VoiceAgentStatus:
        response = await self._request("GET", "/v1/status", timeout=self._timeout)
        payload = self._parse_json(response, allow_conflict=False)
        version = _validate_protocol_version(payload, required=True)
        return VoiceAgentStatus(
            protocol_version=PROTOCOL_VERSION if version is None else version,
            connected=_require_bool(payload, "connected"),
            sink_available=_require_bool(payload, "sink_available"),
            busy=_require_bool(payload, "busy"),
        )

    async def set_connected(self, connected: bool) -> VoiceAgentConnectionResult:
        response = await self._request(
            "POST",
            "/v1/connection",
            json_body={"connected": connected},
            timeout=self._timeout,
        )
        payload = self._parse_json(response, allow_conflict=True)
        # В протоколе v1 поле protocol_version обязательно в /v1/status; если
        # агент прислал его и здесь — значение должно совпадать.
        _validate_protocol_version(payload, required=False)
        return VoiceAgentConnectionResult(
            connected=_require_bool(payload, "connected"),
            sink_available=_require_bool(payload, "sink_available"),
            changed=_require_bool(payload, "changed"),
        )

    async def play_wav(self, wav: bytes, idempotency_key: str) -> VoiceAgentPlayResult:
        if not idempotency_key:
            raise ValueError("idempotency_key не должен быть пустым")
        response = await self._request(
            "POST",
            "/v1/play",
            content=wav,
            headers={
                "Content-Type": "audio/wav",
                "Idempotency-Key": idempotency_key,
            },
            timeout=self._play_timeout,
        )
        payload = self._parse_json(response, allow_conflict=True)
        _validate_protocol_version(payload, required=False)
        return VoiceAgentPlayResult(
            played=_require_bool(payload, "played"),
            duplicate=_require_bool(payload, "duplicate"),
            duration_seconds=_require_non_negative_number(payload, "duration_seconds"),
        )
