"""Тесты воркера уведомлений Frigate: главный цикл на фейках, без сети и реальной БД.

FakeFrigateEvents подменяет FrigateClient (события, снимки, кадры, клипы),
FakeTelegramSender — TelegramAPI, хранилище — InMemoryNotificationStore,
состояния — InMemoryStateStore. Модель эпизодов: длинное событие разбивается
на эпизоды по FRIGATE_NOTIFY_EVENT_MAX_SECONDS (фото в начале, видео в конце).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from conftest import make_settings

from ai_house.config import Settings
from ai_house.db import DatabaseNotConfiguredError
from ai_house.debug_log import DebugLogger, InMemoryDebugLogStore
from ai_house.frigate import (
    CameraFrame,
    FrigateEvent,
    FrigateResponseError,
    FrigateUnavailableError,
    RecordingClipUnavailableError,
)
from ai_house.frigate_notifier import (
    FrigateNotifier,
    backoff_seconds,
    build_caption,
    build_video_caption,
    format_duration_seconds,
    format_local_time,
)
from ai_house.notifications import InMemoryNotificationStore
from ai_house.states import HomeState, InMemoryStateStore, StatesUnavailableError
from ai_house.telegram import TelegramAPIError, TelegramUnavailableError

T0 = 1_800_000_000.0  # фиксированный «сейчас» для тестов (epoch seconds)
CHAT_A = 111
CHAT_B = 222
MOSCOW = ZoneInfo("Europe/Moscow")


class FakeClock:
    """Эпоха-часы, двигаемые тестом вручную."""

    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def as_datetime(self) -> datetime:
        return datetime.fromtimestamp(self.now, tz=UTC)


class FlipStateStore(InMemoryStateStore):
    """watch_home=true, но после N-го чтения возвращает false.

    Имитирует выключение слежения «внутри батча доставки»: первые
    `flip_after_reads` чтений — true, дальше — false.
    """

    def __init__(self, *, flip_after_reads: int) -> None:
        super().__init__({"watch_home": True})
        self._reads = 0
        self._flip_after = flip_after_reads

    async def get_state(self, key: str) -> HomeState:
        self._reads += 1
        if self._reads > self._flip_after:
            self._values["watch_home"] = False
        return await super().get_state(key)


class FakeFrigateEvents:
    """Подменяет FrigateClient: события, снимки, кадры и клипы записей.

    events — регулярная выборка (опрос after=...), active_events — выборка
    in_progress (без after и без ограничения по возрасту); по умолчанию
    активных нет. Один и тот же event_id может быть в обеих выборках —
    как с реальным сервером, объединяет воркер.
    snapshots: event_id → байты снимка (нет ключа/None — снимка нет).
    latest_frames: камера → байты свежего кадра (нет ключа — кадр недоступен).
    clips: камера → байты клипа (нет ключа — записи нет, RecordingClipUnavailableError).
    *_errors — исключения по ключу; clip_error/latest_error — глобальные.
    """

    def __init__(
        self,
        events: list[FrigateEvent],
        snapshots: Mapping[str, bytes] | None = None,
        *,
        active_events: list[FrigateEvent] | None = None,
        filter_results: bool = True,
        events_error: Exception | None = None,
        snapshot_error: Exception | None = None,
        snapshot_errors: Mapping[str, Exception] | None = None,
        latest_frames: Mapping[str, bytes] | None = None,
        latest_errors: Mapping[str, Exception] | None = None,
        latest_error: Exception | None = None,
        clips: Mapping[str, bytes] | None = None,
        clip_errors: Mapping[str, Exception] | None = None,
        clip_error: Exception | None = None,
        get_event_error: Exception | None = None,
        get_event_errors: Mapping[str, Exception] | None = None,
    ) -> None:
        self.events = list(events)
        self.active_events = list(active_events or [])
        self.snapshots: dict[str, bytes | None] = dict(snapshots or {})
        self.latest_frames: dict[str, bytes] = dict(latest_frames or {})
        self.clips: dict[str, bytes] = dict(clips or {})
        self._filter = filter_results
        self._events_error = events_error
        self._snapshot_error = snapshot_error
        self._snapshot_errors: dict[str, Exception] = dict(snapshot_errors or {})
        self._latest_errors: dict[str, Exception] = dict(latest_errors or {})
        self._latest_error = latest_error
        self._clip_errors: dict[str, Exception] = dict(clip_errors or {})
        self._clip_error = clip_error
        self._get_event_error = get_event_error
        self._get_event_errors: dict[str, Exception] = dict(get_event_errors or {})
        self.after_requests: list[float | None] = []
        self.in_progress_requests: list[bool] = []
        self.snapshot_requests: list[str] = []
        self.latest_requests: list[str] = []
        self.clip_requests: list[tuple[str, float, float]] = []
        self.event_requests: list[str] = []

    async def get_events(
        self,
        *,
        after: float | None = None,
        cameras: list[str],
        labels: list[str],
        limit: int = 100,
        in_progress: bool = False,
    ) -> list[FrigateEvent]:
        if in_progress:
            self.in_progress_requests.append(True)
        else:
            self.after_requests.append(after)
        if self._events_error is not None:
            raise self._events_error
        events = self.active_events if in_progress else self.events
        if self._filter:
            camera_set, label_set = set(cameras), set(labels)
            threshold = after if after is not None else float("-inf")
            events = [
                event
                for event in events
                if (in_progress or event.start_time > threshold)
                and event.camera in camera_set
                and event.label in label_set
            ]
        return sorted(events, key=lambda event: (event.start_time, event.id))

    async def get_event(self, event_id: str) -> FrigateEvent | None:
        # Прямой запрос по id (без фильтра after, как реальный /api/events/{id}):
        # событие может завершиться и выпасть из выборки опроса, но остаться
        # доступным по id. Нет ни в списках — None (404).
        self.event_requests.append(event_id)
        error = self._get_event_errors.get(event_id, self._get_event_error)
        if error is not None:
            raise error
        for source in (self.events, self.active_events):
            for item in source:
                if item.id == event_id:
                    return item
        return None

    async def get_event_snapshot(self, event_id: str) -> CameraFrame | None:
        self.snapshot_requests.append(event_id)
        error = self._snapshot_errors.get(event_id, self._snapshot_error)
        if error is not None:
            raise error
        data = self.snapshots.get(event_id)
        if data is None:
            return None
        return CameraFrame(data=data, mime_type="image/jpeg")

    async def get_latest_jpeg(self, camera: str) -> CameraFrame:
        self.latest_requests.append(camera)
        error = self._latest_errors.get(camera, self._latest_error)
        if error is not None:
            raise error
        data = self.latest_frames.get(camera)
        if data is None:
            raise FrigateUnavailableError(f"камера {camera} не отдаёт кадр")
        return CameraFrame(data=data, mime_type="image/jpeg")

    async def get_recording_clip(
        self, camera: str, start: float, end: float, *, max_bytes: int = 50 * 1024 * 1024
    ) -> bytes:
        self.clip_requests.append((camera, start, end))
        error = self._clip_errors.get(camera, self._clip_error)
        if error is not None:
            raise error
        data = self.clips.get(camera)
        if data is None:
            raise RecordingClipUnavailableError("записи за период не найдены")
        if len(data) > max_bytes:
            raise FrigateUnavailableError("клип больше лимита")
        return data


class FakeTelegramSender:
    """Подменяет TelegramAPI: пишет отправленное; сбои по chat_id или по сценарию."""

    def __init__(
        self,
        failures: Mapping[int, Exception] | None = None,
        script: list[Exception | None] | None = None,
    ) -> None:
        self.sent_messages: list[tuple[int, str]] = []
        self.sent_photos: list[tuple[int, bytes, str]] = []
        self.sent_videos: list[tuple[int, bytes, str]] = []
        # порядок вызовов по видам (photo/video) — для проверки очерёдности
        self.calls: list[tuple[str, int, bytes]] = []
        self.failures: dict[int, Exception] = dict(failures or {})
        self.script = script

    async def send_message(self, chat_id: int, text: str) -> None:
        self._maybe_raise(chat_id)
        self.sent_messages.append((chat_id, text))

    async def send_photo(
        self,
        chat_id: int,
        image: bytes,
        caption: str,
        *,
        filename: str = "snapshot.jpg",
        mime_type: str = "image/jpeg",
    ) -> None:
        self._maybe_raise(chat_id)
        self.sent_photos.append((chat_id, image, caption))
        self.calls.append(("photo", chat_id, image))

    async def send_video(
        self,
        chat_id: int,
        video: bytes,
        caption: str,
        *,
        filename: str = "video.mp4",
        mime_type: str = "video/mp4",
    ) -> None:
        self._maybe_raise(chat_id)
        self.sent_videos.append((chat_id, video, caption))
        self.calls.append(("video", chat_id, video))

    def _maybe_raise(self, chat_id: int) -> None:
        if self.script is not None:
            if not self.script:
                return
            failure = self.script.pop(0)
            if failure is not None:
                raise failure
            return
        failure = self.failures.get(chat_id)
        if failure is not None:
            raise failure


def notifier_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"telegram_allowed_user_ids": frozenset({CHAT_A, CHAT_B})}
    values.update(overrides)
    return make_settings(**values)


def make_notifier(
    frigate: FakeFrigateEvents,
    telegram: FakeTelegramSender,
    *,
    store: InMemoryNotificationStore | None = None,
    states: InMemoryStateStore | None = None,
    clock: FakeClock | None = None,
    settings: Settings | None = None,
    debug_log: DebugLogger | None = None,
) -> tuple[FrigateNotifier, InMemoryNotificationStore, FakeClock]:
    fake_clock = clock or FakeClock()
    notification_store = store or InMemoryNotificationStore(clock=lambda: fake_clock.as_datetime())
    state_store = states or InMemoryStateStore({"watch_home": True})
    notifier = FrigateNotifier(
        settings=settings or notifier_settings(),
        frigate=frigate,
        telegram=telegram,
        store=notification_store,
        states=state_store,
        clock=fake_clock,
        debug_log=debug_log,
    )
    return notifier, notification_store, fake_clock


def debug_store_for(clock: FakeClock) -> tuple[InMemoryDebugLogStore, DebugLogger]:
    store = InMemoryDebugLogStore(clock=lambda: clock.as_datetime())
    logger = DebugLogger(store, "frigate-notifier", clock=lambda: clock.now)
    return store, logger


def debug_entries(store: InMemoryDebugLogStore):
    return list(reversed(asyncio.run(store.list(limit=200))))


def cycle(notifier: FrigateNotifier) -> None:
    asyncio.run(notifier.run_once())


def local(start_time: float) -> str:
    return format_local_time(start_time, MOSCOW)


def episode(
    store: InMemoryNotificationStore,
    event_id: str,
    index: int,
):
    return store._episodes[f"{event_id}:{index}"]


def delivery(
    store: InMemoryNotificationStore,
    episode_id: str,
    kind: str,
    chat_id: int,
):
    return store._deliveries[(episode_id, kind, chat_id)]


def event(
    event_id: str,
    *,
    camera: str = "living_room",
    label: str = "person",
    start_time: float = T0 + 3.0,
    false_positive: bool = False,
    end_time: float | None = None,
) -> FrigateEvent:
    """Тестовое событие; end_time=None — событие ещё идёт (in_progress)."""
    return FrigateEvent(
        id=event_id,
        camera=camera,
        label=label,
        start_time=start_time,
        false_positive=false_positive,
        end_time=end_time,
    )


# --- Подписи и backoff ---


def test_build_caption_translates_known_label_and_camera() -> None:
    caption = build_caption("person", "living_room", T0 + 3.0, MOSCOW)
    assert caption == (f"Обнаружено: человек\nКамера: Зал\nВремя: {local(T0 + 3.0)}")


def test_build_caption_unknown_label_and_camera_as_is() -> None:
    caption = build_caption("opossum", "garage", T0, MOSCOW)
    assert caption.startswith("Обнаружено: opossum\nКамера: garage\nВремя: ")


def test_build_video_caption_format() -> None:
    started = T0 + 3.0  # 03:00:03 UTC → 06:00:03 Moscow (T0 = 03:00:00 UTC)
    caption = build_video_caption("person", "living_room", started, started + 60.0, MOSCOW)
    clock_start = datetime.fromtimestamp(started, tz=MOSCOW).strftime("%H:%M:%S")
    clock_end = datetime.fromtimestamp(started + 60.0, tz=MOSCOW).strftime("%H:%M:%S")
    assert caption == (
        f"Видео: человек\nКамера: Зал\nВремя: {clock_start}–{clock_end}\nДлительность: 60 с"
    )


def test_format_duration_seconds_integral_and_fractional() -> None:
    assert format_duration_seconds(60.0) == "60"
    assert format_duration_seconds(7.5) == "7.5"
    assert format_duration_seconds(0.0) == "0"


def test_backoff_seconds_progression() -> None:
    assert [backoff_seconds(attempts) for attempts in range(1, 8)] == [
        5.0,
        10.0,
        20.0,
        40.0,
        80.0,
        160.0,
        300.0,
    ]
    assert backoff_seconds(20) == 300.0  # ограничен сверху


# --- Первый запуск ---


def test_first_run_initializes_cursor_without_history_notifications() -> None:
    frigate = FakeFrigateEvents([event("old-1", start_time=T0 - 100.0)])
    telegram = FakeTelegramSender()
    notifier, notification_store, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    assert asyncio.run(notification_store.get_cursor()) == T0
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []
    assert telegram.sent_messages == []
    assert frigate.after_requests == []  # опроса событий в этом цикле не было
    assert notification_store._receipts == {}


# --- watch_home включён: эпизод 0 активного события ---


def test_new_active_event_creates_episode0_and_sends_snapshot_photo() -> None:
    live = event("evt-live", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-live": b"jpg-bytes"}, active_events=[live])
    telegram = FakeTelegramSender()
    notifier, notification_store, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    ep0 = episode(notification_store, "evt-live", 0)
    assert ep0.status == "open"
    assert ep0.started_at == T0 + 1.0
    assert ep0.ended_at is None
    assert notification_store._receipts["evt-live"].decision == "queued"

    expected_caption = f"Обнаружено: человек\nКамера: Зал\nВремя: {local(T0 + 1.0)}"
    assert [(chat, image, caption) for chat, image, caption in telegram.sent_photos] == [
        (CHAT_A, b"jpg-bytes", expected_caption),
        (CHAT_B, b"jpg-bytes", expected_caption),
    ]
    # видео ещё нет: эпизод открыт
    assert telegram.sent_videos == []
    assert ("evt-live:0", "video", CHAT_A) not in notification_store._deliveries
    events = asyncio.run(
        notification_store.notification_events.list_recent(
            datetime.fromtimestamp(T0 + 3600.0, tz=UTC), 24, 10
        )
    )
    assert len(events) == 1
    assert events[0].dedup_key == "frigate:evt-live:0:photo:telegram"
    assert events[0].source == "frigate"
    assert events[0].text == expected_caption
    assert events[0].camera == "living_room" and events[0].label == "person"
    assert events[0].media_kind == "photo"


def test_watch_on_outdoor_camera_and_other_labels_translated() -> None:
    fresh = event("evt-out", camera="outdoor", label="car", start_time=T0 + 4.0, end_time=T0 + 9.0)
    frigate = FakeFrigateEvents([fresh], {"evt-out": b"car"})
    telegram = FakeTelegramSender()
    notifier, _, _ = make_notifier(frigate, telegram)

    cycle(notifier)  # первый запуск — инициализация курсора
    telegram.sent_photos.clear()
    cycle(notifier)

    caption = telegram.sent_photos[0][2]
    assert caption == f"Обнаружено: машина\nКамера: Улица\nВремя: {local(T0 + 4.0)}"


def test_completed_short_event_sends_photo_only_if_below_video_min() -> None:
    # Событие завершилось через 3 с (< video_min=5): только фото, без видео.
    short = event("evt-short", start_time=T0 + 5.0, end_time=T0 + 8.0)
    frigate = FakeFrigateEvents([short], {"evt-short": b"jpg"})
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 12.0
    cycle(notifier)

    ep0 = episode(notification_store, "evt-short", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "event_ended"
    assert ep0.ended_at == T0 + 8.0
    assert len(telegram.sent_photos) == 2
    assert telegram.sent_videos == []
    assert ("evt-short:0", "video", CHAT_A) not in notification_store._deliveries


def test_completed_event_above_video_min_sends_video_after_delay() -> None:
    # Событие завершилось через 8 с (>= video_min=5): фото сразу, видео —
    # после video_delay (клип запланирован на now + 12 с).
    done = event("evt-done", start_time=T0 + 5.0, end_time=T0 + 13.0)
    frigate = FakeFrigateEvents([done], {"evt-done": b"jpg"}, clips={"living_room": b"mp4-bytes"})
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 16.0
    cycle(notifier)  # событие обработано: фото уходит, видео запланировано на +12

    assert len(telegram.sent_photos) == 2  # фото в начале эпизода
    assert telegram.sent_videos == []  # видео ещё не due

    video = delivery(notification_store, "evt-done:0", "video", CHAT_A)
    assert video.next_attempt_at == datetime.fromtimestamp(T0 + 16.0 + 12.0, tz=UTC)

    fake_clock.now = T0 + 30.0
    cycle(notifier)
    started = datetime.fromtimestamp(T0 + 5.0, tz=MOSCOW).strftime("%H:%M:%S")
    ended = datetime.fromtimestamp(T0 + 13.0, tz=MOSCOW).strftime("%H:%M:%S")
    expected_caption = f"Видео: человек\nКамера: Зал\nВремя: {started}–{ended}\nДлительность: 8 с"
    assert [(chat, clip, caption) for chat, clip, caption in telegram.sent_videos] == [
        (CHAT_A, b"mp4-bytes", expected_caption),
        (CHAT_B, b"mp4-bytes", expected_caption),
    ]
    # клип запрошен за период эпизода
    assert frigate.clip_requests == [("living_room", T0 + 5.0, T0 + 13.0)]
    assert delivery(notification_store, "evt-done:0", "video", CHAT_A).status == "sent"
    events = asyncio.run(
        notification_store.notification_events.list_recent(
            datetime.fromtimestamp(T0 + 3600.0, tz=UTC), 24, 10
        )
    )
    # Фото (2 получателя) и видео (2 получателя) — по одной записи на вид.
    assert {event.dedup_key for event in events} == {
        "frigate:evt-done:0:photo:telegram",
        "frigate:evt-done:0:video:telegram",
    }
    video_event = next(event for event in events if event.media_kind == "video")
    assert video_event.text == expected_caption
    assert video_event.id == max(event.id for event in events)  # видео доставлено позже


# --- Эпизоды длинного события (60 с) ---


def test_long_active_event_splits_into_episodes_every_60s() -> None:
    live = event("evt-long", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-long": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh-frame"},
        clips={"living_room": b"clip"},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 открыт: фото (снимок события) обоим чатам
    assert [(chat, image) for chat, image, _ in telegram.sent_photos] == [
        (CHAT_A, b"snap"),
        (CHAT_B, b"snap"),
    ]
    assert episode(notification_store, "evt-long", 0).status == "open"

    # Событие продолжается, прошло 61 с: эпизод 0 закрыт на границе 60 с,
    # создан эпизод 1 (фото — свежий кадр), видео эпизода 0 запланировано.
    fake_clock.now = T0 + 62.0
    cycle(notifier)

    ep0 = episode(notification_store, "evt-long", 0)
    ep1 = episode(notification_store, "evt-long", 1)
    assert ep0.status == "closed"
    assert ep0.end_reason == "max_duration"
    assert ep0.ended_at == T0 + 1.0 + 60.0
    assert ep1.status == "open"
    assert ep1.started_at == T0 + 1.0 + 60.0
    # фото эпизода 1 — свежий кадр камеры (не снимок события)
    assert [(chat, image) for chat, image, _ in telegram.sent_photos] == [
        (CHAT_A, b"snap"),
        (CHAT_B, b"snap"),
        (CHAT_A, b"fresh-frame"),
        (CHAT_B, b"fresh-frame"),
    ]
    assert frigate.latest_requests == ["living_room"]  # кэш: одна загрузка на оба чата
    # видео эпизода 0 запланировано на now + video_delay
    video = delivery(notification_store, "evt-long:0", "video", CHAT_A)
    assert video.next_attempt_at == datetime.fromtimestamp(T0 + 62.0 + 12.0, tz=UTC)
    assert telegram.sent_videos == []

    # Курс времени: видео эпизода 0 доставлено после video_delay
    fake_clock.now = T0 + 80.0
    cycle(notifier)
    assert [(chat, clip) for chat, clip, _ in telegram.sent_videos] == [
        (CHAT_A, b"clip"),
        (CHAT_B, b"clip"),
    ]
    assert frigate.clip_requests == [("living_room", T0 + 1.0, T0 + 61.0)]
    assert delivery(notification_store, "evt-long:0", "video", CHAT_A).status == "sent"

    # Повторные циклы без новых событий не создают дублей
    fake_clock.now = T0 + 82.0
    cycle(notifier)
    fake_clock.now = T0 + 84.0
    cycle(notifier)
    assert len(telegram.sent_photos) == 4
    assert len(telegram.sent_videos) == 2
    assert episode(notification_store, "evt-long", 1).status == "open"
    # курсор дошёл до start_time события и дальше не двигается/не откатывается
    assert asyncio.run(notification_store.get_cursor()) == T0 + 1.0


def test_active_event_older_than_max_age_starts_episode_at_now() -> None:
    # Древний активный трек (старше max_event_age): эпизод 0 начинается «сейчас»,
    # а не от start_time события — длительность не раздувается.
    live = event("evt-ancient", start_time=T0 - 500.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-ancient": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"frame"},
    )
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_event_age_seconds=180.0)
    notifier, notification_store, _ = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)

    ep0 = episode(notification_store, "evt-ancient", 0)
    assert ep0.status == "open"
    assert ep0.started_at == T0  # «сейчас», не T0 - 500
    assert notification_store._receipts["evt-ancient"].decision == "queued"
    assert len(telegram.sent_photos) == 2


# --- Завершение длинного события: цепочка эпизодов ---


def test_completed_130s_event_splits_into_episodes_correctly() -> None:
    # Воркер «спал» (пропущенные опросы): активное событие жило 130 с и
    # завершилось. Открытый эпизод 0 закрывается цепочкой: 0 [0..60),
    # 1 [60..120), 2 [120..130] — фото в начале каждого, видео для каждого
    # (все >= 5 с).
    done = event("evt-130", start_time=T0 + 1.0, end_time=T0 + 131.0)
    frigate = FakeFrigateEvents(
        [done],
        {"evt-130": b"snap"},
        latest_frames={"living_room": b"fresh"},
        clips={"living_room": b"clip"},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # инициализация курсора; событие ещё не в выборке
    fake_clock.now = T0 + 140.0
    cycle(notifier)  # событие завершено и попало в опрос

    episodes = asyncio.run(notification_store.get_episodes("evt-130"))
    assert [(ep.episode_index, ep.status, ep.end_reason, ep.ended_at) for ep in episodes] == [
        (0, "closed", "max_duration", T0 + 61.0),
        (1, "closed", "max_duration", T0 + 121.0),
        (2, "closed", "event_ended", T0 + 131.0),
    ]
    # фото: эпизод 0 (снимок события) + эпизоды 1, 2 (свежий кадр)
    assert len(telegram.sent_photos) == 6
    # видео: по одной доставке на эпизод на чат, все запланированы
    for index in range(3):
        video = delivery(notification_store, f"evt-130:{index}", "video", CHAT_A)
        assert video.status == "pending"
        assert video.next_attempt_at == datetime.fromtimestamp(T0 + 140.0 + 12.0, tz=UTC)

    fake_clock.now = T0 + 160.0
    cycle(notifier)
    assert len(telegram.sent_videos) == 6  # три эпизода × два чата
    kinds = [item for item in telegram.sent_videos]
    assert all(clip == b"clip" for _, clip, _ in kinds)
    # клипы запрошены за периоды всех трёх эпизодов
    requested = sorted(frigate.clip_requests, key=lambda item: item[1])
    assert requested == [
        ("living_room", T0 + 1.0, T0 + 61.0),
        ("living_room", T0 + 61.0, T0 + 121.0),
        ("living_room", T0 + 121.0, T0 + 131.0),
    ]


def test_completed_130s_event_without_episodes_creates_full_chain() -> None:
    # Крайний случай: событие целиком прошло между «просыпанием» воркера
    # (нет ни одного эпизода): создаётся эпизод 0 от start_time события
    # и закрывается цепочкой до end_time.
    done = event("evt-gap", start_time=T0 + 5.0, end_time=T0 + 135.0)
    frigate = FakeFrigateEvents(
        [done],
        {"evt-gap": b"snap"},
        latest_frames={"living_room": b"fresh"},
        clips={"living_room": b"clip"},
    )
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_event_age_seconds=180.0)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 140.0
    cycle(notifier)

    episodes = asyncio.run(notification_store.get_episodes("evt-gap"))
    assert [(ep.episode_index, ep.end_reason, ep.started_at, ep.ended_at) for ep in episodes] == [
        (0, "max_duration", T0 + 5.0, T0 + 65.0),
        (1, "max_duration", T0 + 65.0, T0 + 125.0),
        (2, "event_ended", T0 + 125.0, T0 + 135.0),
    ]
    assert len(telegram.sent_photos) == 6
    assert ("evt-gap:2", "video", CHAT_A) in notification_store._deliveries
    # средний эпизод 60 с >= 5 — видео есть у всех трёх
    for index in range(3):
        assert (f"evt-gap:{index}", "video", CHAT_B) in notification_store._deliveries


# --- Короткое завершённое событие между опросами ---


def test_short_completed_event_between_polls_single_episode() -> None:
    # Событие началось и завершилось между опросами: один эпизод 0 с фото
    # (снимок события) и видео (8 с >= 5 с).
    done = event("evt-mid", start_time=T0 + 5.0, end_time=T0 + 13.0)
    frigate = FakeFrigateEvents([done], {"evt-mid": b"snap"}, clips={"living_room": b"clip"})
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)
    fake_clock.now = T0 + 20.0
    cycle(notifier)

    episodes = asyncio.run(notification_store.get_episodes("evt-mid"))
    assert len(episodes) == 1
    assert episodes[0].end_reason == "event_ended"
    assert episodes[0].started_at == T0 + 5.0
    assert episodes[0].ended_at == T0 + 13.0
    assert [(chat, image) for chat, image, _ in telegram.sent_photos] == [
        (CHAT_A, b"snap"),
        (CHAT_B, b"snap"),
    ]

    fake_clock.now = T0 + 40.0
    cycle(notifier)
    assert len(telegram.sent_videos) == 2
    assert frigate.clip_requests == [("living_room", T0 + 5.0, T0 + 13.0)]


# --- Порядок доставки: фото раньше видео ---


def test_photo_delivered_before_video_when_both_due() -> None:
    done = event("evt-order", start_time=T0 + 5.0, end_time=T0 + 13.0)
    frigate = FakeFrigateEvents([done], {"evt-order": b"snap"}, clips={"living_room": b"clip"})
    telegram = FakeTelegramSender()
    # video_delay=0: фото и видео становятся due одновременно — порядок
    # выбирает хранилище (фото раньше видео).
    settings = notifier_settings(frigate_notify_video_delay_seconds=0.0)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 20.0
    cycle(notifier)  # эпизод закрыт: фото + видео запланированы на «сейчас»

    # батч доставляет фото раньше видео (порядок вызовов Telegram)
    assert [(kind, chat) for kind, chat, _ in telegram.calls] == [
        ("photo", CHAT_A),
        ("photo", CHAT_B),
        ("video", CHAT_A),
        ("video", CHAT_B),
    ]
    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"sent"}


# --- watch_home выключен ---


def test_watch_off_marks_events_and_sends_nothing() -> None:
    live = event("evt-live", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], active_events=[live])
    telegram = FakeTelegramSender()
    states = InMemoryStateStore({"watch_home": False})
    notifier, notification_store, _ = make_notifier(frigate, telegram, states=states)

    cycle(notifier)

    assert notification_store._receipts["evt-live"].decision == "watch_disabled"
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []
    assert notification_store._episodes == {}
    assert notification_store._deliveries == {}
    # активное событие запрашивалось и при выключенном watch (receipt не копится)
    assert frigate.in_progress_requests

    # После включения старое событие не уведомляется: receipt терминальный
    states._values["watch_home"] = True
    cycle(notifier)
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []


def test_watch_off_closes_open_episodes_and_cancels_pending() -> None:
    live = event("evt-live", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-live": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender(script=[TelegramUnavailableError("нет связи")] * 2)
    states = InMemoryStateStore({"watch_home": True})
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, states=states)

    cycle(notifier)  # эпизод 0 открыт, обе доставки сорвались — pending

    states._values["watch_home"] = False
    fake_clock.now = T0 + 10.0
    cycle(notifier)  # выключение: эпизод закрыт, доставки отменены

    ep0 = episode(notification_store, "evt-live", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "watch_disabled"
    # ended_at обязательно проставлен (время выключения) — без него следующий
    # эпизод не смог бы корректно стартовать «от конца предыдущего»
    assert ep0.ended_at == T0 + 10.0
    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"cancelled"}
    assert telegram.sent_photos == []

    # Повторное включение: активное событие ещё идёт, receipt queued не
    # терминальный — отслеживание возобновляется со следующим эпизодом (фото
    # уходит заново; отменённые доставки не воскрешаются).
    states._values["watch_home"] = True
    fake_clock.now = T0 + 30.0
    cycle(notifier)
    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"cancelled", "sent"}  # отмена фото эпизода 0 + новое фото эпизода 1
    ep1 = episode(notification_store, "evt-live", 1)
    assert ep1.status == "open"
    # C2: новый эпизод начинается «сейчас», не перекрывает предыдущий и не
    # тянется от старого start_time — лавины эпизодов/фото/видео нет.
    assert ep1.started_at == T0 + 30.0
    assert ep1.started_at >= (ep0.ended_at or 0.0)
    episodes = asyncio.run(notification_store.get_episodes("evt-live"))
    assert len(episodes) == 2
    # видео за эпизод 0 не планируется: он закрыт watch_disabled без доставок
    assert ("evt-live:0", "video", CHAT_A) not in notification_store._deliveries


def test_watch_off_mid_batch_cancels_remaining_deliveries() -> None:
    # watch_home выключили, пока шёл батч доставки: перепроверка внутри батча
    # отменяет оставшиеся pending-доставки, уже отправленные не откатываются.
    events = [
        event(f"evt-{index:02d}", start_time=T0 + 3.0 + index, end_time=T0 + 4.0 + index)
        for index in range(6)
    ]
    frigate = FakeFrigateEvents(
        events, {item.id: b"jpg" for item in events}, latest_frames={"living_room": b"fresh"}
    )
    telegram = FakeTelegramSender()
    # чтения watch: 1 — первый цикл (run_once), 2 — доставка первого цикла
    # (пустая), 3 — начало второго цикла, 4 — начало батча, 5 — перепроверка
    # после 5 доставок → false
    states = FlipStateStore(flip_after_reads=4)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, states=states)

    cycle(notifier)
    fake_clock.now = T0 + 20.0
    cycle(notifier)  # 6 событий обработаны; на перепроверке watch уже false

    assert len(telegram.sent_photos) == 5  # успели уйти до перепроверки
    statuses = [item.status for item in notification_store._deliveries.values()]
    assert statuses.count("sent") == 5
    assert statuses.count("cancelled") == 7  # 12 доставок минус отправленные

    # Новый цикл: watch_home=false — новых отправок нет
    fake_clock.now = T0 + 30.0
    cycle(notifier)
    assert len(telegram.sent_photos) == 5


# --- Дедупликация и рестарт ---


def test_repeated_cycles_do_not_duplicate_notifications() -> None:
    live = event("evt-live", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-live": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender()
    notifier, _, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)
    fake_clock.now = T0 + 3.0
    cycle(notifier)
    fake_clock.now = T0 + 5.0
    cycle(notifier)

    assert len(telegram.sent_photos) == 2  # по одному на chat_id, без повторов


def test_worker_restart_with_same_store_does_not_duplicate() -> None:
    live = event("evt-live", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-live": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender()
    notifier, notification_store, _ = make_notifier(frigate, telegram)

    cycle(notifier)
    assert len(telegram.sent_photos) == 2

    # «Рестарт»: новый экземпляр воркера с тем же хранилищем
    restarted, _, _ = make_notifier(
        frigate, telegram, store=notification_store, clock=FakeClock(T0 + 5.0)
    )
    cycle(restarted)
    assert len(telegram.sent_photos) == 2


# --- Классификация событий ---


def test_false_positive_marked_and_skipped() -> None:
    frigate = FakeFrigateEvents([], active_events=[event("evt-fp", false_positive=True)])
    telegram = FakeTelegramSender()
    notifier, notification_store, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    assert notification_store._receipts["evt-fp"].decision == "false_positive"
    assert notification_store._deliveries == {}
    assert telegram.sent_photos == []


def test_unsupported_camera_or_label_marked() -> None:
    # filter_results=False: «сервер» вернул события вне запрошенных фильтров.
    frigate = FakeFrigateEvents(
        [
            event("evt-cam", camera="kitchen", start_time=T0 + 3.0),
            event("evt-lbl", label="couch", start_time=T0 + 4.0),
        ],
        filter_results=False,
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)
    fake_clock.now = T0 + 10.0
    cycle(notifier)

    assert notification_store._receipts["evt-cam"].decision == "unsupported"
    assert notification_store._receipts["evt-lbl"].decision == "unsupported"
    assert notification_store._deliveries == {}
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []


def test_stale_event_marked_and_skipped() -> None:
    # Завершённое (end_time проставлен) событие старше max_event_age — stale.
    old = event("evt-old", start_time=T0 - 200.0, end_time=T0 - 140.0)  # возраст 200 с > 180 с
    frigate = FakeFrigateEvents([old], {"evt-old": b"jpg"})
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_event_age_seconds=180.0)
    notifier, notification_store, _ = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # курсор = T0
    # Курсор уже T0, после = T0-2: событие не попадёт в опрос. Инициализируем
    # курсор раньше, чтобы «старое» событие всё же пришло в выборку.
    notification_store._cursor = T0 - 300.0
    cycle(notifier)

    assert notification_store._receipts["evt-old"].decision == "stale"
    assert notification_store._episodes == {}
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []


# --- Активные события: объединение выборок ---


def test_active_event_and_new_event_processed_together() -> None:
    # Активное старое событие не блокирует обработку свежего завершённого
    # (и наоборот): активное уходит в первом цикле (выборка in_progress),
    # свежее завершённое — в следующем (регулярная выборка).
    live = event("evt-live", start_time=T0 - 200.0)
    fresh = event("evt-fresh", start_time=T0 + 5.0, end_time=T0 + 6.0)
    frigate = FakeFrigateEvents(
        [fresh],
        {"evt-live": b"live", "evt-fresh": b"fresh"},
        active_events=[live],
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # первый запуск: активное событие
    fake_clock.now = T0 + 10.0
    cycle(notifier)  # свежее завершённое из регулярной выборки

    assert notification_store._receipts["evt-live"].decision == "queued"
    assert notification_store._receipts["evt-fresh"].decision == "queued"
    images = sorted(image for _, image, _ in telegram.sent_photos)
    assert images == [b"fresh", b"fresh", b"live", b"live"]


def test_active_event_in_both_queries_notified_once() -> None:
    # Событие, попавшее и в регулярную выборку, и в выборку in_progress,
    # обрабатывается один раз — объединение по id.
    live = event("evt-both", start_time=T0 + 5.0)
    frigate = FakeFrigateEvents([live], {"evt-both": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # первый запуск (только активные)
    fake_clock.now = T0 + 8.0
    cycle(notifier)

    assert len(telegram.sent_photos) == 2  # по одному на chat_id, не по два

    # Трек завершился в пределах эпизода 0 (длительность 4 с < 5): эпизод
    # закрывается event_ended, дубля фото нет, видео нет.
    frigate.events = [replace(live, end_time=T0 + 9.0)]
    frigate.active_events.clear()
    fake_clock.now = T0 + 14.0
    cycle(notifier)
    assert len(telegram.sent_photos) == 2
    assert ("evt-both:0", "video", CHAT_A) not in notification_store._deliveries
    assert telegram.sent_videos == []


# --- Фото эпизодов: источники и fallback ---


def test_episode_photo_0_uses_event_snapshot() -> None:
    live = event("evt-a", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-a": b"snapshot"}, active_events=[live])
    telegram = FakeTelegramSender()
    notifier, _, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    assert frigate.snapshot_requests == ["evt-a"]
    assert frigate.latest_requests == []  # снимок есть — свежий кадр не нужен


def test_episode_photo_0_falls_back_to_latest_frame_without_snapshot() -> None:
    # У снимка события 404/нет — фото берётся из свежего кадра камеры.
    live = event("evt-nosnap", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], active_events=[live], latest_frames={"living_room": b"fresh"})
    telegram = FakeTelegramSender()
    notifier, _, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    assert frigate.snapshot_requests == ["evt-nosnap"]
    assert [(chat, image) for chat, image, _ in telegram.sent_photos] == [
        (CHAT_A, b"fresh"),
        (CHAT_B, b"fresh"),
    ]


def test_episode_photo_0_falls_back_to_latest_frame_on_snapshot_error() -> None:
    # Ошибка снимка = снимок недоступен: используется свежий кадр камеры.
    live = event("evt-err", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        active_events=[live],
        snapshot_error=FrigateUnavailableError("Frigate не отвечает"),
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender()
    notifier, _, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    assert [(chat, image) for chat, image, _ in telegram.sent_photos] == [
        (CHAT_A, b"fresh"),
        (CHAT_B, b"fresh"),
    ]


# --- Сбои Telegram ---


def test_temporary_telegram_error_retries_then_succeeds() -> None:
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(
        script=[TelegramUnavailableError("Telegram API вернул HTTP 429")] * 2
    )
    settings = notifier_settings(frigate_notify_max_attempts=5)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # обе доставки сорвались (script), retry через 5 с
    assert telegram.sent_photos == []
    photo = delivery(notification_store, "evt-1:0", "photo", CHAT_A)
    assert photo.status == "pending"
    assert photo.attempts == 1
    assert photo.last_error == "Telegram API вернул HTTP 429"
    assert photo.next_attempt_at == datetime.fromtimestamp(T0 + 5.0, tz=UTC)

    fake_clock.now = T0 + 6.0  # пауза вышла
    cycle(notifier)
    # Обе доставки дошли (script исчерпан после первого сбоя)
    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"sent"}
    assert sorted(chat_id for chat_id, _, _ in telegram.sent_photos) == [CHAT_A, CHAT_B]


def test_permanent_telegram_error_marks_failed_immediately() -> None:
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(
        script=[
            TelegramAPIError(
                "Telegram API отклонил запрос sendPhoto: chat not found", error_code=400
            )
        ]
    )
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)

    # Первый чат получил постоянную ошибку 4xx — failed без повторов
    # (attempts фиксирует фактическую попытку отправки); второй (сценарий
    # сбоев исчерпан) — доставлен нормально.
    photo = delivery(notification_store, "evt-1:0", "photo", CHAT_A)
    assert photo.status == "failed"
    assert photo.attempts == 1
    assert "chat not found" in (photo.last_error or "")
    assert [chat_id for chat_id, _, _ in telegram.sent_photos] == [CHAT_B]

    fake_clock.now = T0 + 100.0
    cycle(notifier)  # failed не повторяется
    assert [chat_id for chat_id, _, _ in telegram.sent_photos] == [CHAT_B]


def test_max_attempts_exhausted_marks_failed() -> None:
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(script=[TelegramUnavailableError("нет связи")] * 4)
    settings = notifier_settings(frigate_notify_max_attempts=2)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # сбой 1 → attempts=1 < 2, retry через 5 с
    fake_clock.now = T0 + 6.0
    cycle(notifier)  # сбой 2 → attempts=2 >= MAX_ATTEMPTS → failed

    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"failed"}
    assert {item.attempts for item in notification_store._deliveries.values()} == {2}
    assert telegram.sent_photos == []

    fake_clock.now = T0 + 200.0
    cycle(notifier)  # failed больше не пытается
    assert telegram.sent_photos == []


# --- Rate-limit Telegram (429 с retry_after) ---


def test_rate_limit_retry_after_extends_delay_and_keeps_attempts() -> None:
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(
        failures={
            CHAT_A: TelegramUnavailableError("Telegram API вернул HTTP 429", retry_after=120.0)
        }
    )
    settings = notifier_settings(frigate_notify_max_attempts=5)
    notifier, notification_store, _ = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)

    photo = delivery(notification_store, "evt-1:0", "photo", CHAT_A)
    assert photo.status == "pending"
    assert photo.attempts == 0  # 429 не расходует попытки
    # пауза — сколько просит Telegram, но не меньше обычного backoff (5 с)
    assert photo.next_attempt_at == datetime.fromtimestamp(T0 + 120.0, tz=UTC)
    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B]  # B доставлен


def test_rate_limit_does_not_exhaust_attempts() -> None:
    # Даже с max_attempts=1 доставка не становится failed из-за 429:
    # rate-limit — не сбой доставки, ждём и пробуем снова.
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(
        failures={CHAT_A: TelegramUnavailableError("429", retry_after=30.0)}
    )
    settings = notifier_settings(frigate_notify_max_attempts=1)
    notifier, notification_store, _ = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)

    photo = delivery(notification_store, "evt-1:0", "photo", CHAT_A)
    assert photo.status == "pending"
    assert photo.attempts == 0
    assert photo.next_attempt_at == datetime.fromtimestamp(T0 + 30.0, tz=UTC)  # max(5, 30)
    assert delivery(notification_store, "evt-1:0", "photo", CHAT_B).status == "sent"


def test_rate_limit_retry_after_capped_at_one_hour() -> None:
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(
        failures={
            CHAT_A: TelegramUnavailableError("Telegram API вернул HTTP 429", retry_after=99_999.0)
        }
    )
    notifier, notification_store, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    photo = delivery(notification_store, "evt-1:0", "photo", CHAT_A)
    assert photo.status == "pending"
    assert photo.next_attempt_at == datetime.fromtimestamp(T0 + 3600.0, tz=UTC)


def test_chat_failures_are_independent() -> None:
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(
        failures={CHAT_A: TelegramAPIError("Bad Request: chat not found", error_code=400)}
    )
    notifier, notification_store, _ = make_notifier(frigate, telegram)

    cycle(notifier)

    assert [chat_id for chat_id, _, _ in telegram.sent_photos] == [CHAT_B]
    by_chat = {item.chat_id: item.status for item in notification_store._deliveries.values()}
    assert by_chat == {CHAT_A: "failed", CHAT_B: "sent"}


# --- Клип записи: недоступность и ретраи ---


def test_clip_unavailable_retries_then_succeeds_when_clip_appears() -> None:
    # Сегменты записи ещё не сохранены (RecordingClipUnavailableError) —
    # ретрай с backoff; клип появился — доставка доходит.
    done = event("evt-slow", start_time=T0 + 5.0, end_time=T0 + 13.0)
    frigate = FakeFrigateEvents(
        [done],
        {"evt-slow": b"jpg"},
        clips={},  # записей ещё нет
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 20.0
    cycle(notifier)  # эпизод закрыт, видео запланировано на +12
    assert telegram.sent_photos  # фото ушло

    fake_clock.now = T0 + 40.0
    cycle(notifier)  # клип ещё не сохранён → retry attempts=1 через 5 с
    video = delivery(notification_store, "evt-slow:0", "video", CHAT_A)
    assert video.status == "pending"
    assert video.attempts == 1
    assert video.next_attempt_at == datetime.fromtimestamp(T0 + 45.0, tz=UTC)
    assert "записи" in (video.last_error or "")

    frigate.clips["living_room"] = b"mp4"  # сегменты сохранились
    fake_clock.now = T0 + 50.0
    cycle(notifier)
    assert [(chat, clip) for chat, clip, _ in telegram.sent_videos] == [
        (CHAT_A, b"mp4"),
        (CHAT_B, b"mp4"),
    ]
    statuses = {
        item.status for item in notification_store._deliveries.values() if item.kind == "video"
    }
    assert statuses == {"sent"}


def test_clip_unavailable_exhausts_attempts_marks_failed() -> None:
    # Клип так и не появился: после max_attempts видео помечается failed,
    # не зависая в pending и не молотя каждые 2 с.
    done = event("evt-gone", start_time=T0 + 5.0, end_time=T0 + 13.0)
    frigate = FakeFrigateEvents([done], {"evt-gone": b"jpg"})  # записей нет вообще
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_attempts=2)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)
    fake_clock.now = T0 + 20.0
    cycle(notifier)  # видео запланировано; фото доставлено

    fake_clock.now = T0 + 40.0
    cycle(notifier)  # попытка 1: RecordingClipUnavailableError → retry через 5
    fake_clock.now = T0 + 50.0
    cycle(notifier)  # попытка 2: attempts=2 >= 2 → failed

    statuses = {
        item.status for item in notification_store._deliveries.values() if item.kind == "video"
    }
    assert statuses == {"failed"}
    assert telegram.sent_videos == []

    fake_clock.now = T0 + 300.0
    cycle(notifier)  # failed больше не пытается
    assert telegram.sent_videos == []


def test_clip_frigate_error_does_not_block_other_deliveries() -> None:
    # Реальный сценарий с несколькими due-видео в одном батче: клип первого
    # эпизода срывается (Frigate недоступен), видео второго эпизода той же
    # камеры доставляется в том же цикле — сбой одного эпизода не блокирует
    # остальные доставки.
    done_a = event("evt-vid", start_time=T0 + 5.0, end_time=T0 + 13.0)
    done_b = event("evt-out", camera="outdoor", start_time=T0 + 6.0, end_time=T0 + 14.0)
    frigate = FakeFrigateEvents(
        [done_a, done_b],
        {"evt-vid": b"vid", "evt-out": b"out"},
        clips={"outdoor": b"mp4-out"},
        clip_errors={"living_room": FrigateUnavailableError("Frigate не отвечает")},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # первый запуск: инициализация курсора
    fake_clock.now = T0 + 20.0
    cycle(notifier)  # оба события закрыты: фото доставлены, видео запланированы
    assert len(telegram.sent_photos) == 4

    fake_clock.now = T0 + 40.0
    cycle(notifier)  # видео due: клип living_room срывается, outdoor — доставляется

    video_a = delivery(notification_store, "evt-vid:0", "video", CHAT_A)
    assert video_a.status == "pending"
    assert video_a.attempts == 1
    assert video_a.next_attempt_at == datetime.fromtimestamp(T0 + 45.0, tz=UTC)
    # видео второго события доставлено обоим чатам в том же цикле
    assert [(chat, clip) for chat, clip, _ in telegram.sent_videos] == [
        (CHAT_A, b"mp4-out"),
        (CHAT_B, b"mp4-out"),
    ]
    statuses = {
        item.status for item in notification_store._deliveries.values() if item.kind == "video"
    }
    assert statuses == {"pending", "sent"}
    # клип ошибочного эпизода запрашивался один раз на батч (ошибка кэшируется
    # по episode_id), клип доставленного — один раз на обоих получателей
    assert frigate.clip_requests.count(("living_room", T0 + 5.0, T0 + 13.0)) == 1
    assert frigate.clip_requests.count(("outdoor", T0 + 6.0, T0 + 14.0)) == 1


# --- Ошибки источника фото при доставке ---


def test_photo_source_error_retries_then_succeeds() -> None:
    # Свежий кадр недоступен (камера offline): фото-доставка уходит в ретрай
    # с attempts/next_attempt_at (не tight-loop, не вечный pending); после
    # появления кадра доставка доходит.
    live = event("evt-off", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        active_events=[live],
        latest_error=FrigateUnavailableError("камера не отдаёт кадр"),
    )
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_attempts=3)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # снимка нет, кадр недоступен → retry attempts=1 через 5 с
    photo = delivery(notification_store, "evt-off:0", "photo", CHAT_A)
    assert photo.status == "pending"
    assert photo.attempts == 1
    assert photo.next_attempt_at == datetime.fromtimestamp(T0 + 5.0, tz=UTC)
    assert telegram.sent_photos == []
    assert telegram.sent_messages == []  # текстового fallback больше нет
    # ошибка кадра кэшируется на батч: один запрос на обе доставки (чата)
    assert frigate.latest_requests == ["living_room"]

    frigate._latest_error = None
    frigate.latest_frames["living_room"] = b"frame"
    fake_clock.now = T0 + 6.0
    cycle(notifier)
    assert [(chat, image) for chat, image, _ in telegram.sent_photos] == [
        (CHAT_A, b"frame"),
        (CHAT_B, b"frame"),
    ]


def test_photo_source_error_exhausts_attempts_marks_failed() -> None:
    live = event("evt-off", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        active_events=[live],
        latest_error=FrigateUnavailableError("камера не отдаёт кадр"),
    )
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_attempts=2)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # попытка 1 → retry через 5 с
    fake_clock.now = T0 + 6.0
    cycle(notifier)  # попытка 2 → attempts=2 >= 2 → failed

    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"failed"}
    assert telegram.sent_photos == []
    assert telegram.sent_messages == []


# --- Сбои зависимостей ---


def test_frigate_unavailable_keeps_cursor_and_does_not_raise() -> None:
    frigate = FakeFrigateEvents([], events_error=FrigateUnavailableError("Frigate не отвечает"))
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)
    fake_clock.now = T0 + 10.0
    cycle(notifier)  # не должно упасть

    assert asyncio.run(notification_store.get_cursor()) == T0  # курсор не двигался
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []


def test_states_unavailable_skips_cycle_without_sends() -> None:
    frigate = FakeFrigateEvents([], active_events=[event("evt-1", start_time=T0 + 1.0)])
    telegram = FakeTelegramSender()
    states = InMemoryStateStore(
        {"watch_home": True}, failure=StatesUnavailableError("БД недоступна")
    )
    notifier, notification_store, _ = make_notifier(frigate, telegram, states=states)

    cycle(notifier)  # watch_home недоступен — цикл пропущен целиком
    assert asyncio.run(notification_store.get_cursor()) is None  # курсор даже не создан
    assert telegram.sent_photos == []
    assert frigate.after_requests == []


def test_store_unavailable_skips_cycle_without_sends() -> None:
    frigate = FakeFrigateEvents([], active_events=[event("evt-1", start_time=T0 + 1.0)])
    telegram = FakeTelegramSender()
    failing_store = InMemoryNotificationStore(
        failure=DatabaseNotConfiguredError("БД не настроена"),
        clock=lambda: datetime.fromtimestamp(T0, tz=UTC),
    )
    notifier, _, _ = make_notifier(frigate, telegram, store=failing_store)

    cycle(notifier)  # сбой БД на чтении курсора — цикл пропущен
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []


# --- Секреты в логах ---


def test_no_secrets_in_logs(caplog) -> None:
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-1": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(script=[TelegramUnavailableError("Telegram API вернул HTTP 429")])
    notifier, _, fake_clock = make_notifier(frigate, telegram)

    with caplog.at_level(logging.INFO):
        cycle(notifier)
        fake_clock.now = T0 + 10.0
        cycle(notifier)
        fake_clock.now = T0 + 20.0
        cycle(notifier)

    # Воркер не знает токен и не логирует URL Bot API: в сообщениях об ошибках
    # только chat_id и паузы (сам токен живёт в TelegramAPI — там свои тесты).
    assert "api.telegram.org" not in caplog.text
    assert "/bot" not in caplog.text
    assert "TOKEN" not in caplog.text
    # Циклы с временным сбоем завершились штатно, доставка в итоге дошла
    assert caplog.records  # что-то записано (логи живые), без падения цикла


# --- run_forever ---


def test_run_forever_stops_on_event_and_polls() -> None:
    frigate = FakeFrigateEvents([])
    telegram = FakeTelegramSender()
    notifier, _, _ = make_notifier(frigate, telegram)

    async def scenario() -> list[float]:
        stop_event = asyncio.Event()
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                stop_event.set()

        await notifier.run_forever(stop_event=stop_event, sleep=fake_sleep)
        return sleeps

    sleeps = asyncio.run(scenario())
    assert sleeps == [2.0, 2.0, 2.0]  # интервал из настроек по умолчанию


def test_run_forever_survives_unexpected_error() -> None:
    # m8: неожиданное исключение итерации логируется и не роняет процесс —
    # цикл продолжается после паузы poll_seconds (нет crash-loop).
    frigate = FakeFrigateEvents([])
    telegram = FakeTelegramSender()
    notifier, _, _ = make_notifier(frigate, telegram)
    runs = {"count": 0}
    original_run_once = notifier.run_once

    async def broken_run_once() -> None:
        runs["count"] += 1
        if runs["count"] == 1:
            raise ValueError("неожиданный сбой")
        await original_run_once()

    notifier.run_once = broken_run_once  # type: ignore[method-assign]

    async def scenario() -> list[float]:
        stop_event = asyncio.Event()
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                stop_event.set()

        await notifier.run_forever(stop_event=stop_event, sleep=fake_sleep)
        return sleeps

    sleeps = asyncio.run(scenario())
    assert len(sleeps) == 3  # паузы шли и после сбоя — процесс не упал
    assert runs["count"] >= 2


# --- B1: завершение событий с открытым эпизодом вне окна опроса ---


def test_completed_event_outside_poll_window_closed_via_get_event() -> None:
    # Два пересекающихся события (A старше, B новее); курсор ушёл на start_time
    # B. A завершается и выпадает из after-выборки — благодаря прямому запросу
    # get_event(A) эпизод A закрывается event_ended, видео A ставится в очередь
    # и доставляется; повторные циклы не создают дублей.
    a_live = event("evt-a", start_time=T0 + 1.0)
    b_live = event("evt-b", start_time=T0 + 30.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-a": b"jpg-a", "evt-b": b"jpg-b"},
        active_events=[a_live, b_live],
        clips={"living_room": b"clip"},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # оба события активны: эпизоды 0 открыты, фото доставлены
    assert len(telegram.sent_photos) == 4
    assert asyncio.run(notification_store.get_cursor()) == T0 + 30.0

    # A завершается, B остаётся активным; A (start T0+1) старше окна after
    frigate.events = [replace(a_live, end_time=T0 + 40.0)]
    frigate.active_events = [b_live]
    fake_clock.now = T0 + 42.0
    cycle(notifier)

    # A выпало из after-выборки, но добрано по id (B был в выборке — не зовётся)
    assert frigate.event_requests == ["evt-a"]
    ep_a = episode(notification_store, "evt-a", 0)
    assert ep_a.status == "closed"
    assert ep_a.end_reason == "event_ended"
    assert ep_a.ended_at == T0 + 40.0
    video = delivery(notification_store, "evt-a:0", "video", CHAT_A)
    assert video.status == "pending"
    assert video.next_attempt_at == datetime.fromtimestamp(T0 + 42.0 + 12.0, tz=UTC)
    # эпизод B не тронут, курсор не откатился
    assert episode(notification_store, "evt-b", 0).status == "open"
    assert asyncio.run(notification_store.get_cursor()) == T0 + 30.0

    # видео A доставляется после задержки
    fake_clock.now = T0 + 60.0
    cycle(notifier)
    assert [(chat, clip) for chat, clip, _ in telegram.sent_videos] == [
        (CHAT_A, b"clip"),
        (CHAT_B, b"clip"),
    ]
    assert frigate.clip_requests == [("living_room", T0 + 1.0, T0 + 40.0)]

    # повторные циклы без изменений: дублей нет, get_event больше не зовётся
    fake_clock.now = T0 + 70.0
    cycle(notifier)
    assert frigate.event_requests == ["evt-a"]
    assert len(telegram.sent_photos) == 4
    assert len(telegram.sent_videos) == 2


def test_disappeared_event_closes_open_episode_without_video() -> None:
    # Событие с открытым эпизодом исчезло из Frigate (404 — удалено/очищено
    # retention-ом): эпизод закрывается event_ended с ended_at=now, чтобы не
    # висеть вечно; видео не планируется.
    live = event("evt-gone", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-gone": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)
    assert episode(notification_store, "evt-gone", 0).status == "open"

    frigate.active_events = []  # событие исчезло из всех выборок и из get_event
    fake_clock.now = T0 + 10.0
    cycle(notifier)

    assert frigate.event_requests == ["evt-gone"]
    ep0 = episode(notification_store, "evt-gone", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "event_ended"
    assert ep0.ended_at == T0 + 10.0
    assert ("evt-gone:0", "video", CHAT_A) not in notification_store._deliveries


def test_get_event_error_keeps_episode_open_for_next_cycle() -> None:
    # Ошибка запроса события (Frigate недоступен) не закрывает эпизод и не
    # роняет цикл — попытка повторится в следующем цикле.
    live = event("evt-err", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-err": b"jpg"},
        active_events=[live],
        get_event_error=FrigateUnavailableError("Frigate не отвечает"),
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)

    frigate.active_events = []
    fake_clock.now = T0 + 10.0
    cycle(notifier)  # get_event сорвался — эпизод остаётся открытым

    assert frigate.event_requests == ["evt-err"]
    assert episode(notification_store, "evt-err", 0).status == "open"

    # Frigate ожил и отдал завершённое событие — эпизод закрывается штатно
    frigate._get_event_error = None
    frigate.events = [replace(live, end_time=T0 + 9.0)]
    fake_clock.now = T0 + 12.0
    cycle(notifier)
    ep0 = episode(notification_store, "evt-err", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "event_ended"
    assert ep0.ended_at == T0 + 9.0
    assert len(asyncio.run(notification_store.get_episodes("evt-err"))) == 1  # без дублей


# --- C2: правила старта следующего эпизода ---


def test_next_episode_after_close_continues_from_previous_end() -> None:
    # Рестарт/сбой между закрытием эпизода и созданием следующего: новый
    # эпизод активного события стартует от фактического конца предыдущего
    # (стыковка next.started_at == prev.ended_at), пока тот не устарел.
    live = event("evt-live", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [], {"evt-live": b"snap"}, active_events=[live], latest_frames={"living_room": b"fresh"}
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 открыт
    # «Рестарт» забыл создать следующий эпизод: ep0 закрыт вручную на границе
    asyncio.run(notification_store.close_episode("evt-live:0", T0 + 50.0, "max_duration"))

    fake_clock.now = T0 + 55.0
    cycle(notifier)

    ep0 = episode(notification_store, "evt-live", 0)
    ep1 = episode(notification_store, "evt-live", 1)
    assert ep1.started_at == ep0.ended_at == T0 + 50.0
    assert ep1.status == "open"


def test_active_event_after_long_gap_catches_up_without_backfill() -> None:
    # Воркер «спал» 5 минут при активном событии: backfill запрещён —
    # m4: просрочка больше одного интервала закрывает перезревший эпизод на
    # границе (видео не планируется: граница старше max_event_age), разрыв
    # пропускается и создаётся ОДИН догоняющий эпизод с started_at=now
    # (одно фото), без промежуточных эпизодов и без второго фото в цикле.
    live = event("evt-sleep", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-sleep": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 [T0+1, ...) открыт, фото (снимок) доставлено
    fake_clock.now = T0 + 300.0
    cycle(notifier)

    episodes = asyncio.run(notification_store.get_episodes("evt-sleep"))
    assert [(ep.episode_index, ep.started_at, ep.ended_at) for ep in episodes] == [
        (0, T0 + 1.0, T0 + 61.0),
        (1, T0 + 300.0, None),  # догоняющий эпизод от «сейчас», не T0+61/now-60
    ]
    # лавины фото нет: 2 (эпизод 0) + 2 (эпизод 1) — одно фото на догоняющий
    assert len(telegram.sent_photos) == 4
    # видео не планируется: граница эпизода 0 (T0+61) старше max_event_age
    video_ids = {key[0] for key in notification_store._deliveries if key[1] == "video"}
    assert video_ids == set()

    # Повторный цикл без большого сдвига времени: обычный континуитет —
    # догоняющий эпизод дозревает и закрывается на своей границе.
    fake_clock.now = T0 + 362.0
    cycle(notifier)
    episodes = asyncio.run(notification_store.get_episodes("evt-sleep"))
    assert [(ep.episode_index, ep.started_at, ep.ended_at) for ep in episodes] == [
        (0, T0 + 1.0, T0 + 61.0),
        (1, T0 + 300.0, T0 + 360.0),
        (2, T0 + 360.0, None),
    ]
    assert len(telegram.sent_photos) == 6


def test_active_event_overdue_by_one_interval_single_catchup_with_video() -> None:
    # m4, просрочка больше одного интервала, но граница свежая (не старше
    # max_event_age): старый эпизод закрывается на границе С видео, дальше
    # один догоняющий эпизод от «сейчас» — без промежуточных эпизодов.
    live = event("evt-odue", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-odue": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
        clips={"living_room": b"clip"},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 открыт, фото доставлено
    fake_clock.now = T0 + 130.0  # граница T0+61 свежая (< max_age=180)
    cycle(notifier)

    episodes = asyncio.run(notification_store.get_episodes("evt-odue"))
    assert [(ep.episode_index, ep.started_at, ep.ended_at, ep.end_reason) for ep in episodes] == [
        (0, T0 + 1.0, T0 + 61.0, "max_duration"),
        (1, T0 + 130.0, None, None),  # один догоняющий эпизод от «сейчас»
    ]
    # видео эпизода 0 запланировано (граница свежая), фото — 2 + 2
    assert ("evt-odue:0", "video", CHAT_A) in notification_store._deliveries
    assert len(telegram.sent_photos) == 4


def test_normal_splits_continue_by_time_without_zero_episodes() -> None:
    # m4, континуитет обычных сплитов: опоздание в пределах одного интервала
    # закрывает эпизод на границе и открывает следующий С ТАМ ЖЕ started_at
    # (граница), без «перезревания» нового эпизода в том же цикле и без
    # нулевых/мгновенных эпизодов.
    live = event("evt-cont", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-cont": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 [T0+1) открыт
    fake_clock.now = T0 + 62.0
    cycle(notifier)  # сплит 1: эп0 [T0+1, T0+61], эп1 от T0+61
    fake_clock.now = T0 + 124.0
    cycle(notifier)  # сплит 2: эп1 [T0+61, T0+121], эп2 от T0+121

    episodes = asyncio.run(notification_store.get_episodes("evt-cont"))
    assert [(ep.episode_index, ep.started_at, ep.ended_at) for ep in episodes] == [
        (0, T0 + 1.0, T0 + 61.0),
        (1, T0 + 61.0, T0 + 121.0),
        (2, T0 + 121.0, None),
    ]
    assert episode(notification_store, "evt-cont", 2).status == "open"
    # по 2 фото на каждый эпизод, без лишних
    assert len(telegram.sent_photos) == 6


def test_completed_giant_event_gets_single_recent_episode() -> None:
    # Завершённое событие 700 с (больше 10×event_max) между опросами: без
    # цепочки на всю длину — один эпизод за последнее окно event_max.
    done = event("evt-big", start_time=T0 + 5.0, end_time=T0 + 705.0)
    frigate = FakeFrigateEvents([done], {"evt-big": b"snap"}, clips={"living_room": b"clip"})
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_event_age_seconds=1000.0)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 710.0
    cycle(notifier)

    episodes = asyncio.run(notification_store.get_episodes("evt-big"))
    assert [(ep.episode_index, ep.started_at, ep.ended_at, ep.end_reason) for ep in episodes] == [
        (0, T0 + 645.0, T0 + 705.0, "event_ended")
    ]
    assert len(telegram.sent_photos) == 2  # один эпизод — одно фото на чат
    assert ("evt-big:0", "video", CHAT_A) in notification_store._deliveries


# --- m7: терминальное решение при открытом эпизоде ---


def test_false_positive_after_queued_closes_episodes_and_cancels() -> None:
    # Событие отслеживалось (receipt queued, эпизод открыт), затем Frigate
    # пометил его false_positive: receipt становится терминальным, эпизод
    # закрывается 'false_positive', pending-доставки отменяются, событие
    # больше не обрабатывается.
    live = event("evt-fp", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-fp": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(script=[TelegramUnavailableError("нет связи")] * 2)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 открыт, receipt queued, фото в ретрае
    assert notification_store._receipts["evt-fp"].decision == "queued"

    frigate.active_events = [replace(live, false_positive=True)]
    fake_clock.now = T0 + 10.0
    cycle(notifier)

    ep0 = episode(notification_store, "evt-fp", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "false_positive"
    assert ep0.ended_at == T0 + 10.0
    assert notification_store._receipts["evt-fp"].decision == "false_positive"
    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"cancelled"}
    assert telegram.sent_photos == []

    # терминальный receipt: новых эпизодов и доставок нет
    fake_clock.now = T0 + 20.0
    cycle(notifier)
    assert len(asyncio.run(notification_store.get_episodes("evt-fp"))) == 1
    assert telegram.sent_photos == []


def test_stale_completed_event_closes_open_episode_and_cancels() -> None:
    # Давно завершившееся событие с открытым эпизодом: end_time старше
    # max_event_age (M1: stale по времени окончания, не старта) — событие
    # покидает отслеживание атомарно: открытый эпизод закрывается
    # 'event_ended' с ended_at=now, pending-доставки ВСЕХ эпизодов
    # отменяются (видео закрытого эпизода 0 + фото открытого эпизода 1),
    # receipt — stale, новых эпизодов не появляется.
    live = event("evt-st", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-st": b"jpg"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender(script=[TelegramUnavailableError("нет связи")] * 6)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 открыт, фото в ретрае (pending)
    # Сплит на границе 60 с: эпизод 0 закрыт (видео запланировано, pending),
    # эпизод 1 открыт, его фото тоже в ретрае (pending).
    fake_clock.now = T0 + 62.0
    cycle(notifier)
    assert episode(notification_store, "evt-st", 0).status == "closed"
    assert episode(notification_store, "evt-st", 1).status == "open"
    assert delivery(notification_store, "evt-st:0", "video", CHAT_A).status == "pending"
    assert delivery(notification_store, "evt-st:1", "photo", CHAT_A).status == "pending"

    # Событие завершилось давно: end_time на 250 с раньше now (> max_age=180).
    frigate.events = [replace(live, end_time=T0 + 150.0)]
    frigate.active_events = []
    fake_clock.now = T0 + 400.0
    cycle(notifier)  # добор по id: завершено давно → stale → abandon

    ep1 = episode(notification_store, "evt-st", 1)
    assert ep1.status == "closed"
    assert ep1.end_reason == "event_ended"
    assert ep1.ended_at == T0 + 400.0
    assert notification_store._receipts["evt-st"].decision == "stale"
    # pending-доставки ВСЕХ эпизодов события отменены (M2): видео эпизода 0
    # и фото эпизода 1 не отправятся.
    assert delivery(notification_store, "evt-st:0", "video", CHAT_A).status == "cancelled"
    assert delivery(notification_store, "evt-st:1", "photo", CHAT_A).status == "cancelled"
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []
    # новых эпизодов и доставок не появляется
    episodes = asyncio.run(notification_store.get_episodes("evt-st"))
    assert len(episodes) == 2


def test_long_tracked_completed_event_not_stale_closes_on_end_time() -> None:
    # M1(а): отслеживаемое событие 200 с (дольше max_event_age=180) штатно
    # завершилось — НЕ stale (классификация по end_time, не по start_time):
    # эпизоды закрываются цепочкой на фактический end_time, хвостовое видео
    # запланировано, receipt остаётся queued.
    live = event("evt-200", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-200": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_event_age_seconds=180.0)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # эпизод 0 [T0+1) открыт, фото доставлено
    fake_clock.now = T0 + 62.0
    cycle(notifier)  # эп0 [T0+1, T0+61] закрыт, эп1 от T0+61
    fake_clock.now = T0 + 130.0
    cycle(notifier)  # эп1 [T0+61, T0+121] закрыт, эп2 от T0+121

    # Событие завершилось на T0+201 (длилось 200 с > max_age, но end_time
    # свежий, эпизоды есть): не stale — цепочка закрывает эп2 и хвост.
    frigate.events = [replace(live, end_time=T0 + 201.0)]
    frigate.active_events = []
    fake_clock.now = T0 + 205.0
    cycle(notifier)

    episodes = asyncio.run(notification_store.get_episodes("evt-200"))
    assert [(ep.episode_index, ep.started_at, ep.ended_at, ep.end_reason) for ep in episodes] == [
        (0, T0 + 1.0, T0 + 61.0, "max_duration"),
        (1, T0 + 61.0, T0 + 121.0, "max_duration"),
        (2, T0 + 121.0, T0 + 181.0, "max_duration"),
        (3, T0 + 181.0, T0 + 201.0, "event_ended"),
    ]
    # receipt остался queued (не stale), хвостовое видео запланировано
    assert notification_store._receipts["evt-200"].decision == "queued"
    for index in range(4):
        video = delivery(notification_store, f"evt-200:{index}", "video", CHAT_A)
        assert video.status == "pending"  # клипов нет — видео в ретраях


def test_untracked_completed_event_old_start_fresh_end_is_stale() -> None:
    # M1(в): неотслеживаемое давно начавшееся событие (эпизодов нет)
    # завершилось свежо — не догоняем: stale по start_time, эпизоды
    # не создаются.
    old = event("evt-untr", start_time=T0 - 200.0, end_time=T0 + 5.0)
    frigate = FakeFrigateEvents([old], {"evt-untr": b"jpg"})
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_event_age_seconds=180.0)
    notifier, notification_store, _ = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # курсор = T0; событие началось до курсора
    notification_store._cursor = T0 - 300.0  # «старое» событие приходит в выборку
    cycle(notifier)

    assert notification_store._receipts["evt-untr"].decision == "stale"
    assert notification_store._episodes == {}
    assert telegram.sent_photos == []
    assert telegram.sent_videos == []


def test_false_positive_cancels_pending_video_of_closed_episode() -> None:
    # M2(а): событие стало false_positive после того, как эпизод 0 уже
    # закрыт по max_duration с запланированным (pending) видео — хвостовое
    # видео отменяется вместе с эпизодами события и не отправляется.
    live = event("evt-fpv", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-fpv": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 открыт, фото доставлено
    fake_clock.now = T0 + 62.0
    cycle(notifier)  # эпизод 0 закрыт (видео pending), эпизод 1 открыт (фото)
    assert delivery(notification_store, "evt-fpv:0", "video", CHAT_A).status == "pending"

    frigate.active_events = [replace(live, false_positive=True)]
    fake_clock.now = T0 + 70.0
    cycle(notifier)

    ep1 = episode(notification_store, "evt-fpv", 1)
    assert ep1.status == "closed"
    assert ep1.end_reason == "false_positive"
    assert notification_store._receipts["evt-fpv"].decision == "false_positive"
    # видео уже закрытого эпизода 0 отменено и не отправляется
    assert delivery(notification_store, "evt-fpv:0", "video", CHAT_A).status == "cancelled"
    assert delivery(notification_store, "evt-fpv:0", "video", CHAT_B).status == "cancelled"
    assert telegram.sent_videos == []

    # после отмены клип не запрашивается и доставка не воскрешается
    fake_clock.now = T0 + 100.0
    cycle(notifier)
    assert telegram.sent_videos == []
    assert frigate.clip_requests == []


def test_disappeared_event_cancels_pending_photo() -> None:
    # M2(б): 404 при доборе события с открытым эпизодом и pending-фото —
    # эпизод закрывается, доставка отменяется и не отправляется.
    live = event("evt-gonep", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-gonep": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender(script=[TelegramUnavailableError("нет связи")] * 2)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # эпизод 0 открыт, фото в ретрае (pending)

    frigate.active_events = []  # событие исчезло (404 по id)
    fake_clock.now = T0 + 10.0
    cycle(notifier)

    ep0 = episode(notification_store, "evt-gonep", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "event_ended"
    assert ep0.ended_at == T0 + 10.0
    assert delivery(notification_store, "evt-gonep:0", "photo", CHAT_A).status == "cancelled"
    assert delivery(notification_store, "evt-gonep:0", "photo", CHAT_B).status == "cancelled"
    assert telegram.sent_photos == []

    fake_clock.now = T0 + 30.0  # отмена не воскрешается
    cycle(notifier)
    assert telegram.sent_photos == []


def test_unsupported_cancels_pending_of_all_episodes() -> None:
    # M2(д): unsupported (камера/лейбл вне настроек) отменяет pending-доставки
    # всех эпизодов события — включая уже закрытые.
    frigate = FakeFrigateEvents(
        [event("evt-uns", camera="kitchen", start_time=T0 + 3.0, end_time=T0 + 9.0)],
        filter_results=False,
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    # Имитируем ранее начатое отслеживание: эпизод 0 закрыт с pending-видео.
    now_dt = fake_clock.as_datetime()
    asyncio.run(
        notification_store.start_episode_with_photo(
            "evt-uns", 0, "kitchen", "person", T0 + 3.0, (CHAT_A,), now_dt
        )
    )
    asyncio.run(
        notification_store.finish_episode_with_media(
            "evt-uns:0",
            T0 + 9.0,
            "event_ended",
            video=True,
            video_next_attempt_at=now_dt,
            chat_ids=(CHAT_A,),
        )
    )
    assert delivery(notification_store, "evt-uns:0", "video", CHAT_A).status == "pending"

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 20.0
    cycle(notifier)  # событие в выборке: камера kitchen — unsupported → abandon

    assert notification_store._receipts["evt-uns"].decision == "unsupported"
    assert delivery(notification_store, "evt-uns:0", "video", CHAT_A).status == "cancelled"
    assert telegram.sent_videos == []


def test_terminal_receipt_with_open_episode_closes_and_stops_get_event() -> None:
    # m1: терминальный receipt при висящем открытом эпизоде (остаток после
    # сбоя) — цикл закрывает эпизод и отменяет pending, и добор get_event
    # по id больше не зацикливается на этом событии.
    live_x = event("evt-term", start_time=T0 + 1.0)
    live_y = event("evt-new", start_time=T0 + 5.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-term": b"jpg-x", "evt-new": b"jpg-y"},
        active_events=[live_x, live_y],
    )
    telegram = FakeTelegramSender(script=[TelegramUnavailableError("нет связи")] * 4)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # оба события активны: эпизоды 0 открыты, фото в ретрае
    assert asyncio.run(notification_store.get_cursor()) == T0 + 5.0
    # Имитируем остаток после сбоя: событие evt-term уже получило
    # терминальное решение, но его эпизод остался открытым.
    asyncio.run(
        notification_store.record_receipt("evt-term", "living_room", "person", T0 + 1.0, "stale")
    )

    # evt-term завершается и выпадает из окна опроса (курсор ушёл на T0+5);
    # get_event по id возвращает его — терминальная ветка закрывает эпизод.
    frigate.events = [replace(live_x, end_time=T0 + 9.0)]
    frigate.active_events = [live_y]
    fake_clock.now = T0 + 20.0
    cycle(notifier)
    assert frigate.event_requests == ["evt-term"]
    ep0 = episode(notification_store, "evt-term", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "event_ended"
    assert delivery(notification_store, "evt-term:0", "photo", CHAT_A).status == "cancelled"

    # Повторные циклы: открытых эпизодов evt-term нет — get_event не зовётся.
    fake_clock.now = T0 + 30.0
    cycle(notifier)
    fake_clock.now = T0 + 40.0
    cycle(notifier)
    assert frigate.event_requests == ["evt-term"]


def test_completed_event_after_watch_disabled_not_caught_up() -> None:
    # m2: событие завершилось, пока watch_home был выключен (последний эпизод
    # закрыт watch_disabled) — после включения новые фото/видео по этому
    # событию не догоняются.
    live = event("evt-wd", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-wd": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
    )
    telegram = FakeTelegramSender()
    states = InMemoryStateStore({"watch_home": True})
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, states=states)

    cycle(notifier)  # эпизод 0 открыт, фото доставлено
    states._values["watch_home"] = False
    fake_clock.now = T0 + 10.0
    cycle(notifier)  # выключение: эпизод 0 закрыт watch_disabled (ended_at)
    ep0 = episode(notification_store, "evt-wd", 0)
    assert ep0.status == "closed"
    assert ep0.end_reason == "watch_disabled"

    # Событие завершилось при выключенном watch; включаем watch обратно.
    frigate.events = [replace(live, end_time=T0 + 25.0)]
    frigate.active_events = []
    states._values["watch_home"] = True
    fake_clock.now = T0 + 40.0
    cycle(notifier)

    # Догоняющих эпизодов/фото/видео нет: единственный эпизод — закрытый
    # watch_disabled эпизод 0.
    episodes = asyncio.run(notification_store.get_episodes("evt-wd"))
    assert [(ep.episode_index, ep.end_reason) for ep in episodes] == [(0, "watch_disabled")]
    assert len(telegram.sent_photos) == 2  # только исходное фото эпизода 0
    assert ("evt-wd:1", "photo", CHAT_A) not in notification_store._deliveries
    assert ("evt-wd:0", "video", CHAT_A) not in notification_store._deliveries


def test_completed_giant_event_with_open_episode_gets_last_window() -> None:
    # m3: завершённое событие с открытым эпизодом и гигантским хвостом
    # (воркер долго не видел событие): как в ветке без эпизодов — разрыв
    # пропускается, обрабатывается только последнее окно event_max (новый
    # эпизод с обычным правилом видео), а не один эпизод произвольной длины.
    live = event("evt-bigopen", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-bigopen": b"snap"},
        active_events=[live],
        latest_frames={"living_room": b"fresh"},
        clips={"living_room": b"clip"},
    )
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_event_age_seconds=1000.0)
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)  # эпизод 0 [T0+1) открыт, фото доставлено

    # Воркер «спал»: событие завершилось на T0+705 (хвост 704 с > 10×60).
    frigate.events = [replace(live, end_time=T0 + 705.0)]
    frigate.active_events = []
    fake_clock.now = T0 + 710.0
    cycle(notifier)

    episodes = asyncio.run(notification_store.get_episodes("evt-bigopen"))
    assert [(ep.episode_index, ep.started_at, ep.ended_at, ep.end_reason) for ep in episodes] == [
        (0, T0 + 1.0, T0 + 1.0, "event_ended"),  # разрыв пропущен, без видео
        (1, T0 + 645.0, T0 + 705.0, "event_ended"),  # последнее окно 60 с
    ]
    # видео — только за последнее окно (обычное правило)
    video_ids = {key[0] for key in notification_store._deliveries if key[1] == "video"}
    assert video_ids == {"evt-bigopen:1"}
    assert len(telegram.sent_photos) == 4  # эпизод 0 + эпизод 1 (по 2 на чат)


def test_get_event_error_for_one_event_does_not_block_closing_second() -> None:
    # m5: ошибка get_event для одного из двух missing-событий не мешает
    # закрытию второго (первое падает, второе закрывается).
    live_a = event("evt-erra", start_time=T0 + 1.0)
    live_b = event("evt-errb", start_time=T0 + 2.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-erra": b"jpg-a", "evt-errb": b"jpg-b"},
        active_events=[live_a, live_b],
        get_event_errors={"evt-erra": FrigateUnavailableError("Frigate не отвечает")},
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # оба события активны: эпизоды 0 открыты

    frigate.active_events = []  # оба исчезли из выборок
    fake_clock.now = T0 + 10.0
    cycle(notifier)  # добор: evt-erra падает, evt-errb (404) закрывается

    assert frigate.event_requests == ["evt-erra", "evt-errb"]
    assert episode(notification_store, "evt-erra", 0).status == "open"
    ep_b = episode(notification_store, "evt-errb", 0)
    assert ep_b.status == "closed"
    assert ep_b.end_reason == "event_ended"


# --- M5: приоритет фото, кэш ошибок, актуальное время ретраев ---


def test_camera_unavailable_queried_once_per_batch_across_episodes() -> None:
    # Недоступная камера: кадр запрашивается один раз на батч даже при
    # нескольких событиях/эпизодах — ошибка кэшируется до конца батча.
    live_a = event("evt-ca", start_time=T0 + 1.0)
    live_b = event("evt-cb", start_time=T0 + 2.0)
    frigate = FakeFrigateEvents(
        [],
        active_events=[live_a, live_b],
        latest_error=FrigateUnavailableError("камера не отдаёт кадр"),
    )
    telegram = FakeTelegramSender()
    settings = notifier_settings(frigate_notify_max_attempts=5)
    notifier, notification_store, _ = make_notifier(frigate, telegram, settings=settings)

    cycle(notifier)

    # 4 фото-доставки (2 события × 2 чата) в ретрае, но кадр запрошен один раз
    assert frigate.latest_requests == ["living_room"]
    statuses = {item.status for item in notification_store._deliveries.values()}
    assert statuses == {"pending"}
    assert {item.attempts for item in notification_store._deliveries.values()} == {1}


def test_fresh_photo_delivered_before_older_video_retries() -> None:
    # Видео-ретрай назначен раньше свежего фото, но фото всегда идёт первым
    # в батче (сортировка due_deliveries: фото раньше видео).
    done = event("evt-order2", start_time=T0 + 5.0, end_time=T0 + 13.0)
    frigate = FakeFrigateEvents([done], {"evt-order2": b"snap"}, clips={})
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 20.0
    cycle(notifier)  # фото доставлено, видео запланировано
    fake_clock.now = T0 + 35.0
    cycle(notifier)  # клипа ещё нет → видео-ретрай (next_attempt T0+40)

    live = event("evt-new", start_time=T0 + 36.0)
    frigate.active_events.append(live)
    frigate.snapshots["evt-new"] = b"new-snap"
    fake_clock.now = T0 + 40.0
    cycle(notifier)

    # свежее фото доставлено раньше видео-ретрая (клип всё ещё отсутствует —
    # видео снова в ретрае, но уже после фото)
    assert [(kind, chat) for kind, chat, _ in telegram.calls] == [
        ("photo", CHAT_A),
        ("photo", CHAT_B),
        ("photo", CHAT_A),
        ("photo", CHAT_B),
    ]
    video = delivery(notification_store, "evt-order2:0", "video", CHAT_A)
    assert video.status == "pending"
    assert video.attempts == 2


def test_retry_scheduled_from_current_clock_in_long_batch() -> None:
    # next_attempt_at ретрая считается от актуального clock в момент
    # планирования, а не от начала цикла: батч мог «длиться» минуты.
    live = event("evt-clock", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents([], {"evt-clock": b"jpg"}, active_events=[live])
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    async def slow_failing_send_photo(chat_id, image, caption, **kwargs):
        fake_clock.now = T0 + 100.0  # отправка «длилась» до T0+100 и сорвалась
        raise TelegramUnavailableError("нет связи")

    telegram.send_photo = slow_failing_send_photo  # type: ignore[method-assign]
    cycle(notifier)

    photo = delivery(notification_store, "evt-clock:0", "photo", CHAT_A)
    # ретрай от T0+100 (+5 с backoff), не от начала цикла T0
    assert photo.next_attempt_at == datetime.fromtimestamp(T0 + 105.0, tz=UTC)


def test_video_downloads_limited_per_cycle() -> None:
    # 6 завершённых событий с видео: за цикл скачивается не больше 5 разных
    # эпизодов-видео, 6-й остаётся pending и доставляется следующим циклом.
    events = [
        event(f"evt-v{index}", start_time=T0 + 3.0 + index, end_time=T0 + 11.0 + index)
        for index in range(6)
    ]
    frigate = FakeFrigateEvents(
        events, {item.id: b"jpg" for item in events}, clips={"living_room": b"mp4"}
    )
    telegram = FakeTelegramSender()
    notifier, notification_store, fake_clock = make_notifier(frigate, telegram)

    cycle(notifier)  # инициализация курсора
    fake_clock.now = T0 + 30.0
    cycle(notifier)  # 6 эпизодов закрыты: фото доставлены, видео запланированы
    assert len(telegram.sent_photos) == 12

    fake_clock.now = T0 + 50.0
    cycle(notifier)  # видео due: 5 эпизодов скачивается, 6-й остаётся pending
    assert len(telegram.sent_videos) == 10
    pending = [
        item
        for item in notification_store._deliveries.values()
        if item.kind == "video" and item.status == "pending"
    ]
    assert len(pending) == 2
    assert {item.attempts for item in pending} == {0}  # даже попытки не было
    # 5 разных клипов — по одному на эпизод (кэш на получателей)
    assert len(frigate.clip_requests) == 5

    fake_clock.now = T0 + 52.0
    cycle(notifier)  # оставшийся эпизод доставляется
    assert len(telegram.sent_videos) == 12
    assert {
        item.status for item in notification_store._deliveries.values() if item.kind == "video"
    } == {"sent"}


# --- Журнал отладки (debug_logs) ---


def test_debug_logs_episode_start_split_close_and_delivery() -> None:
    import json

    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    live = event("evt-live", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {"evt-live": b"jpg"},
        active_events=[live],
        clips={"living_room": b"clip"},
    )
    telegram = FakeTelegramSender()
    notifier, _, _ = make_notifier(frigate, telegram, clock=fake_clock, debug_log=logger)

    cycle(notifier)
    entries = debug_entries(store)
    started = [e for e in entries if e.message == "Эпизод уведомления начат"]
    assert len(started) == 1
    assert started[0].level == "info"
    assert started[0].source == "frigate-notifier"
    assert started[0].details["episode_id"] == "evt-live:0"
    assert started[0].details["episode_index"] == 0
    assert started[0].details["event_id"] == "evt-live"
    assert started[0].details["camera"] == "living_room"
    assert started[0].details["label"] == "person"
    assert started[0].details["started_at"] == T0 + 1.0
    photo_sent = [
        e
        for e in entries
        if e.message == "Доставка медиа отправлена" and e.details["kind"] == "photo"
    ]
    assert len(photo_sent) == 2
    assert {e.details["recipient_index"] for e in photo_sent} == {0, 1}
    assert all(e.details["recipients_count"] == 2 for e in photo_sent)
    assert all(e.details["attempts"] == 1 for e in photo_sent)

    fake_clock.now = T0 + 61.0
    cycle(notifier)
    entries = debug_entries(store)
    closed = [e for e in entries if e.message == "Эпизод уведомления закрыт"]
    ep0_closed = [
        e
        for e in closed
        if e.details["episode_id"] == "evt-live:0" and e.details["end_reason"] == "max_duration"
    ]
    assert len(ep0_closed) == 1
    assert ep0_closed[0].details["duration_seconds"] == 60.0
    assert ep0_closed[0].details["video_planned"] is True
    split = [e for e in entries if e.message == "Эпизод уведомления разбит по границе"]
    assert len(split) == 1
    assert split[0].details["reason"] == "max_duration"
    assert split[0].details["previous_episode_id"] == "evt-live:0"
    started = [e for e in entries if e.message == "Эпизод уведомления начат"]
    assert len(started) == 2
    assert started[-1].details["episode_index"] == 1
    assert started[-1].details["previous_episode_id"] == "evt-live:0"

    for entry in entries:
        assert "chat_id" not in entry.details
        payload = json.dumps(entry.details, ensure_ascii=False)
        assert "111" not in payload
        assert "222" not in payload


def test_debug_logs_terminal_decisions() -> None:
    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    events = [
        event("fp", start_time=T0 + 1.0, false_positive=True),
        event("unsup", camera="garage", start_time=T0 + 2.0),
        event("stale", start_time=T0 + 3.0, end_time=T0 + 4.0),
    ]
    frigate = FakeFrigateEvents(events, filter_results=False)
    notifier, notification_store, _ = make_notifier(
        frigate, FakeTelegramSender(), clock=fake_clock, debug_log=logger
    )
    cycle(notifier)  # первый запуск: инициализация курсора T0, история не обрабатывается
    assert notification_store._receipts == {}
    fake_clock.now = T0 + 1000.0
    cycle(notifier)

    entries = debug_entries(store)
    decisions = {
        e.details["decision"]: e for e in entries if e.message == "Терминальное решение по событию"
    }
    assert set(decisions) == {"false_positive", "unsupported", "stale"}
    assert decisions["false_positive"].details["event_id"] == "fp"
    assert decisions["unsupported"].details["event_id"] == "unsup"
    assert decisions["unsupported"].details["label"] == "person"
    assert decisions["stale"].details["event_id"] == "stale"
    assert all(e.level == "info" for e in decisions.values())
    assert notification_store._receipts["fp"].decision == "false_positive"
    assert notification_store._receipts["unsup"].decision == "unsupported"
    assert notification_store._receipts["stale"].decision == "stale"


def test_debug_logs_watch_disabled_aggregated() -> None:
    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    events = [
        event("wd-1", start_time=T0 + 1.0),
        event("wd-2", start_time=T0 + 2.0),
    ]
    frigate = FakeFrigateEvents([], active_events=events)
    states = InMemoryStateStore({"watch_home": False})
    notifier, notification_store, _ = make_notifier(
        frigate,
        FakeTelegramSender(),
        states=states,
        clock=fake_clock,
        debug_log=logger,
    )
    cycle(notifier)
    entries = debug_entries(store)
    aggregated = [e for e in entries if e.message == "События пропущены при выключенном watch_home"]
    assert len(aggregated) == 1
    assert aggregated[0].details == {"decision": "watch_disabled", "count": 2}
    assert notification_store._receipts["wd-1"].decision == "watch_disabled"
    assert notification_store._receipts["wd-2"].decision == "watch_disabled"

    cycle(notifier)
    entries = debug_entries(store)
    assert (
        len([e for e in entries if e.message == "События пропущены при выключенном watch_home"])
        == 1
    )


def test_debug_logs_retries_fallbacks_and_failed_no_secrets() -> None:
    import json

    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    live = event("evt-1", start_time=T0 + 1.0)
    frigate = FakeFrigateEvents(
        [],
        {},
        active_events=[live],
        latest_frames={"living_room": b"jpg"},
    )
    telegram = FakeTelegramSender(
        script=[
            TelegramUnavailableError("HTTP 429", retry_after=42.0),
            TelegramAPIError("bad request", error_code=400),
        ]
    )
    notifier, _, _ = make_notifier(frigate, telegram, clock=fake_clock, debug_log=logger)
    cycle(notifier)
    entries = debug_entries(store)

    fallback = [e for e in entries if e.message == "Доставка медиа: fallback на свежий кадр камеры"]
    assert len(fallback) == 1
    assert fallback[0].level == "info"
    assert fallback[0].details["reason"] == "snapshot_missing"

    retry = [e for e in entries if e.message == "Повтор доставки медиа"]
    assert len(retry) == 1
    assert retry[0].level == "warning"
    assert retry[0].details["reason"] == "rate_limit"
    assert retry[0].details["retry_after"] == 42.0
    assert retry[0].details["attempt"] == 1
    assert retry[0].details["recipient_index"] == 0
    assert retry[0].details["recipients_count"] == 2
    assert retry[0].details["kind"] == "photo"
    assert "next_attempt_at" in retry[0].details

    failed = [e for e in entries if e.message == "Доставка медиа не удалась"]
    assert len(failed) == 1
    assert failed[0].level == "error"
    assert failed[0].details["reason"] == "telegram_rejected"
    assert failed[0].details["error_code"] == 400
    assert failed[0].details["recipient_index"] == 1

    for entry in entries:
        assert "chat_id" not in entry.details
        payload = json.dumps(entry.details, ensure_ascii=False)
        assert "111" not in payload
        assert "222" not in payload
        assert "api.telegram.org" not in payload
        assert "/bot" not in payload


def test_debug_logs_media_retry_exhausted_failed() -> None:
    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    frigate = FakeFrigateEvents(
        [],
        {},
        active_events=[event("evt-m", start_time=T0 + 1.0)],
        latest_error=FrigateUnavailableError("камера недоступна"),
    )
    notifier, _, _ = make_notifier(
        frigate,
        FakeTelegramSender(),
        clock=fake_clock,
        settings=notifier_settings(frigate_notify_max_attempts=1),
        debug_log=logger,
    )
    cycle(notifier)
    entries = debug_entries(store)
    failed = [e for e in entries if e.message == "Доставка медиа не удалась"]
    assert failed
    first = failed[0]
    assert first.level == "error"
    assert first.details["reason"] == "media_error"
    assert first.details["error_type"] == "FrigateUnavailableError"
    assert first.details["kind"] == "photo"
    assert first.details["attempts"] == 1
    assert "chat_id" not in first.details


def test_debug_logs_stage_errors_and_recovery() -> None:
    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    frigate = FakeFrigateEvents([], events_error=FrigateUnavailableError("Frigate недоступен"))
    notifier, _, _ = make_notifier(
        frigate, FakeTelegramSender(), clock=fake_clock, debug_log=logger
    )
    cycle(notifier)
    entries = debug_entries(store)
    errors = [e for e in entries if e.message == "Ошибка стадии воркера уведомлений"]
    assert len(errors) == 1
    assert errors[0].level == "warning"
    assert errors[0].details == {
        "stage": "frigate_events",
        "error_type": "FrigateUnavailableError",
    }
    assert "Frigate недоступен" not in str(errors[0].details)

    frigate._events_error = None
    cycle(notifier)
    entries = debug_entries(store)
    recovered = [e for e in entries if e.message == "Стадия воркера уведомлений восстановлена"]
    assert len(recovered) == 1
    assert recovered[0].level == "info"
    assert recovered[0].details == {"stage": "frigate_events"}

    # сбой хранилища на стадии курсора
    failing_clock = FakeClock()
    failing_store, failing_logger = debug_store_for(failing_clock)
    notification_store = InMemoryNotificationStore(
        failure=DatabaseNotConfiguredError("секрет БД"),
        clock=lambda: failing_clock.as_datetime(),
    )
    notifier2, _, _ = make_notifier(
        FakeFrigateEvents([]),
        FakeTelegramSender(),
        store=notification_store,
        clock=failing_clock,
        debug_log=failing_logger,
    )
    cycle(notifier2)
    entries2 = debug_entries(failing_store)
    db_error = [e for e in entries2 if e.message == "Ошибка стадии воркера уведомлений"]
    assert db_error
    cursor_error = next(e for e in db_error if e.details.get("stage") == "cursor")
    assert cursor_error.details == {
        "stage": "cursor",
        "error_type": "DatabaseNotConfiguredError",
    }
    assert any(e.details.get("stage") == "cleanup" for e in db_error)


def test_debug_logs_stage_error_type_change_not_hidden_by_dedup() -> None:
    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    frigate = FakeFrigateEvents([], events_error=FrigateUnavailableError("нет связи"))
    notifier, _, _ = make_notifier(
        frigate, FakeTelegramSender(), clock=fake_clock, debug_log=logger
    )
    cycle(notifier)
    frigate._events_error = FrigateResponseError("битый ответ")
    fake_clock.now += 1.0
    cycle(notifier)
    cycle(notifier)  # тот же тип/стадия — подавлено дедупликацией
    errors = [
        entry
        for entry in debug_entries(store)
        if entry.message == "Ошибка стадии воркера уведомлений"
        and entry.details.get("stage") == "frigate_events"
    ]
    assert [entry.details["error_type"] for entry in errors] == [
        "FrigateUnavailableError",
        "FrigateResponseError",
    ]


def test_debug_logs_watch_disabled_recovered_when_watch_home_true() -> None:
    fake_clock = FakeClock()
    store, logger = debug_store_for(fake_clock)
    notification_store = InMemoryNotificationStore(
        failure=DatabaseNotConfiguredError("секрет БД"),
        clock=lambda: fake_clock.as_datetime(),
    )
    states = InMemoryStateStore({"watch_home": False})
    notifier, _, _ = make_notifier(
        FakeFrigateEvents([]),
        FakeTelegramSender(),
        store=notification_store,
        states=states,
        clock=fake_clock,
        debug_log=logger,
    )
    cycle(notifier)
    entries = debug_entries(store)
    assert any(
        entry.message == "Ошибка стадии воркера уведомлений"
        and entry.details
        == {
            "stage": "watch_disabled",
            "error_type": "DatabaseNotConfiguredError",
        }
        for entry in entries
    )
    assert not any(
        entry.message == "Стадия воркера уведомлений восстановлена"
        and entry.details.get("stage") == "watch_disabled"
        for entry in entries
    )

    notification_store._failure = None
    asyncio.run(states.set_boolean("watch_home", True))
    fake_clock.now += 1.0
    cycle(notifier)
    recovered = [
        entry
        for entry in debug_entries(store)
        if entry.message == "Стадия воркера уведомлений восстановлена"
        and entry.details == {"stage": "watch_disabled"}
    ]
    assert len(recovered) == 1
    assert recovered[0].level == "info"
