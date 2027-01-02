"""Тесты воркера учёта яиц (fake Frigate/AI/clock, без сети и реальной БД)."""

from __future__ import annotations

import asyncio
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from ai_house.config import Settings
from ai_house.debug_log import DebugLogger, InMemoryDebugLogStore
from ai_house.egg_photos import EggPhotoStore
from ai_house.egg_tracker import (
    DEFAULT_EGG_VISION_PROMPT,
    EGG_RESPONSE_SUFFIX,
    EggTrackerWorker,
    EggVisionResponseError,
    EggVisionResult,
    build_egg_vision_question,
    classify_count,
    parse_egg_vision_result,
)
from ai_house.egg_vision_image import prepare_vision_jpeg
from ai_house.eggs import InMemoryEggStore
from ai_house.frigate import (
    CameraFrame,
    CameraUnavailableError,
    FrigateEvent,
    FrigateResponseError,
    FrigateUnavailableError,
)
from ai_house.image_crop import CropError
from ai_house.llm import AIUnavailableError


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "webchat_password": "test-password-123",
        "webchat_session_secret": "test-session-secret-0123456789abcdef0123",
        "egg_tracker_enabled": True,
        "cloud_vision_cameras": frozenset({"coop"}),
        "house_timezone": UTC,
        "egg_camera": "coop",
        "egg_zone": "nest",
        "egg_quiet_seconds": 120.0,
        "egg_retry_seconds": 300.0,
        "egg_min_confidence": 0.7,
        "egg_max_vision_calls_per_hour": 20,
        "egg_idle_count_hours": 6.0,
        "egg_night_recount_hour": 23,
        "egg_retention_days": 30,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _image(fmt: str = "JPEG", color: tuple[int, int, int] = (100, 80, 60)) -> bytes:
    image = Image.new("RGB", (32, 24), color)
    output = io.BytesIO()
    image.save(output, format=fmt)
    return output.getvalue()


def _frame(data: bytes, mime: str = "image/jpeg") -> CameraFrame:
    return CameraFrame(data=data, mime_type=mime)


def _reply(
    eggs: int,
    confidence: float = 0.9,
    *,
    hen_present: bool = False,
    occluded: bool = False,
    reason: str = "видно N яиц",
) -> str:
    return json.dumps(
        {
            "hen_present": hen_present,
            "occluded": occluded,
            "eggs": eggs,
            "confidence": confidence,
            "reason": reason,
        },
        ensure_ascii=False,
    )


class Clock:
    def __init__(self, now: datetime) -> None:
        self.dt = now

    def __call__(self) -> float:
        return self.dt.timestamp()

    def advance(self, seconds: float) -> None:
        self.dt = self.dt + timedelta(seconds=seconds)


class FakeAI:
    def __init__(self, replies: list[str | Exception] | None = None) -> None:
        self.replies: list[str | Exception] = list(replies or [])
        self.calls: list[tuple[bytes, str, str]] = []

    async def analyze_image(self, image: bytes, mime_type: str, question: str) -> str:
        self.calls.append((image, mime_type, question))
        if not self.replies:
            raise AssertionError("FakeAI: ответы закончились")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeFrigate:
    def __init__(self) -> None:
        self.active: list[FrigateEvent] = []
        self.completed: list[FrigateEvent] = []
        self.active_error: Exception | None = None
        self.completed_error: Exception | None = None
        self.snapshots: dict[str, CameraFrame | None] = {}
        self.snapshot_errors: dict[str, Exception] = {}
        self.latest_responses: list[CameraFrame | Exception] = []
        self.default_frame = _frame(_image("JPEG"))
        self.get_events_calls: list[dict[str, object]] = []
        self.snapshot_calls: list[str] = []
        self.latest_calls: list[str] = []

    async def get_events(
        self,
        *,
        after: float | None = None,
        cameras: list[str],
        labels: list[str],
        limit: int = 100,
        in_progress: bool = False,
    ) -> list[FrigateEvent]:
        self.get_events_calls.append(
            {
                "after": after,
                "cameras": list(cameras),
                "labels": list(labels),
                "limit": limit,
                "in_progress": in_progress,
            }
        )
        if in_progress:
            if self.active_error is not None:
                raise self.active_error
            return list(self.active)
        if self.completed_error is not None:
            raise self.completed_error
        assert after is not None
        return [event for event in self.completed if event.start_time > after]

    async def get_event_snapshot(self, event_id: str) -> CameraFrame | None:
        self.snapshot_calls.append(event_id)
        if event_id in self.snapshot_errors:
            raise self.snapshot_errors[event_id]
        return self.snapshots.get(event_id)

    async def get_latest_jpeg(self, camera: str) -> CameraFrame:
        self.latest_calls.append(camera)
        if self.latest_responses:
            response = self.latest_responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return self.default_frame


def _event(
    event_id: str,
    *,
    start: float,
    end: float | None,
    camera: str = "coop",
    label: str = "bird",
    zones: tuple[str, ...] = ("nest",),
    false_positive: bool = False,
) -> FrigateEvent:
    return FrigateEvent(
        id=event_id,
        camera=camera,
        label=label,
        start_time=start,
        end_time=end,
        zones=zones,
        false_positive=false_positive,
    )


def _make_env(tmp_path: Path, *, ai: bool = True, **setting_overrides: object):
    clock = Clock(datetime(2027, 1, 1, 10, 0, tzinfo=UTC))
    settings = _settings(egg_photo_dir=str(tmp_path / "eggs"), **setting_overrides)
    store = InMemoryEggStore(house_timezone=settings.house_timezone, clock=clock.dt)
    photos = EggPhotoStore(tmp_path / "eggs")
    photos.ensure_ready()
    frigate = FakeFrigate()
    fake_ai = FakeAI() if ai else None
    debug_store = InMemoryDebugLogStore()
    debug = DebugLogger(debug_store, "egg-tracker")
    worker = EggTrackerWorker(
        settings=settings,
        frigate=frigate,  # type: ignore[arg-type]
        store=store,
        photos=photos,
        ai=fake_ai,
        clock=clock,
        debug_log=debug,
    )
    return SimpleNamespace(
        clock=clock,
        settings=settings,
        store=store,
        photos=photos,
        frigate=frigate,
        ai=fake_ai,
        debug_store=debug_store,
        worker=worker,
    )


async def _bootstrap(env, eggs: int = 0, confidence: float = 0.9) -> None:
    assert env.ai is not None
    env.ai.replies.append(_reply(eggs, confidence))
    await env.worker.run_once()
    state = await env.store.get_state()
    assert state.initialized is True
    assert state.current_eggs == eggs


def _add_completed_nest_event(
    env, event_id: str = "evt-1", *, snapshot: bool = True
) -> FrigateEvent:
    now = env.clock.dt.timestamp()
    event = _event(event_id, start=now - 400, end=now - 130, zones=("nest",))
    env.frigate.completed.append(event)
    if snapshot:
        env.frigate.snapshots[event_id] = _frame(_image("JPEG", (50, 60, 70)))
    return event


def _visit_by_event(env, event_id: str):
    matches = [v for v in env.store._visits.values() if v.frigate_event_id == event_id]
    assert len(matches) == 1
    return matches[0]


# --- Чистые функции ---


