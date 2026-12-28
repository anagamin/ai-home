"""Воркер уведомлений о детекциях Frigate: `python -m ai_house.frigate_notifier`.

Опрашивает /api/events Frigate (REST, без MQTT): завершённые события после
курсора и активные (in_progress) события независимо от их возраста — Frigate
может держать один длинный трек, чей start_time старше курсора. События с
открытыми эпизодами, не попавшие в выборки (курсор ушёл вперёд), добираются
прямым запросом GET /api/events/{id}. Длинное событие разбивается на эпизоды
по FRIGATE_NOTIFY_EVENT_MAX_SECONDS (по умолчанию 60 с): в начале каждого
эпизода уходит фото (снимок события для эпизода 0, свежий кадр камеры — для
остальных), в конце эпизода — видео за его период (если эпизод длиннее
FRIGATE_NOTIFY_VIDEO_MIN_SECONDS; клип записи запрашивается через
FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS после конца эпизода — сегменты записи
сохраняются с задержкой). Создание/закрытие эпизода вместе с его доставками
атомарны в БД; терминальные решения (false_positive/unsupported/stale,
404 при доборе) атомарно прекращают эпизоды события: открытые закрываются,
pending-доставки всех эпизодов отменяются. Завершённое событие считается
устаревшим (stale) по времени ЗАВЕРШЕНИЯ (end_time), а не старта.
Дедупликация и состояние — в PostgreSQL (миграции
0002/0004/0005). Отдельный процесс поверх того же Docker-образа backend.
Токен бота в логи не попадает.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from ai_house.config import Settings, SettingsError
from ai_house.db import Database, DatabaseError
from ai_house.debug_log import DebugLogger, DebugLogLevel, PostgresDebugLogStore
from ai_house.frigate import (
    CameraFrame,
    EventGateway,
    FrigateClient,
    FrigateError,
    FrigateEvent,
)
from ai_house.intents import CAMERA_TITLES
from ai_house.notifications import (
    EndReason,
    Episode,
    MediaDelivery,
    NotificationStore,
    PostgresNotificationStore,
)
from ai_house.states import WATCH_HOME, PostgresStateStore, StateError, StateStore
from ai_house.telegram import (
    TelegramAPI,
    TelegramAPIError,
    TelegramError,
    TelegramUnavailableError,
)

logger = logging.getLogger("ai_house.frigate_notifier")

# Переводы меток — только код, без LLM; неизвестное — как есть.
LABEL_TITLES: Mapping[str, str] = {
    "person": "человек",
    "bicycle": "велосипед",
    "car": "машина",
    "motorcycle": "мотоцикл",
    "bus": "автобус",
    "boat": "лодка",
    "bird": "птица",
    "cat": "кошка",
    "dog": "собака",
    "horse": "лошадь",
    "sheep": "овца",
    "cow": "корова",
    "bear": "медведь",
    "elephant": "слон",
    "giraffe": "жираф",
    "zebra": "зебра",
    "backpack": "рюкзак",
    "handbag": "сумка",
    "suitcase": "чемодан",
}

_OVERLAP_SECONDS = 2.0  # перекрытие окна опроса: рестарт между receipts и курсором безопасен
_DELIVERY_BATCH_LIMIT = 50
# watch_home перепроверяется внутри батча каждые N доставок (могли выключить
# во время батча); чтение из БД дешёвое, но делать его перед каждой доставкой
# незачем.
_WATCH_RECHECK_INTERVAL = 5
_BACKOFF_BASE_SECONDS = 5.0
_BACKOFF_MAX_SECONDS = 300.0
# 429 с retry_after: пауза не больше часа, чтобы next_attempt_at не улетал в вечность.
_RETRY_AFTER_MAX_SECONDS = 3600.0
_CLEANUP_INTERVAL_SECONDS = 3600.0
_MAX_ERROR_LENGTH = 200  # last_error: короткая sanitized строка
# Предохранитель темпа видео: не больше N разных эпизодов-видео реально
# скачивается за цикл (клип — ffmpeg concat на стороне Frigate, до 50 МиБ);
# остальные due-видео остаются pending и уходят следующими циклами.
_MAX_VIDEO_EPISODES_PER_CYCLE = 5
# Защита от гигантских эпизодных цепочек по завершённому событию: если хвост
# события длиннее N × event_max, интервал не разбивается на все эпизоды.
_BACKFILL_EPISODE_LIMIT = 10


class TelegramSender(Protocol):
    """Минимальный интерфейс отправки медиа (подмена TelegramAPI в тестах)."""

    async def send_photo(
        self,
        chat_id: int,
        image: bytes,
        caption: str,
        *,
        filename: str = "snapshot.jpg",
        mime_type: str = "image/jpeg",
    ) -> None: ...

    async def send_video(
        self,
        chat_id: int,
        video: bytes,
        caption: str,
        *,
        filename: str = "video.mp4",
        mime_type: str = "video/mp4",
    ) -> None: ...


def format_local_time(epoch_seconds: float, timezone: ZoneInfo) -> str:
    """Локальное время события в часовом поясе дома, формат DD.MM.YYYY HH:MM:SS."""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone).strftime("%d.%m.%Y %H:%M:%S")


def format_local_clock(epoch_seconds: float, timezone: ZoneInfo) -> str:
    """Локальное время суток HH:MM:SS (для интервалов видео-подписей)."""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone).strftime("%H:%M:%S")


def format_duration_seconds(seconds: float) -> str:
    """Длительность для подписи: целые секунды без дроби, иначе один знак."""
    if seconds == int(seconds):
        return str(int(seconds))
    return f"{seconds:.1f}"


def build_caption(label: str, camera: str, start_time: float, timezone: ZoneInfo) -> str:
    """Подпись фото-уведомления: объект, камера, локальное время."""
    return "\n".join(
        [
            f"Обнаружено: {LABEL_TITLES.get(label, label)}",
            f"Камера: {CAMERA_TITLES.get(camera, camera)}",
            f"Время: {format_local_time(start_time, timezone)}",
        ]
    )


def build_video_caption(
    label: str,
    camera: str,
    started_at: float,
    ended_at: float,
    timezone: ZoneInfo,
) -> str:
    """Подпись видео-уведомления: объект, камера, локальный интервал, длительность."""
    duration = max(ended_at - started_at, 0.0)
    return "\n".join(
        [
            f"Видео: {LABEL_TITLES.get(label, label)}",
            f"Камера: {CAMERA_TITLES.get(camera, camera)}",
            "Время: "
            f"{format_local_clock(started_at, timezone)}–{format_local_clock(ended_at, timezone)}",
            f"Длительность: {format_duration_seconds(duration)} с",
        ]
    )


def backoff_seconds(attempts: int) -> float:
    """Пауза до следующей попытки: 5, 10, 20, 40, ... с, максимум 300 с."""
    return min(_BACKOFF_MAX_SECONDS, _BACKOFF_BASE_SECONDS * 2 ** max(attempts - 1, 0))


def shorten_error(error: str) -> str:
    """Укороченное сообщение ошибки для last_error.

    Сообщения наших исключений не содержат URL и токенов; функция только
    ограничивает длину записи.
    """
    return error.strip()[:_MAX_ERROR_LENGTH]


@dataclass
class _DeliveryBatch:
    """Кэши источников медиа на один батч доставки.

    Снимок/кадр/клип запрашиваются у Frigate один раз на батч — включая
    ошибки источников: недоступная камера не «долбится» на каждой доставке
    (ошибка кэшируется как результат, доставки отдельно планируют ретраи).
    Кэш клипа — ровно один последний ключ (максимум один клип в памяти,
    в пределах video_max_bytes); ошибки клипов кэшируются по episode_id.
    """

    snapshot_cache: dict[str, CameraFrame | None] = field(default_factory=dict)
    snapshot_errors: set[str] = field(default_factory=set)
    frame_cache: dict[str, CameraFrame] = field(default_factory=dict)
    frame_errors: dict[str, FrigateError] = field(default_factory=dict)
    clip_cache: dict[tuple[str, float, float], bytes] = field(default_factory=dict)
    clip_errors: dict[str, FrigateError] = field(default_factory=dict)
    video_attempted: set[str] = field(default_factory=set)


class FrigateNotifier:
    """Цикл: опрос событий → эпизоды/доставки в БД → отправка due-медиа.

    Каждый цикл опрашивает и завершённые события после курсора, и активные
    (in_progress) — независимо от их возраста; события с открытыми эпизодами,
    не попавшие в выборки, добираются запросом по id. Активное событие
    разбивается на эпизоды по FRIGATE_NOTIFY_EVENT_MAX_SECONDS: фото уходит
    в начале эпизода сразу, видео за период эпизода — после его закрытия
    (событие завершилось либо эпизод достиг границы). Создание/закрытие
    эпизода вместе с его доставками атомарны в БД. Любой сбой (Frigate,
    Telegram, БД, состояния) логируется и не роняет воркер; курсор движется
    только вперёд по обработанным событиям. Повторные циклы и рестарт не
    создают дублей: эпизоды и доставки уникальны в БД, закрытие действует
    только на открытый эпизод.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        frigate: EventGateway,
        telegram: TelegramSender,
        store: NotificationStore,
        states: StateStore,
        clock: Callable[[], float] | None = None,
        debug_log: DebugLogger | None = None,
    ) -> None:
        self._settings = settings
        self._frigate = frigate
        self._telegram = telegram
        self._store = store
        self._states = states
        self._clock = clock or time.time
        self._chat_ids = sorted(settings.telegram_allowed_user_ids)
        self._timezone = settings.house_timezone
        self._last_cleanup: float | None = None
        self._debug = debug_log or DebugLogger(None, "frigate-notifier")
        self._failed_stages: set[str] = set()

    async def _dlog(
        self,
        level: DebugLogLevel,
        message: str,
        details: dict[str, object] | None = None,
        *,
        dedup_key: str | None = None,
        dedup_ttl_seconds: float | None = None,
    ) -> None:
        await self._debug.log(
            level, message, details, dedup_key=dedup_key, dedup_ttl_seconds=dedup_ttl_seconds
        )

    async def _stage_error(self, stage: str, error_type: str) -> None:
        self._failed_stages.add(stage)
        await self._dlog(
            "warning",
            "Ошибка стадии воркера уведомлений",
            {"stage": stage, "error_type": error_type},
            dedup_key=f"stage_error:{stage}:{error_type}",
        )

    async def _stage_recovered(self, stage: str) -> None:
        if stage in self._failed_stages:
            self._failed_stages.discard(stage)
            await self._dlog(
                "info",
                "Стадия воркера уведомлений восстановлена",
                {"stage": stage},
            )

    def _recipient_index(self, chat_id: int) -> int:
        try:
            return self._chat_ids.index(chat_id)
        except ValueError:
            return -1

    async def run_once(self) -> None:
        """Один цикл опроса и доставки. Исключения наружу не выходят."""
        now = self._clock()
        await self._maybe_cleanup(now)

        try:
            watch = (await self._states.get_state(WATCH_HOME)).value
        except StateError as exc:
            logger.warning("watch_home недоступен — цикл пропущен (ничего не отправляем)")
            await self._stage_error("watch_home", type(exc).__name__)
            return
        await self._stage_recovered("watch_home")
        if not watch:
            try:
                await self._disable_watch()
            except DatabaseError as exc:
                logger.warning("Хранилище уведомлений недоступно — цикл пропущен")
                await self._stage_error("watch_disabled", type(exc).__name__)
                return
        # Восстановление стадии watch_disabled фиксируем и при watch_home=true:
        # иначе ошибка выключения висела бы в debug_logs до следующего выключения.
        await self._stage_recovered("watch_disabled")

        try:
            cursor = await self._store.get_cursor()
            first_run = cursor is None
            if first_run:
                await self._store.init_cursor(now)
                cursor = now
                logger.info(
                    "Курсор уведомлений инициализирован текущим временем "
                    "(исторические события не уведомляются; активные — обрабатываются)"
                )
                await self._dlog(
                    "info",
                    "Курсор уведомлений инициализирован",
                    {"reason": "first_run"},
                )
        except DatabaseError as exc:
            logger.warning("Хранилище уведомлений недоступно — цикл пропущен")
            await self._stage_error("cursor", type(exc).__name__)
            return
        await self._stage_recovered("cursor")

        try:
            await self._process_events(now, cursor, watch, first_run=first_run)
        except FrigateError as exc:
            logger.warning("Frigate недоступен — повтор в следующем цикле (курсор не двигается)")
            await self._stage_error("frigate_events", type(exc).__name__)
            return
        except DatabaseError as exc:
            logger.warning("Сбой хранилища при обработке событий — цикл прерван, курсор цел")
            await self._stage_error("event_store", type(exc).__name__)
            return
        await self._stage_recovered("frigate_events")
        await self._stage_recovered("event_store")

        try:
            await self._deliver(now)
        except DatabaseError as exc:
            logger.warning("Сбой хранилища при доставке — продолжим в следующем цикле")
            await self._stage_error("delivery_store", type(exc).__name__)

    async def run_forever(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Рабочий цикл воркера: run_once → пауза POLL_SECONDS, до stop_event.

        Неожиданное исключение итерации логируется (тип ошибки в traceback)
        и не роняет процесс: после паузы poll_seconds цикл продолжается —
        crash-loop исключён, состояние воркера живёт в БД.
        """
        poll_seconds = self._settings.frigate_notify_poll_seconds
        while stop_event is None or not stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                logger.exception("Неожиданная ошибка цикла уведомлений — продолжаем после паузы")
                await self._dlog(
                    "error",
                    "Неожиданная ошибка цикла уведомлений",
                    {"error_type": type(exc).__name__},
                    dedup_key="cycle_unexpected_error",
                )
            await sleep(poll_seconds)

    async def _maybe_cleanup(self, now: float) -> None:
        """Раз в час — очистка receipts/эпизодов старше RETENTION_DAYS."""
        if self._last_cleanup is not None and now - self._last_cleanup < _CLEANUP_INTERVAL_SECONDS:
            return
        self._last_cleanup = now
        try:
            removed = await self._store.cleanup(self._settings.frigate_notify_retention_days)
        except DatabaseError as exc:
            logger.warning("Очистка старых записей уведомлений не выполнена — продолжаем цикл")
            await self._stage_error("cleanup", type(exc).__name__)
            return
        await self._stage_recovered("cleanup")
        if removed:
            logger.info(
                "Очистка уведомлений: удалено %s записей старше %s дней",
                removed,
                self._settings.frigate_notify_retention_days,
            )
            await self._dlog(
                "info",
                "Очистка старых записей уведомлений",
                {
                    "removed": removed,
                    "retention_days": self._settings.frigate_notify_retention_days,
                },
            )

    async def _disable_watch(self) -> None:
        """watch_home выключен: открытые эпизоды закрываются, pending-доставки отменяются.

        ended_at берётся от актуального clock: эпизод без времени конца ломал
        бы цепочку следующих эпизодов («старт от конца предыдущего»).
        """
        now = self._clock()
        closed = await self._store.close_all_open_episodes("watch_disabled", now)
        cancelled = await self._store.cancel_pending_deliveries()
        if closed:
            logger.info("watch_home выключен: закрыто открытых эпизодов: %s", closed)
        if cancelled:
            logger.info("watch_home выключен: отменено pending-доставок: %s", cancelled)
        if closed or cancelled:
            await self._dlog(
                "info",
                "watch_home выключен: открытые эпизоды закрыты",
                {
                    "closed_episodes": closed,
                    "cancelled_deliveries": cancelled,
                    "end_reason": "watch_disabled",
                },
            )

    async def _process_events(
        self,
        now: float,
        cursor: float,
        watch: bool,
        *,
        first_run: bool = False,
    ) -> None:
        """Классификация событий и разбиение на эпизоды; курсор — по обработанным.

        Помимо завершённых событий после курсора (after=cursor-overlap) каждый
        цикл запрашиваются активные (in_progress) события без ограничения по
        возрасту, а события с открытыми эпизодами, не попавшие в обе выборки,
        добираются напрямую по id. Выборки объединяются по id; терминальные
        receipts (watch_disabled/stale/unsupported/false_positive) блокируют
        повторную обработку события, queued — только отметка для аудита.
        Терминальное решение (и остатки после него — висящий открытый эпизод)
        атомарно закрывает открытые эпизоды и отменяет pending-доставки всех
        эпизодов события (abandon_event_episodes): false_positive →
        'false_positive'; unsupported/stale/404 → 'event_ended'. Правило
        stale (max_event_age) — по времени ЗАВЕРШЕНИЯ события (end_time), а не
        старта: отслеживаемое событие, которое штатно завершилось, пусть и
        дольше max_event_age, не помечается stale; к активным событиям правило
        не применяется; курсор активными событиями не откатывается и не
        блокируется. Первый запуск (курсор только что создан = текущее время):
        завершённая история не уведомляется, но активные события
        обрабатываются как текущие.
        """
        cameras = list(self._settings.frigate_notify_cameras)
        labels = list(self._settings.frigate_notify_labels)
        merged: dict[str, FrigateEvent] = {}
        if not first_run:
            # Копия из регулярного опроса предпочтительнее при гонке «событие
            # завершилось между запросами»: в ней end_time уже проставлен.
            for event in await self._frigate.get_events(
                after=cursor - _OVERLAP_SECONDS, cameras=cameras, labels=labels
            ):
                merged[event.id] = event
        for event in await self._frigate.get_events(
            cameras=cameras, labels=labels, in_progress=True
        ):
            merged.setdefault(event.id, event)
        open_episode_ids = await self._fetch_open_episode_events(now, merged)
        events = sorted(merged.values(), key=lambda event: (event.start_time, event.id))
        camera_set = set(cameras)
        label_set = set(labels)
        max_age = self._settings.frigate_notify_max_event_age_seconds
        frontier = cursor
        now_dt = datetime.fromtimestamp(now, tz=UTC)
        watch_disabled_count = 0
        for event in events:
            terminal = await self._store.has_terminal_receipt(event.id)
            if terminal is not None:
                # m1: терминальный receipt не должен оставлять висящие открытые
                # эпизоды (сбой между решением и закрытием, ручные правки) —
                # иначе добор get_event по id зацикливается на таком событие.
                if event.id in open_episode_ids:
                    closed = await self._store.abandon_event_episodes(event.id, now, "event_ended")
                    logger.info(
                        "Событие %s уже покинуло отслеживание (%s) — открытые эпизоды"
                        " закрыты, pending-доставки отменены",
                        event.id,
                        terminal,
                    )
                    await self._dlog(
                        "info",
                        "Событие уже покинуло отслеживание: открытые эпизоды закрыты",
                        {
                            "event_id": event.id,
                            "decision": terminal,
                            "closed_episodes": closed,
                            "end_reason": "event_ended",
                        },
                    )
                frontier = max(frontier, event.start_time)
                continue
            if event.false_positive:
                await self._abandon_event_episodes(event.id, now, "false_positive")
                await self._store.record_receipt(
                    event.id, event.camera, event.label, event.start_time, "false_positive"
                )
                await self._dlog(
                    "info",
                    "Терминальное решение по событию",
                    {
                        "event_id": event.id,
                        "camera": event.camera,
                        "label": event.label,
                        "decision": "false_positive",
                    },
                )
            elif event.camera not in camera_set or event.label not in label_set:
                await self._abandon_event_episodes(event.id, now, "event_ended")
                await self._store.record_receipt(
                    event.id, event.camera, event.label, event.start_time, "unsupported"
                )
                await self._dlog(
                    "info",
                    "Терминальное решение по событию",
                    {
                        "event_id": event.id,
                        "camera": event.camera,
                        "label": event.label,
                        "decision": "unsupported",
                    },
                )
            elif not event.in_progress and await self._completed_is_stale(event, now, max_age):
                await self._abandon_event_episodes(event.id, now, "event_ended")
                await self._store.record_receipt(
                    event.id, event.camera, event.label, event.start_time, "stale"
                )
                await self._dlog(
                    "info",
                    "Терминальное решение по событию",
                    {
                        "event_id": event.id,
                        "camera": event.camera,
                        "label": event.label,
                        "decision": "stale",
                    },
                )
            elif not watch:
                # watch_disabled делается терминальным только для событий без
                # receipt: уже отслеживаемые (queued) события остаются queued,
                # чтобы после включения watch_home отслеживание продолжилось.
                if not await self._store.has_receipt(event.id):
                    await self._store.record_receipt(
                        event.id, event.camera, event.label, event.start_time, "watch_disabled"
                    )
                    watch_disabled_count += 1
            else:
                await self._process_episodes(now, now_dt, event)
            frontier = max(frontier, event.start_time)
        if watch_disabled_count:
            await self._dlog(
                "info",
                "События пропущены при выключенном watch_home",
                {"decision": "watch_disabled", "count": watch_disabled_count},
            )
        if frontier > cursor:
            await self._store.advance_cursor(frontier)

    async def _completed_is_stale(self, event: FrigateEvent, now: float, max_age: float) -> bool:
        """Завершённое событие stale — по времени окончания, а не старта.

        stale, если событие завершилось раньше now - max_event_age (давно
        прошло — уведомлять поздно), ЛИБО оно ни разу не отслеживалось (нет ни
        одного эпизода), а началось раньше now - max_event_age (неотслеживаемое
        давно прошедшее — не догоняем). Отслеживаемое событие (есть эпизоды),
        которое штатно завершилось, — НЕ stale, даже если длилось дольше
        max_event_age: эпизоды закрываются на фактический end_time, хвостовое
        видео планируется, receipt остаётся queued.
        """
        end = event.end_time
        if end is not None and end < now - max_age:
            return True
        if event.start_time >= now - max_age:
            return False
        # Давно начавшееся событие: догоняем, только если оно уже отслеживается.
        return not await self._store.get_episodes(event.id)

    async def _fetch_open_episode_events(
        self, now: float, merged: dict[str, FrigateEvent]
    ) -> set[str]:
        """Добор событий с открытыми эпизодами, не попавших в выборки опроса.

        Возвращает множество event_id, имевших открытые эпизоды на начало цикла
        (для терминальной ветки классификации). Курсор мог уйти вперёд (более
        новое событие), пока длинное событие ещё шло: завершившись, оно
        выпадает из окна `after` — его эпизод закрывается только через прямой
        запрос GET /api/events/{id}. Если Frigate отдаёт 404 (событие
        удалено/очищено retention-ом), эпизоды события прекращаются
        атомарно (abandon_event_episodes: закрыть 'event_ended' с
        ended_at=now, отменить pending-доставки всех эпизодов), чтобы не
        висели вечно; видео не планируется — записи события могли удалиться
        вместе с ним. Ошибка запроса не прерывает цикл и не мешает обработке
        остальных событий: попробуем в следующем.
        """
        open_episodes = await self._store.list_open_episodes()
        open_episode_ids = {episode.event_id for episode in open_episodes}
        missing = sorted(open_episode_ids - merged.keys())
        for event_id in missing:
            try:
                event = await self._frigate.get_event(event_id)
            except FrigateError as exc:
                logger.warning(
                    "Событие %s с открытым эпизодом недоступно (ошибка=%s) — "
                    "повторим в следующем цикле",
                    event_id,
                    type(exc).__name__,
                )
                await self._dlog(
                    "warning",
                    "Событие с открытым эпизодом недоступно в Frigate",
                    {"event_id": event_id, "error_type": type(exc).__name__},
                    dedup_key=f"open_episode_fetch:{event_id}:{type(exc).__name__}",
                )
                continue
            if event is not None:
                merged[event.id] = event
                continue
            closed = await self._store.abandon_event_episodes(event_id, now, "event_ended")
            if closed:
                logger.info(
                    "Событие %s исчезло из Frigate — закрыто эпизодов: %s "
                    "(event_ended, без видео; pending-доставки отменены)",
                    event_id,
                    closed,
                )
                await self._dlog(
                    "info",
                    "Событие исчезло из Frigate: эпизоды прекращены",
                    {
                        "event_id": event_id,
                        "closed_episodes": closed,
                        "decision": "not_found",
                        "end_reason": "event_ended",
                    },
                )
        return open_episode_ids

    async def _abandon_event_episodes(self, event_id: str, now: float, reason: EndReason) -> None:
        """Терминальное решение по событию: атомарно прекратить его эпизоды.

        Одна операция хранилища (abandon_event_episodes) закрывает открытые
        эпизоды события (false_positive → end_reason='false_positive',
        unsupported/stale → 'event_ended', ended_at=now) и отменяет
        pending-доставки ВСЕХ эпизодов события — включая уже закрытые
        (хвостовое видео неактуально); отправленное не откатывается.
        Идемпотентно: повторный вызов дочищает остатки.
        """
        closed = await self._store.abandon_event_episodes(event_id, now, reason)
        if closed:
            logger.info(
                "Событие %s покидает отслеживание — закрыто эпизодов: %s (%s), "
                "pending-доставки отменены",
                event_id,
                closed,
                reason,
            )
            await self._dlog(
                "info",
                "Эпизоды события прекращены",
                {
                    "event_id": event_id,
                    "closed_episodes": closed,
                    "end_reason": reason,
                    "reason": "event_abandoned",
                },
            )

    async def _process_episodes(self, now: float, now_dt: datetime, event: FrigateEvent) -> None:
        """Разбиение события на эпизоды: фото в начале каждого, видео в конце.

        Активное событие: создаётся эпизод 0 (или продолжается существующий);
        когда эпизод «перезрел» (now - started >= event_max), он закрывается на
        границе и открывается следующий эпизод с фото. Опоздание воркера в
        пределах одного интервала — обычный сплит на границе; долгий простой
        (больше одного интервала) — один догоняющий эпизод от «сейчас» (в
        _split_open_episode), без лавины фото за весь простой.
        Завершённое событие: открытый эпизод закрывается цепочкой до end_time
        (эпизоды по границам event_max), каждое закрытие >= video_min получает
        видео; короткое событие между опросами получает один эпизод 0 с фото
        и (если достаточно длинное) видео. Слишком длинный хвост события
        (больше _BACKFILL_EPISODE_LIMIT × event_max) не разбивается на всю
        длину и не закрывается одним эпизодом произвольной длительности —
        как для события без эпизодов, разрыв пропускается и обрабатывается
        только последнее окно event_max (новый эпизод [end - event_max, end]
        с обычным правилом видео); эпизод после watch_disabled-закрытия не
        догоняется (защита от лавины уведомлений после долгого простоя).
        """
        episodes = await self._store.get_episodes(event.id)
        open_episode = next((episode for episode in episodes if episode.status == "open"), None)
        event_max = self._settings.frigate_notify_event_max_seconds
        if event.in_progress:
            if open_episode is None:
                open_episode = await self._start_episode(event, episodes, now, now_dt)
            # После пропуска циклов эпизод может «перезреть» сильнее, чем на
            # одну границу: закрываем, пока текущий ещё перезрел. Новый эпизод
            # со started_at >= now «перезреть» в этом же цикле не может
            # (условие now - started_at >= event_max требует started_at < now).
            while open_episode is not None and now - open_episode.started_at >= event_max:
                open_episode = await self._split_open_episode(event, open_episode, now, now_dt)
        else:
            end = event.end_time
            if end is None:
                return  # завершённое событие обязано иметь end_time (парсинг гарантирует)
            if open_episode is None:
                if episodes and episodes[-1].end_reason == "event_ended":
                    # Событие полностью обработано в более раннем цикле
                    # (повторный опрос в окне перекрытия) — дублей не создаём.
                    return
                open_episode = await self._start_episode(event, episodes, now, now_dt)
                if open_episode is None:
                    return  # событие уже покрыто предыдущими эпизодами
            if end - open_episode.started_at > _BACKFILL_EPISODE_LIMIT * event_max:
                # Гигантский интервал (воркер долго не видел событие):
                # фактический конец открытого эпизода неизвестен, клип за весь
                # период бессмысленно велик. Как для события без эпизодов:
                # разрыв пропускаем, открытый эпизод закрываем нулевой длины
                # (без видео), обрабатываем только последнее окно event_max —
                # новый эпизод [end - event_max, end] с обычным правилом видео.
                await self._finish_episode(
                    open_episode,
                    open_episode.started_at,
                    "event_ended",
                    allow_video=False,
                )
                episodes = await self._store.get_episodes(event.id)
                open_episode = await self._start_episode(event, episodes, now, now_dt)
                if open_episode is None:
                    return  # событие уже покрыто предыдущими эпизодами
            # Эпизоды по границам event_max, последний закрывается на end_time.
            while open_episode is not None:
                if end - open_episode.started_at > event_max:
                    open_episode = await self._split_open_episode(event, open_episode, now, now_dt)
                    continue
                await self._finish_episode(
                    open_episode, max(end, open_episode.started_at), "event_ended"
                )
                open_episode = None
        # Receipt для аудита: не блокирует обработку (episodes уникальны в БД).
        if not await self._store.has_receipt(event.id):
            await self._store.record_receipt(
                event.id, event.camera, event.label, event.start_time, "queued"
            )

    def _next_episode_start(
        self, event: FrigateEvent, episodes: list[Episode], now: float
    ) -> float | None:
        """Старт следующего эпизода; None — новый эпизод не нужен.

        Активное событие: от конца предыдущего эпизода, но только если тот
        закрыт не watch_disabled и его конец не старше event_max (backfill
        активного события запрещён) — иначе «сейчас». Эпизод 0 — от
        start_time события, если оно не древнее max_event_age, иначе «сейчас».
        Завершённое событие: если последний эпизод закрыт watch_disabled —
        None (событие закончилось, пока слежение было выключено, — эпизод
        после выключения не догоняется); иначе цепочка от конца предыдущего
        эпизода (или его начала, если конца нет — нормализуется миграцией
        0005) до end_time; слишком длинный интервал ужимается до последнего
        окна event_max, а если предыдущие эпизоды уже покрывают конец
        события — None.
        """
        event_max = self._settings.frigate_notify_event_max_seconds
        if not episodes:
            max_age = self._settings.frigate_notify_max_event_age_seconds
            if event.in_progress:
                # Защита от древних активных треков: эпизод не растягивается
                # на часы — стартуем от «сейчас».
                return event.start_time if now - event.start_time <= max_age else now
            end = event.end_time
            if end is not None and end - event.start_time > _BACKFILL_EPISODE_LIMIT * event_max:
                # Один эпизод за последнее окно event_max — без лавины.
                return max(event.start_time, end - event_max)
            return event.start_time
        last = episodes[-1]  # отсортированы по episode_index
        if event.in_progress:
            if (
                last.ended_at is not None
                and last.end_reason != "watch_disabled"
                and 0.0 <= now - last.ended_at <= event_max
            ):
                return last.ended_at
            return now
        if last.end_reason == "watch_disabled":
            # Событие завершилось при выключенном watch_home — эпизод после
            # выключения не догоняется (новых фото/видео по нему не будет).
            return None
        end = event.end_time
        if end is None:
            return now  # pragma: no cover - завершённое событие имеет end_time
        ref = last.ended_at if last.ended_at is not None else last.started_at
        if ref >= end:
            return None  # предыдущие эпизоды уже покрывают конец события
        if end - ref > _BACKFILL_EPISODE_LIMIT * event_max:
            return max(event.start_time, end - event_max)
        return ref

    async def _start_episode(
        self,
        event: FrigateEvent,
        episodes: list[Episode],
        now: float,
        now_dt: datetime,
    ) -> Episode | None:
        """Создаёт следующий эпизод события (index = max+1 или 0) и планирует фото.

        Эпизод и его фото-доставки создаются одной атомарной операцией
        хранилища — рестарт не может оставить эпизод без доставок. None —
        новый эпизод не нужен (событие уже покрыто).
        """
        started = self._next_episode_start(event, episodes, now)
        if started is None:
            return None
        index = episodes[-1].episode_index + 1 if episodes else 0
        episode = await self._store.start_episode_with_photo(
            event.id, index, event.camera, event.label, started, self._chat_ids, now_dt
        )
        logger.info("Эпизод %s начат (%s, %s)", episode.episode_id, episode.label, episode.camera)
        await self._dlog(
            "info",
            "Эпизод уведомления начат",
            {
                "episode_id": episode.episode_id,
                "episode_index": episode.episode_index,
                "event_id": event.id,
                "camera": episode.camera,
                "label": episode.label,
                "started_at": episode.started_at,
                "recipients_count": len(self._chat_ids),
            },
        )
        return episode

    async def _split_open_episode(
        self,
        event: FrigateEvent,
        episode: Episode,
        now: float,
        now_dt: datetime,
    ) -> Episode | None:
        """Закрывает эпизод на границе event_max и открывает следующий (фото сразу).

        Для завершённого события — обычный сплит: следующий эпизод стартует
        на границе (цепочка до end_time). Для активного события backfill
        запрещён: опоздание в пределах одного интервала (now - boundary <
        event_max) — следующий эпизод на границе, как обычно; просрочка
        больше одного интервала (долгий простой воркера) — старый эпизод
        закрывается на границе (видео — только если граница не старше
        max_event_age), разрыв пропускается и создаётся ОДИН догоняющий
        эпизод с started_at = now (одно фото), без промежуточных эпизодов и
        без второго фото в этом же цикле.
        """
        event_max = self._settings.frigate_notify_event_max_seconds
        boundary = episode.started_at + event_max
        allow_video = True
        next_started = boundary
        if event.in_progress and now - boundary >= event_max:
            # Долгий простой: граница старше одного интервала. Клип за старый
            # период имеет смысл, только пока граница свежая (max_event_age).
            max_age = self._settings.frigate_notify_max_event_age_seconds
            allow_video = boundary >= now - max_age
            next_started = now
        await self._finish_episode(episode, boundary, "max_duration", allow_video=allow_video)
        next_episode = await self._store.start_episode_with_photo(
            event.id,
            episode.episode_index + 1,
            event.camera,
            event.label,
            next_started,
            self._chat_ids,
            now_dt,
        )
        logger.info(
            "Эпизод %s начат (%s, %s)", next_episode.episode_id, episode.label, episode.camera
        )
        await self._dlog(
            "info",
            "Эпизод уведомления начат",
            {
                "episode_id": next_episode.episode_id,
                "previous_episode_id": episode.episode_id,
                "episode_index": next_episode.episode_index,
                "event_id": event.id,
                "camera": next_episode.camera,
                "label": next_episode.label,
                "started_at": next_episode.started_at,
                "recipients_count": len(self._chat_ids),
            },
        )
        await self._dlog(
            "info",
            "Эпизод уведомления разбит по границе",
            {
                "event_id": event.id,
                "episode_id": next_episode.episode_id,
                "previous_episode_id": episode.episode_id,
                "episode_index": next_episode.episode_index,
                "reason": "max_duration",
            },
        )
        return next_episode

    async def _finish_episode(
        self,
        episode: Episode,
        ended_at: float,
        reason: EndReason,
        *,
        allow_video: bool = True,
    ) -> None:
        """Атомарно закрывает эпизод; для достаточно длинных планирует видео.

        Закрытие и видео-доставки — одна операция хранилища: повторный цикл не
        дублирует видео. Задержка VIDEO_DELAY перед первой попыткой: сегменты
        записи Frigate (10 с) сохраняются только после завершения — клип за
        только что закрывшийся эпизод ещё не существует. Время планирования —
        от актуального clock (батч доставки может быть длинным).
        """
        duration = ended_at - episode.started_at
        video_at: datetime | None = None
        if allow_video and duration >= self._settings.frigate_notify_video_min_seconds:
            video_at = datetime.fromtimestamp(
                self._clock() + self._settings.frigate_notify_video_delay_seconds, tz=UTC
            )
        closed = await self._store.finish_episode_with_media(
            episode.episode_id,
            ended_at,
            reason,
            video=video_at is not None,
            video_next_attempt_at=video_at,
            chat_ids=self._chat_ids,
        )
        if not closed:
            return  # уже закрыт (повторный цикл) — доставки не дублируем
        logger.info(
            "Эпизод %s закрыт (%s, %.0f с)%s",
            episode.episode_id,
            reason,
            duration,
            " — видео запланировано" if video_at is not None else "",
        )
        await self._dlog(
            "info",
            "Эпизод уведомления закрыт",
            {
                "episode_id": episode.episode_id,
                "episode_index": episode.episode_index,
                "event_id": episode.event_id,
                "camera": episode.camera,
                "label": episode.label,
                "started_at": episode.started_at,
                "ended_at": ended_at,
                "duration_seconds": duration,
                "end_reason": reason,
                "video_planned": video_at is not None,
            },
        )

    async def _deliver(self, now: float) -> None:
        """Отправка due-медиа; watch_home проверяется до батча и внутри него."""
        try:
            watch = (await self._states.get_state(WATCH_HOME)).value
            if not watch:
                await self._disable_watch()
                return
            await self._stage_recovered("delivery_watch")
            now_dt = datetime.fromtimestamp(now, tz=UTC)
            deliveries = await self._store.due_deliveries(now_dt, limit=_DELIVERY_BATCH_LIMIT)
        except StateError as exc:
            logger.warning("Доставки отложены: состояние или хранилище недоступны")
            await self._stage_error("delivery_watch", type(exc).__name__)
            return
        except DatabaseError as exc:
            logger.warning("Доставки отложены: состояние или хранилище недоступны")
            await self._stage_error("delivery_store", type(exc).__name__)
            return
        await self._stage_recovered("delivery_store")
        # Кэши источников на батч: снимок/кадр/клип (и их ошибки) запрашиваются
        # у Frigate один раз на всех получателей; клип — только последний ключ.
        batch = _DeliveryBatch()
        for index, delivery in enumerate(deliveries):
            if index and index % _WATCH_RECHECK_INTERVAL == 0:
                # watch_home могли выключить, пока идёт батч: перепроверяем
                # каждые несколько доставок и отменяем оставшиеся.
                try:
                    watch = (await self._states.get_state(WATCH_HOME)).value
                except StateError as exc:
                    logger.warning("watch_home недоступен — оставшиеся доставки отложены")
                    await self._stage_error("delivery_watch", type(exc).__name__)
                    return
                await self._stage_recovered("delivery_watch")
                if not watch:
                    await self._disable_watch()
                    logger.info("watch_home выключен во время батча — оставшиеся доставки отменены")
                    return
            await self._deliver_one(delivery, batch)

    async def _deliver_one(self, delivery: MediaDelivery, batch: _DeliveryBatch) -> None:
        if delivery.kind == "photo":
            await self._deliver_photo(delivery, batch)
        else:
            await self._deliver_video(delivery, batch)

    async def _deliver_photo(self, delivery: MediaDelivery, batch: _DeliveryBatch) -> None:
        try:
            frame = await self._episode_photo(delivery, batch)
        except FrigateError as exc:
            # Источник фото недоступен: не оставляем доставку в вечном pending
            # без backoff — ретрай с attempts/next_attempt_at, после исчерпания
            # попыток — failed. Сбой одного получателя/эпизода не роняет батч.
            await self._schedule_media_retry(delivery, exc)
            return
        caption = build_caption(
            delivery.label, delivery.camera, delivery.started_at, self._timezone
        )
        try:
            await self._telegram.send_photo(
                delivery.chat_id,
                frame.data,
                caption,
                filename=f"{delivery.episode_id}.jpg",
                mime_type=frame.mime_type,
            )
        except TelegramUnavailableError as exc:
            await self._schedule_telegram_retry(delivery, exc)
        except TelegramAPIError as exc:
            # Постоянная ошибка (HTTP 4xx): повтор бессмысленен.
            await self._store.mark_failed(
                delivery.episode_id,
                "photo",
                delivery.chat_id,
                shorten_error(str(exc)),
                delivery.attempts + 1,
            )
            logger.warning(
                "Фото эпизода %s в чат %s отклонено Telegram — failed (код=%s)",
                delivery.episode_id,
                delivery.chat_id,
                exc.error_code,
            )
            await self._dlog(
                "error",
                "Доставка медиа не удалась",
                {
                    "episode_id": delivery.episode_id,
                    "event_id": delivery.event_id,
                    "kind": "photo",
                    "recipient_index": self._recipient_index(delivery.chat_id),
                    "recipients_count": len(self._chat_ids),
                    "attempts": delivery.attempts + 1,
                    "error_code": exc.error_code,
                    "error_type": type(exc).__name__,
                    "reason": "telegram_rejected",
                },
            )
        else:
            await self._store.mark_sent(
                delivery.episode_id,
                "photo",
                delivery.chat_id,
                datetime.fromtimestamp(self._clock(), tz=UTC),
                caption=caption,
            )
            await self._dlog(
                "info",
                "Доставка медиа отправлена",
                {
                    "episode_id": delivery.episode_id,
                    "event_id": delivery.event_id,
                    "kind": "photo",
                    "recipient_index": self._recipient_index(delivery.chat_id),
                    "recipients_count": len(self._chat_ids),
                    "attempts": delivery.attempts + 1,
                },
            )

    async def _episode_photo(self, delivery: MediaDelivery, batch: _DeliveryBatch) -> CameraFrame:
        """Фото эпизода: снимок события для эпизода 0, свежий кадр — для остальных.

        Снимок, кадр и ошибки кадра кэшируются на батч: одна загрузка на всех
        получателей, недоступная камера не запрашивается повторно на каждой
        доставке (каждая доставка планирует свой ретрай по общим правилам).
        """
        if delivery.episode_index == 0:
            if delivery.event_id not in batch.snapshot_cache:
                try:
                    batch.snapshot_cache[
                        delivery.event_id
                    ] = await self._frigate.get_event_snapshot(delivery.event_id)
                except FrigateError as exc:
                    logger.warning(
                        "Снимок события %s недоступен — берём свежий кадр камеры",
                        delivery.event_id,
                    )
                    batch.snapshot_cache[delivery.event_id] = None
                    batch.snapshot_errors.add(delivery.event_id)
                    await self._dlog(
                        "info",
                        "Доставка медиа: fallback на свежий кадр камеры",
                        {
                            "episode_id": delivery.episode_id,
                            "event_id": delivery.event_id,
                            "camera": delivery.camera,
                            "kind": "photo",
                            "reason": "snapshot_unavailable",
                            "error_type": type(exc).__name__,
                        },
                        dedup_key=f"snapshot_fallback:{delivery.event_id}",
                    )
            snapshot = batch.snapshot_cache[delivery.event_id]
            if snapshot is not None:
                return snapshot
            if delivery.event_id not in batch.snapshot_errors:
                await self._dlog(
                    "info",
                    "Доставка медиа: fallback на свежий кадр камеры",
                    {
                        "episode_id": delivery.episode_id,
                        "event_id": delivery.event_id,
                        "camera": delivery.camera,
                        "kind": "photo",
                        "reason": "snapshot_missing",
                    },
                    dedup_key=f"snapshot_fallback:{delivery.event_id}",
                )
        cached_error = batch.frame_errors.get(delivery.camera)
        if cached_error is not None:
            raise cached_error
        if delivery.camera not in batch.frame_cache:
            try:
                batch.frame_cache[delivery.camera] = await self._frigate.get_latest_jpeg(
                    delivery.camera
                )
            except FrigateError as exc:
                batch.frame_errors[delivery.camera] = exc
                raise
        return batch.frame_cache[delivery.camera]

    async def _deliver_video(self, delivery: MediaDelivery, batch: _DeliveryBatch) -> None:
        if delivery.ended_at is None:
            # Не должно случаться (видео планируется только для закрытых
            # эпизодов) — помечаем failed, не зависая в pending.
            await self._store.mark_failed(
                delivery.episode_id, "video", delivery.chat_id, "эпизод не закрыт", 1
            )
            logger.warning(
                "Видео эпизода %s: эпизод без времени окончания — failed", delivery.episode_id
            )
            await self._dlog(
                "error",
                "Доставка медиа не удалась",
                {
                    "episode_id": delivery.episode_id,
                    "event_id": delivery.event_id,
                    "kind": "video",
                    "recipient_index": self._recipient_index(delivery.chat_id),
                    "recipients_count": len(self._chat_ids),
                    "attempts": 1,
                    "reason": "episode_not_closed",
                },
            )
            return
        if delivery.episode_id not in batch.video_attempted:
            if len(batch.video_attempted) >= _MAX_VIDEO_EPISODES_PER_CYCLE:
                # Предохранитель темпа: тяжёлые скачивания клипов не забивают
                # цикл; остальные due-видео остаются pending и уходят следующими
                # циклами (доставки отсортированы, фото — всегда раньше).
                logger.info(
                    "Видео эпизода %s отложено на следующий цикл (лимит %s эпизодов за цикл)",
                    delivery.episode_id,
                    _MAX_VIDEO_EPISODES_PER_CYCLE,
                )
                return
            batch.video_attempted.add(delivery.episode_id)
        caption = build_video_caption(
            delivery.label,
            delivery.camera,
            delivery.started_at,
            delivery.ended_at,
            self._timezone,
        )
        cached_error = batch.clip_errors.get(delivery.episode_id)
        if cached_error is not None:
            await self._schedule_media_retry(delivery, cached_error)
            return
        try:
            # Клип кэшируется на батч (одна сборка ffmpeg на всех получателей),
            # но только последний ключ: в памяти максимум один клип в пределах
            # video_max_bytes. Ошибка клипа кэшируется по episode_id до конца
            # батча — Frigate не запрашивается повторно для того же эпизода.
            clip_key = (delivery.camera, delivery.started_at, delivery.ended_at)
            if clip_key not in batch.clip_cache:
                batch.clip_cache.clear()
                batch.clip_cache[clip_key] = await self._frigate.get_recording_clip(
                    delivery.camera,
                    delivery.started_at,
                    delivery.ended_at,
                    max_bytes=self._settings.frigate_notify_video_max_bytes,
                )
            clip = batch.clip_cache[clip_key]
        except FrigateError as exc:
            # В том числе RecordingClipUnavailableError: сегменты записи могли
            # ещё не сохраниться (для этого и VIDEO_DELAY), но и после ретраев
            # клип может отсутствовать — ретрай с backoff, после исчерпания
            # попыток — failed. Не молотим каждые 2 с вечно.
            batch.clip_errors[delivery.episode_id] = exc
            await self._schedule_media_retry(delivery, exc)
            return
        try:
            await self._telegram.send_video(
                delivery.chat_id,
                clip,
                caption,
                filename=f"{delivery.episode_id}.mp4",
            )
        except TelegramUnavailableError as exc:
            await self._schedule_telegram_retry(delivery, exc)
        except TelegramAPIError as exc:
            await self._store.mark_failed(
                delivery.episode_id,
                "video",
                delivery.chat_id,
                shorten_error(str(exc)),
                delivery.attempts + 1,
            )
            logger.warning(
                "Видео эпизода %s в чат %s отклонено Telegram — failed (код=%s)",
                delivery.episode_id,
                delivery.chat_id,
                exc.error_code,
            )
            await self._dlog(
                "error",
                "Доставка медиа не удалась",
                {
                    "episode_id": delivery.episode_id,
                    "event_id": delivery.event_id,
                    "kind": "video",
                    "recipient_index": self._recipient_index(delivery.chat_id),
                    "recipients_count": len(self._chat_ids),
                    "attempts": delivery.attempts + 1,
                    "error_code": exc.error_code,
                    "error_type": type(exc).__name__,
                    "reason": "telegram_rejected",
                },
            )
        else:
            await self._store.mark_sent(
                delivery.episode_id,
                "video",
                delivery.chat_id,
                datetime.fromtimestamp(self._clock(), tz=UTC),
                caption=caption,
            )
            await self._dlog(
                "info",
                "Доставка медиа отправлена",
                {
                    "episode_id": delivery.episode_id,
                    "event_id": delivery.event_id,
                    "kind": "video",
                    "recipient_index": self._recipient_index(delivery.chat_id),
                    "recipients_count": len(self._chat_ids),
                    "attempts": delivery.attempts + 1,
                },
            )

    async def _schedule_media_retry(self, delivery: MediaDelivery, exc: FrigateError) -> None:
        """Сбой получения медиа из Frigate: ретрай с backoff, при исчерпании — failed.

        next_attempt_at считается от актуального clock в момент планирования —
        батч доставки может идти дольше poll-интервала.
        """
        now = self._clock()
        attempts = delivery.attempts + 1
        error = shorten_error(str(exc))
        base_details: dict[str, object] = {
            "episode_id": delivery.episode_id,
            "event_id": delivery.event_id,
            "kind": delivery.kind,
            "recipient_index": self._recipient_index(delivery.chat_id),
            "recipients_count": len(self._chat_ids),
            "error_type": type(exc).__name__,
        }
        if attempts >= self._settings.frigate_notify_max_attempts:
            await self._store.mark_failed(
                delivery.episode_id, delivery.kind, delivery.chat_id, error, attempts
            )
            logger.warning(
                "Медиа эпизода %s недоступно — доставка в чат %s failed (попытка %s)",
                delivery.episode_id,
                delivery.chat_id,
                attempts,
            )
            await self._dlog(
                "error",
                "Доставка медиа не удалась",
                {**base_details, "attempts": attempts, "reason": "media_error"},
            )
            return
        delay = backoff_seconds(attempts)
        next_attempt_at = datetime.fromtimestamp(now + delay, tz=UTC)
        await self._store.mark_retry(
            delivery.episode_id,
            delivery.kind,
            delivery.chat_id,
            attempts,
            next_attempt_at,
            error,
        )
        logger.info(
            "Медиа эпизода %s недоступно — доставка в чат %s повторится через %.0f с (попытка %s)",
            delivery.episode_id,
            delivery.chat_id,
            delay,
            attempts,
        )
        await self._dlog(
            "warning",
            "Повтор доставки медиа",
            {
                **base_details,
                "attempt": attempts,
                "next_attempt_at": next_attempt_at.isoformat(),
                "reason": "media_unavailable",
            },
        )

    async def _schedule_telegram_retry(self, delivery: MediaDelivery, exc: TelegramError) -> None:
        now = self._clock()  # актуальное время: батч может быть длинным
        attempts = delivery.attempts + 1
        error = shorten_error(str(exc))
        retry_after = exc.retry_after if isinstance(exc, TelegramUnavailableError) else None
        base_details: dict[str, object] = {
            "episode_id": delivery.episode_id,
            "event_id": delivery.event_id,
            "kind": delivery.kind,
            "recipient_index": self._recipient_index(delivery.chat_id),
            "recipients_count": len(self._chat_ids),
            "error_type": type(exc).__name__,
        }
        if retry_after is not None:
            # HTTP 429 с retry_after: попытки не расходуются (rate-limit — не
            # сбой доставки), пауза — сколько просит Telegram, но не меньше
            # обычного backoff и не больше часа; доставка не становится failed
            # из-за 429.
            delay = min(max(backoff_seconds(attempts), retry_after), _RETRY_AFTER_MAX_SECONDS)
            next_attempt_at = datetime.fromtimestamp(now + delay, tz=UTC)
            await self._store.mark_retry(
                delivery.episode_id,
                delivery.kind,
                delivery.chat_id,
                delivery.attempts,
                next_attempt_at,
                error,
            )
            logger.info(
                "Доставка %s в чат %s: rate-limit Telegram — повтор через %.0f с",
                delivery.kind,
                delivery.chat_id,
                delay,
            )
            await self._dlog(
                "warning",
                "Повтор доставки медиа",
                {
                    **base_details,
                    "attempt": delivery.attempts + 1,
                    "retry_after": retry_after,
                    "next_attempt_at": next_attempt_at.isoformat(),
                    "reason": "rate_limit",
                },
            )
            return
        if attempts >= self._settings.frigate_notify_max_attempts:
            await self._store.mark_failed(
                delivery.episode_id, delivery.kind, delivery.chat_id, error, attempts
            )
            logger.warning(
                "Доставка %s эпизода %s в чат %s: исчерпаны попытки (%s) — failed",
                delivery.kind,
                delivery.episode_id,
                delivery.chat_id,
                attempts,
            )
            await self._dlog(
                "error",
                "Доставка медиа не удалась",
                {**base_details, "attempts": attempts, "reason": "telegram_unavailable"},
            )
            return
        delay = backoff_seconds(attempts)
        next_attempt_at = datetime.fromtimestamp(now + delay, tz=UTC)
        await self._store.mark_retry(
            delivery.episode_id,
            delivery.kind,
            delivery.chat_id,
            attempts,
            next_attempt_at,
            error,
        )
        logger.info(
            "Доставка %s эпизода %s в чат %s временно не удалась — "
            "повтор через %.0f с (попытка %s)",
            delivery.kind,
            delivery.episode_id,
            delivery.chat_id,
            delay,
            attempts,
        )
        await self._dlog(
            "warning",
            "Повтор доставки медиа",
            {
                **base_details,
                "attempt": attempts,
                "next_attempt_at": next_attempt_at.isoformat(),
                "reason": "telegram_unavailable",
            },
        )


async def run() -> int:
    """Запускает воркер; возвращает код выхода (0 — нормальная остановка/выключен)."""
    settings = Settings.from_env()
    if not settings.frigate_notify_enabled:
        logger.info("Уведомления Frigate выключены: FRIGATE_NOTIFY_ENABLED=false")
        return 0
    if not settings.telegram_bot_token:
        logger.info("Уведомления Frigate выключены: TELEGRAM_BOT_TOKEN не задан")
        return 0
    if not settings.telegram_allowed_user_ids:
        logger.info("Уведомления Frigate выключены: TELEGRAM_ALLOWED_USER_IDS пуст")
        return 0
    if not settings.postgres_password:
        logger.error(
            "Уведомления Frigate требуют PostgreSQL (watch_home и дедупликация): "
            "POSTGRES_PASSWORD пуст; контейнер будет перезапущен"
        )
        return 1

    frigate = FrigateClient(settings.frigate_url, settings.frigate_timeout_seconds)
    api = TelegramAPI(
        settings.telegram_bot_token,
        base_url=settings.telegram_api_base_url,
        proxy_url=settings.telegram_proxy_url or None,
    )
    database = Database(settings)
    debug_log = DebugLogger(PostgresDebugLogStore(database), "frigate-notifier")
    notifier = FrigateNotifier(
        settings=settings,
        frigate=frigate,
        telegram=api,
        store=PostgresNotificationStore(database),
        states=PostgresStateStore(database),
        debug_log=debug_log,
    )
    try:
        try:
            me = await api.get_me()
        except TelegramError as exc:
            logger.error(
                "Telegram: не удалось проверить токен (getMe) — проверьте TELEGRAM_BOT_TOKEN "
                "и TELEGRAM_PROXY_URL; контейнер будет перезапущен"
            )
            await debug_log.error(
                "Не удалось проверить токен Telegram (getMe)",
                {"stage": "telegram_get_me", "error_type": type(exc).__name__},
            )
            return 1
        username = me.get("username")
        if isinstance(username, str):
            logger.info("Воркер уведомлений Frigate запущен (@%s)", username)
        else:
            logger.info("Воркер уведомлений Frigate запущен")
        await debug_log.info("Воркер уведомлений Frigate запущен", {"status": "started"})
        await notifier.run_forever()
    except asyncio.CancelledError:
        # Отмена главной задачи (Ctrl+C: asyncio.run отменяет её при выходе) —
        # аккуратно закрываем соединения. SIGTERM (docker compose stop)
        # завершает процесс сразу без этого обработчика — принятый компромисс:
        # состояние воркера живёт в PostgreSQL и переживает жёсткую остановку.
        logger.info("Воркер уведомлений Frigate останавливается")
        await debug_log.info("Воркер уведомлений Frigate остановлен", {"status": "stopped"})
    finally:
        await api.aclose()
        await frigate.aclose()
        await database.close()
    return 0


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx на INFO логирует полный URL запроса — а в URL Bot API входит токен.
    # Приглушаем до WARNING, чтобы токен не попадал в логи.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        code = asyncio.run(run())
    except KeyboardInterrupt:
        code = 0
    except SettingsError as exc:
        # Сообщения SettingsError не содержат значений секретов.
        logger.error("Ошибка конфигурации: %s", exc)
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
