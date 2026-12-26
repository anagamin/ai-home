"""Клиент внутреннего API Frigate: подсчёт активных событий `person` и кадры камер."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)


class FrigateError(Exception):
    """Базовая ошибка при работе с Frigate."""


class FrigateUnavailableError(FrigateError):
    """Frigate недоступен: сеть, таймаут или HTTP-ошибка."""


class FrigateResponseError(FrigateError):
    """Frigate вернул невалидный JSON или неожиданную структуру ответа."""


class CameraUnavailableError(FrigateError):
    """Камера не найдена или не работает (camera_fps <= 0). Это unknown, а не 0."""


class PersonCountProvider(Protocol):
    """Источник количества людей (активных событий person) по камере."""

    async def count_persons(self, camera: str) -> int: ...


@dataclass(frozen=True)
class CameraFrame:
    """Кадр с камеры: байты изображения и его MIME-тип."""

    data: bytes
    mime_type: str


class CameraGateway(PersonCountProvider, Protocol):
    """Источник данных камер: счётчик людей и последний кадр."""

    async def get_latest_frame(self, camera: str) -> CameraFrame: ...


class FrigateClient:
    """Обёртка над внутренним REST API Frigate (http://frigate:5000, без аутентификации).

    Порт 5000 Frigate не публикуется наружу — клиент работает только внутри docker-сети.
    """

    def __init__(self, base_url: str, timeout_seconds: float) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def count_persons(self, camera: str) -> int:
        """Количество активных (in_progress) событий person по камере.

        Сначала проверяет по /api/stats, что камера существует и работает (camera_fps > 0),
        иначе CameraUnavailableError — недоступная камера не превращается в 0.
        """
        await self._ensure_camera_online(camera)
        try:
            response = await self._http.get(
                "/api/events",
                params={"camera": camera, "label": "person", "in_progress": 1, "limit": 100},
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Frigate /api/events недоступен (камера=%s, ошибка=%s)", camera, type(exc).__name__
            )
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code >= 400:
            logger.warning("Frigate /api/events: HTTP %s (камера=%s)", response.status_code, camera)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на /api/events"
            )
        try:
            events = response.json()
        except ValueError as exc:
            raise FrigateResponseError("Frigate вернул невалидный JSON в /api/events") from exc
        if not isinstance(events, list):
            raise FrigateResponseError("Frigate /api/events: ожидается JSON-список")
        return len(events)

    async def _ensure_camera_online(self, camera: str) -> None:
        try:
            response = await self._http.get("/api/stats")
        except httpx.HTTPError as exc:
            logger.warning(
                "Frigate /api/stats недоступен (камера=%s, ошибка=%s)", camera, type(exc).__name__
            )
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code >= 400:
            logger.warning("Frigate /api/stats: HTTP %s (камера=%s)", response.status_code, camera)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на /api/stats"
            )
        try:
            stats = response.json()
        except ValueError as exc:
            raise FrigateResponseError("Frigate вернул невалидный JSON в /api/stats") from exc
        if not isinstance(stats, dict):
            raise FrigateResponseError("Frigate /api/stats: ожидается JSON-объект")
        cameras = stats.get("cameras")
        if not isinstance(cameras, dict):
            raise FrigateResponseError("Frigate /api/stats: отсутствует объект cameras")
        camera_stats = cameras.get(camera)
        if not isinstance(camera_stats, dict):
            raise CameraUnavailableError(f"камера {camera} отсутствует в статистике Frigate")
        fps = camera_stats.get("camera_fps")
        if isinstance(fps, bool) or not isinstance(fps, int | float) or fps <= 0:
            raise CameraUnavailableError(f"камера {camera} не работает (camera_fps <= 0)")

    async def get_latest_frame(self, camera: str) -> CameraFrame:
        """Последний кадр камеры (WebP).

        Сначала проверяет по /api/stats, что камера существует и работает. Заглушку
        «камера offline» модели не отдаём — это CameraUnavailableError, а не картинка.
        """
        await self._ensure_camera_online(camera)
        try:
            response = await self._http.get(f"/api/{camera}/latest.webp")
        except httpx.HTTPError as exc:
            logger.warning(
                "Frigate latest.webp недоступен (камера=%s, ошибка=%s)",
                camera,
                type(exc).__name__,
            )
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.headers.get("X-Frigate-Offline", "").strip().lower() == "true":
            raise CameraUnavailableError(f"камера {camera} не отдаёт кадр (offline)")
        if response.status_code >= 400:
            logger.warning("Frigate latest.webp: HTTP %s (камера=%s)", response.status_code, camera)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на /api/{camera}/latest.webp"
            )
        if not response.content:
            raise FrigateResponseError("Frigate вернул пустое тело кадра")
        content_type = response.headers.get("content-type", "")
        mime_type = content_type.split(";", 1)[0].strip().lower()
        if not mime_type.startswith("image/"):
            mime_type = "image/webp"
        return CameraFrame(data=response.content, mime_type=mime_type)
