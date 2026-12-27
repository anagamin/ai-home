"""Клиент внутреннего API Frigate: события детекций, подсчёт людей и кадры камер."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

# Клип собирается ffmpeg concat и грузится по локальной сети (1–10 МБ): таймаут
# больше обычного FRIGATE_TIMEOUT_SECONDS, но не меньше 30 с.
_CLIP_TIMEOUT_SECONDS = 30.0
_DEFAULT_CLIP_MAX_BYTES = 50 * 1024 * 1024
# Текст HTTP-ошибки клипа читается не целиком: достаточно 4 КиБ, чтобы
# распознать «No recordings found».
_ERROR_BODY_LIMIT = 4096


class FrigateError(Exception):
    """Базовая ошибка при работе с Frigate."""


class FrigateUnavailableError(FrigateError):
    """Frigate недоступен: сеть, таймаут или HTTP-ошибка."""


class FrigateResponseError(FrigateError):
    """Frigate вернул невалидный JSON или неожиданную структуру ответа."""


class RecordingClipUnavailableError(FrigateResponseError):
    """Клип за диапазон недоступен: записей нет (HTTP 400/404 «No recordings found»).

    Сегменты записи сохраняются с задержкой — для свежего эпизода это ожидаемое
    состояние, а не сбой: доставка должна повториться позже.
    """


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


@dataclass(frozen=True)
class CameraInfo:
    """Камера Frigate: имя и признак работы (camera_fps > 0)."""

    name: str
    online: bool


@dataclass(frozen=True)
class FrigateCameraConfig:
    """Безопасный срез конфигурации камеры: имя, зоны и доступные метки."""

    name: str
    zones: tuple[str, ...]
    labels: tuple[str, ...]


@dataclass(frozen=True)
class FrigateConfig:
    """Безопасный срез /api/config: только камеры/зоны/метки, без секретов."""

    cameras: tuple[FrigateCameraConfig, ...]
    labels: tuple[str, ...]


class CameraGateway(PersonCountProvider, Protocol):
    """Источник данных камер: счётчик людей, список камер, кадры и конфигурация."""

    async def list_cameras(self) -> list[CameraInfo]: ...

    async def get_config(self) -> FrigateConfig: ...

    async def get_latest_frame(self, camera: str) -> CameraFrame: ...

    async def get_latest_jpeg(self, camera: str) -> CameraFrame: ...


@dataclass(frozen=True)
class FrigateEvent:
    """Событие детекции из /api/events: только фактические поля ответа Frigate."""

    id: str
    camera: str
    label: str
    start_time: float
    has_snapshot: bool = True  # поле отсутствует/битое — считаем, что снимок может быть
    false_positive: bool = False
    top_score: float | None = None
    # Frigate 0.18 не возвращает отдельного поля in_progress: активное событие
    # держит end_time=null, завершённое — число (проверено на живом API 0.18.4).
    end_time: float | None = None  # None — событие ещё идёт
    # Накопленные зоны события (zones/entered_zones/current_zones ответа) и
    # нормализованный bbox из data.box в внутреннем формате (x1, y1, x2, y2 в
    # долях кадра 0..1).
    zones: tuple[str, ...] = ()
    # Frigate 0.18.4 отдаёт data.box как относительный [x, y, w, h] в долях
    # кадра 0..1 (to_relative_box в frigate/util/builtin.py: x/W, y/H,
    # (x2-x1)/W, (y2-y1)/H); парсер переводит его в (x1, y1, x2, y2).
    # Невалидный/пиксельный bbox — None.
    box: tuple[float, float, float, float] | None = None

    @property
    def in_progress(self) -> bool:
        """Активное (незакрытое) событие: end_time отсутствует или null."""
        return self.end_time is None


class EventGateway(Protocol):
    """Источник событий детекции, снимков, кадров и записей Frigate (для воркера)."""

    async def get_events(
        self,
        *,
        after: float | None = None,
        cameras: list[str],
        labels: list[str],
        limit: int = 100,
        in_progress: bool = False,
    ) -> list[FrigateEvent]: ...

    async def get_event(self, event_id: str) -> FrigateEvent | None: ...

    async def get_event_snapshot(self, event_id: str) -> CameraFrame | None: ...

    async def get_latest_jpeg(self, camera: str) -> CameraFrame: ...

    async def get_recording_clip(
        self, camera: str, start: float, end: float, *, max_bytes: int = 50 * 1024 * 1024
    ) -> bytes: ...


class FrigateClient:
    """Обёртка над внутренним REST API Frigate (http://frigate:5000, без аутентификации).

    Порт 5000 Frigate не публикуется наружу — клиент работает только внутри docker-сети.
    """

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._http = httpx.AsyncClient(
            base_url=base_url, timeout=timeout_seconds, transport=transport
        )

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

    async def _get_stats_cameras(self, camera: str | None = None) -> dict[str, object]:
        """Объект cameras из GET /api/stats (общий разбор для кадров и списка камер)."""
        context = f" (камера={camera})" if camera is not None else ""
        try:
            response = await self._http.get("/api/stats")
        except httpx.HTTPError as exc:
            logger.warning(
                "Frigate /api/stats недоступен%s (ошибка=%s)", context, type(exc).__name__
            )
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code >= 400:
            logger.warning("Frigate /api/stats: HTTP %s%s", response.status_code, context)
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
        return cameras

    async def _ensure_camera_online(self, camera: str) -> None:
        cameras = await self._get_stats_cameras(camera)
        camera_stats = cameras.get(camera)
        if not isinstance(camera_stats, dict):
            raise CameraUnavailableError(f"камера {camera} отсутствует в статистике Frigate")
        if not _is_camera_online(camera_stats):
            raise CameraUnavailableError(f"камера {camera} не работает (camera_fps <= 0)")

    async def list_cameras(self) -> list[CameraInfo]:
        """Камеры из /api/stats: имя и признак работы (camera_fps > 0), по имени."""
        cameras = await self._get_stats_cameras()
        infos = [
            CameraInfo(
                name=name,
                online=isinstance(stats, Mapping) and _is_camera_online(stats),
            )
            for name, stats in cameras.items()
        ]
        return sorted(infos, key=lambda camera: camera.name)

    async def get_config(self) -> FrigateConfig:
        """Безопасный срез GET /api/config: камеры, зоны и доступные labels.

        Сырой ответ Frigate содержит RTSP-пароли и прочие секреты — наружу
        возвращаются только имена камер, имена зон и списки меток; остальное
        отбрасывается. Ошибки — FrigateUnavailableError/FrigateResponseError.
        """
        try:
            response = await self._http.get("/api/config")
        except httpx.HTTPError as exc:
            logger.warning("Frigate /api/config недоступен (ошибка=%s)", type(exc).__name__)
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code >= 400:
            logger.warning("Frigate /api/config: HTTP %s", response.status_code)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на /api/config"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise FrigateResponseError("Frigate вернул невалидный JSON в /api/config") from exc
        if not isinstance(payload, dict):
            raise FrigateResponseError("Frigate /api/config: ожидается JSON-объект")
        return _parse_config(payload)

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

    async def get_latest_jpeg(self, camera: str) -> CameraFrame:
        """Последний кадр камеры (JPEG; 404 — fallback на WebP-версию).

        Тот же контракт, что у `get_latest_frame`: камера проверяется по
        /api/stats (offline-заглушка не отдаётся — CameraUnavailableError),
        пустое тело — битый ответ. JPEG-вариант нужен свежим эпизодам длинных
        событий: Telegram sendPhoto принимает jpeg/png/webp.
        """
        await self._ensure_camera_online(camera)
        try:
            response = await self._http.get(f"/api/{quote(camera, safe='')}/latest.jpg")
        except httpx.HTTPError as exc:
            logger.warning(
                "Frigate latest.jpg недоступен (камера=%s, ошибка=%s)",
                camera,
                type(exc).__name__,
            )
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code == 404:
            # Сервер без JPEG-эндпоинта: отдаём WebP-кадр той же камеры.
            return await self.get_latest_frame(camera)
        if response.headers.get("X-Frigate-Offline", "").strip().lower() == "true":
            raise CameraUnavailableError(f"камера {camera} не отдаёт кадр (offline)")
        if response.status_code >= 400:
            logger.warning("Frigate latest.jpg: HTTP %s (камера=%s)", response.status_code, camera)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на /api/{camera}/latest.jpg"
            )
        if not response.content:
            raise FrigateResponseError("Frigate вернул пустое тело кадра")
        content_type = response.headers.get("content-type", "")
        mime_type = content_type.split(";", 1)[0].strip().lower()
        if not mime_type.startswith("image/"):
            mime_type = "image/jpeg"
        return CameraFrame(data=response.content, mime_type=mime_type)

    async def get_recording_clip(
        self,
        camera: str,
        start: float,
        end: float,
        *,
        max_bytes: int = _DEFAULT_CLIP_MAX_BYTES,
    ) -> bytes:
        """Клип записи камеры за диапазон epoch seconds (GET .../clip.mp4).

        Тело читается потоково (без загрузки целиком в память): Content-Length
        (если задан) проверяется до чтения, при превышении max_bytes чтение
        прерывается и бросается FrigateResponseError — в памяти не оказывается
        клип целиком. Сегменты записи 10-секундные и сохраняются с задержкой:
        Frigate отвечает HTTP 400 «No recordings found», пока последний
        сегмент эпизода не записан — это RecordingClipUnavailableError (не
        сбой, повод повторить). Прочие ошибки —
        FrigateUnavailableError/FrigateResponseError; пустое тело —
        FrigateResponseError.
        """
        path = f"/api/{quote(camera, safe='')}/start/{start:.3f}/end/{end:.3f}/clip.mp4"
        timeout = max(self._timeout_seconds, _CLIP_TIMEOUT_SECONDS)
        try:
            async with self._http.stream("GET", path, timeout=timeout) as response:
                if response.status_code in (400, 404):
                    # Текст ошибки читаем ограниченно (до 4 КиБ) — только чтобы
                    # отличить «No recordings found» от прочих ошибок.
                    text = (await _read_limited(response, _ERROR_BODY_LIMIT)).strip().lower()
                    if not text or "no recording" in text:
                        raise RecordingClipUnavailableError("записи за период не найдены")
                if response.status_code >= 400:
                    logger.warning(
                        "Frigate clip.mp4: HTTP %s (камера=%s)", response.status_code, camera
                    )
                    raise FrigateUnavailableError(
                        f"Frigate вернул HTTP {response.status_code} на клип записи"
                    )
                content_length = _content_length(response.headers)
                if content_length is not None and content_length > max_bytes:
                    raise FrigateResponseError(
                        f"клип больше лимита: {content_length} байт (лимит {max_bytes})"
                    )
                buffer = bytearray()
                async for chunk in response.aiter_bytes():
                    buffer.extend(chunk)
                    if len(buffer) > max_bytes:
                        # Прерываем чтение: клип заведомо больше лимита.
                        raise FrigateResponseError(
                            f"клип больше лимита: {len(buffer)}+ байт (лимит {max_bytes})"
                        )
                if not buffer:
                    raise FrigateResponseError("Frigate вернул пустое тело клипа")
                return bytes(buffer)
        except httpx.HTTPError as exc:
            logger.warning(
                "Frigate clip.mp4 недоступен (камера=%s, ошибка=%s)", camera, type(exc).__name__
            )
            raise FrigateUnavailableError("Frigate не отвечает") from exc

    async def get_events(
        self,
        *,
        after: float | None = None,
        cameras: list[str],
        labels: list[str],
        limit: int = 100,
        in_progress: bool = False,
    ) -> list[FrigateEvent]:
        """События детекций, отсортированные по (start_time, id).

        GET /api/events с параметрами after (start_time > after; не задан —
        без ограничения по времени) / cameras (через запятую) / labels
        (через запятую) / sort=date_asc / limit. in_progress=True — только
        активные события (параметр in_progress=1; Frigate 0.18 принимает
        именно 1, не true), опрос без after: длинный незакрытый трек может
        начаться задолго до курсора. Битые элементы ответа пропускаются
        с warning: одно битое поле не должно ронять опрос, но и не может
        превращаться в уведомление. Ответ не-список или невалидный
        JSON — FrigateResponseError.
        """
        params: dict[str, float | int | str] = {
            "cameras": ",".join(cameras),
            "labels": ",".join(labels),
            "sort": "date_asc",
            "limit": limit,
        }
        if after is not None:
            params["after"] = after
        if in_progress:
            params["in_progress"] = 1
        try:
            response = await self._http.get("/api/events", params=params)
        except httpx.HTTPError as exc:
            logger.warning("Frigate /api/events недоступен (ошибка=%s)", type(exc).__name__)
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code >= 400:
            logger.warning("Frigate /api/events: HTTP %s", response.status_code)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на /api/events"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise FrigateResponseError("Frigate вернул невалидный JSON в /api/events") from exc
        if not isinstance(payload, list):
            raise FrigateResponseError("Frigate /api/events: ожидается JSON-список")
        return _parse_events(payload)

    async def get_event(self, event_id: str) -> FrigateEvent | None:
        """Одно событие по id или None, если события нет (HTTP 404).

        GET /api/events/{event_id}. Frigate 0.18 возвращает один объект
        события (не список, без обёрток; проверено по исходникам 0.18 —
        обработчик отдаёт model_to_dict(event)); неизвестный id — 404
        «Event not found». Используется воркером для добора событий с
        открытыми эпизодами, выпавших из окна опроса `after`.
        """
        path = f"/api/events/{quote(event_id, safe='')}"
        try:
            response = await self._http.get(path)
        except httpx.HTTPError as exc:
            logger.warning("Frigate /api/events/{id} недоступен (ошибка=%s)", type(exc).__name__)
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            logger.warning("Frigate /api/events/{id}: HTTP %s", response.status_code)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на запрос события"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise FrigateResponseError("Frigate вернул невалидный JSON в /api/events/{id}") from exc
        event = _parse_event(payload)
        if event is None:
            # 200 с телом не-объект события — битый ответ, а не «не найдено».
            raise FrigateResponseError("Frigate /api/events/{id}: неожиданная структура ответа")
        return event

    async def get_event_snapshot(self, event_id: str) -> CameraFrame | None:
        """Полный снимок события (JPEG) без кропа/bbox или None, если снимка нет.

        GET /api/events/{event_id}/snapshot.jpg?bbox=0&crop=0&quality=90.
        Frigate отдаёт 404 и для «снимок ещё не записан» у свежего события —
        это не ошибка, а указание подождать. Заголовок X-Frigate-Offline
        и прочие ошибки — недоступность, пустое тело — битый ответ.
        """
        path = f"/api/events/{quote(event_id, safe='')}/snapshot.jpg"
        try:
            response = await self._http.get(path, params={"bbox": 0, "crop": 0, "quality": 90})
        except httpx.HTTPError as exc:
            logger.warning("Frigate snapshot.jpg недоступен (ошибка=%s)", type(exc).__name__)
            raise FrigateUnavailableError("Frigate не отвечает") from exc
        if response.status_code == 404:
            return None
        if response.headers.get("X-Frigate-Offline", "").strip().lower() == "true":
            logger.warning("Frigate snapshot.jpg: камера события offline (event_id=%s)", event_id)
            raise FrigateUnavailableError("снимок события недоступен: Frigate offline")
        if response.status_code >= 400:
            logger.warning("Frigate snapshot.jpg: HTTP %s", response.status_code)
            raise FrigateUnavailableError(
                f"Frigate вернул HTTP {response.status_code} на снимок события"
            )
        if not response.content:
            raise FrigateResponseError("Frigate вернул пустое тело снимка")
        content_type = response.headers.get("content-type", "")
        mime_type = content_type.split(";", 1)[0].strip().lower()
        if not mime_type.startswith("image/"):
            mime_type = "image/jpeg"
        return CameraFrame(data=response.content, mime_type=mime_type)


def _parse_events(payload: list[object]) -> list[FrigateEvent]:
    """Валидные события без дубликатов id, отсортированные по (start_time, id)."""
    events: dict[str, FrigateEvent] = {}
    invalid = 0
    for item in payload:
        event = _parse_event(item)
        if event is None:
            invalid += 1
            continue
        events.setdefault(event.id, event)
    if invalid:
        logger.warning("Frigate /api/events: пропущено битых элементов: %s", invalid)
    return sorted(events.values(), key=lambda event: (event.start_time, event.id))


def _parse_event(item: object) -> FrigateEvent | None:
    """Элемент /api/events → FrigateEvent; битые элементы → None (пропуск)."""
    if not isinstance(item, dict):
        return None
    event_id = item.get("id")
    camera = item.get("camera")
    label = item.get("label")
    start_time = item.get("start_time")
    if not _is_nonempty_str(event_id) or not _is_nonempty_str(camera):
        return None
    if not _is_nonempty_str(label):
        return None
    if isinstance(start_time, bool) or not isinstance(start_time, int | float):
        return None
    start_time_float = float(start_time)
    if not math.isfinite(start_time_float):
        return None  # NaN/inf — невалидное время события
    has_snapshot = item.get("has_snapshot", True)
    if not isinstance(has_snapshot, bool):
        has_snapshot = True
    false_positive = item.get("false_positive", False)
    if not isinstance(false_positive, bool):
        false_positive = False
    top_score = item.get("top_score")
    if isinstance(top_score, bool) or not isinstance(top_score, int | float):
        top_score = None
    # end_time: null у активного события, число у завершённого; отсутствующее,
    # битое или не-конечное (NaN/inf) значение — None (событие считается ещё
    # идущим, данных нет).
    end_time = item.get("end_time")
    if isinstance(end_time, bool) or not isinstance(end_time, int | float):
        end_time = None
    else:
        end_time_float = float(end_time)
        end_time = end_time_float if math.isfinite(end_time_float) else None
    zones = _parse_zones(item)
    box = _parse_event_box(item.get("data"))
    return FrigateEvent(
        id=event_id,
        camera=camera,
        label=label,
        start_time=start_time_float,
        has_snapshot=has_snapshot,
        false_positive=false_positive,
        top_score=None if top_score is None else float(top_score),
        end_time=None if end_time is None else float(end_time),
        zones=zones,
        box=box,
    )


def _parse_zones(item: Mapping[str, object]) -> tuple[str, ...]:
    """Накопленные зоны события из zones/entered_zones/current_zones (без дублей)."""
    zones: list[str] = []
    for key in ("zones", "entered_zones", "current_zones"):
        raw = item.get(key)
        if not isinstance(raw, list):
            continue
        for value in raw:
            if isinstance(value, str) and value and value not in zones:
                zones.append(value)
    return tuple(zones)


_BOX_EPSILON = 1e-3


def _parse_event_box(data: object) -> tuple[float, float, float, float] | None:
    """Нормализованный bbox события (x1, y1, x2, y2) из data.box Frigate 0.18.4.

    Frigate отдаёт data.box как относительный [x, y, w, h] в долях кадра 0..1
    (to_relative_box): 0 <= x <= 1, 0 <= y <= 1, w > 0, h > 0, x+w <= 1,
    y+h <= 1. На выходе внутренний формат (x, y, x+w, y+h); небольшое
    отклонение за границы 0..1 в пределах _BOX_EPSILON клэмпится. Неверная
    длина/типы, не-конечные числа, нулевые/отрицательные размеры и выход за
    правую/нижнюю границу — None.
    """
    if not isinstance(data, dict):
        return None
    raw = data.get("box")
    if not isinstance(raw, list | tuple) or len(raw) != 4:
        return None
    coords: list[float] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        number = float(value)
        if not math.isfinite(number):
            return None
        coords.append(number)
    x, y, w, h = coords
    if any(value < -_BOX_EPSILON or value > 1.0 + _BOX_EPSILON for value in coords):
        return None
    if w <= 0.0 or h <= 0.0:
        return None
    x2 = x + w
    y2 = y + h
    if x2 > 1.0 + _BOX_EPSILON or y2 > 1.0 + _BOX_EPSILON:
        return None
    x1 = min(1.0, max(0.0, x))
    y1 = min(1.0, max(0.0, y))
    x2 = min(1.0, max(0.0, x2))
    y2 = min(1.0, max(0.0, y2))
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _parse_config(payload: Mapping[str, object]) -> FrigateConfig:
    """Строит безопасный FrigateConfig из сырого /api/config."""
    cameras_raw = payload.get("cameras")
    if not isinstance(cameras_raw, dict):
        raise FrigateResponseError("Frigate /api/config: отсутствует объект cameras")
    objects = payload.get("objects")
    if not isinstance(objects, dict) or not isinstance(objects.get("track"), list):
        raise FrigateResponseError("Frigate /api/config: отсутствует список objects.track")
    global_labels = _parse_name_list(objects.get("track"))
    cameras: list[FrigateCameraConfig] = []
    for name in sorted(key for key in cameras_raw if isinstance(key, str) and key):
        raw_camera = cameras_raw.get(name)
        zones: tuple[str, ...] = ()
        labels = global_labels
        if isinstance(raw_camera, dict):
            raw_zones = raw_camera.get("zones")
            if isinstance(raw_zones, dict):
                zones = tuple(sorted(zone for zone in raw_zones if isinstance(zone, str) and zone))
            raw_objects = raw_camera.get("objects")
            if isinstance(raw_objects, dict) and isinstance(raw_objects.get("track"), list):
                labels = _parse_name_list(raw_objects.get("track"))
        cameras.append(FrigateCameraConfig(name=name, zones=zones, labels=labels))
    return FrigateConfig(cameras=tuple(cameras), labels=global_labels)


def _parse_name_list(raw: object) -> tuple[str, ...]:
    """Список непустых строк без дублей в порядке появления."""
    if not isinstance(raw, list):
        return ()
    names: list[str] = []
    for value in raw:
        if isinstance(value, str):
            name = value.strip()
            if name and name not in names:
                names.append(name)
    return tuple(names)


def _is_camera_online(camera_stats: Mapping[str, object]) -> bool:
    """Камера работает, если camera_fps — число > 0 (bool/строки не считаются)."""
    fps = camera_stats.get("camera_fps")
    return not isinstance(fps, bool) and isinstance(fps, int | float) and fps > 0


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value)


async def _read_limited(response: httpx.Response, limit: int) -> str:
    """Тело потокового ответа до limit байт (для распознавания текста ошибки)."""
    data = bytearray()
    async for chunk in response.aiter_bytes():
        data.extend(chunk)
        if len(data) >= limit:
            break
    return bytes(data[:limit]).decode("utf-8", errors="replace")


def _content_length(headers: httpx.Headers) -> int | None:
    """Content-Length как int; отсутствующий/битый заголовок — None."""
    raw = headers.get("Content-Length")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None
