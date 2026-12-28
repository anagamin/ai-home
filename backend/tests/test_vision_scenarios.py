"""Тесты воркера vision-сценариев: dwell/cooldown/vision/доставки (без сети и БД)."""

from __future__ import annotations

import asyncio
import gc
import io
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest
from conftest import make_settings
from PIL import Image, ImageDraw

from ai_house.config import Settings
from ai_house.db import DatabaseError, DatabaseUnavailableError
from ai_house.debug_log import DebugLogger, InMemoryDebugLogStore
from ai_house.frigate import (
    CameraFrame,
    FrigateEvent,
    FrigateResponseError,
    FrigateUnavailableError,
)
from ai_house.frigate_notifier import format_local_time
from ai_house.llm import AIUnavailableError
from ai_house.scenarios import (
    CameraScenario,
    InMemoryScenarioStore,
    ScenarioDraft,
    ScenarioIncident,
)
from ai_house.telegram import TelegramAPIError, TelegramUnavailableError
from ai_house.vision_scenarios import (
    VISION_RESPONSE_SUFFIX,
    CropError,
    VisionResponseError,
    VisionResult,
    VisionScenarioWorker,
    build_vision_question,
    crop_snapshot,
    parse_vision_result,
    render_message,
    validate_box,
    validate_snapshot,
)

T0 = 1_800_000_000.0  # 2027-01-15 08:00:00 UTC
CHAT_A = 111
CHAT_B = 222
BG_COLOR = (20, 40, 200)
FG_COLOR = (230, 30, 30)


class FakeClock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def dt(self) -> datetime:
        return datetime.fromtimestamp(self.now, tz=UTC)

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeScenarioFrigate:
    def __init__(
        self,
        events: list[FrigateEvent] | None = None,
        snapshots: Mapping[str, bytes] | None = None,
        *,
        events_error: Exception | None = None,
        event_error: Exception | None = None,
        event_errors: Mapping[str, Exception] | None = None,
        snapshot_error: Exception | None = None,
        snapshot_errors: Mapping[str, Exception] | None = None,
        latest_frames: Mapping[str, bytes] | None = None,
        latest_jpeg_error: Exception | None = None,
        latest_jpeg_errors: Mapping[str, Exception] | None = None,
    ) -> None:
        self.active_events = list(events or [])
        self.events_by_id = {event.id: event for event in self.active_events}
        self.snapshots = dict(snapshots or {})
        self.events_error = events_error
        self.event_error = event_error
        self.event_errors = dict(event_errors or {})
        self.snapshot_error = snapshot_error
        self.snapshot_errors = dict(snapshot_errors or {})
        self.latest_frames = dict(latest_frames or {})
        self.latest_jpeg_error = latest_jpeg_error
        self.latest_jpeg_errors = dict(latest_jpeg_errors or {})
        self.list_requests: list[tuple[tuple[str, ...], tuple[str, ...], bool]] = []
        self.event_requests: list[str] = []
        self.snapshot_requests: list[str] = []
        self.latest_jpeg_requests: list[str] = []

    async def get_events(
        self,
        *,
        after: float | None = None,
        cameras: list[str],
        labels: list[str],
        limit: int = 100,
        in_progress: bool = False,
    ) -> list[FrigateEvent]:
        self.list_requests.append((tuple(cameras), tuple(labels), in_progress))
        if self.events_error is not None:
            raise self.events_error
        camera_set, label_set = set(cameras), set(labels)
        events = [
            event
            for event in self.active_events
            if event.camera in camera_set and event.label in label_set
        ]
        return sorted(events, key=lambda event: (event.start_time, event.id))

    async def get_event(self, event_id: str) -> FrigateEvent | None:
        self.event_requests.append(event_id)
        error = self.event_errors.get(event_id, self.event_error)
        if error is not None:
            raise error
        return self.events_by_id.get(event_id)

    async def get_event_snapshot(self, event_id: str) -> CameraFrame | None:
        self.snapshot_requests.append(event_id)
        error = self.snapshot_errors.get(event_id, self.snapshot_error)
        if error is not None:
            raise error
        data = self.snapshots.get(event_id)
        if data is None:
            return None
        return CameraFrame(data=data, mime_type="image/jpeg")

    async def get_latest_jpeg(self, camera: str) -> CameraFrame:
        self.latest_jpeg_requests.append(camera)
        error = self.latest_jpeg_errors.get(camera, self.latest_jpeg_error)
        if error is not None:
            raise error
        data = self.latest_frames.get(camera, DEFAULT_SNAPSHOT)
        return CameraFrame(data=data, mime_type="image/jpeg")


class FakeTelegram:
    def __init__(
        self,
        failures: Mapping[int, Exception] | None = None,
        script: list[Exception | None] | None = None,
    ) -> None:
        self.failures = dict(failures or {})
        self.script = script
        self.observed: list[tuple[int, bytes, str]] = []
        self.sent_photos: list[tuple[int, bytes, str]] = []

    async def send_photo(
        self,
        chat_id: int,
        image: bytes,
        caption: str,
        *,
        filename: str = "snapshot.jpg",
        mime_type: str = "image/jpeg",
    ) -> None:
        self.observed.append((chat_id, image, caption))
        failure: Exception | None = None
        if self.script is not None:
            if self.script:
                failure = self.script.pop(0)
        else:
            failure = self.failures.get(chat_id)
        if failure is not None:
            raise failure
        self.sent_photos.append((chat_id, image, caption))


class ScriptedAI:
    def __init__(self, results: list[object] | None = None) -> None:
        self.results = list(results or [])
        self.image_calls: list[tuple[bytes, str, str]] = []

    async def chat(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]]
    ) -> object:
        raise AssertionError("chat в vision-воркере не используется")

    async def analyze_image(self, image: bytes, mime_type: str, question: str) -> str:
        self.image_calls.append((image, mime_type, question))
        if not self.results:
            raise AssertionError("ScriptedAI: сценарий ответов исчерпан")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return str(result)


def make_image(width: int = 200, height: int = 100) -> bytes:
    """Цветная тестовая картинка: синий фон, красный объект в центре (BOX)."""
    image = Image.new("RGB", (width, height), BG_COLOR)
    draw = ImageDraw.Draw(image)
    left = int(0.4 * width)
    top = int(0.3 * height)
    right = max(left + 1, int(0.6 * width)) - 1
    bottom = max(top + 1, int(0.7 * height)) - 1
    draw.rectangle((left, top, right, bottom), fill=FG_COLOR)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


DEFAULT_SNAPSHOT = make_image()
# Внутренний нормализованный bbox (x1, y1, x2, y2): (0.4..0.6, 0.3..0.7) на
# 200x100 = (80..120, 30..70). Из Frigate data.box [x, y, w, h] его даёт парсер.
BOX = (0.4, 0.3, 0.6, 0.7)


def scenario_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "telegram_allowed_user_ids": frozenset({CHAT_A, CHAT_B}),
        "cloud_vision_cameras": frozenset({"living_room"}),
    }
    values.update(overrides)
    return make_settings(**values)


def scenario_event(
    event_id: str = "evt-1",
    *,
    camera: str = "living_room",
    label: str = "person",
    zones: tuple[str, ...] = ("indoor",),
    box: tuple[float, float, float, float] | None = BOX,
    false_positive: bool = False,
    end_time: float | None = None,
    start_time: float | None = None,
    has_snapshot: bool = True,
) -> FrigateEvent:
    return FrigateEvent(
        id=event_id,
        camera=camera,
        label=label,
        start_time=T0 if start_time is None else start_time,
        false_positive=false_positive,
        has_snapshot=has_snapshot,
        end_time=end_time,
        zones=zones,
        box=box,
    )


def draft(**overrides: object) -> ScenarioDraft:
    values: dict[str, object] = {
        "name": "Человек в зале",
        "camera": "living_room",
        "zone": "indoor",
        "labels": ("person",),
        "dwell_seconds": 5.0,
        "cooldown_seconds": 0.0,
        "vision_prompt": None,
        "notification_template": None,
    }
    values.update(overrides)
    return ScenarioDraft(**values)  # type: ignore[arg-type]


def add_scenario(store: InMemoryScenarioStore, **overrides: object) -> CameraScenario:
    return asyncio.run(store.create_scenario(draft(**overrides)))


class Env:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        events: list[FrigateEvent] | None = None,
        snapshots: Mapping[str, bytes] | None = None,
        ai: ScriptedAI | None = None,
        telegram: FakeTelegram | None = None,
        frigate: FakeScenarioFrigate | None = None,
        store: InMemoryScenarioStore | None = None,
        debug_log: DebugLogger | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.settings = settings or scenario_settings()
        self.store = store or InMemoryScenarioStore(clock=self.clock.dt)
        self.frigate = frigate or FakeScenarioFrigate(
            events, snapshots if snapshots is not None else {"evt-1": DEFAULT_SNAPSHOT}
        )
        self.telegram = telegram or FakeTelegram()
        self.ai = ai
        self.debug_store = InMemoryDebugLogStore(clock=self.clock.dt)
        self.debug_log = debug_log or DebugLogger(
            self.debug_store, "vision-scenarios", clock=lambda: self.clock.now
        )
        self.worker = VisionScenarioWorker(
            settings=self.settings,
            frigate=self.frigate,
            telegram=self.telegram,
            store=self.store,
            ai=ai,
            clock=self.clock,
            debug_log=self.debug_log,
        )

    def debug_entries(self):
        return list(reversed(asyncio.run(self.debug_store.list(limit=200))))

    def debug_messages(self) -> list[str]:
        return [entry.message for entry in self.debug_entries()]

    def run_cycle(self) -> None:
        async def cycle() -> None:
            await self.worker.run_once()
            await self.worker.wait_for_vision()

        asyncio.run(cycle())

    def scenario(self, **overrides: object) -> CameraScenario:
        return add_scenario(self.store, **overrides)

    def incident(self, scenario_id, event_id: str = "evt-1") -> ScenarioIncident:
        incident = asyncio.run(self.store.get_incident_by_event(scenario_id, event_id))
        assert incident is not None
        return incident

    def deliveries(self):
        return list(self.store._deliveries.values())


def find_delivery(env: Env, incident_id, *, chat_id: int = CHAT_A, channel: str = "telegram"):
    return next(
        d
        for d in env.deliveries()
        if d.incident_id == incident_id and d.channel == channel and d.chat_id == chat_id
    )


# --- Строгий разбор vision и кроп ---


def test_build_vision_question_appends_immutable_suffix() -> None:
    question = build_vision_question("Это человек?")
    assert question == f"Это человек?\n\n{VISION_RESPONSE_SUFFIX}"
    assert "ТОЛЬКО" in VISION_RESPONSE_SUFFIX
    assert '"match"' in VISION_RESPONSE_SUFFIX