def test_parse_egg_vision_result_valid_and_invalid() -> None:
    parsed = parse_egg_vision_result(_reply(3, 0.75, reason="три яйца"))
    assert parsed == EggVisionResult(
        hen_present=False, occluded=False, eggs=3, confidence=0.75, reason="три яйца"
    )
    assert parsed.to_dict()["eggs"] == 3
    assert parse_egg_vision_result(_reply(1000)).eggs == 1000
    multiline = parse_egg_vision_result(_reply(1, reason="строка 1\nстрока\t2"))
    assert multiline.reason == "строка 1\nстрока\t2"
    invalid = [
        "не json",
        "```json\n" + _reply(1) + "\n```",
        "[]",
        json.dumps({"hen_present": False, "occluded": False, "eggs": 1, "confidence": 0.9}),
        json.dumps(
            {
                "hen_present": False,
                "occluded": False,
                "eggs": 1,
                "confidence": 0.9,
                "reason": "x",
                "extra": 1,
            }
        ),
        '{"hen_present": 1, "occluded": false, "eggs": 1, "confidence": 0.9, "reason": "x"}',
        '{"hen_present": false, "occluded": "no", "eggs": 1, "confidence": 0.9, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": true, "confidence": 0.9, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": 1.5, "confidence": 0.9, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": -1, "confidence": 0.9, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": 1, "confidence": true, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": 1, "confidence": NaN, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": 1, "confidence": 1.1, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": 1, "confidence": -0.1, "reason": "x"}',
        '{"hen_present": false, "occluded": false, "eggs": 1, "confidence": 0.9, "reason": 1}',
        json.dumps(
            {
                "hen_present": False,
                "occluded": False,
                "eggs": 1,
                "confidence": 0.9,
                "reason": "x" * 501,
            }
        ),
        _reply(1001),
        _reply(1, reason="bad\x00null"),
        _reply(1, reason="bad\x01ctrl"),
        _reply(1, reason="bad\x7fdel"),
    ]
    for raw in invalid:
        with pytest.raises(EggVisionResponseError):
            parse_egg_vision_result(raw)
    with pytest.raises(EggVisionResponseError):
        parse_egg_vision_result(None)  # type: ignore[arg-type]


def test_prompt_override_and_suffix() -> None:
    question = build_egg_vision_question("")
    assert DEFAULT_EGG_VISION_PROMPT in question
    assert EGG_RESPONSE_SUFFIX in question
    assert "hen_present" in question and "occluded" in question and "eggs" in question
    custom = build_egg_vision_question("  Мой промпт  ")
    assert custom.startswith("Мой промпт\n\n")
    assert DEFAULT_EGG_VISION_PROMPT not in custom
    assert "таймстамп" in DEFAULT_EGG_VISION_PROMPT.lower()
    assert "2×2" in DEFAULT_EGG_VISION_PROMPT


def test_classify_count_rules() -> None:
    common = {
        "current_eggs": 4,
        "eggs": 4,
        "confidence": 0.9,
        "hen_present": False,
        "occluded": False,
        "min_confidence": 0.7,
    }
    assert classify_count(initialized=False, **{**common, "eggs": 9}) == "unchanged"
    assert classify_count(initialized=True, **common) == "unchanged"
    assert classify_count(initialized=True, **{**common, "eggs": 2}) == "collection"
    assert classify_count(initialized=True, **{**common, "eggs": 6}) == "needs_verification"
    assert classify_count(initialized=True, verification=True, **{**common, "eggs": 6}) == "lay"
    assert classify_count(initialized=True, **{**common, "confidence": 0.5}) == "pending"
    assert classify_count(initialized=True, **{**common, "hen_present": True}) == "ignored"
    assert classify_count(initialized=True, **{**common, "occluded": True}) == "ignored"
    # Рост при курице/перекрытии: достоверный рост → pending, равенство/меньше → ignored.
    assert (
        classify_count(initialized=True, **{**common, "hen_present": True, "eggs": 6}) == "pending"
    )
    assert classify_count(initialized=True, **{**common, "occluded": True, "eggs": 6}) == "pending"
    assert (
        classify_count(
            initialized=False, **{**common, "occluded": True, "eggs": 6, "current_eggs": 0}
        )
        == "pending"
    )
    assert (
        classify_count(initialized=True, **{**common, "hen_present": True, "eggs": 2}) == "ignored"
    )
    assert classify_count(initialized=True, **{**common, "occluded": True, "eggs": 2}) == "ignored"
    assert (
        classify_count(
            initialized=True, **{**common, "hen_present": True, "eggs": 6, "confidence": 0.5}
        )
        == "ignored"
    )


# --- Воркер ---


def test_worker_first_run_bootstrap_and_cursor_init(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=4)
        state = await env.store.get_state()
        assert state.current_eggs == 4
        assert state.laid_today == 0
        assert state.last_count_at == env.clock.dt
        assert state.event_cursor_start_at == env.clock.dt
        # Первый запуск: активные опрошены без after, завершённые не запрашивались.
        calls = env.frigate.get_events_calls
        assert len(calls) == 1
        assert calls[0]["in_progress"] is True
        assert calls[0]["after"] is None
        assert calls[0]["cameras"] == ["coop"]
        assert calls[0]["labels"] == ["bird"]
        assert env.ai is not None and len(env.ai.calls) == 1
        assert await env.store.list_lays() == []

    asyncio.run(scenario())