@pytest.mark.parametrize(
    ("raw", "match", "confidence", "reason"),
    [
        ('{"match": true, "confidence": 0.9, "reason": "человек"}', True, 0.9, "человек"),
        ('{"match": false, "confidence": 1, "reason": "нет"}', False, 1.0, "нет"),
        ('{"match": null, "confidence": 0.0, "reason": "не видно"}', None, 0.0, "не видно"),
        ('  {"reason": "ок", "confidence": 0.5, "match": true}  ', True, 0.5, "ок"),
    ],
)
def test_parse_vision_result_valid(
    raw: str, match: bool | None, confidence: float, reason: str
) -> None:
    result = parse_vision_result(raw)
    assert result == VisionResult(match=match, confidence=confidence, reason=reason)


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"match": true, "confidence": 0.9, "reason": "x"}\n```',
        'Вот ответ: {"match": true, "confidence": 0.9, "reason": "x"}',
        '{"match": true, "confidence": 0.9, "reason": "x", "extra": 1}',
        '{"match": true, "confidence": 0.9}',
        '{"match": "true", "confidence": 0.9, "reason": "x"}',
        '{"match": 1, "confidence": 0.9, "reason": "x"}',
        '{"match": true, "confidence": true, "reason": "x"}',
        '{"match": true, "confidence": "0.9", "reason": "x"}',
        '{"match": true, "confidence": -0.01, "reason": "x"}',
        '{"match": true, "confidence": 1.01, "reason": "x"}',
        '{"match": true, "confidence": 0.9, "reason": 123}',
        '{"match": true, "confidence": 0.9, "reason": null}',
        '{"match": true, "confidence": NaN, "reason": "x"}',
        '{"match": true, "confidence": Infinity, "reason": "x"}',
        '[true, 0.9, "x"]',
        "null",
        "не json",
        "",
    ],
)
def test_parse_vision_result_invalid(raw: str) -> None:
    with pytest.raises(VisionResponseError):
        parse_vision_result(raw)


def decode_image(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def close_color(pixel: tuple[int, ...], expected: tuple[int, int, int], tol: int = 40) -> bool:
    return all(abs(int(pixel[i]) - expected[i]) <= tol for i in range(3))


def test_crop_snapshot_normalized_box_margin_position_and_color() -> None:
    # Нормализованный bbox (0.4..0.6, 0.3..0.7) на 200x100 = (80..120, 30..70),
    # запас 25% → (70,20)-(130,80) = 60x60: объект в центре, фон по углам.
    cropped = crop_snapshot(make_image(200, 100), BOX)
    decoded = decode_image(cropped)
    assert decoded.format == "JPEG"
    assert decoded.size == (60, 60)
    assert close_color(decoded.getpixel((30, 30)), FG_COLOR)
    assert close_color(decoded.getpixel((2, 2)), BG_COLOR)
    assert close_color(decoded.getpixel((57, 57)), BG_COLOR)


def test_crop_snapshot_live_frigate_xywh_box_position_and_color() -> None:
    # Живой формат Frigate 0.18.4 data.box [x, y, w, h] → внутренний bbox →
    # кроп: на 200x100 красный объект в центре, синий фон по углам.
    from ai_house.frigate import _parse_event_box

    box = _parse_event_box({"box": [0.4, 0.3, 0.2, 0.4]})
    assert box is not None
    cropped = crop_snapshot(make_image(200, 100), box)
    decoded = decode_image(cropped)
    # 0.4 + 0.2 в float чуть больше 0.6 → ceil даёт +1 px по ширине.
    assert decoded.size[1] == 60
    assert abs(decoded.size[0] - 60) <= 1
    assert close_color(decoded.getpixel((decoded.width // 2, decoded.height // 2)), FG_COLOR)
    assert close_color(decoded.getpixel((2, 2)), BG_COLOR)
    assert close_color(decoded.getpixel((decoded.width - 3, decoded.height - 3)), BG_COLOR)


def test_crop_snapshot_clamps_to_image_bounds() -> None:
    image = make_image(200, 100)
    # box (0..0.1, 0..0.1): x 0..20 + 5 → (0,25); y 0..10 + 2.5 → (0,13)
    cropped = crop_snapshot(image, (0.0, 0.0, 0.1, 0.1))
    assert decode_image(cropped).size == (25, 13)
    # у правого нижнего края: 0.9..1.0, 0.8..1.0 → 25x25
    cropped2 = crop_snapshot(image, (0.9, 0.8, 1.0, 1.0))
    assert decode_image(cropped2).size == (25, 25)


def test_crop_snapshot_min_size() -> None:
    image = make_image(200, 100)
    cropped = crop_snapshot(image, (0.5, 0.5, 0.505, 0.51))
    assert decode_image(cropped).size == (8, 8)


@pytest.mark.parametrize(
    ("box", "expected"),
    [
        ((0.0, 0.0, 1.0, 1.0), (0.0, 0.0, 1.0, 1.0)),
        ((0.4, 0.3, 0.6, 0.7), (0.4, 0.3, 0.6, 0.7)),
        ((0, 0, 0.5, 0.5), (0.0, 0.0, 0.5, 0.5)),
        # допуск у границ 0..1 клэмпится
        ((-0.0005, 0.0, 1.0005, 1.0), (0.0, 0.0, 1.0, 1.0)),
        ("[0.4, 0.3, 0.6, 0.7]", (0.4, 0.3, 0.6, 0.7)),
    ],
)
def test_validate_box_valid(box: object, expected: tuple[float, ...]) -> None:
    assert validate_box(box) == expected


@pytest.mark.parametrize(
    "box",
    [
        None,
        (1.0, 2.0, 3.0),
        (0.2, 0.1, 0.2, 0.5),  # x2 == x1
        (0.2, 0.5, 0.5, 0.5),  # y2 == y1
        (0.5, 0.2, 0.2, 0.5),  # x2 < x1
        (0.2, 0.5, 0.5, 0.2),  # y2 < y1
        (-0.01, 0.0, 0.5, 0.5),
        (0.0, 0.0, 1.01, 1.0),
        (0.0, 0.0, 1.0, 1.01),
        (10.0, 20.0, 110.0, 220.0),  # пиксельный bbox недопустим
        (float("nan"), 0.0, 1.0, 1.0),
        (float("inf"), 0.0, 1.0, 1.0),
        (True, 0.0, 1.0, 1.0),
        ("bad", 0.0, 1.0, 1.0),
        "not-json",
        {"box": [0.1, 0.1, 0.2, 0.2]},
    ],
)
def test_validate_box_invalid(box: object) -> None:
    with pytest.raises(CropError, match="bbox"):
        validate_box(box)


@pytest.mark.parametrize("box", [None, (0.4, 0.3, 0.6), (0.5, 0.5, 0.5, 0.8), (10, 10, 20, 5)])
def test_crop_snapshot_bad_box(box: object) -> None:
    with pytest.raises(CropError, match="bbox"):
        crop_snapshot(make_image(), box)


def test_crop_snapshot_bad_or_too_large_image(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(CropError):
        crop_snapshot(b"", BOX)
    with pytest.raises(CropError):
        crop_snapshot(b"not-an-image", BOX)
    import ai_house.image_crop as crop_module

    monkeypatch.setattr(crop_module, "MAX_SNAPSHOT_BYTES", 100)
    with pytest.raises(CropError, match="слишком большой"):
        crop_snapshot(b"x" * 101, BOX)
    # Число пикселей проверяется до load()/convert() (m2).
    monkeypatch.undo()
    monkeypatch.setattr(crop_module, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(CropError, match="слишком большое"):
        crop_snapshot(make_image(20, 20), BOX)


def test_validate_snapshot_checks_size_and_pixels(monkeypatch: pytest.MonkeyPatch) -> None:
    validate_snapshot(make_image(200, 100))
    for bad in (b"", b"not-an-image"):
        with pytest.raises(CropError):
            validate_snapshot(bad)
    import ai_house.image_crop as crop_module

    monkeypatch.setattr(crop_module, "MAX_SNAPSHOT_BYTES", 100)
    with pytest.raises(CropError, match="слишком большой"):
        validate_snapshot(b"x" * 101)
    monkeypatch.undo()
    monkeypatch.setattr(crop_module, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(CropError, match="слишком большое"):
        validate_snapshot(make_image(20, 20))


def test_validate_snapshot_rejects_truncated_jpeg_body() -> None:
    # Заголовок JPEG читается (размер 200x100), но тело обрезано — load() падает.
    truncated = DEFAULT_SNAPSHOT[: len(DEFAULT_SNAPSHOT) // 2]
    with Image.open(io.BytesIO(truncated)) as image:
        assert image.size == (200, 100)
    with pytest.raises(CropError, match="не удалось обработать изображение"):
        validate_snapshot(truncated)


def test_render_message_truncates_to_telegram_caption_limit() -> None:
    from zoneinfo import ZoneInfo

    moscow = ZoneInfo("Europe/Moscow")
    message = render_message(
        "я" * 1000 + " {name}",
        name="и" * 100,
        camera="living_room",
        zone="indoor",
        label="person",
        timestamp=T0,
        timezone=moscow,
    )
    assert len(message) == 1024
    assert message.endswith("...")


def test_render_message_placeholders_and_fallback() -> None:
    from zoneinfo import ZoneInfo

    moscow = ZoneInfo("Europe/Moscow")
    template = "{name}|{camera}|{zone}|{label}|{time}|{confidence:.2f}"
    message = render_message(
        template,
        name="Тест",
        camera="living_room",
        zone="indoor",
        label="person",
        timestamp=T0,
        timezone=moscow,
        confidence=0.91,
    )
    assert message.startswith("Тест|Зал|indoor|человек|")
    assert message.endswith("|0.91")
    # неизвестный плейсхолдер из БД не роняет воркер — fallback на шаблон по умолчанию
    fallback = render_message(
        "{unknown}",
        name="Тест",
        camera="living_room",
        zone="indoor",
        label="person",
        timestamp=T0,
        timezone=moscow,
    )
    assert "Тест" in fallback and "человек" in fallback
    assert "confidence" not in fallback.lower()


# --- Dwell, cooldown, отмена ---


def test_worker_dwell_confirms_and_delivers_with_crop_cache() -> None:
    env = Env(events=[scenario_event()])
    scenario = env.scenario(
        dwell_seconds=5.0,
        notification_template="Сц {name}: {label}/{camera}/{zone} ({confidence}) {time}",
    )

    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "dwelling"
    assert inc.first_seen_at == env.clock.dt()
    assert env.telegram.sent_photos == []
    assert env.frigate.list_requests[0] == (("living_room",), ("person",), True)

    env.clock.advance(4.9)
    env.run_cycle()
    assert env.incident(scenario.id).status == "dwelling"
    assert env.telegram.sent_photos == []

    env.clock.advance(0.1)  # T0 + 5
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "confirmed"
    assert inc.dwell_reached_at == env.clock.dt()
    stored = asyncio.run(env.store.get_scenario(scenario.id))
    assert stored is not None and stored.last_triggered_at == env.clock.dt()

    assert len(env.telegram.sent_photos) == 2
    sent_chats = [chat for chat, _, _ in env.telegram.sent_photos]
    assert sent_chats == [CHAT_A, CHAT_B]
    caption = env.telegram.sent_photos[0][2]
    assert caption.startswith("Сц Человек в зале: человек/Зал/indoor () ")
    assert inc.message_text == caption
    # кроп 60x60 закэширован на инцидент в рамках батча: снимок запрошен один раз
    assert env.frigate.snapshot_requests == ["evt-1"]
    assert decode_image(env.telegram.sent_photos[0][1]).size == (60, 60)

    # повторный цикл идемпотентен: нет новых доставок/снимков
    env.run_cycle()
    assert len(env.telegram.sent_photos) == 2
    assert env.frigate.snapshot_requests == ["evt-1"]
    assert len(env.deliveries()) == 2


def test_worker_gap_resets_dwell() -> None:
    env = Env(
        settings=scenario_settings(vision_scenarios_dwell_gap_seconds=4.0),
        events=[scenario_event()],
    )
    scenario = env.scenario(dwell_seconds=5.0)

    env.run_cycle()
    assert env.incident(scenario.id).first_seen_at == env.clock.dt()

    env.clock.advance(3)
    env.run_cycle()
    assert env.incident(scenario.id).first_seen_at == datetime.fromtimestamp(T0, tz=UTC)

    env.clock.advance(5)  # пауза 5 > gap 4 — сброс first_seen_at
    env.run_cycle()
    assert env.incident(scenario.id).first_seen_at == env.clock.dt()
    assert env.incident(scenario.id).status == "dwelling"

    env.clock.advance(3)
    env.run_cycle()
    assert env.incident(scenario.id).status == "dwelling"

    env.clock.advance(2)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    assert len(env.telegram.sent_photos) == 2


def test_worker_event_finished_before_dwell_expires() -> None:
    event = scenario_event()
    env = Env(events=[event])
    scenario = env.scenario(dwell_seconds=10.0)

    env.run_cycle()
    assert env.incident(scenario.id).status == "dwelling"
    env.frigate.active_events.clear()
    env.frigate.events_by_id["evt-1"] = scenario_event(end_time=T0 + 2.0)
    env.clock.advance(2)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "expired"
    assert inc.error == "событие завершилось до dwell"
    assert env.telegram.sent_photos == []


def test_worker_event_404_expires_and_frigate_error_keeps_candidate() -> None:
    env = Env(events=[scenario_event()])
    scenario = env.scenario(dwell_seconds=10.0)

    env.run_cycle()
    env.frigate.active_events.clear()
    env.frigate.event_error = FrigateUnavailableError("Frigate не отвечает")
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "dwelling"

    env.frigate.event_error = None
    env.frigate.events_by_id.clear()  # get_event → None (404)
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "expired"
    assert inc.error == "событие не найдено (404)"


def test_worker_event_completed_after_dwell_still_triggers() -> None:
    env = Env(events=[scenario_event()])
    scenario = env.scenario(dwell_seconds=5.0)
    env.run_cycle()  # T0: first_seen_at = T0
    env.frigate.active_events.clear()
    env.frigate.events_by_id["evt-1"] = scenario_event(end_time=T0 + 7.0)
    env.clock.advance(6)  # событие завершилось после набора dwell (T0+5), но воркер ещё не видел
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "confirmed"
    # dwell зафиксирован на first_seen_at + dwell_seconds, а не на времени поздней обработки (M3)
    assert inc.dwell_reached_at == datetime.fromtimestamp(T0 + 5.0, tz=UTC)
    assert inc.message_text is not None
    assert format_local_time(T0 + 5.0, env.settings.house_timezone) in inc.message_text
    assert format_local_time(T0 + 6.0, env.settings.house_timezone) not in inc.message_text
    assert len(env.telegram.sent_photos) == 2


def test_worker_skips_false_positive_and_nonmatching_events() -> None:
    env = Env(
        events=[
            scenario_event("fp", false_positive=True),
            scenario_event("wrong-zone", zones=("yard",)),
            scenario_event("wrong-label", label="car"),
            scenario_event("wrong-camera", camera="outdoor"),
        ]
    )
    scenario = env.scenario()
    env.run_cycle()
    assert asyncio.run(env.store.list_active_incidents()) == []
    assert asyncio.run(env.store.get_incident_by_event(scenario.id, "fp")) is None


def test_worker_cooldown_suppresses_second_incident() -> None:
    env = Env(events=[scenario_event("evt-1")])
    scenario = env.scenario(dwell_seconds=1.0, cooldown_seconds=100.0)

    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id, "evt-1").status == "confirmed"
    assert len(env.telegram.sent_photos) == 2

    env.frigate.active_events.append(scenario_event("evt-2", start_time=env.clock.now))
    env.frigate.events_by_id["evt-2"] = env.frigate.active_events[-1]
    env.run_cycle()  # первое наблюдение evt-2
    env.clock.advance(1)
    env.run_cycle()  # dwell достигнут, но cooldown активен
    second = env.incident(scenario.id, "evt-2")
    assert second.status == "suppressed"
    assert second.error == "кулдаун активен"
    assert len(env.telegram.sent_photos) == 2


def test_worker_cancels_active_candidate_on_version_change_and_disable() -> None:
    env = Env(events=[scenario_event("evt-1")])
    scenario = env.scenario(dwell_seconds=10.0)
    env.run_cycle()
    assert env.incident(scenario.id, "evt-1").status == "dwelling"

    # Обновление сценария → config_version+1; активный кандидат отменяется
    env.clock.advance(1)
    asyncio.run(env.store.update_scenario(scenario.id, draft(name="v2", dwell_seconds=10.0)))
    env.run_cycle()
    assert env.incident(scenario.id, "evt-1").status == "cancelled"
    assert env.telegram.sent_photos == []

    # Отключение сценария → новый активный кандидат тоже отменяется
    env.frigate.active_events.append(scenario_event("evt-2", start_time=env.clock.now))
    env.frigate.events_by_id["evt-2"] = env.frigate.active_events[-1]
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id, "evt-2").status == "dwelling"
    updated = asyncio.run(env.store.get_scenario(scenario.id))
    assert updated is not None
    asyncio.run(
        env.store.update_scenario(scenario.id, draft(name="v3", dwell_seconds=10.0, enabled=False))
    )
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id, "evt-2").status == "cancelled"


# --- Vision-проверки ---


def test_worker_vision_confirmation_uses_fresh_time_after_llm() -> None:
    class AdvancingAI(ScriptedAI):
        async def analyze_image(self, image: bytes, mime_type: str, question: str) -> str:
            env.clock.advance(30)  # долгий LLM-вызов
            return await super().analyze_image(image, mime_type, question)

    ai = AdvancingAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, cooldown_seconds=100.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()  # T0+1: dwell → vision; LLM сдвигает часы до T0+31
    inc = env.incident(scenario.id)
    assert inc.status == "confirmed"
    assert inc.vision_attempted_at == datetime.fromtimestamp(T0 + 1.0, tz=UTC)
    assert inc.updated_at == env.clock.dt()
    stored = asyncio.run(env.store.get_scenario(scenario.id))
    assert stored is not None
    assert stored.last_triggered_at == env.clock.dt()
    assert all(d.next_attempt_at == env.clock.dt() for d in env.deliveries())


def test_worker_vision_confirmed_full_frame_for_llm_and_crop_delivery() -> None:
    raw = '{"match": true, "confidence": 0.92, "reason": "человек виден"}'
    ai = ScriptedAI([raw])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(
        dwell_seconds=1.0,
        vision_prompt="Есть ли человек в кадре?",
        notification_template="{name}: {label} ({confidence})",
    )

    env.run_cycle()  # T0: observation
    env.clock.advance(1)
    env.run_cycle()  # dwell → vision_pending → фоновая LLM → confirmed + deliveries
    inc = env.incident(scenario.id)
    assert inc.status == "confirmed"
    assert inc.vision_match is True
    assert inc.vision_confidence == 0.92
    assert inc.vision_reason == "человек виден"
    assert inc.vision_attempted_at == env.clock.dt()
    assert inc.message_text == "Человек в зале: человек (0.92)"

    assert len(ai.image_calls) == 1
    image, mime_type, question = ai.image_calls[0]
    assert mime_type == "image/jpeg"
    assert question == build_vision_question("Есть ли человек в кадре?")
    # В vision уходит полный кадр события (200x100), не кроп по bbox.
    assert image == DEFAULT_SNAPSHOT
    assert decode_image(image).size == (200, 100)
    # Vision-доставки созданы в фоне после доставки цикла — отправляются следующим циклом.
    assert len(env.deliveries()) == 2
    assert env.telegram.sent_photos == []
    env.run_cycle()
    assert len(env.telegram.sent_photos) == 2
    assert env.telegram.sent_photos[0][2] == "Человек в зале: человек (0.92)"
    # Доставка — по-прежнему кроп по bbox (60x60), зафиксирован без повторного снимка.
    assert env.frigate.snapshot_requests == ["evt-1"]
    delivered = env.telegram.sent_photos[0][1]
    assert decode_image(delivered).size == (60, 60)
    assert delivered != image


def test_worker_vision_full_frame_sent_to_llm_and_crop_to_delivery() -> None:
    snapshot = make_image(320, 160)
    ai = ScriptedAI(['{"match": true, "confidence": 0.9, "reason": "ок"}'])
    env = Env(events=[scenario_event()], snapshots={"evt-1": snapshot}, ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    image, mime_type, _ = ai.image_calls[0]
    assert image == snapshot
    assert mime_type == "image/jpeg"
    assert decode_image(image).size == (320, 160)
    env.run_cycle()
    delivered = env.telegram.sent_photos[0][1]
    # bbox (0.4..0.6, 0.3..0.7) + запас 25%: 64 px + 2*16 = 96x96.
    assert decode_image(delivered).size == (96, 96)
    assert env.frigate.snapshot_requests == ["evt-1"]


@pytest.mark.parametrize(
    ("ai_result", "expected_status", "expected_error"),
    [
        ('{"match": true, "confidence": 0.79, "reason": "может быть"}', "unknown", "уверенность"),
        ('{"match": false, "confidence": 0.99, "reason": "нет"}', "rejected", None),
        ('{"match": null, "confidence": 0.5, "reason": "не понял"}', "unknown", "однозначного"),
        (
            '```json\n{"match": true, "confidence": 0.99, "reason": "x"}\n```',
            "unknown",
            "невалидный",
        ),
        ("{not-json", "unknown", "невалидный"),
    ],
)
def test_worker_vision_outcomes(
    ai_result: str, expected_status: str, expected_error: str | None
) -> None:
    ai = ScriptedAI([ai_result])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")

    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == expected_status
    if expected_error is not None:
        assert inc.error is not None and expected_error in inc.error
    assert env.telegram.sent_photos == []


def test_worker_vision_match_false_stores_fields() -> None:
    ai = ScriptedAI(['{"match": false, "confidence": 0.99, "reason": "не тот объект"}'])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "rejected"
    assert inc.vision_match is False
    assert inc.vision_confidence == 0.99
    assert inc.vision_reason == "не тот объект"
    assert inc.vision_attempted_at is not None


@pytest.mark.parametrize(
    "error",
    [
        AIUnavailableError("LLM не отвечает"),
        TimeoutError("timeout"),
        RuntimeError("неожиданный сбой"),
    ],
)
def test_worker_vision_llm_errors_become_unknown(error: Exception) -> None:
    ai = ScriptedAI([error])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "unknown"
    assert inc.error is not None and "ошибка LLM" in inc.error
    assert inc.vision_attempted_at is not None
    assert env.telegram.sent_photos == []


def test_worker_vision_failure_does_not_block_other_incident() -> None:
    ai = ScriptedAI(
        [AIUnavailableError("сбой"), '{"match": true, "confidence": 0.95, "reason": "ок"}']
    )
    env = Env(
        events=[scenario_event("evt-1")],
        ai=ai,
    )
    scenario = env.scenario(dwell_seconds=2.0, vision_prompt="Проверь")
    env.run_cycle()  # T0: evt-1 observed
    env.clock.advance(1)
    env.frigate.active_events.append(scenario_event("evt-2", start_time=env.clock.now))
    env.frigate.events_by_id["evt-2"] = env.frigate.active_events[-1]
    env.frigate.snapshots["evt-2"] = DEFAULT_SNAPSHOT
    env.run_cycle()  # T0+1: evt-2 observed; evt-1 elapsed 1 < 2
    env.clock.advance(1)
    env.run_cycle()  # T0+2: evt-1 reaches dwell → LLM fails
    assert env.incident(scenario.id, "evt-1").status == "unknown"
    env.clock.advance(1)
    env.run_cycle()  # T0+3: evt-2 reaches dwell → LLM confirmed
    assert env.incident(scenario.id, "evt-2").status == "confirmed"
    assert len(ai.image_calls) == 2


def test_worker_vision_allowlist_blocks_camera_without_image_call() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.99, "reason": "ок"}'])
    env = Env(
        settings=scenario_settings(cloud_vision_cameras=frozenset()),
        events=[scenario_event()],
        ai=ai,
    )
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "unknown"
    assert inc.error is not None and "не разрешена" in inc.error
    assert ai.image_calls == []
    assert env.frigate.snapshot_requests == []
    assert env.telegram.sent_photos == []


def test_worker_vision_missing_box_sends_full_frame_to_llm_and_delivery() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.99, "reason": "ок"}'])
    env = Env(events=[scenario_event(box=None)], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "confirmed"
    assert len(ai.image_calls) == 1
    assert ai.image_calls[0][0] == DEFAULT_SNAPSHOT
    assert ai.image_calls[0][1] == "image/jpeg"
    assert env.frigate.snapshot_requests == ["evt-1"]
    assert env.telegram.sent_photos == []
    env.run_cycle()
    assert len(env.telegram.sent_photos) == 2
    assert all(photo[1] == DEFAULT_SNAPSHOT for photo in env.telegram.sent_photos)
    assert env.frigate.snapshot_requests == ["evt-1"]


def test_worker_vision_complete_snapshot_check_blocks_llm() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.99, "reason": "ок"}'])
    env = Env(events=[scenario_event()], snapshots={"evt-1": b"not-an-image"}, ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "unknown"
    assert inc.vision_attempted_at is None
    assert ai.image_calls == []
    assert env.telegram.sent_photos == []


def test_worker_vision_truncated_jpeg_rejected_before_llm_and_budget() -> None:
    # Валидный заголовок JPEG (200x100), но битое тело: отклоняется до LLM
    # и не расходует почасовой бюджет vision-проверок.
    broken = DEFAULT_SNAPSHOT[: len(DEFAULT_SNAPSHOT) // 2]
    ai = ScriptedAI(['{"match": true, "confidence": 0.99, "reason": "ок"}'])
    env = Env(
        settings=scenario_settings(vision_scenarios_max_vision_calls_per_hour=1),
        events=[scenario_event("evt-1"), scenario_event("evt-2")],
        snapshots={"evt-1": broken, "evt-2": DEFAULT_SNAPSHOT},
        ai=ai,
    )
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    broken_inc = env.incident(scenario.id, "evt-1")
    assert broken_inc.status == "unknown"
    assert broken_inc.vision_attempted_at is None
    valid_inc = env.incident(scenario.id, "evt-2")
    assert valid_inc.status == "confirmed"
    assert valid_inc.vision_attempted_at is not None
    assert len(ai.image_calls) == 1
    assert ai.image_calls[0][0] == DEFAULT_SNAPSHOT


def test_worker_vision_delivery_crop_error_falls_back_to_full_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_crop(*args: object, **kwargs: object) -> bytes:
        raise CropError("кроп не удался")

    monkeypatch.setattr("ai_house.vision_scenarios.crop_snapshot", fail_crop)
    ai = ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    assert ai.image_calls[0][0] == DEFAULT_SNAPSHOT
    env.run_cycle()
    assert len(env.telegram.sent_photos) == 2
    assert all(photo[1] == DEFAULT_SNAPSHOT for photo in env.telegram.sent_photos)
    warnings = _debug_by_message(env, "Ошибка подготовки кропа для доставки")
    assert len(warnings) == 1
    assert warnings[0].details["error_type"] == "CropError"


def test_worker_vision_snapshot_unavailable_waits_next_cycle() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'])
    env = Env(events=[scenario_event()], snapshots={}, ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()  # снимка ещё нет (None) — остаётся vision_pending
    inc = env.incident(scenario.id)
    assert inc.status == "vision_pending"
    assert inc.vision_attempted_at is None
    assert ai.image_calls == []

    env.frigate.snapshots["evt-1"] = DEFAULT_SNAPSHOT
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    assert len(ai.image_calls) == 1


def test_worker_vision_budget_one_call_per_hour() -> None:
    ai = ScriptedAI(
        [
            '{"match": true, "confidence": 0.95, "reason": "ок"}',
            '{"match": true, "confidence": 0.95, "reason": "ок"}',
        ]
    )
    env = Env(
        settings=scenario_settings(vision_scenarios_max_vision_calls_per_hour=1),
        events=[scenario_event("evt-1"), scenario_event("evt-2")],
        ai=ai,
    )
    env.frigate.snapshots["evt-2"] = DEFAULT_SNAPSHOT
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    statuses = {
        env.incident(scenario.id, "evt-1").status,
        env.incident(scenario.id, "evt-2").status,
    }
    assert statuses == {"confirmed", "unknown"}
    assert len(ai.image_calls) == 1
    unknown = next(
        inc
        for inc in (env.incident(scenario.id, "evt-1"), env.incident(scenario.id, "evt-2"))
        if inc.status == "unknown"
    )
    assert unknown.error is not None and "бюджет" in unknown.error


def test_worker_vision_restart_with_attempted_timestamp_marks_unknown_without_call() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.99, "reason": "ок"}'])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    # Имитируем зависший после рестарта vision_pending с уже проставленной попыткой
    inc = env.incident(scenario.id)
    asyncio.run(env.store.reach_dwell(inc.id, env.clock.dt()))
    asyncio.run(env.store.set_vision_pending(inc.id, env.clock.dt()))
    assert asyncio.run(
        env.store.claim_vision_attempt(
            inc.id, env.clock.dt(), env.clock.dt() - timedelta(hours=1), 20
        )
    )
    env.clock.advance(1)
    env.run_cycle()
    stored = env.incident(scenario.id)
    assert stored.status == "unknown"
    assert stored.error is not None and "прервана" in stored.error
    assert ai.image_calls == []
    assert env.frigate.snapshot_requests == []


def test_worker_notify_missing_box_sends_full_event_snapshot() -> None:
    # data.box=None у Frigate: без кропа отправляется полный снимок события (M6).
    env = Env(events=[scenario_event(box=None)])
    scenario = env.scenario(dwell_seconds=1.0)
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    assert len(env.telegram.sent_photos) == 2
    assert env.telegram.sent_photos[0][1] == DEFAULT_SNAPSHOT  # полный кадр 200x100, не кроп
    deliveries = env.deliveries()
    assert len(deliveries) == 2
    assert all(d.status == "sent" for d in deliveries)
    assert env.frigate.snapshot_requests == ["evt-1"]


def test_worker_notify_crop_error_sends_full_event_snapshot() -> None:
    # Ошибка кропа (повреждённый снимок) — полный снимок события, не latest.jpg.
    corrupted = b"not-an-image"
    env = Env(events=[scenario_event()], snapshots={"evt-1": corrupted})
    latest = make_image(320, 240)
    env.frigate.latest_frames["living_room"] = latest
    scenario = env.scenario(dwell_seconds=1.0)
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    assert len(env.telegram.sent_photos) == 2
    assert env.telegram.sent_photos[0][1] == corrupted
    assert env.frigate.latest_jpeg_requests == []
    assert all(d.status == "sent" for d in env.deliveries())


def test_worker_notify_missing_snapshot_falls_back_to_latest_jpeg() -> None:
    env = Env(events=[scenario_event()], snapshots={})
    latest = make_image(320, 240)
    env.frigate.latest_frames["living_room"] = latest
    scenario = env.scenario(dwell_seconds=1.0)
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    assert len(env.telegram.sent_photos) == 2
    assert env.telegram.sent_photos[0][1] == latest
    assert env.frigate.snapshot_requests == ["evt-1"]
    assert env.frigate.latest_jpeg_requests == ["living_room"]
    assert all(d.status == "sent" for d in env.deliveries())


def test_worker_notify_no_snapshot_and_no_frame_retries_then_fails() -> None:
    frigate = FakeScenarioFrigate(
        [scenario_event()],
        {},
        latest_jpeg_error=FrigateUnavailableError("свежий кадр недоступен"),
    )
    env = Env(
        settings=scenario_settings(vision_scenarios_max_attempts=2),
        frigate=frigate,
    )
    scenario = env.scenario(dwell_seconds=1.0)
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    deliveries = env.deliveries()
    assert len(deliveries) == 2
    assert all(d.status == "pending" and d.attempts == 1 for d in deliveries)
    assert env.telegram.sent_photos == []
    env.clock.advance(5)
    env.run_cycle()
    deliveries = env.deliveries()
    assert all(d.status == "failed" and d.attempts == 2 for d in deliveries)
    # Недоступный источник закэширован на батч: снимок/кадр запрошены один раз за цикл.
    assert frigate.snapshot_requests == ["evt-1", "evt-1"]
    assert frigate.latest_jpeg_requests == ["living_room", "living_room"]


# --- Доставка: retry/429/ошибки ---


def confirm_notify(env: Env, **scenario_overrides: object) -> CameraScenario:
    scenario = env.scenario(dwell_seconds=1.0, **scenario_overrides)
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    return scenario


def test_worker_delivers_only_telegram_and_does_not_take_voice() -> None:
    class RecordingStore(InMemoryScenarioStore):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.due_channels: list[str | None] = []

        async def due_deliveries(self, now, channel=None, limit=50):
            self.due_channels.append(channel)
            return await super().due_deliveries(now, channel=channel, limit=limit)

    clock = FakeClock()
    store = RecordingStore(clock=clock.dt)
    env = Env(events=[scenario_event()], store=store)
    env.clock = clock
    env.worker = VisionScenarioWorker(
        settings=env.settings,
        frigate=env.frigate,
        telegram=env.telegram,
        store=store,
        ai=None,
        clock=clock,
    )
    scenario = add_scenario(store, dwell_seconds=1.0, actions=("telegram", "voice"))
    env.run_cycle()
    clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    incident_id = env.incident(scenario.id).id
    assert len(env.telegram.sent_photos) == 2
    assert store.due_channels
    assert set(store.due_channels) == {"telegram"}
    deliveries = [d for d in env.deliveries() if d.incident_id == incident_id]
    assert sorted((d.channel, d.chat_id, d.status, d.attempts) for d in deliveries) == [
        ("telegram", CHAT_A, "sent", 0),
        ("telegram", CHAT_B, "sent", 0),
        ("voice", None, "pending", 0),
    ]


def test_worker_delivery_caption_truncated_to_telegram_limit() -> None:
    env = Env(events=[scenario_event()])
    env.scenario(
        name="и" * 100,
        dwell_seconds=1.0,
        notification_template="я" * 1000 + " {name}",
    )
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert len(env.telegram.sent_photos) == 2
    assert all(len(caption) <= 1024 for _, _, caption in env.telegram.sent_photos)
    assert all(caption.endswith("...") for _, _, caption in env.telegram.sent_photos)


def test_worker_delivery_event_uses_actual_truncated_caption() -> None:
    env = Env(events=[scenario_event()])
    scenario = env.scenario(
        name="и" * 100,
        dwell_seconds=1.0,
        notification_template="я" * 1000 + " {name}",
    )
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert len(env.telegram.sent_photos) == 2
    caption = env.telegram.sent_photos[0][2]
    listed = asyncio.run(
        env.store.notification_events.list_recent(env.clock.dt() + timedelta(hours=1), 24, 10)
    )
    assert len(listed) == 1
    event = listed[0]
    assert event.source == "scenario"
    assert event.channel == "telegram"
    assert event.text == caption
    assert event.text.endswith("...")
    incident = env.incident(scenario.id)
    assert event.dedup_key == f"scenario:{incident.id}"
    assert (event.camera, event.zone, event.label) == ("living_room", "indoor", "person")


def test_worker_delivery_one_recipient_failure_does_not_block_other_and_retries() -> None:
    telegram = FakeTelegram(failures={CHAT_A: TelegramUnavailableError("временный сбой")})
    env = Env(events=[scenario_event()], telegram=telegram)
    scenario = confirm_notify(env)

    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B]
    incident_id = env.incident(scenario.id).id
    delivery_a = find_delivery(env, incident_id, chat_id=CHAT_A)
    assert delivery_a.status == "pending"
    assert delivery_a.attempts == 1
    assert delivery_a.next_attempt_at == env.clock.dt() + timedelta(seconds=5)

    telegram.failures.clear()
    env.clock.advance(2)
    env.run_cycle()
    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B]
    env.clock.advance(3)
    env.run_cycle()
    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B, CHAT_A]
    final_a = find_delivery(env, incident_id, chat_id=CHAT_A)
    assert final_a.status == "sent"


def test_worker_delivery_rate_limit_retry_after() -> None:
    telegram = FakeTelegram(
        failures={CHAT_A: TelegramUnavailableError("HTTP 429", retry_after=120.0)}
    )
    env = Env(events=[scenario_event()], telegram=telegram)
    scenario = confirm_notify(env)

    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B]
    delivery_a = next(d for d in env.deliveries() if d.chat_id == CHAT_A)
    assert delivery_a.status == "pending"
    assert delivery_a.attempts == 0  # 429 не расходует попытки
    assert delivery_a.next_attempt_at == env.clock.dt() + timedelta(seconds=120)

    telegram.failures.clear()
    env.clock.advance(119)
    env.run_cycle()
    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B]
    env.clock.advance(1)
    env.run_cycle()
    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B, CHAT_A]
    assert env.incident(scenario.id).status == "confirmed"


def test_worker_delivery_permanent_and_max_attempts_failures() -> None:
    telegram = FakeTelegram(failures={CHAT_A: TelegramAPIError("bad request", error_code=400)})
    env = Env(events=[scenario_event()], telegram=telegram)
    confirm_notify(env)
    delivery_a = next(d for d in env.deliveries() if d.chat_id == CHAT_A)
    assert delivery_a.status == "failed"
    assert delivery_a.attempts == 1
    assert [chat for chat, _, _ in telegram.sent_photos] == [CHAT_B]

    # Исчерпание попыток временной ошибкой → failed
    telegram2 = FakeTelegram(failures={CHAT_A: TelegramUnavailableError("temp")})
    env2 = Env(
        settings=scenario_settings(vision_scenarios_max_attempts=2),
        events=[scenario_event()],
        telegram=telegram2,
    )
    confirm_notify(env2)
    first = next(d for d in env2.deliveries() if d.chat_id == CHAT_A)
    assert first.status == "pending" and first.attempts == 1
    env2.clock.advance(5)
    env2.run_cycle()
    second = next(d for d in env2.deliveries() if d.chat_id == CHAT_A)
    assert second.status == "failed" and second.attempts == 2
    env2.clock.advance(100)
    env2.run_cycle()
    assert find_delivery(env2, second.incident_id, chat_id=CHAT_A).attempts == 2


def test_worker_delivery_snapshot_error_retries_then_succeeds() -> None:
    snapshots = {"evt-1": DEFAULT_SNAPSHOT}
    frigate = FakeScenarioFrigate(
        [scenario_event()],
        snapshots,
        snapshot_errors={"evt-1": FrigateUnavailableError("Frigate не отвечает")},
    )
    env = Env(frigate=frigate)
    confirm_notify(env)
    assert env.telegram.sent_photos == []
    deliveries = env.deliveries()
    assert len(deliveries) == 2
    assert all(d.status == "pending" and d.attempts == 1 for d in deliveries)
    assert all(d.next_attempt_at == env.clock.dt() + timedelta(seconds=5) for d in deliveries)
    # ошибка источника закэширована на батч: снимок запрошен один раз
    assert frigate.snapshot_requests == ["evt-1"]

    frigate.snapshot_errors.clear()
    env.clock.advance(5)
    env.run_cycle()
    assert len(env.telegram.sent_photos) == 2
    assert frigate.snapshot_requests == ["evt-1", "evt-1"]


def test_worker_frigate_events_error_does_not_crash_and_keeps_incident() -> None:
    env = Env(events=[scenario_event()])
    scenario = env.scenario(dwell_seconds=10.0)
    env.run_cycle()
    assert env.incident(scenario.id).status == "dwelling"

    env.frigate.events_error = FrigateUnavailableError("Frigate недоступен")
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "dwelling"
    assert env.frigate.event_requests == []  # при сбое опроса не истекаем кандидатов

    env.frigate.events_error = None
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "dwelling"


def test_worker_poll_failure_does_not_advance_dwell() -> None:
    env = Env(
        settings=scenario_settings(vision_scenarios_dwell_gap_seconds=2.0),
        events=[scenario_event()],
    )
    scenario = env.scenario(dwell_seconds=1.0)
    env.run_cycle()  # T0: observation
    env.frigate.events_error = FrigateUnavailableError("Frigate недоступен")
    env.clock.advance(5)  # дольше dwell и gap
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "dwelling"
    assert inc.dwell_reached_at is None
    stored = asyncio.run(env.store.get_scenario(scenario.id))
    assert stored is not None and stored.last_triggered_at is None
    assert env.telegram.sent_photos == []
    assert env.frigate.event_requests == []

    # После восстановления опроса разрыв > gap сбрасывает dwell, а не подтверждает по старым данным.
    env.frigate.events_error = None
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "dwelling"
    assert inc.first_seen_at == env.clock.dt()
    assert env.telegram.sent_photos == []
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "confirmed"
    assert len(env.telegram.sent_photos) == 2


def test_worker_completed_event_after_gap_expires_not_confirms() -> None:
    env = Env(
        settings=scenario_settings(vision_scenarios_dwell_gap_seconds=2.0),
        events=[scenario_event()],
    )
    scenario = env.scenario(dwell_seconds=5.0)
    env.run_cycle()  # T0
    env.frigate.active_events.clear()
    env.frigate.events_by_id["evt-1"] = scenario_event(end_time=T0 + 7.0)
    env.clock.advance(20)  # простой дольше dwell и gap
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "expired"
    assert inc.error == "наблюдение прервано (разрыв больше dwell gap)"
    assert env.telegram.sent_photos == []


def test_worker_expire_disappeared_limits_event_checks_per_cycle() -> None:
    events = [scenario_event(f"evt-{index:02d}") for index in range(12)]
    env = Env(events=events)
    scenario = env.scenario(dwell_seconds=100.0)
    env.run_cycle()  # наблюдение 12 кандидатов
    assert len(asyncio.run(env.store.list_active_incidents())) == 12
    env.frigate.active_events.clear()
    env.frigate.events_by_id.clear()  # get_event → None (404) для всех
    env.clock.advance(1)
    env.run_cycle()
    assert len(env.frigate.event_requests) == 10  # лимит HTTP get_event за цикл
    assert len(asyncio.run(env.store.list_active_incidents())) == 2
    env.run_cycle()
    assert len(env.frigate.event_requests) == 12
    assert asyncio.run(env.store.list_active_incidents()) == []
    scenarios = asyncio.run(env.store.list_scenarios())
    assert [item.id for item in scenarios] == [scenario.id]


@pytest.mark.parametrize(
    ("first_result", "first_status"),
    [
        ('{"match": false, "confidence": 0.99, "reason": "не тот объект"}', "rejected"),
        ('{"match": true, "confidence": 0.5, "reason": "неуверенно"}', "unknown"),
        ("{not-json", "unknown"),
    ],
)
def test_worker_vision_rejected_or_unknown_does_not_consume_cooldown(
    first_result: str, first_status: str
) -> None:
    ai = ScriptedAI(
        [
            first_result,
            '{"match": true, "confidence": 0.95, "reason": "ок"}',
        ]
    )
    env = Env(events=[scenario_event("evt-1")], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, cooldown_seconds=100.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id, "evt-1").status == first_status
    stored = asyncio.run(env.store.get_scenario(scenario.id))
    assert stored is not None and stored.last_triggered_at is None

    env.frigate.active_events.append(scenario_event("evt-2", start_time=env.clock.now))
    env.frigate.events_by_id["evt-2"] = env.frigate.active_events[-1]
    env.frigate.snapshots["evt-2"] = DEFAULT_SNAPSHOT
    env.run_cycle()  # наблюдение evt-2
    env.clock.advance(1)
    env.run_cycle()  # dwell → vision confirm (cooldown не занят отказом)
    assert env.incident(scenario.id, "evt-2").status == "confirmed"
    stored = asyncio.run(env.store.get_scenario(scenario.id))
    assert stored is not None and stored.last_triggered_at == env.clock.dt()
    env.run_cycle()  # доставка
    assert len(env.telegram.sent_photos) == 2


def test_worker_slow_vision_does_not_block_poll_dwell_or_delivery() -> None:
    class GatedAI:
        def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
            self.started = started
            self.release = release
            self.image_calls = 0

        async def chat(self, messages, tools):  # pragma: no cover - не используется
            raise AssertionError("chat не используется")

        async def analyze_image(self, image: bytes, mime_type: str, question: str) -> str:
            self.image_calls += 1
            self.started.set()
            await self.release.wait()
            return '{"match": true, "confidence": 0.95, "reason": "ок"}'

    async def flow() -> None:
        clock = FakeClock()
        store = InMemoryScenarioStore(clock=clock.dt)
        frigate = FakeScenarioFrigate(
            [
                scenario_event("evt-v", zones=("indoor",)),
                scenario_event("evt-o", camera="outdoor", zones=("yard",)),
            ],
            {"evt-v": DEFAULT_SNAPSHOT},
        )
        telegram = FakeTelegram()
        started = asyncio.Event()
        release = asyncio.Event()
        ai = GatedAI(started, release)
        worker = VisionScenarioWorker(
            settings=scenario_settings(
                telegram_allowed_user_ids=frozenset({CHAT_A}),
                cloud_vision_cameras=frozenset({"living_room"}),
            ),
            frigate=frigate,
            telegram=telegram,
            store=store,
            ai=ai,
            clock=clock,
        )
        vision_scenario = await store.create_scenario(
            draft(
                name="vision",
                camera="living_room",
                zone="indoor",
                dwell_seconds=1.0,
                vision_prompt="Проверь",
            )
        )
        plain_scenario = await store.create_scenario(
            draft(
                name="plain",
                camera="outdoor",
                zone="yard",
                dwell_seconds=1.0,
            )
        )
        await worker.run_once()  # T0: наблюдение обоих событий
        clock.advance(1)
        await worker.run_once()  # dwell: vision_scenario → фоновая LLM, plain → confirm+deliver
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert (await store.get_incident_by_event(vision_scenario.id, "evt-v")).status == (
            "vision_pending"
        )
        plain_incident = await store.get_incident_by_event(plain_scenario.id, "evt-o")
        assert plain_incident is not None and plain_incident.status == "confirmed"
        assert len(telegram.sent_photos) == 1

        # Медленная LLM ещё висит: новый цикл опроса/dwell/доставки завершается быстро.
        new_event = scenario_event(
            "evt-o2", camera="outdoor", zones=("yard",), start_time=clock.now
        )
        frigate.active_events.append(new_event)
        frigate.events_by_id["evt-o2"] = new_event
        await asyncio.wait_for(worker.run_once(), timeout=0.5)  # наблюдение evt-o2
        clock.advance(1)
        await asyncio.wait_for(worker.run_once(), timeout=0.5)
        second_plain = await store.get_incident_by_event(plain_scenario.id, "evt-o2")
        assert second_plain is not None and second_plain.status == "confirmed"
        assert len(telegram.sent_photos) == 2
        assert (
            await store.get_incident_by_event(vision_scenario.id, "evt-v")
        ).status == "vision_pending"

        release.set()
        await worker.wait_for_vision()
        vision_incident = await store.get_incident_by_event(vision_scenario.id, "evt-v")
        assert vision_incident is not None and vision_incident.status == "confirmed"
        assert ai.image_calls == 1

    asyncio.run(flow())


def test_worker_vision_snapshot_wait_timeout_marks_unknown() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'])
    env = Env(
        settings=scenario_settings(vision_scenarios_snapshot_wait_seconds=5.0),
        events=[scenario_event()],
        snapshots={},
        ai=ai,
    )
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()  # dwell_reached_at = T0+1, снимка нет — vision_pending
    assert env.incident(scenario.id).status == "vision_pending"
    env.clock.advance(6)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "unknown"
    assert inc.error is not None and "не получен за 5 с" in inc.error
    assert ai.image_calls == []
    assert env.telegram.sent_photos == []


def test_worker_vision_has_snapshot_false_waits_then_confirms() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'])
    env = Env(events=[scenario_event(has_snapshot=False)], snapshots={}, ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()  # has_snapshot=false, снимка нет — ждём, не unknown (M5)
    inc = env.incident(scenario.id)
    assert inc.status == "vision_pending"
    assert inc.vision_attempted_at is None
    assert env.frigate.snapshot_requests == ["evt-1"]
    assert ai.image_calls == []

    # Frigate публикует снимок и обновляет has_snapshot в событии
    env.frigate.active_events[0] = scenario_event(has_snapshot=True)
    env.frigate.events_by_id["evt-1"] = env.frigate.active_events[0]
    env.frigate.snapshots["evt-1"] = DEFAULT_SNAPSHOT
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "confirmed"
    assert inc.has_snapshot is True
    assert len(ai.image_calls) == 1


def test_worker_vision_has_snapshot_false_times_out_unknown() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'])
    env = Env(
        settings=scenario_settings(vision_scenarios_snapshot_wait_seconds=5.0),
        events=[scenario_event(has_snapshot=False)],
        snapshots={},
        ai=ai,
    )
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()  # dwell_reached_at = T0+1 — ждём снимок до таймаута
    assert env.incident(scenario.id).status == "vision_pending"
    env.clock.advance(6)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "unknown"
    assert inc.error is not None and "не получен за 5 с" in inc.error
    assert ai.image_calls == []
    assert env.telegram.sent_photos == []


def test_worker_snapshot_box_frozen_after_dwell() -> None:
    ai = ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'])
    env = Env(events=[scenario_event()], snapshots={}, ai=ai)
    scenario = env.scenario(dwell_seconds=5.0, vision_prompt="Проверь")
    env.run_cycle()  # T0: box BOX
    new_box = (0.1, 0.1, 0.2, 0.2)
    env.frigate.active_events[0] = scenario_event(box=new_box)
    env.clock.advance(4)
    env.run_cycle()  # до dwell: bbox ещё обновляется
    assert env.incident(scenario.id).snapshot_box == new_box
    env.clock.advance(1)
    env.run_cycle()  # dwell достигнут → vision_pending; снимка нет
    assert env.incident(scenario.id).status == "vision_pending"
    assert env.incident(scenario.id).snapshot_box == new_box
    another_box = (0.3, 0.3, 0.4, 0.4)
    env.frigate.active_events[0] = scenario_event(box=another_box)
    env.clock.advance(1)
    env.run_cycle()
    inc = env.incident(scenario.id)
    assert inc.status == "vision_pending"
    assert inc.snapshot_box == new_box  # bbox заморожен после dwell


def test_worker_vision_reason_truncated_and_time_uses_dwell_moment() -> None:
    long_reason = "я" * 1000
    ai = ScriptedAI([f'{{"match": true, "confidence": 0.95, "reason": "{long_reason}"}}'])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(
        dwell_seconds=1.0,
        vision_prompt="Проверь",
        notification_template="{time}",
    )
    env.run_cycle()
    inc = env.incident(scenario.id)
    dwell_moment = datetime.fromtimestamp(T0 + 1.0, tz=UTC)
    asyncio.run(env.store.reach_dwell(inc.id, dwell_moment))
    asyncio.run(env.store.set_vision_pending(inc.id, dwell_moment))
    env.clock.advance(10)  # поздняя обработка vision
    env.run_cycle()
    stored = env.incident(scenario.id)
    assert stored.status == "confirmed"
    assert stored.vision_reason is not None
    assert len(stored.vision_reason) == 500
    assert stored.vision_reason.endswith("...")
    assert stored.message_text == format_local_time(T0 + 1.0, env.settings.house_timezone)


def test_worker_cancel_db_error_does_not_abort_deliveries() -> None:
    class CancelFailingStore(InMemoryScenarioStore):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.fail_cancel_ids: set[object] = set()

        async def cancel_incident(self, incident_id, now, error=None):
            if incident_id in self.fail_cancel_ids:
                raise DatabaseError("сбой отмены")
            return await super().cancel_incident(incident_id, now, error)

    clock = FakeClock()
    store = CancelFailingStore(clock=clock.dt)
    env = Env(
        events=[
            scenario_event("evt-a", zones=("zone_a",)),
            scenario_event("evt-b", zones=("zone_b",)),
        ],
        store=store,
    )
    # Env создаёт свой clock; подменим на общий для store/worker.
    env.clock = clock
    env.worker = VisionScenarioWorker(
        settings=env.settings,
        frigate=env.frigate,
        telegram=env.telegram,
        store=store,
        ai=None,
        clock=clock,
    )
    scenario1 = add_scenario(store, name="s1", zone="zone_a", dwell_seconds=10.0)
    scenario2 = add_scenario(store, name="s2", zone="zone_b", dwell_seconds=1.0)
    env.run_cycle()
    inc1 = env.incident(scenario1.id, "evt-a")
    store.fail_cancel_ids.add(inc1.id)
    updated = asyncio.run(
        store.update_scenario(
            scenario1.id,
            draft(name="s1-off", zone="zone_a", dwell_seconds=10.0, enabled=False),
        )
    )
    assert updated is not None and updated.enabled is False
    clock.advance(1)
    env.run_cycle()  # reconcile: cancel падает с DatabaseError, но доставка s2 проходит
    assert env.incident(scenario2.id, "evt-b").status == "confirmed"
    assert len(env.telegram.sent_photos) == 2
    assert env.incident(scenario1.id, "evt-a").status == "dwelling"


def test_worker_cleanup_db_error_does_not_abort_deliveries() -> None:
    class CleanupFailingStore(InMemoryScenarioStore):
        async def cleanup(self, retention_days: int, now=None) -> int:
            raise DatabaseError("сбой очистки")

    clock = FakeClock()
    store = CleanupFailingStore(clock=clock.dt)
    scenario = add_scenario(store, dwell_seconds=1.0)
    incident = asyncio.run(
        store.observe_candidate(
            scenario.id, 1, "evt-1", "living_room", "indoor", "person", BOX, clock.dt(), 10.0
        )
    )
    assert incident is not None
    asyncio.run(store.reach_dwell(incident.id, clock.dt()))
    asyncio.run(
        store.mark_confirmed_with_deliveries(incident.id, "Текст", [CHAT_A, CHAT_B], clock.dt())
    )
    telegram = FakeTelegram()
    worker = VisionScenarioWorker(
        settings=scenario_settings(),
        frigate=FakeScenarioFrigate(events=[scenario_event()]),
        telegram=telegram,
        store=store,
        ai=None,
        clock=clock,
    )
    asyncio.run(worker.run_once())
    assert len(telegram.sent_photos) == 2


def test_worker_cleanup_runs_once_per_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env()
    calls: list[int] = []
    original = env.store.cleanup

    async def counting_cleanup(retention_days: int) -> int:
        calls.append(retention_days)
        return await original(retention_days)

    monkeypatch.setattr(env.store, "cleanup", counting_cleanup)
    env.run_cycle()
    env.clock.advance(10)
    env.run_cycle()
    assert calls == [30]
    env.clock.advance(3600)
    env.run_cycle()
    assert calls == [30, 30]


def test_worker_schedule_vision_retrieves_done_task_exception() -> None:
    env = Env()

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        unhandled: list[dict[str, object]] = []
        loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

        async def boom() -> None:
            raise RuntimeError("boom")

        task = asyncio.create_task(boom())
        await asyncio.sleep(0)
        assert task.done()
        env.worker._vision_task = task
        env.worker._schedule_vision([], {})
        assert env.worker._vision_task is None
        del task
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []

    asyncio.run(scenario())


def test_worker_run_forever_stops_and_survives_unexpected_error() -> None:
    env = Env()
    runs = {"count": 0}
    original_run_once = env.worker.run_once

    async def broken_run_once() -> None:
        runs["count"] += 1
        if runs["count"] == 1:
            raise ValueError("неожиданный сбой")
        await original_run_once()

    env.worker.run_once = broken_run_once  # type: ignore[method-assign]

    async def scenario() -> list[float]:
        stop_event = asyncio.Event()
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                stop_event.set()

        await env.worker.run_forever(stop_event=stop_event, sleep=fake_sleep)
        return sleeps

    sleeps = asyncio.run(scenario())
    assert sleeps == [2.0, 2.0, 2.0]
    assert runs["count"] >= 2


def test_worker_no_secrets_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    secret_prompt = "секретный промпт"
    ai = ScriptedAI(['{"match": true, "confidence": 0.9, "reason": "ок"}'])
    env = Env(events=[scenario_event()], ai=ai)
    env.scenario(dwell_seconds=1.0, vision_prompt=secret_prompt)
    with caplog.at_level("DEBUG"):
        env.run_cycle()
        env.clock.advance(1)
        env.run_cycle()
    assert secret_prompt not in caplog.text


# --- Журнал отладки (debug_logs) ---


def _debug_by_message(env: Env, message: str):
    return [entry for entry in env.debug_entries() if entry.message == message]


def test_worker_debug_logs_zone_missed_once_per_event_id() -> None:
    env = Env(events=[scenario_event("evt-cat", label="cat", zones=("yard",))])
    scenario = env.scenario(zone="cat_await", labels=("cat",))

    env.run_cycle()
    env.clock.advance(2)
    env.run_cycle()
    # даже если зона появилась позже, zone_missed для этого event_id уже не дублируется
    env.frigate.active_events[0] = scenario_event(
        "evt-cat", label="cat", zones=("yard", "cat_await")
    )
    env.frigate.events_by_id["evt-cat"] = env.frigate.active_events[0]
    env.run_cycle()

    missed = _debug_by_message(env, "Событие подходит по камере/метке, но нужной зоны нет")
    assert len(missed) == 1
    entry = missed[0]
    assert entry.level == "info"
    assert entry.source == "vision-scenarios"
    assert entry.details["event_id"] == "evt-cat"
    assert entry.details["camera"] == "living_room"
    assert entry.details["label"] == "cat"
    assert entry.details["zones"] == ["yard"]
    assert entry.details["expected_zones"] == [
        {"scenario_id": str(scenario.id), "zone": "cat_await"}
    ]
    # после появления зоны кандидат уже наблюдается
    assert len(_debug_by_message(env, "Кандидат сценария наблюдается")) == 1


def test_worker_debug_marks_bounded_by_lru_and_ttl(monkeypatch) -> None:
    import ai_house.vision_scenarios as vision_module

    monkeypatch.setattr(vision_module, "_DEBUG_MARK_TTL_SECONDS", 5.0)
    monkeypatch.setattr(vision_module, "_DEBUG_MARK_MAX_ENTRIES", 2)
    env = Env(events=[scenario_event()])
    worker = env.worker
    marks = worker._zone_missed_logged

    assert worker._debug_mark_active(marks, "a") is False
    worker._mark_debug_once(marks, "a")
    worker._mark_debug_once(marks, "b")
    assert list(marks) == ["a", "b"]
    worker._mark_debug_once(marks, "c")
    assert list(marks) == ["b", "c"]  # LRU: самая старая отметка вытеснена
    assert worker._debug_mark_active(marks, "b") is True
    assert worker._debug_mark_active(marks, "a") is False

    env.clock.advance(5.0)
    assert worker._debug_mark_active(marks, "b") is False  # TTL истёк
    worker._mark_debug_once(marks, "b")
    assert list(marks) == ["c", "b"]
    assert len(worker._logged_candidates) == 0


def test_worker_debug_logs_full_chain_candidate_dwell_vision_terminal_delivery() -> None:
    raw = '{"match": true, "confidence": 0.92, "reason": "кот виден"}'
    ai = ScriptedAI([raw])
    env = Env(events=[scenario_event()], ai=ai)
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Есть ли кот?")

    env.run_cycle()
    env.run_cycle()  # повторный цикл не дублирует candidate_observed
    candidates = _debug_by_message(env, "Кандидат сценария наблюдается")
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.level == "info"
    assert candidate.details["event_id"] == "evt-1"
    assert candidate.details["scenario_id"] == str(scenario.id)
    assert candidate.details["camera"] == "living_room"
    assert candidate.details["zone"] == "indoor"
    assert candidate.details["label"] == "person"
    assert candidate.details["zones"] == ["indoor"]
    assert candidate.details["dwell_seconds"] == 1.0
    assert candidate.details["has_snapshot"] is True
    assert candidate.details["box"] == list(BOX)

    env.clock.advance(1)
    env.run_cycle()
    messages = env.debug_messages()
    for expected in (
        "Dwell сценария достигнут",
        "Инцидент передан в vision-проверку",
        "Запрос vision-проверки",
        "Ответ vision-проверки",
        "Инцидент сценария подтверждён",
    ):
        assert expected in messages, expected

    requested = _debug_by_message(env, "Запрос vision-проверки")[0]
    assert requested.level == "info"
    assert requested.details["prompt"] == "Есть ли кот?"
    assert requested.details["model"] == env.settings.llm_model
    assert requested.details["min_confidence"] == env.settings.vision_scenarios_min_confidence
    assert requested.details["frame_mode"] == "full"
    assert requested.details["box"] == list(BOX)
    assert requested.details["snapshot_size"] == len(DEFAULT_SNAPSHOT)
    assert requested.details["image_size"] == len(DEFAULT_SNAPSHOT)
    assert requested.details["delivery_size"] > 0
    assert "crop_size" not in requested.details
    assert not any(
        forbidden in requested.details for forbidden in ("image", "base64", "chat_id", "photo")
    )

    response = _debug_by_message(env, "Ответ vision-проверки")[0]
    assert response.details["match"] is True
    assert response.details["confidence"] == 0.92
    assert response.details["reason"] == "кот виден"

    confirmed = _debug_by_message(env, "Инцидент сценария подтверждён")[0]
    assert confirmed.details["status"] == "confirmed"
    assert confirmed.details["reason"] == "vision_match"
    assert confirmed.details["recipients_count"] == 2

    env.run_cycle()  # доставка фото
    sent = _debug_by_message(env, "Доставка сценария отправлена")
    assert len(sent) == 2
    assert {entry.details["recipient_index"] for entry in sent} == {0, 1}
    assert all(entry.level == "info" for entry in sent)
    assert all(entry.details["recipients_count"] == 2 for entry in sent)
    assert all(entry.details["attempts"] == 1 for entry in sent)

    def contains_chat_id(value: object, chat_id: int) -> bool:
        if isinstance(value, dict):
            return any(contains_chat_id(item, chat_id) for item in value.values())
        if isinstance(value, list):
            return any(contains_chat_id(item, chat_id) for item in value)
        return value in (chat_id, str(chat_id))

    for entry in env.debug_entries():
        assert "chat_id" not in entry.details
        assert not contains_chat_id(entry.details, CHAT_A)
        assert not contains_chat_id(entry.details, CHAT_B)


def test_worker_debug_logs_vision_invalid_json_and_llm_error() -> None:
    raw = "x" * 3000
    env = Env(events=[scenario_event()], ai=ScriptedAI([raw]))
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    assert env.incident(scenario.id).status == "unknown"
    invalid = _debug_by_message(env, "Невалидный ответ vision")
    assert len(invalid) == 1
    assert invalid[0].level == "warning"
    assert invalid[0].details["error_type"] == "VisionResponseError"
    assert len(str(invalid[0].details["raw_response"])) <= 2000
    unknown = _debug_by_message(env, "Инцидент сценария завершён: unknown")
    assert unknown[-1].details["reason"] == "invalid_response"

    env2 = Env(events=[scenario_event()], ai=ScriptedAI([AIUnavailableError("нет LLM")]))
    scenario2 = env2.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env2.run_cycle()
    env2.clock.advance(1)
    env2.run_cycle()
    assert env2.incident(scenario2.id).status == "unknown"
    llm_error = _debug_by_message(env2, "Ошибка vision-провайдера")
    assert len(llm_error) == 1
    assert llm_error[0].level == "warning"
    assert llm_error[0].details["error_type"] == "AIUnavailableError"
    assert "нет LLM" not in json.dumps(llm_error[0].details, ensure_ascii=False)
    unknown2 = _debug_by_message(env2, "Инцидент сценария завершён: unknown")
    assert unknown2[-1].details["reason"] == "llm_error"


def test_worker_debug_logs_budget_allowlist_and_snapshot_errors() -> None:
    # Бюджет: второй инцидент получает unknown/budget + warning
    ai = ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}'] * 2)
    env = Env(
        settings=scenario_settings(vision_scenarios_max_vision_calls_per_hour=1),
        events=[scenario_event("evt-1"), scenario_event("evt-2")],
        ai=ai,
    )
    env.frigate.snapshots["evt-2"] = DEFAULT_SNAPSHOT
    scenario = env.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    statuses = {
        env.incident(scenario.id, "evt-1").status,
        env.incident(scenario.id, "evt-2").status,
    }
    assert statuses == {"confirmed", "unknown"}
    budget = _debug_by_message(env, "Исчерпан почасовой бюджет vision-проверок")
    assert budget
    assert all(entry.level == "warning" for entry in budget)
    assert budget[0].details["max_calls"] == 1
    unknown = [e for e in env.debug_entries() if e.message == "Инцидент сценария завершён: unknown"]
    assert any(entry.details["reason"] == "budget" for entry in unknown)

    # Камера вне allowlist
    env2 = Env(
        settings=scenario_settings(cloud_vision_cameras=frozenset()),
        events=[scenario_event()],
        ai=ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}']),
    )
    scenario2 = env2.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env2.run_cycle()
    env2.clock.advance(1)
    env2.run_cycle()
    assert env2.incident(scenario2.id).status == "unknown"
    denied = _debug_by_message(env2, "Камера вне CLOUD_VISION_CAMERAS")
    assert len(denied) == 1
    assert denied[0].level == "warning"
    assert denied[0].details["camera"] == "living_room"
    unknown2 = _debug_by_message(env2, "Инцидент сценария завершён: unknown")
    assert unknown2[-1].details["reason"] == "allowlist"

    # Битый снимок: проверка подготовки полного кадра для vision
    env3 = Env(
        events=[scenario_event()],
        snapshots={"evt-1": b"not-an-image"},
        ai=ScriptedAI(['{"match": true, "confidence": 0.95, "reason": "ок"}']),
    )
    scenario3 = env3.scenario(dwell_seconds=1.0, vision_prompt="Проверь")
    env3.run_cycle()
    env3.clock.advance(1)
    env3.run_cycle()
    assert env3.incident(scenario3.id).status == "unknown"
    snapshot_error = _debug_by_message(env3, "Ошибка подготовки снимка для vision")
    assert len(snapshot_error) == 1
    assert snapshot_error[0].level == "warning"
    assert snapshot_error[0].details["error_type"] == "CropError"
    unknown3 = _debug_by_message(env3, "Инцидент сценария завершён: unknown")
    assert unknown3[-1].details["reason"] == "snapshot_invalid"
    assert env3.ai is not None and env3.ai.image_calls == []


def test_worker_debug_logs_frigate_poll_error_and_recovery() -> None:
    env = Env(events=[scenario_event()])
    scenario = env.scenario(dwell_seconds=10.0)
    env.frigate.events_error = FrigateUnavailableError("Frigate недоступен")
    env.run_cycle()
    failed = _debug_by_message(env, "Ошибка опроса Frigate в сценариях")
    assert len(failed) == 1
    assert failed[0].level == "warning"
    assert failed[0].details == {
        "stage": "get_events",
        "error_type": "FrigateUnavailableError",
    }
    assert "Frigate недоступен" not in json.dumps(failed[0].details, ensure_ascii=False)

    # Смена типа ошибки не скрывается дедупликацией.
    env.frigate.events_error = FrigateResponseError("битый ответ")
    env.clock.advance(1)
    env.run_cycle()
    failed = _debug_by_message(env, "Ошибка опроса Frigate в сценариях")
    assert len(failed) == 2
    assert failed[1].details["error_type"] == "FrigateResponseError"

    env.frigate.events_error = None
    env.run_cycle()
    recovered = _debug_by_message(env, "Опрос Frigate в сценариях восстановлен")
    assert len(recovered) == 1
    assert recovered[0].level == "info"
    incident = asyncio.run(env.store.get_incident_by_event(scenario.id, "evt-1"))
    assert incident is not None and incident.status == "dwelling"


def test_worker_debug_logs_db_errors_do_not_break_cycle() -> None:
    failing_store = InMemoryScenarioStore(failure=DatabaseUnavailableError("секрет БД"))
    env = Env(store=failing_store)
    env.run_cycle()
    entries = env.debug_entries()
    assert [entry.message for entry in entries] == [
        "Сбой хранилища сценариев",
        "Сбой хранилища сценариев",
    ]
    assert all(entry.level == "warning" for entry in entries)
    assert entries[0].details == {
        "stage": "cleanup",
        "error_type": "DatabaseUnavailableError",
    }
    assert entries[1].details == {
        "stage": "list_scenarios",
        "error_type": "DatabaseUnavailableError",
    }
    assert "секрет БД" not in json.dumps([entry.details for entry in entries], ensure_ascii=False)


def test_worker_debug_logs_db_error_type_change_not_hidden_by_dedup() -> None:
    failing_store = InMemoryScenarioStore(failure=DatabaseUnavailableError("секрет БД"))
    env = Env(store=failing_store)
    env.run_cycle()
    first = _debug_by_message(env, "Сбой хранилища сценариев")
    assert [entry.details["error_type"] for entry in first] == [
        "DatabaseUnavailableError",
        "DatabaseUnavailableError",
    ]

    failing_store._failure = DatabaseError("другой сбой")
    env.clock.advance(1)
    env.run_cycle()
    entries = _debug_by_message(env, "Сбой хранилища сценариев")
    assert len(entries) == 3
    assert entries[-1].details == {
        "stage": "list_scenarios",
        "error_type": "DatabaseError",
    }
    assert "секрет БД" not in json.dumps(entries[-1].details, ensure_ascii=False)


def test_worker_debug_logs_telegram_retry_rate_limit_and_failed() -> None:
    telegram = FakeTelegram(
        failures={CHAT_A: TelegramUnavailableError("HTTP 429", retry_after=120.0)}
    )
    env = Env(events=[scenario_event()], telegram=telegram)
    confirm_notify(env)
    retry = _debug_by_message(env, "Повтор доставки сценария")
    assert len(retry) == 1
    assert retry[0].level == "warning"
    assert retry[0].details["reason"] == "rate_limit"
    assert retry[0].details["recipient_index"] == 0
    assert retry[0].details["recipients_count"] == 2
    assert retry[0].details["retry_after"] == 120.0
    assert retry[0].details["attempt"] == 1
    assert "next_attempt_at" in retry[0].details
    assert "chat_id" not in retry[0].details

    # постоянная ошибка Telegram → error delivery_failed
    telegram2 = FakeTelegram(failures={CHAT_A: TelegramAPIError("bad request", error_code=400)})
    env2 = Env(events=[scenario_event()], telegram=telegram2)
    confirm_notify(env2)
    failed = _debug_by_message(env2, "Доставка сценария не удалась")
    assert len(failed) == 1
    assert failed[0].level == "error"
    assert failed[0].details["reason"] == "telegram_rejected"
    assert failed[0].details["error_code"] == 400
    assert failed[0].details["recipient_index"] == 0
    assert "chat_id" not in failed[0].details
    sent = _debug_by_message(env2, "Доставка сценария отправлена")
    assert len(sent) == 1
    assert sent[0].details["recipient_index"] == 1


def test_worker_debug_logs_fallbacks_expired_suppressed_cancelled() -> None:
    # fallback на полный снимок (bbox отсутствует) и свежий кадр (снимка нет)
    env = Env(events=[scenario_event(box=None)])
    confirm_notify(env)
    fallback = _debug_by_message(env, "Доставка сценария: полный снимок события")
    assert fallback and fallback[0].details["reason"] == "no_box"

    env_no_snapshot = Env(events=[scenario_event()], snapshots={})
    confirm_notify(env_no_snapshot)
    fresh = _debug_by_message(env_no_snapshot, "Доставка сценария: свежий кадр камеры")
    assert fresh and fresh[0].details["reason"] == "snapshot_missing"

    # cooldown suppressed
    env_sup = Env(events=[scenario_event("evt-1")])
    env_sup.scenario(dwell_seconds=1.0, cooldown_seconds=100.0)
    env_sup.run_cycle()
    env_sup.clock.advance(1)
    env_sup.run_cycle()
    env_sup.frigate.active_events.append(scenario_event("evt-2", start_time=env_sup.clock.now))
    env_sup.frigate.events_by_id["evt-2"] = env_sup.frigate.active_events[-1]
    env_sup.run_cycle()
    env_sup.clock.advance(1)
    env_sup.run_cycle()
    suppressed = _debug_by_message(env_sup, "Кандидат сценария подавлен кулдауном")
    assert suppressed and suppressed[-1].details["reason"] == "cooldown"

    # cancelled при изменении версии сценария
    env_cancel = Env(events=[scenario_event()])
    scenario_cancel = env_cancel.scenario(dwell_seconds=10.0)
    env_cancel.run_cycle()
    env_cancel.clock.advance(1)
    asyncio.run(
        env_cancel.store.update_scenario(scenario_cancel.id, draft(name="v2", dwell_seconds=10.0))
    )
    env_cancel.run_cycle()
    cancelled = _debug_by_message(env_cancel, "Кандидат сценария отменён")
    assert cancelled and cancelled[0].details["reason"] == "scenario_version_changed"

    # expired 404
    env_exp = Env(events=[scenario_event()])
    env_exp.scenario(dwell_seconds=10.0)
    env_exp.run_cycle()
    env_exp.frigate.active_events.clear()
    env_exp.frigate.events_by_id.clear()
    env_exp.clock.advance(1)
    env_exp.run_cycle()
    expired = _debug_by_message(env_exp, "Кандидат сценария истёк")
    assert expired and expired[0].details["reason"] == "event_not_found"
    assert expired[0].details["event_id"] == "evt-1"


# --- Развязка от обязательного Telegram ---


def _rebuild_worker(
    env: Env,
    *,
    telegram: FakeTelegram | None = None,
    settings: Settings | None = None,
) -> VisionScenarioWorker:
    return VisionScenarioWorker(
        settings=settings or env.settings,
        frigate=env.frigate,
        telegram=telegram,
        store=env.store,
        ai=env.ai,
        clock=env.clock,
        debug_log=env.debug_log,
    )


def test_worker_telegram_not_configured_marks_deliveries_failed() -> None:
    env = Env(events=[scenario_event()])
    env.worker = _rebuild_worker(env, telegram=None)
    scenario = env.scenario(dwell_seconds=1.0, actions=("telegram", "voice"))
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    incident = env.incident(scenario.id)
    assert incident.status == "confirmed"
    deliveries = [d for d in env.deliveries() if d.incident_id == incident.id]
    telegram_deliveries = [d for d in deliveries if d.channel == "telegram"]
    assert len(telegram_deliveries) == 2
    assert all(
        d.status == "failed" and d.last_error == "telegram_not_configured" and d.attempts == 1
        for d in telegram_deliveries
    )
    voice = [d for d in deliveries if d.channel == "voice"]
    assert len(voice) == 1 and voice[0].status == "pending"
    assert env.telegram.sent_photos == []
    failed = _debug_by_message(env, "Доставка сценария не удалась")
    assert len(failed) == 2
    assert all(entry.level == "error" for entry in failed)
    assert all(entry.details["reason"] == "telegram_not_configured" for entry in failed)
    assert all("chat_id" not in entry.details for entry in failed)


def test_worker_voice_only_without_telegram_works() -> None:
    settings = scenario_settings(telegram_allowed_user_ids=frozenset())
    env = Env(settings=settings, events=[scenario_event()])
    env.worker = _rebuild_worker(env, telegram=None, settings=settings)
    scenario = env.scenario(dwell_seconds=1.0, actions=("voice",))
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    incident = env.incident(scenario.id)
    assert incident.status == "confirmed"
    deliveries = [d for d in env.deliveries() if d.incident_id == incident.id]
    assert [(d.channel, d.status) for d in deliveries] == [("voice", "pending")]
    assert env.telegram.sent_photos == []
    assert not _debug_by_message(
        env, "Telegram не настроен — доставка сценария в Telegram пропущена"
    )


def test_worker_telegram_without_recipients_logs_skip() -> None:
    settings = scenario_settings(telegram_allowed_user_ids=frozenset())
    env = Env(settings=settings, events=[scenario_event()])
    env.worker = _rebuild_worker(env, telegram=None, settings=settings)
    scenario = env.scenario(dwell_seconds=1.0, actions=("telegram",))
    env.run_cycle()
    env.clock.advance(1)
    env.run_cycle()
    incident = env.incident(scenario.id)
    assert incident.status == "confirmed"
    assert [d for d in env.deliveries() if d.incident_id == incident.id] == []
    skipped = _debug_by_message(
        env, "Telegram не настроен — доставка сценария в Telegram пропущена"
    )
    assert len(skipped) == 1
    assert skipped[0].level == "warning"
    assert skipped[0].details["reason"] == "telegram_not_configured"
    assert skipped[0].details["status"] == "failed"


class _FakeRunDatabase:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _FakeRunFrigate:
    instances: list[_FakeRunFrigate] = []

    def __init__(self, url: str, timeout: float) -> None:
        self.url = url
        self.timeout = timeout
        self.closed = False
        _FakeRunFrigate.instances.append(self)

    async def aclose(self) -> None:
        self.closed = True


class _FakeRunWorker:
    instances: list[_FakeRunWorker] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.started = 0
        self.closed = 0
        _FakeRunWorker.instances.append(self)

    async def run_forever(self) -> None:
        self.started += 1

    async def aclose(self) -> None:
        self.closed += 1


def _patch_run_deps(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    *,
    telegram_cls: type | None = None,
) -> None:
    import ai_house.vision_scenarios as vision_module

    monkeypatch.setattr(
        vision_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )
    monkeypatch.setattr(vision_module, "Database", _FakeRunDatabase)
    monkeypatch.setattr(vision_module, "FrigateClient", _FakeRunFrigate)
    monkeypatch.setattr(
        vision_module, "PostgresDebugLogStore", lambda database: InMemoryDebugLogStore()
    )
    monkeypatch.setattr(vision_module, "VisionScenarioWorker", _FakeRunWorker)
    if telegram_cls is not None:
        monkeypatch.setattr(vision_module, "TelegramAPI", telegram_cls)


def test_run_without_telegram_starts_worker_and_does_not_call_get_me(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ai_house.vision_scenarios as vision_module

    settings = scenario_settings(
        postgres_password="pg-secret",
        telegram_bot_token="",
        telegram_allowed_user_ids=frozenset({CHAT_A}),
    )
    _patch_run_deps(monkeypatch, settings)

    def forbidden_api(*args: object, **kwargs: object) -> None:
        raise AssertionError("TelegramAPI не должен создаваться без токена")

    monkeypatch.setattr(vision_module, "TelegramAPI", forbidden_api)
    assert vision_module.TelegramAPI is forbidden_api

    code = asyncio.run(vision_module.run())
    assert code == 0
    worker = _FakeRunWorker.instances[-1]
    assert worker.kwargs["telegram"] is None
    assert worker.kwargs["settings"] is settings
    assert worker.started == 1
    assert worker.closed == 1
    assert _FakeRunFrigate.instances[-1].closed is True


def test_run_with_telegram_calls_get_me_and_passes_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ai_house.vision_scenarios as vision_module

    created: list[object] = []

    class FakeTelegramAPI:
        def __init__(self, token: str, *, base_url: str, proxy_url: str | None) -> None:
            self.token = token
            self.base_url = base_url
            self.proxy_url = proxy_url
            self.get_me_calls = 0
            self.closed = False
            created.append(self)

        async def get_me(self) -> dict[str, object]:
            self.get_me_calls += 1
            return {"username": "testbot"}

        async def aclose(self) -> None:
            self.closed = True

    settings = scenario_settings(
        postgres_password="pg-secret",
        telegram_bot_token="123:token",
        telegram_allowed_user_ids=frozenset({CHAT_A}),
    )
    _patch_run_deps(monkeypatch, settings, telegram_cls=FakeTelegramAPI)
    code = asyncio.run(vision_module.run())
    assert code == 0
    api = created[-1]
    assert api.token == "123:token"
    assert api.get_me_calls == 1
    assert api.closed is True
    worker = _FakeRunWorker.instances[-1]
    assert worker.kwargs["telegram"] is api
    assert worker.started == 1


def test_run_with_telegram_get_me_error_returns_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ai_house.vision_scenarios as vision_module

    class FailingTelegramAPI:
        def __init__(self, token: str, *, base_url: str, proxy_url: str | None) -> None:
            self.closed = False

        async def get_me(self) -> dict[str, object]:
            raise TelegramUnavailableError("нет связи")

        async def aclose(self) -> None:
            self.closed = True

    settings = scenario_settings(
        postgres_password="pg-secret",
        telegram_bot_token="123:token",
        telegram_allowed_user_ids=frozenset({CHAT_A}),
    )
    _patch_run_deps(monkeypatch, settings, telegram_cls=FailingTelegramAPI)
    code = asyncio.run(vision_module.run())
    assert code == 1
    worker = _FakeRunWorker.instances[-1]
    assert worker.started == 0
    assert worker.closed == 1


def test_run_disabled_and_without_postgres_exit_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ai_house.vision_scenarios as vision_module

    disabled = scenario_settings(
        vision_scenarios_enabled=False,
        postgres_password="pg-secret",
    )
    monkeypatch.setattr(
        vision_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: disabled),
    )
    assert asyncio.run(vision_module.run()) == 0

    no_pg = scenario_settings(
        vision_scenarios_enabled=True,
        postgres_password="",
        telegram_bot_token="123:token",
        telegram_allowed_user_ids=frozenset({CHAT_A}),
    )
    monkeypatch.setattr(
        vision_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: no_pg),
    )
    assert asyncio.run(vision_module.run()) == 1