def test_worker_filters_events_records_visit_and_cursor(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        now = env.clock.dt.timestamp()
        events = [
            _event("evt-nest", start=now - 300, end=now - 130, zones=("nest",)),
            _event("evt-out", start=now - 280, end=now - 200, zones=("yard",)),
            _event(
                "evt-fp",
                start=now - 250,
                end=now - 210,
                zones=("nest",),
                false_positive=True,
            ),
            _event("evt-other-cam", start=now - 240, end=now - 220, camera="outdoor"),
            _event("evt-cat", start=now - 230, end=now - 220, label="cat"),
        ]
        env.frigate.completed.extend(events)
        env.frigate.snapshots["evt-nest"] = _frame(_image("JPEG", (1, 2, 3)))
        env.frigate.snapshots["evt-out"] = _frame(_image("JPEG", (9, 9, 9)))
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        # Завершённые запрошены с after=cursor-1s после инициализации курсора.
        completed_calls = [c for c in env.frigate.get_events_calls if c["in_progress"] is False]
        assert len(completed_calls) == 1
        assert completed_calls[0]["after"] == pytest.approx(
            datetime(2027, 1, 1, 10, 0, tzinfo=UTC).timestamp() - 1.0
        )
        assert completed_calls[0]["limit"] == 100
        # Курсор продвинут по максимальному start_time завершённых валидных
        # (coop/bird, не false_positive) событий.
        valid_completed = [
            event
            for event in events
            if not event.false_positive
            and event.camera == "coop"
            and event.label == "bird"
            and event.end_time is not None
        ]
        state = await env.store.get_state()
        assert state.event_cursor_start_at == datetime.fromtimestamp(
            max(event.start_time for event in valid_completed), tz=UTC
        )
        # Визит только для bird в nest (не false_positive, не другая камера/метка/зона).
        visits = list(env.store._visits.values())
        assert len(visits) == 1
        visit = visits[0]
        assert visit.frigate_event_id == "evt-nest"
        assert visit.camera == "coop"
        assert visit.photo_file is not None
        assert (env.photos.root / visit.photo_file).exists()
        assert not [v for v in visits if v.frigate_event_id == "evt-out"]
        # Подсчёт выполнен (dirty от визита, quiet прошёл): current 2 без изменений.
        assert env.ai is not None and len(env.ai.calls) == 2
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.dirty is False

    asyncio.run(scenario())


def test_worker_active_bird_shifts_quiet_and_blocks_count(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        start = env.clock.dt.timestamp() - 30
        env.frigate.active = [_event("evt-active", start=start, end=None, zones=("nest",))]
        await env.worker.run_once()
        state = await env.store.get_state()
        boundary = datetime.fromtimestamp(start + 120, tz=UTC)
        # Активное nest-событие блокирует до start_time + quiet, а не до now + quiet.
        assert state.next_count_at == boundary
        assert state.next_count_at == env.clock.dt + timedelta(seconds=90)
        assert env.ai is not None and len(env.ai.calls) == 1  # bootstrap only
        assert env.store._counts and len(env.store._counts) == 1
        assert env.store._visits == {}
        # Пока now < границы, повторный цикл не сдвигает таймер дальше start_time + quiet.
        env.clock.advance(50)
        await env.worker.run_once()
        state = await env.store.get_state()
        assert state.next_count_at == boundary
        assert len(env.ai.calls) == 1
        # После границы событие остаётся активным, но не блокирует и не сдвигает quiet.
        env.clock.advance(80)
        await env.worker.run_once()
        state = await env.store.get_state()
        assert state.next_count_at == boundary
        assert len(env.ai.calls) == 1
        # Без активных птиц и без новых визитов подсчёта нет (dirty=false, idle не наступил).
        env.frigate.active = []
        env.clock.advance(130)
        await env.worker.run_once()
        assert len(env.ai.calls) == 1

    asyncio.run(scenario())


def test_worker_active_bird_outside_nest_does_not_block_or_shift(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        before = (await env.store.get_state()).next_count_at
        env.clock.advance(600)
        now = env.clock.dt.timestamp()
        active_outside = _event("evt-yard", start=now - 10, end=None, zones=("yard",))
        env.frigate.active = [active_outside]
        await env.worker.run_once()
        state = await env.store.get_state()
        assert state.next_count_at == before
        assert env.ai is not None and len(env.ai.calls) == 1
        assert env.store._visits == {}
        # Вне nest событие не блокирует подсчёт: due-визит в nest подсчитывается,
        # хотя птица в yard всё ещё активна.
        _add_completed_nest_event(env, "evt-nest")
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        assert len(env.ai.calls) == 2
        assert len(env.store._visits) == 1
        state = await env.store.get_state()
        assert state.dirty is False

    asyncio.run(scenario())


def test_worker_completed_event_outside_nest_no_quiet_cursor_advances(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        before = (await env.store.get_state()).next_count_at
        env.clock.advance(600)
        now = env.clock.dt.timestamp()
        start = now - 300
        event = _event("evt-outside", start=start, end=now - 10, zones=("yard",))
        env.frigate.completed.append(event)
        await env.worker.run_once()
        state = await env.store.get_state()
        assert state.next_count_at == before
        assert state.event_cursor_start_at == datetime.fromtimestamp(start, tz=UTC)
        assert env.store._visits == {}
        assert env.ai is not None and len(env.ai.calls) == 1
        assert state.dirty is False

    asyncio.run(scenario())


def test_worker_active_nest_event_after_boundary_allows_due_count(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        now = env.clock.dt.timestamp()
        active_old = _event("evt-active-old", start=now - 300, end=None, zones=("nest",))
        env.frigate.active = [active_old]
        completed = _event("evt-nest-done", start=now - 200, end=now - 130, zones=("nest",))
        env.frigate.completed.append(completed)
        env.frigate.snapshots["evt-nest-done"] = _frame(_image("JPEG", (4, 5, 6)))
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        # Старое активное nest-событие за границей quiet не блокирует due-подсчёт.
        assert env.ai is not None and len(env.ai.calls) == 2
        assert len(env.store._visits) == 1
        state = await env.store.get_state()
        assert state.dirty is False
        assert state.current_eggs == 2

    asyncio.run(scenario())


def test_worker_completed_event_waits_for_quiet(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        now = env.clock.dt.timestamp()
        event = _event("evt-nest", start=now - 100, end=now - 60, zones=("nest",))
        env.frigate.completed.append(event)
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        # end_time + quiet (now + 60) ещё не наступил → подсчёта нет.
        state = await env.store.get_state()
        assert state.next_count_at == datetime.fromtimestamp(event.end_time + 120, tz=UTC)
        assert state.dirty is True
        assert len(env.ai.calls) == 1
        env.clock.advance(61)
        await env.worker.run_once()
        # quiet прошёл: подсчёт выполнен; повторный опрос события не создаёт дубль визита.
        assert len(env.ai.calls) == 2
        assert len(env.store._visits) == 1
        state = await env.store.get_state()
        assert state.dirty is False

    asyncio.run(scenario())


def test_worker_poll_failure_skips_counting(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        env.frigate.active_error = FrigateUnavailableError("Frigate не отвечает")
        await env.worker.run_once()
        assert len(env.ai.calls) == 1
        state = await env.store.get_state()
        assert state.event_cursor_start_at == datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
        assert state.dirty is False
        assert env.frigate.latest_calls == ["coop"]  # только bootstrap
        # Ошибка опроса завершённых событий тоже пропускает цикл.
        env.frigate.active_error = None
        env.frigate.completed_error = FrigateUnavailableError("сбой")
        env.frigate.active = [_event("evt-active", start=env.clock.dt.timestamp() - 10, end=None)]
        await env.worker.run_once()
        assert len(env.ai.calls) == 1
        state = await env.store.get_state()
        # Активное событие не обработано из-за сбоя: next_count_at остался от bootstrap.
        assert state.next_count_at == datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    asyncio.run(scenario())


def test_worker_snapshot_404_retried_later(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        event = _add_completed_nest_event(env, "evt-late-photo", snapshot=False)
        env.frigate.snapshots["evt-late-photo"] = None
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        visit = _visit_by_event(env, event.id)
        assert visit.photo_file is None
        assert visit.photo_attempts == 1
        assert env.frigate.snapshot_calls == ["evt-late-photo"]
        # До backoff повторно не запрашиваем.
        await env.worker.run_once()
        assert env.frigate.snapshot_calls == ["evt-late-photo"]
        # После backoff снимок появился — докачиваем для старого визита.
        env.clock.advance(61)
        env.frigate.snapshots["evt-late-photo"] = _frame(_image("JPEG", (5, 6, 7)))
        await env.worker.run_once()
        visit = _visit_by_event(env, event.id)
        assert visit.photo_file is not None
        assert visit.photo_file.startswith("visit_")
        assert (env.photos.root / visit.photo_file).exists()
        assert env.frigate.snapshot_calls == ["evt-late-photo", "evt-late-photo"]

    asyncio.run(scenario())


def test_worker_webp_latest_normalized_to_jpeg(tmp_path) -> None:
    env = _make_env(tmp_path)
    env.frigate.latest_responses = [_frame(_image("WEBP"), "image/webp")]
    env.ai.replies.append(_reply(0))

    async def scenario() -> None:
        await env.worker.run_once()
        assert len(env.ai.calls) == 1
        image, mime_type, question = env.ai.calls[0]
        assert mime_type == "image/jpeg"
        assert image[:2] == b"\xff\xd8"
        assert EGG_RESPONSE_SUFFIX in question
        count = next(iter(env.store._counts.values()))
        assert count.status == "accepted"
        assert count.photo_file == f"count_{count.id}.jpg"
        saved = env.photos.read(count.photo_file)
        assert saved is not None and saved[:2] == b"\xff\xd8"

    asyncio.run(scenario())


def test_worker_vision_gets_nest_crop_and_resize_while_photo_is_full_frame(tmp_path) -> None:
    env = _make_env(tmp_path, egg_vision_max_side=128)
    image = Image.new("RGB", (1280, 720), (200, 20, 20))
    image.paste((20, 180, 20), (600, 200, 900, 600))
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=95)
    full_frame = output.getvalue()
    env.frigate.latest_responses = [_frame(full_frame)]
    env.ai.replies.append(_reply(0))

    async def scenario() -> None:
        await env.worker.run_once()
        assert len(env.ai.calls) == 1
        vision_image = env.ai.calls[0][0]
        assert vision_image[:2] == b"\xff\xd8"
        with Image.open(io.BytesIO(vision_image)) as cropped:
            assert cropped.format == "JPEG"
            # Кроп 0.41..0.82 x 0.21..0.93 кадра 1280x720 → 526x519, ресайз до 128x126.
            assert cropped.size == (128, 126)
            r, g, b = cropped.convert("RGB").getpixel((64, 63))
            assert g > 140 and r < 80 and b < 80
        count = next(iter(env.store._counts.values()))
        assert count.status == "accepted"
        assert count.photo_file == f"count_{count.id}.jpg"
        saved = env.photos.read(count.photo_file)
        assert saved == full_frame
        with Image.open(io.BytesIO(saved)) as full:
            assert full.size == (1280, 720)

    asyncio.run(scenario())


def test_worker_vision_empty_crop_sends_full_frame_resized(tmp_path) -> None:
    env = _make_env(tmp_path, egg_vision_crop=None, egg_vision_max_side=128)
    full_frame = _image_bytes_large()
    env.frigate.latest_responses = [_frame(full_frame)]
    env.ai.replies.append(_reply(0))

    async def scenario() -> None:
        await env.worker.run_once()
        assert len(env.ai.calls) == 1
        with Image.open(io.BytesIO(env.ai.calls[0][0])) as vision_image:
            assert vision_image.size == (128, 72)
        count = next(iter(env.store._counts.values()))
        assert count.photo_file is not None
        assert env.photos.read(count.photo_file) == full_frame

    asyncio.run(scenario())


def _image_bytes_large() -> bytes:
    image = Image.new("RGB", (1280, 720), (60, 90, 120))
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=95)
    return output.getvalue()


def test_worker_vision_prepare_error_fails_attempt_without_ai_call(tmp_path) -> None:
    # Невалидный кроп (x1 > x2) защищает helper даже при обходе валидации Settings.
    env = _make_env(tmp_path, egg_vision_crop=(0.6, 0.2, 0.4, 0.8))

    async def scenario() -> None:
        env.ai.replies.append(_reply(0))
        await env.worker.run_once()
        assert env.ai.calls == []
        count = next(iter(env.store._counts.values()))
        assert count.status == "ignored"
        assert count.outcome == "unknown"
        assert count.photo_file is None
        assert count.error and "некорректный кадр" in count.error
        state = await env.store.get_state()
        assert state.initialized is False
        assert state.current_eggs == 0
        assert state.dirty is True
        assert state.next_count_at == env.clock.dt + timedelta(seconds=300)
        assert list(env.photos.root.iterdir()) == []

    asyncio.run(scenario())


def test_worker_verification_vision_prepare_error_fails_second_attempt(
    tmp_path, monkeypatch
) -> None:
    env = _make_env(tmp_path)
    calls = {"n": 0}
    real_prepare = prepare_vision_jpeg

    def flaky_prepare(image_bytes, crop, *, max_side):
        calls["n"] += 1
        if calls["n"] == 3:  # bootstrap (1), первая проверка роста (2), вторая проверка (3)
            raise CropError("битый кадр")
        return real_prepare(image_bytes, crop, max_side=max_side)

    monkeypatch.setattr("ai_house.egg_tracker.prepare_vision_jpeg", flaky_prepare)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-verify-prepare-error")
        env.ai.replies.append(_reply(4, 0.9))
        await env.worker.run_once()
        # bootstrap + первая проверка роста; вторая не дошла до AI из-за ошибки подготовки.
        assert len(env.ai.calls) == 2
        counts = sorted(env.store._counts.values(), key=lambda c: c.counted_at)
        first, second = counts[1], counts[2]
        assert first.status == "ignored"
        assert first.verification_of is None
        assert second.status == "ignored"
        assert second.outcome == "unknown"
        assert second.verification_of == first.id
        assert second.photo_file is None
        assert second.error and "некорректный кадр" in second.error
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.pending_count_id is None

    asyncio.run(scenario())


def test_worker_hen_occluded_ignored_with_backoff(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-hen")
        # Без роста (eggs <= current) курица/перекрытие → ignored.
        env.ai.replies.append(_reply(2, 0.95, hen_present=True))
        await env.worker.run_once()
        first = list(env.store._counts.values())[-1]
        assert first.status == "ignored"
        assert first.outcome == "unknown"
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.laid_today == 0
        assert state.dirty is True
        assert state.next_count_at == env.clock.dt + timedelta(seconds=300)
        assert state.pending_count_id is None
        # Backoff: до next_count_at повторного вызова нет.
        await env.worker.run_once()
        assert len(env.ai.calls) == 2  # bootstrap + первый подсчёт
        # После backoff — occluded с уменьшением также ignored, dirty сохраняется.
        env.clock.advance(301)
        env.ai.replies.append(_reply(1, 0.95, occluded=True))
        await env.worker.run_once()
        second = list(env.store._counts.values())[-1]
        assert second.id != first.id
        assert second.status == "ignored"
        assert second.occluded is True
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.dirty is True
        assert len(env.ai.calls) == 3

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("hen_present", "occluded"),
    [(True, False), (False, True)],
)
def test_worker_hen_occluded_growth_creates_pending(
    tmp_path, hen_present: bool, occluded: bool
) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        event = _add_completed_nest_event(env, "evt-occl-growth")
        env.ai.replies.append(
            _reply(5, 0.9, hen_present=hen_present, occluded=occluded, reason="не видно")
        )
        await env.worker.run_once()
        # Один vision-вызов (без второй проверки) и pending на рост.
        assert env.ai is not None and len(env.ai.calls) == 2
        pending = await env.store.get_pending()
        assert pending is not None
        assert pending.status == "pending"
        assert pending.hen_present is hen_present
        assert pending.occluded is occluded
        assert pending.eggs == 5
        assert pending.current_before == 2
        assert pending.delta == 3
        assert pending.photo_file is not None
        assert (env.photos.root / pending.photo_file).exists()
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.laid_today == 0
        assert state.pending_count_id == pending.id
        assert state.dirty is False
        assert await env.store.list_lays() == []
        entries = await env.debug_store.list(limit=50)
        assert any(
            e.source == "egg-tracker"
            and e.level == "warning"
            and e.message == "Рост при курице/перекрытии требует ручной проверки"
            for e in entries
        )
        _visit_by_event(env, event.id)
        # Подтверждение pending: lay ровно один раз, дельта применяется один раз.
        resolved = await env.store.resolve_pending(
            pending.id,
            accept=True,
            now=env.clock.dt + timedelta(seconds=5),
            retry_seconds=env.settings.egg_retry_seconds,
        )
        assert resolved.resolution == "accepted"
        state = await env.store.get_state()
        assert state.current_eggs == 5
        assert state.laid_today == 3
        assert state.pending_count_id is None
        lays = await env.store.list_lays()
        assert len(lays) == 1
        assert lays[0].count_id == pending.id
        assert lays[0].delta == 3
        assert lays[0].eggs_after == 5
        visit = _visit_by_event(env, event.id)
        assert lays[0].visit_id == visit.id
        assert lays[0].photo_file == visit.photo_file
        repeated = await env.store.resolve_pending(
            pending.id,
            accept=True,
            now=env.clock.dt + timedelta(seconds=6),
            retry_seconds=env.settings.egg_retry_seconds,
        )
        assert repeated.resolution == "already_resolved"
        assert len(await env.store.list_lays()) == 1
        state = await env.store.get_state()
        assert state.current_eggs == 5
        assert state.laid_today == 3

    asyncio.run(scenario())


@pytest.mark.parametrize("eggs", [2, 1])
@pytest.mark.parametrize(
    ("hen_present", "occluded"),
    [(True, False), (False, True)],
)
def test_worker_hen_occluded_not_growing_ignored(
    tmp_path, hen_present: bool, occluded: bool, eggs: int
) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-occl-no-growth")
        env.ai.replies.append(_reply(eggs, 0.9, hen_present=hen_present, occluded=occluded))
        await env.worker.run_once()
        await env.worker.run_once()  # no-op: второй цикл без нового события
        assert env.ai is not None and len(env.ai.calls) == 2
        last = list(env.store._counts.values())[-1]
        assert last.status == "ignored"
        assert last.outcome == "unknown"
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.laid_today == 0
        assert state.pending_count_id is None
        assert await env.store.get_pending() is None
        assert state.dirty is True

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("hen_present", "occluded"),
    [(True, False), (False, True)],
)
def test_worker_hen_occluded_low_confidence_ignored(
    tmp_path, hen_present: bool, occluded: bool
) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-occl-lowconf")
        env.ai.replies.append(_reply(5, 0.5, hen_present=hen_present, occluded=occluded))
        await env.worker.run_once()
        assert env.ai is not None and len(env.ai.calls) == 2
        last = list(env.store._counts.values())[-1]
        assert last.status == "ignored"
        assert await env.store.get_pending() is None
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.pending_count_id is None
        assert state.dirty is True
        assert state.next_count_at == env.clock.dt + timedelta(seconds=300)

    asyncio.run(scenario())


def test_worker_bootstrap_occluded_growth_pending_accept_baseline(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        env.ai.replies.append(_reply(4, 0.9, occluded=True))
        await env.worker.run_once()
        pending = await env.store.get_pending()
        assert pending is not None
        assert pending.status == "pending"
        assert pending.current_before == 0
        assert pending.eggs == 4
        assert pending.delta == 4
        state = await env.store.get_state()
        assert state.initialized is False
        assert state.current_eggs == 0
        assert state.pending_count_id == pending.id
        resolved = await env.store.resolve_pending(
            pending.id,
            accept=True,
            now=env.clock.dt + timedelta(seconds=5),
            retry_seconds=env.settings.egg_retry_seconds,
        )
        assert resolved.resolution == "accepted"
        state = await env.store.get_state()
        assert state.initialized is True
        assert state.current_eggs == 4
        assert state.laid_today == 0
        assert state.pending_count_id is None
        assert await env.store.list_lays() == []
        assert env.store._collections == {}

    asyncio.run(scenario())


def test_worker_frame_ai_and_json_errors_ignored_with_backoff(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-errors")
        # Ошибка кадра.
        env.frigate.latest_responses.append(FrigateUnavailableError("нет кадра"))
        await env.worker.run_once()
        last = list(env.store._counts.values())[-1]
        assert last.status == "ignored"
        assert last.outcome == "unknown"
        assert last.error and "кадр недоступен" in last.error
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.dirty is True
        assert state.next_count_at == env.clock.dt + timedelta(seconds=300)
        # Ошибка AI.
        env.clock.advance(301)
        env.ai.replies.append(AIUnavailableError("LLM недоступна"))
        await env.worker.run_once()
        last = list(env.store._counts.values())[-1]
        assert last.status == "ignored"
        assert last.error and "ошибка AI" in last.error
        assert (await env.store.get_state()).current_eggs == 2
        # Невалидный JSON / markdown.
        env.clock.advance(301)
        env.ai.replies.append("```json\n" + _reply(5) + "\n```")
        await env.worker.run_once()
        last = list(env.store._counts.values())[-1]
        assert last.status == "ignored"
        assert last.error and "невалидный ответ vision" in last.error
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.dirty is True
        # Все три попытки (плюс bootstrap) учтены в бюджете попыток.
        assert len(env.store._counts) == 4
        assert len(env.ai.calls) == 3  # bootstrap + две попытки с AI (кадр не дошёл до AI)

    asyncio.run(scenario())


def test_worker_low_confidence_pending_blocks_and_manual_collect_invalidates(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-pending")
        env.ai.replies.append(_reply(4, 0.5, reason="сомнительно"))
        await env.worker.run_once()
        state = await env.store.get_state()
        pending = await env.store.get_pending()
        assert pending is not None
        assert state.pending_count_id == pending.id
        assert state.current_eggs == 2
        assert state.laid_today == 0
        assert state.dirty is False
        assert pending.eggs == 4
        assert pending.delta == 2
        assert pending.photo_file is not None
        assert (env.photos.root / pending.photo_file).exists()
        assert len(env.ai.calls) == 2
        # Пока pending не решён, новые визиты пишутся (dirty), но vision не вызывается.
        env.clock.advance(301)
        _add_completed_nest_event(env, "evt-while-pending")
        await env.worker.run_once()
        assert len(env.ai.calls) == 2
        assert len(env.store._visits) == 2
        state = await env.store.get_state()
        assert state.pending_count_id == pending.id
        assert state.dirty is True
        # Ручной сбор инвалидирует pending и сбрасывает current в 0.
        state = await env.store.collect_manual(env.clock.dt)
        assert state.current_eggs == 0
        assert state.pending_count_id is None
        assert state.dirty is True
        assert env.store._counts[pending.id].status == "ignored"
        # После решения и backoff подсчёт снова разрешён.
        env.clock.advance(301)
        env.ai.replies.append(_reply(0))
        await env.worker.run_once()
        assert len(env.ai.calls) == 3
        state = await env.store.get_state()
        assert state.current_eggs == 0
        assert state.pending_count_id is None

    asyncio.run(scenario())


def test_worker_growth_two_calls_agree_lay(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        event = _add_completed_nest_event(env, "evt-lay")
        frame1 = _frame(_image("JPEG", (10, 20, 30)))
        frame2 = _frame(_image("JPEG", (40, 50, 60)))
        env.frigate.latest_responses = [frame1, frame2]
        env.ai.replies.extend([_reply(4, 0.9), _reply(4, 0.85)])
        await env.worker.run_once()
        assert len(env.ai.calls) == 3  # bootstrap + 2 проверки роста
        expected1 = prepare_vision_jpeg(
            frame1.data,
            env.settings.egg_vision_crop,
            max_side=env.settings.egg_vision_max_side,
        )
        expected2 = prepare_vision_jpeg(
            frame2.data,
            env.settings.egg_vision_crop,
            max_side=env.settings.egg_vision_max_side,
        )
        assert env.ai.calls[1][0] == expected1
        assert env.ai.calls[2][0] == expected2
        assert env.ai.calls[1][0] != frame1.data
        assert env.ai.calls[2][0] != frame2.data
        counts = sorted(env.store._counts.values(), key=lambda c: c.counted_at)
        assert len(counts) == 3
        first, second = counts[1], counts[2]
        assert first.status == "ignored"
        assert first.verification_of is None
        assert second.status == "accepted"
        assert second.outcome == "lay"
        assert second.verification_of == first.id
        assert second.delta == 2
        assert second.photo_file == f"count_{second.id}.jpg"
        # Для UI сохранены полные нормализованные кадры обеих попыток.
        assert first.photo_file is not None
        assert env.photos.read(first.photo_file) == frame1.data
        assert env.photos.read(second.photo_file) == frame2.data
        state = await env.store.get_state()
        assert state.current_eggs == 4
        assert state.laid_today == 2
        assert state.dirty is False
        lays = await env.store.list_lays()
        assert len(lays) == 1
        lay = lays[0]
        assert lay.count_id == second.id
        visit = _visit_by_event(env, event.id)
        assert lay.visit_id == visit.id
        assert lay.photo_file == visit.photo_file
        assert lay.laid_at == visit.ended_at
        assert lay.eggs_after == 4
        assert lay.delta == 2

    asyncio.run(scenario())


def test_worker_growth_disagreement_creates_pending_and_resolve_lay_once(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        event = _add_completed_nest_event(env, "evt-disagree")
        env.ai.replies.extend([_reply(4, 0.9), _reply(3, 0.9)])
        await env.worker.run_once()
        assert len(env.ai.calls) == 3
        counts = sorted(env.store._counts.values(), key=lambda c: c.counted_at)
        first, second = counts[1], counts[2]
        assert first.status == "ignored"
        assert second.status == "pending"
        assert second.verification_of == first.id
        assert second.eggs == 3
        assert second.delta == 1
        state = await env.store.get_state()
        assert state.pending_count_id == second.id
        assert state.current_eggs == 2
        assert state.laid_today == 0
        assert state.dirty is False
        assert await env.store.list_lays() == []
        # Подтверждение pending: применяет current_before→3 (кладка +1), ровно один раз.
        resolved = await env.store.resolve_pending(
            second.id,
            accept=True,
            now=env.clock.dt + timedelta(seconds=5),
            retry_seconds=env.settings.egg_retry_seconds,
        )
        assert resolved.resolution == "accepted"
        state = await env.store.get_state()
        assert state.current_eggs == 3
        assert state.laid_today == 1
        assert state.pending_count_id is None
        lays = await env.store.list_lays()
        assert len(lays) == 1
        visit = _visit_by_event(env, event.id)
        assert lays[0].visit_id == visit.id
        assert lays[0].photo_file == visit.photo_file
        assert lays[0].laid_at == visit.ended_at
        repeated = await env.store.resolve_pending(
            second.id,
            accept=True,
            now=env.clock.dt + timedelta(seconds=6),
            retry_seconds=env.settings.egg_retry_seconds,
        )
        assert repeated.resolution == "already_resolved"
        assert len(await env.store.list_lays()) == 1

    asyncio.run(scenario())


def test_worker_budget_counts_attempts_and_verification_calls(tmp_path) -> None:
    env = _make_env(tmp_path, egg_max_vision_calls_per_hour=2)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)  # 1 попытка
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-budget")
        # Ошибка кадра тоже расходует слот (2-я попытка).
        env.frigate.latest_responses.append(FrigateUnavailableError("нет кадра"))
        await env.worker.run_once()
        assert len(env.store._counts) == 2
        assert len(env.ai.calls) == 1
        # Бюджет исчерпан: dirty сохраняется, но claim отклонён.
        env.clock.advance(301)
        await env.worker.run_once()
        assert len(env.store._counts) == 2
        assert (await env.store.get_state()).dirty is True
        # После скользящего часа слоты освобождаются.
        env.clock.advance(3601)
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        assert len(env.ai.calls) == 2
        assert len(env.store._counts) == 3
        assert (await env.store.get_state()).dirty is False

    asyncio.run(scenario())


def test_worker_growth_requires_two_budget_slots(tmp_path) -> None:
    env = _make_env(tmp_path, egg_max_vision_calls_per_hour=2)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)  # 1 слот
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-growth-budget")
        env.ai.replies.append(_reply(4, 0.9))  # первая проверка роста займёт 2-й слот
        await env.worker.run_once()
        # Второй слот (verification) уже недоступен → первая попытка ignored, pending нет.
        assert len(env.ai.calls) == 2
        assert len(env.store._counts) == 2
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.pending_count_id is None
        assert state.dirty is True
        counts = sorted(env.store._counts.values(), key=lambda c: c.counted_at)
        assert counts[-1].status == "ignored"

    asyncio.run(scenario())


def test_worker_auto_collection_decreases_current(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=4)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-collect")
        env.ai.replies.append(_reply(2, 0.95))
        await env.worker.run_once()
        state = await env.store.get_state()
        assert state.current_eggs == 2
        assert state.laid_today == 0
        assert state.dirty is False
        assert await env.store.list_lays() == []
        collections = list(env.store._collections.values())
        assert len(collections) == 1
        auto = collections[0]
        assert auto.method == "auto"
        assert auto.eggs_before == 4
        assert auto.current_after == 2
        assert auto.count_id is not None
        count = env.store._counts[auto.count_id]
        assert count.outcome == "collection"
        assert count.delta == -2

    asyncio.run(scenario())


def test_worker_idle_count_without_visit(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(6 * 3600 + 1)
        env.ai.replies.extend([_reply(5, 0.9), _reply(5, 0.9)])
        await env.worker.run_once()
        assert len(env.ai.calls) == 3
        state = await env.store.get_state()
        assert state.current_eggs == 5
        assert state.laid_today == 3
        assert state.last_count_at == env.clock.dt
        lays = await env.store.list_lays()
        assert len(lays) == 1
        assert lays[0].visit_id is None
        assert lays[0].photo_file is None
        assert lays[0].laid_at == env.clock.dt
        assert lays[0].delta == 3
        assert env.store._visits == {}

    asyncio.run(scenario())


def test_worker_night_recount_once_per_day_and_final_eggs(tmp_path) -> None:
    tz = ZoneInfo("Europe/Moscow")
    env = _make_env(tmp_path, house_timezone=tz, egg_idle_count_hours=30.0)

    async def scenario() -> None:
        # 13:00 MSK — bootstrap, night_recount_day ещё не выставлен.
        await _bootstrap(env, eggs=2)
        state = await env.store.get_state()
        assert state.night_recount_day is None
        # 23:00 MSK того же дня — ночной пересчёт (рост 2→4: две проверки).
        env.clock.dt = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
        env.ai.replies.extend([_reply(4, 0.9), _reply(4, 0.9)])
        await env.worker.run_once()
        assert len(env.ai.calls) == 3
        state = await env.store.get_state()
        assert state.current_eggs == 4
        assert state.laid_today == 2
        assert state.night_recount_day == state.day
        days = {day.day.isoformat(): day for day in await env.store.list_days()}
        assert days["2027-01-01"].final_eggs == 4
        # Повторный цикл в тот же день — ночного пересчёта нет.
        await env.worker.run_once()
        assert len(env.ai.calls) == 3
        # Следующий день 23:00 MSK — пересчёт снова (idle 30ч ещё не наступил).
        env.clock.dt = datetime(2027, 1, 2, 20, 0, tzinfo=UTC)
        env.ai.replies.append(_reply(4, 0.9))
        await env.worker.run_once()
        assert len(env.ai.calls) == 4
        state = await env.store.get_state()
        assert state.night_recount_day == state.day
        assert state.day.isoformat() == "2027-01-02"
        days = {day.day.isoformat(): day for day in await env.store.list_days()}
        assert days["2027-01-01"].final_eggs == 4
        assert days["2027-01-02"].final_eggs == 4

    asyncio.run(scenario())


def test_worker_without_ai_collects_visits_and_dedup_logs(tmp_path) -> None:
    env = _make_env(tmp_path, ai=False)

    async def scenario() -> None:
        base = env.clock.dt
        await env.store.advance_event_cursor(base, base)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-no-ai")
        await env.worker.run_once()
        assert env.store._counts == {}
        state = await env.store.get_state()
        assert state.initialized is False
        assert state.dirty is True
        assert state.current_eggs == 0
        visits = list(env.store._visits.values())
        assert len(visits) == 1
        assert visits[0].photo_file is not None
        entries = await env.debug_store.list(limit=50)
        warnings = [e for e in entries if e.source == "egg-tracker" and e.level == "warning"]
        assert len(warnings) == 1
        assert "no_ai_provider" == warnings[0].details.get("reason")
        # Повторный цикл не плодит одинаковые записи (dedup).
        await env.worker.run_once()
        entries = await env.debug_store.list(limit=50)
        warnings = [e for e in entries if e.source == "egg-tracker" and e.level == "warning"]
        assert len(warnings) == 1

    asyncio.run(scenario())


def test_worker_restart_does_not_duplicate_visit_or_lay(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-restart")
        env.ai.replies.extend([_reply(3, 0.9), _reply(3, 0.9)])
        await env.worker.run_once()
        assert len(await env.store.list_lays()) == 1
        assert len(env.store._visits) == 1
        counts_before = len(env.store._counts)
        # Новый экземпляр воркера на тех же хранилищах (рестарт).
        worker2 = EggTrackerWorker(
            settings=env.settings,
            frigate=env.frigate,  # type: ignore[arg-type]
            store=env.store,
            photos=env.photos,
            ai=env.ai,
            clock=env.clock,
            debug_log=DebugLogger(env.debug_store, "egg-tracker"),
        )
        await worker2.run_once()
        assert len(env.store._visits) == 1
        assert len(await env.store.list_lays()) == 1
        assert len(env.store._counts) == counts_before
        assert len(env.ai.calls) == 3  # bootstrap + 2 проверки, без новых вызовов

    asyncio.run(scenario())


def test_worker_cursor_not_passed_active_event_start_m1(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        now = env.clock.dt.timestamp()
        active_start = now - 400  # A начинается раньше B
        b_start = now - 100
        event_a = _event("evt-active-a", start=active_start, end=None, zones=("nest",))
        event_b = _event("evt-b", start=b_start, end=now - 60, zones=("nest",))
        env.frigate.active = [event_a]
        env.frigate.completed.append(event_b)
        env.frigate.snapshots["evt-b"] = _frame(_image("JPEG", (10, 10, 10)))
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        state = await env.store.get_state()
        # Курсор ограничен start_time активного A, а не ушёл на start_time B.
        assert state.event_cursor_start_at == datetime.fromtimestamp(active_start, tz=UTC)
        assert _visit_by_event(env, "evt-b") is not None
        # A ещё активен → подсчёта после B нет (quiet сдвинут активным A).
        assert len(env.ai.calls) == 1

        # A завершается позже: курсор не перепрыгнул его start_time, событие получено.
        env.clock.advance(130)
        now2 = env.clock.dt.timestamp()
        event_a_done = _event("evt-active-a", start=active_start, end=now2 - 10, zones=("nest",))
        env.frigate.active = []
        env.frigate.completed.append(event_a_done)
        env.frigate.snapshots["evt-active-a"] = _frame(_image("JPEG", (20, 20, 20)))
        await env.worker.run_once()
        visit_a = _visit_by_event(env, "evt-active-a")
        assert visit_a.photo_file is not None
        state = await env.store.get_state()
        assert state.dirty is True
        # Свежий A завершился только что → quiet ещё не прошёл, подсчёта нет.
        assert state.next_count_at == datetime.fromtimestamp(event_a_done.end_time + 120, tz=UTC)
        assert len(env.ai.calls) == 1

    asyncio.run(scenario())


def test_worker_photo_failures_backoff_and_do_not_block_fresh_m2(tmp_path) -> None:
    env = _make_env(tmp_path, egg_photo_max_attempts=2)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        old_event = _event(
            "evt-old",
            start=env.clock.dt.timestamp() - 500,
            end=env.clock.dt.timestamp() - 200,
            zones=("nest",),
        )
        env.frigate.completed.append(old_event)
        env.frigate.snapshots["evt-old"] = None  # 404
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        old_visit = _visit_by_event(env, "evt-old")
        assert old_visit.photo_file is None
        assert old_visit.photo_attempts == 1
        assert env.frigate.snapshot_calls == ["evt-old"]

        # Пока старый визит на backoff, свежий визит скачивает фото без блокировки.
        env.clock.advance(1)
        fresh_event = _event(
            "evt-fresh",
            start=env.clock.dt.timestamp() - 400,
            end=env.clock.dt.timestamp() - 130,
            zones=("nest",),
        )
        env.frigate.completed.append(fresh_event)
        env.frigate.snapshots["evt-fresh"] = _frame(_image("JPEG", (7, 7, 7)))
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        fresh_visit = _visit_by_event(env, "evt-fresh")
        assert fresh_visit.photo_file is not None
        assert env.frigate.snapshot_calls == ["evt-old", "evt-fresh"]
        assert _visit_by_event(env, "evt-old").photo_attempts == 1

        # После backoff старый визит пробуется второй раз (max=2) → 404 → исчерпан.
        env.clock.advance(61)
        await env.worker.run_once()
        old_visit = _visit_by_event(env, "evt-old")
        assert old_visit.photo_file is None
        assert old_visit.photo_attempts == 2
        calls_at_max = list(env.frigate.snapshot_calls)
        assert calls_at_max.count("evt-old") == 2
        # Больше не выбирается даже после истечения backoff.
        env.clock.advance(1000)
        await env.worker.run_once()
        assert env.frigate.snapshot_calls == calls_at_max

    asyncio.run(scenario())


def test_worker_lay_photo_backfilled_when_visit_photo_arrives_m3(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=0)
        env.clock.advance(600)
        event = _event(
            "evt-lay-photo",
            start=env.clock.dt.timestamp() - 400,
            end=env.clock.dt.timestamp() - 130,
            zones=("nest",),
        )
        env.frigate.completed.append(event)
        env.frigate.snapshots["evt-lay-photo"] = None  # снимок ещё 404
        env.ai.replies.extend([_reply(2, 0.9), _reply(2, 0.9)])
        await env.worker.run_once()
        lays = await env.store.list_lays()
        assert len(lays) == 1
        assert lays[0].photo_file is None
        visit = _visit_by_event(env, "evt-lay-photo")
        assert visit.photo_file is None
        # Снимок появился после backoff → lay получает фото визита.
        env.clock.advance(61)
        env.frigate.snapshots["evt-lay-photo"] = _frame(_image("JPEG", (30, 40, 50)))
        await env.worker.run_once()
        visit = _visit_by_event(env, "evt-lay-photo")
        assert visit.photo_file is not None
        lays = await env.store.list_lays()
        assert lays[0].photo_file == visit.photo_file
        assert (env.photos.root / visit.photo_file).exists()

    asyncio.run(scenario())


def test_worker_reject_bootstrap_pending_retries_after_delay(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        env.ai.replies.append(_reply(4, 0.3))
        await env.worker.run_once()
        state = await env.store.get_state()
        pending = await env.store.get_pending()
        assert pending is not None
        assert state.initialized is False
        assert state.pending_count_id == pending.id
        assert state.last_count_at is None
        assert len(env.ai.calls) == 1
        assert len(env.store._counts) == 1
        reject_time = env.clock.dt
        resolved = await env.store.resolve_pending(
            pending.id,
            accept=False,
            now=reject_time,
            retry_seconds=env.settings.egg_retry_seconds,
        )
        assert resolved.resolution == "rejected"
        state = await env.store.get_state()
        # Bootstrap остаётся неинициализированным: baseline не затирается.
        assert state.initialized is False
        assert state.current_eggs == 0
        assert state.laid_today == 0
        assert state.dirty is True
        assert state.pending_count_id is None
        assert state.last_count_at is None
        assert state.next_count_at == reject_time + timedelta(
            seconds=env.settings.egg_retry_seconds
        )
        # До retry vision не вызывается, новых подсчётов нет.
        await env.worker.run_once()
        env.clock.advance(env.settings.egg_retry_seconds - 1)
        await env.worker.run_once()
        assert len(env.ai.calls) == 1
        assert len(env.store._counts) == 1
        assert await env.store.get_pending() is None
        # После retry ровно один новый подсчёт (bootstrap применяется заново).
        env.clock.advance(1)
        env.ai.replies.append(_reply(0))
        await env.worker.run_once()
        assert len(env.ai.calls) == 2
        assert len(env.store._counts) == 2
        state = await env.store.get_state()
        assert state.initialized is True
        assert state.current_eggs == 0
        assert state.pending_count_id is None

    asyncio.run(scenario())


def test_worker_reject_retry_keeps_visit_id_and_quiet_boundary(tmp_path) -> None:
    env = _make_env(tmp_path, egg_retry_seconds=10.0, egg_quiet_seconds=120.0)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        now = env.clock.dt
        event_a = _event("evt-reject-a", start=now.timestamp() - 400, end=now.timestamp() - 130)
        env.frigate.completed.append(event_a)
        env.frigate.snapshots["evt-reject-a"] = _frame(_image("JPEG", (10, 10, 10)))
        # Низкая уверенность → pending с визитом A.
        env.ai.replies.append(_reply(4, 0.5))
        await env.worker.run_once()
        pending = await env.store.get_pending()
        assert pending is not None
        visit_a = _visit_by_event(env, "evt-reject-a")
        assert pending.visit_id == visit_a.id
        assert len(env.ai.calls) == 2
        # Во время pending приходит визит B: dirty и quiet-граница позже now+retry.
        event_b = _event("evt-reject-b", start=now.timestamp() - 300, end=now.timestamp() - 10)
        env.frigate.completed.append(event_b)
        env.frigate.snapshots["evt-reject-b"] = _frame(_image("JPEG", (20, 20, 20)))
        await env.worker.run_once()
        visit_b = _visit_by_event(env, "evt-reject-b")
        quiet_until = env.clock.dt + timedelta(seconds=110)
        state = await env.store.get_state()
        assert state.pending_count_id == pending.id
        assert state.dirty is True
        assert state.next_count_at == quiet_until
        assert len(env.ai.calls) == 2
        # Reject: retry=now+10с, но quiet-граница now+110с не уменьшается.
        reject_time = env.clock.dt
        resolved = await env.store.resolve_pending(
            pending.id,
            accept=False,
            now=reject_time,
            retry_seconds=env.settings.egg_retry_seconds,
        )
        assert resolved.resolution == "rejected"
        state = await env.store.get_state()
        assert state.initialized is True
        assert state.current_eggs == 2
        assert state.dirty is True
        assert state.pending_count_id is None
        assert state.last_count_at == datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
        assert state.next_count_at == quiet_until
        assert state.next_count_at != reject_time + timedelta(
            seconds=env.settings.egg_retry_seconds
        )
        # До quiet-границы vision не вызывается, хотя retry уже прошёл.
        env.clock.advance(20)
        await env.worker.run_once()
        assert len(env.ai.calls) == 2
        assert len(env.store._counts) == 2
        # После quiet-границы один новый подсчёт с ожидаемым visit_id визита B.
        env.clock.advance(90)
        env.ai.replies.append(_reply(2, 0.9))
        await env.worker.run_once()
        assert len(env.ai.calls) == 3
        assert len(env.store._counts) == 3
        newest = max(env.store._counts.values(), key=lambda item: item.counted_at)
        assert newest.id != pending.id
        assert newest.visit_id == visit_b.id
        state = await env.store.get_state()
        assert state.dirty is False
        assert state.current_eggs == 2

    asyncio.run(scenario())


def test_worker_night_recount_max_three_failed_attempts_m3(tmp_path) -> None:
    tz = ZoneInfo("Europe/Moscow")
    env = _make_env(tmp_path, house_timezone=tz, egg_idle_count_hours=30.0)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.dt = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)  # 23:00 MSK
        for _ in range(3):
            # Перекрытие без роста (eggs == current) → ignored, попытка ночного пересчёта тратится.
            env.ai.replies.append(_reply(2, 0.9, hen_present=True))
            await env.worker.run_once()
            env.clock.advance(301)
        state = await env.store.get_state()
        assert state.night_attempts == 3
        assert state.night_attempt_day == state.day
        assert state.night_recount_day is None
        assert len(env.ai.calls) == 4  # bootstrap + 3 ночных попытки
        # Четвёртая попытка в ту же ночь не запускается (AI-ответа нет).
        await env.worker.run_once()
        assert len(env.ai.calls) == 4
        assert len(env.store._counts) == 4
        # Следующий день — сброс счётчика и новый ночной пересчёт.
        env.clock.dt = datetime(2027, 1, 2, 20, 0, tzinfo=UTC)
        env.ai.replies.append(_reply(2, 0.9))
        await env.worker.run_once()
        assert len(env.ai.calls) == 5
        state = await env.store.get_state()
        assert state.night_recount_day == state.day
        assert state.night_attempts == 0
        days = {day.day.isoformat(): day for day in await env.store.list_days()}
        assert days["2027-01-02"].final_eggs == 2

    asyncio.run(scenario())


def test_worker_first_run_cursor_capped_by_active_event(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        now = env.clock.dt.timestamp()
        active_start = now - 30  # активное nest-событие ещё внутри quiet-границы
        active = _event("evt-first-active", start=active_start, end=None, zones=("nest",))
        env.frigate.active = [active]
        await env.worker.run_once()
        state = await env.store.get_state()
        assert state.event_cursor_start_at == datetime.fromtimestamp(active_start, tz=UTC)
        assert state.initialized is False
        assert env.ai is not None and len(env.ai.calls) == 0
        assert env.store._visits == {}

        # Завершившееся позже событие попадает в выборку after=cursor-1s.
        env.clock.advance(200)
        now2 = env.clock.dt.timestamp()
        done = _event("evt-first-active", start=active_start, end=now2 - 10, zones=("nest",))
        env.frigate.active = []
        env.frigate.completed.append(done)
        env.frigate.snapshots["evt-first-active"] = _frame(_image("JPEG", (11, 12, 13)))
        await env.worker.run_once()
        visit = _visit_by_event(env, "evt-first-active")
        assert visit.photo_file is not None
        state = await env.store.get_state()
        assert state.dirty is True
        # Свежий визит только что завершился — quiet ещё не прошёл.
        assert state.next_count_at == datetime.fromtimestamp(done.end_time + 120, tz=UTC)

    asyncio.run(scenario())


def test_worker_photo_backoff_schedule_and_network_deferral(tmp_path) -> None:
    env = _make_env(tmp_path, egg_photo_max_attempts=10)

    async def scenario() -> None:
        now = env.clock.dt
        delays = [
            int(
                (
                    env.worker._photo_retry_at(SimpleNamespace(photo_attempts=n), now) - now
                ).total_seconds()
            )
            for n in range(5)
        ]
        assert delays == [60, 300, 900, 1800, 1800]
        assert env.worker._is_frigate_unavailable(FrigateUnavailableError("нет сети")) is True
        assert env.worker._is_frigate_unavailable(CameraUnavailableError("камера offline")) is True
        assert env.worker._is_frigate_unavailable(FrigateResponseError("битый ответ")) is False

        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        event = _event(
            "evt-net",
            start=env.clock.dt.timestamp() - 400,
            end=env.clock.dt.timestamp() - 130,
            zones=("nest",),
        )
        env.frigate.completed.append(event)
        env.frigate.snapshot_errors["evt-net"] = FrigateUnavailableError("нет сети")
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        visit = _visit_by_event(env, "evt-net")
        assert visit.photo_file is None
        # Недоступность Frigate не тратит лимит попыток — только сдвиг на 60 с.
        assert visit.photo_attempts == 0
        assert visit.photo_next_attempt_at == env.clock.dt + timedelta(seconds=60)
        calls = list(env.frigate.snapshot_calls)
        assert calls == ["evt-net"]
        # До 60 с не повторяем, после — успешно докачиваем.
        env.clock.advance(30)
        await env.worker.run_once()
        assert env.frigate.snapshot_calls == calls
        env.clock.advance(31)
        env.frigate.snapshot_errors.pop("evt-net")
        env.frigate.snapshots["evt-net"] = _frame(_image("JPEG", (8, 8, 8)))
        await env.worker.run_once()
        visit = _visit_by_event(env, "evt-net")
        assert visit.photo_file is not None
        assert visit.photo_attempts == 0

    asyncio.run(scenario())


def test_worker_retention_rotation_db_then_files(tmp_path) -> None:
    env = _make_env(tmp_path)

    async def scenario() -> None:
        await _bootstrap(env, eggs=2)
        env.clock.advance(600)
        _add_completed_nest_event(env, "evt-old")
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        visit = next(iter(env.store._visits.values()))
        assert visit.photo_file is not None
        old_files = set(env.photos.root.iterdir())
        assert old_files
        # Фиксируем mtime старых файлов, чтобы тест не зависел от реальных часов.
        old_ts = (env.clock.dt - timedelta(days=31)).timestamp()
        for path in old_files:
            os.utime(path, (old_ts, old_ts))
        # Сдвигаем время на 31 день: воркер раз в сутки чистит БД, затем файлы.
        env.clock.advance(31 * 24 * 3600)
        env.frigate.completed = []
        env.ai.replies.append(_reply(2))
        await env.worker.run_once()
        assert env.store._visits == {}
        assert await env.store.list_lays() == []
        surviving_counts = list(env.store._counts.values())
        assert len(surviving_counts) == 1
        remaining = [p.name for p in env.photos.root.iterdir()]
        assert visit.photo_file not in remaining
        # Запись о суточной ротации в debug_log.
        entries = await env.debug_store.list(limit=50)
        assert any(e.message == "Очистка старых записей учёта яиц" for e in entries)

    asyncio.run(scenario())
