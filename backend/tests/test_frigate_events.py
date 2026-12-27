"""Тесты FrigateClient.get_events / get_event_snapshot / get_latest_jpeg / get_recording_clip
(httpx.MockTransport, без сети)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ai_house.frigate import (
    CameraFrame,
    FrigateClient,
    FrigateEvent,
    FrigateResponseError,
    FrigateUnavailableError,
    RecordingClipUnavailableError,
)

BASE_URL = "http://frigate:5000"


class CountingAsyncByteStream(httpx.AsyncByteStream):
    """Поток из фиксированных чанков со счётчиком прочитанных (m5)."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.read_count = 0

    async def __aiter__(self):
        for chunk in self._chunks:
            self.read_count += 1
            yield chunk

    async def aclose(self) -> None:  # pragma: no cover - заглушка закрытия
        return None


def client(handler) -> FrigateClient:
    return FrigateClient(BASE_URL, 3.0, transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


def event_json(
    event_id: str = "1735219025.123456-abcdef",
    camera: str = "living_room",
    label: str = "person",
    start_time: object = 1_800_000_005.5,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": event_id,
        "camera": camera,
        "label": label,
        "start_time": start_time,
    }
    payload.update(extra)
    return payload


def test_get_events_parses_zones_and_normalized_box() -> None:
    # Frigate 0.18.4 отдаёт data.box как относительный [x, y, w, h]; внутрь
    # события он попадает в формате (x1, y1, x2, y2) = (x, y, x+w, y+h).
    payload = [
        event_json(
            "evt-1",
            zones=["yard"],
            entered_zones=["porch", "yard"],
            data={"box": [0.4, 0.3, 0.2, 0.4]},
        ),
        event_json("evt-2", zones="broken", data={"box": [1, 2, 3]}),
        event_json("evt-3", data={"box": [0, 0, True, 10]}),
        event_json("evt-4", data={"box": [10, 20, 110.5, 220]}),  # пиксели — не нормализовано
        event_json("evt-5", data={"box": [0.5, 0.5, 0.0, 0.7]}),  # w == 0
        event_json("evt-6", data={"box": [0.5, 0.5, 0.5, 0.0]}),  # h == 0
        event_json("evt-7", data={"box": [0.7, 0.3, 0.4, 0.6]}),  # x+w > 1
        event_json("evt-8", data={"box": [-0.5, 0.1, 0.5, 0.5]}),
        event_json("evt-9", data={"box": [0.1, 0.1, 0.5, 1.5]}),
        event_json("evt-10", data={"box": [0.1, 0.1, "x", 0.5]}),
        event_json("evt-11", data={"box": [0.4, 0.3, 0.2, 0.4], "extra": 1}),
        event_json("evt-12", data={"box": [0.5, 0.5, -0.1, 0.2]}),  # w < 0
        event_json("evt-13", data={"box": [0.2, 0.3, 0.3, 0.2]}),
        event_json("evt-14", data=[0.4, 0.3, 0.2, 0.4]),
    ]
    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    by_id = {event.id: event for event in events}
    assert by_id["evt-1"].zones == ("yard", "porch")
    assert by_id["evt-1"].box == pytest.approx((0.4, 0.3, 0.6, 0.7))
    assert by_id["evt-2"].zones == ()
    assert by_id["evt-2"].box is None
    assert by_id["evt-3"].box is None
    assert by_id["evt-4"].box is None
    assert by_id["evt-5"].box is None
    assert by_id["evt-6"].box is None
    assert by_id["evt-7"].box is None
    assert by_id["evt-8"].box is None
    assert by_id["evt-9"].box is None
    assert by_id["evt-10"].box is None
    assert by_id["evt-11"].box == pytest.approx((0.4, 0.3, 0.6, 0.7))
    assert by_id["evt-12"].box is None
    assert by_id["evt-13"].box == pytest.approx((0.2, 0.3, 0.5, 0.5))
    assert by_id["evt-14"].box is None


def test_parse_event_box_live_frigate_relative_xywh_regression() -> None:
    # Живой пример из /api/events Frigate 0.18.4: [x, y, w, h] =
    # [0.1469, 0.3886, 0.1516, 0.6033] → (x1, y1, x+w, y+h).
    payload = [
        event_json(
            "1735219025.123456-live",
            data={"box": [0.1469, 0.3886, 0.1516, 0.6033]},
        )
    ]
    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert len(events) == 1
    assert events[0].box == pytest.approx((0.1469, 0.3886, 0.2985, 0.9919))


def test_get_events_box_clamps_small_epsilon_and_none_data() -> None:
    payload = [
        event_json("clamped", data={"box": [-0.0005, 0.0, 1.0005, 1.0]}),
        event_json("edge", data={"box": [0.8, 0.5, 0.2, 0.5]}),
        event_json("over-edge", data={"box": [0.1, 0.1, 0.9015, 0.5]}),
        event_json("no-data", data=None),
    ]
    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    by_id = {event.id: event for event in events}
    assert by_id["clamped"].box == (0.0, 0.0, 1.0, 1.0)
    assert by_id["edge"].box == pytest.approx((0.8, 0.5, 1.0, 1.0))
    assert by_id["over-edge"].box is None
    assert by_id["no-data"].box is None


def test_get_events_nonfinite_box_returns_none() -> None:
    raw = (
        '[{"id": "nan-box", "camera": "living_room", "label": "person",'
        ' "start_time": 100.0, "data": {"box": [NaN, 0.1, 0.2, 0.3]}},'
        ' {"id": "inf-box", "camera": "living_room", "label": "person",'
        ' "start_time": 101.0, "data": {"box": [0.1, 0.1, Infinity, 0.2]}}]'
    )
    frigate = client(lambda _: httpx.Response(200, text=raw))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert [event.box for event in events] == [None, None]


# --- get_events: запрос и разбор ---


def test_get_events_request_params() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    frigate = client(handler)
    events = run(
        frigate.get_events(
            after=100.5, cameras=["living_room", "outdoor"], labels=["person", "cat"]
        )
    )
    assert events == []
    request = requests[0]
    assert request.url.path == "/api/events"
    params = dict(request.url.params)
    assert params["after"] == "100.5"
    assert params["cameras"] == "living_room,outdoor"
    assert params["labels"] == "person,cat"
    assert params["sort"] == "date_asc"
    assert params["limit"] == "100"


def test_get_events_in_progress_request_params() -> None:
    # Активные события: параметр in_progress=1 (Frigate 0.18 принимает именно
    # 1, не true), без after — без ограничения по возрасту.
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    frigate = client(handler)
    events = run(frigate.get_events(cameras=["living_room"], labels=["person"], in_progress=True))
    assert events == []
    params = dict(requests[0].url.params)
    assert params["in_progress"] == "1"
    assert "after" not in params
    assert params["cameras"] == "living_room"
    assert params["labels"] == "person"
    assert params["sort"] == "date_asc"
    assert params["limit"] == "100"


def test_get_events_parses_end_time_and_in_progress() -> None:
    # Frigate 0.18 не возвращает поля in_progress: активное событие — end_time
    # null/отсутствует, завершённое — число (проверено на живом API 0.18.4).
    payload = [
        event_json("done", end_time=1_800_000_015.5),
        event_json("active-one", end_time=None),
        event_json("no-field"),
        event_json("broken", end_time="soon"),  # битое значение — событие ещё идёт
    ]

    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    by_id = {event.id: event for event in events}
    assert by_id["done"].end_time == 1_800_000_015.5
    assert by_id["done"].in_progress is False
    assert by_id["active-one"].end_time is None
    assert by_id["active-one"].in_progress is True
    assert by_id["no-field"].in_progress is True
    assert by_id["broken"].in_progress is True


def test_get_events_parses_fields() -> None:
    payload = [
        event_json(
            has_snapshot=False,
            false_positive=True,
            top_score=0.87,
            end_time=None,
            zones=[],
            sub_label=None,
        )
    ]

    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert events == [
        FrigateEvent(
            id="1735219025.123456-abcdef",
            camera="living_room",
            label="person",
            start_time=1_800_000_005.5,
            has_snapshot=False,
            false_positive=True,
            top_score=0.87,
        )
    ]


def test_get_events_defaults_for_missing_optional_fields() -> None:
    frigate = client(lambda _: httpx.Response(200, json=[event_json()]))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert events[0].has_snapshot is True
    assert events[0].false_positive is False
    assert events[0].top_score is None


def test_get_events_int_start_time_and_top_score() -> None:
    payload = [event_json(start_time=1_800_000_010, top_score=1)]

    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert events[0].start_time == 1_800_000_010.0
    assert events[0].top_score == 1.0


def test_get_events_sorted_by_start_time_and_id() -> None:
    # Ответ в обратном порядке — клиент обязан отдавать (start_time, id).
    payload = [
        event_json("b-late", start_time=20.0),
        event_json("a-late", start_time=20.0),
        event_json("early", start_time=10.0),
    ]

    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert [event.id for event in events] == ["early", "a-late", "b-late"]


def test_get_events_deduplicates_by_id() -> None:
    payload = [event_json("dup"), event_json("dup", start_time=99.0)]

    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert len(events) == 1
    assert events[0].start_time == 1_800_000_005.5  # первый экземпляр, не «свежий» дубликат


@pytest.mark.parametrize(
    "item",
    [
        "не словарь",
        42,
        None,
        {},  # нет id/camera/label/start_time
        event_json(event_id=""),  # пустой id
        event_json(camera=123),
        event_json(label=None),
        event_json(start_time="1723456789.5"),  # строка вместо числа
        event_json(start_time=True),  # bool — подтип int, но не время
        event_json(start_time=None),
    ],
)
def test_get_events_skips_broken_items(item: object) -> None:
    payload = [item, event_json("good-one")]  # битый элемент не мешает валидному

    frigate = client(lambda _: httpx.Response(200, json=payload))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert [event.id for event in events] == ["good-one"]


def test_get_events_all_items_broken_returns_empty() -> None:
    payload = ["битый", {"id": "x"}]

    frigate = client(lambda _: httpx.Response(200, json=payload))
    assert run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"])) == []


def test_get_events_nan_start_time_skipped() -> None:
    # json.loads понимает литерал NaN — такое событие не должно проходить.
    # Ответ задаём текстом: httpx не умеет сериализовать NaN сам.
    raw = '[{"id": "nan-event", "camera": "living_room", "label": "person", "start_time": NaN}]'
    frigate = client(lambda _: httpx.Response(200, text=raw))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert events == []


def test_get_events_response_not_list_raises() -> None:
    frigate = client(lambda _: httpx.Response(200, json={"events": []}))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))


def test_get_events_invalid_json_raises() -> None:
    frigate = client(lambda _: httpx.Response(200, text="не json"))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))


@pytest.mark.parametrize("status", (500, 503, 404))
def test_get_events_http_error_raises_unavailable(status: int) -> None:
    frigate = client(lambda _, status=status: httpx.Response(status, json={}))
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))


def test_get_events_network_error_raises_unavailable() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    frigate = client(handler)
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))


# --- get_event_snapshot ---


def test_get_event_snapshot_success() -> None:
    requests: list[httpx.Request] = []
    image = b"\xff\xd8jpeg-bytes\xff\xd9"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=image, headers={"Content-Type": "image/jpeg"})

    frigate = client(handler)
    frame = run(frigate.get_event_snapshot("1735219025.123456-abcdef"))
    assert frame == CameraFrame(data=image, mime_type="image/jpeg")
    request = requests[0]
    assert request.url.path == "/api/events/1735219025.123456-abcdef/snapshot.jpg"
    assert dict(request.url.params) == {"bbox": "0", "crop": "0", "quality": "90"}


def test_get_event_snapshot_urlencodes_event_id() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"jpg")

    frigate = client(handler)
    run(frigate.get_event_snapshot("weird id/with?specials"))
    # url.path показывает декодированный путь; проверяем «проводной» вариант
    raw_path = requests[0].url.raw_path.decode().split("?", 1)[0]
    assert raw_path == "/api/events/weird%20id%2Fwith%3Fspecials/snapshot.jpg"


def test_get_event_snapshot_404_returns_none() -> None:
    # 404 — «снимка ещё нет/нет»: это ожидаемое состояние свежего события.
    frigate = client(
        lambda _: httpx.Response(404, json={"success": False, "message": "Snapshot not available"})
    )
    assert run(frigate.get_event_snapshot("missing")) is None


def test_get_event_snapshot_offline_header_raises_unavailable() -> None:
    frigate = client(
        lambda _: httpx.Response(200, content=b"jpg", headers={"X-Frigate-Offline": "true"})
    )
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_event_snapshot("offline-event"))


@pytest.mark.parametrize("status", (500, 503, 400))
def test_get_event_snapshot_http_error_raises_unavailable(status: int) -> None:
    frigate = client(lambda _, status=status: httpx.Response(status, json={}))
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_event_snapshot("event"))


def test_get_event_snapshot_empty_body_raises_response_error() -> None:
    frigate = client(lambda _: httpx.Response(200, content=b""))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_event_snapshot("event"))


def test_get_event_snapshot_content_type_default_jpeg() -> None:
    frigate = client(lambda _: httpx.Response(200, content=b"jpg"))  # без Content-Type
    frame = run(frigate.get_event_snapshot("event"))
    assert frame is not None
    assert frame.mime_type == "image/jpeg"


def test_get_event_snapshot_network_error_raises_unavailable() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    frigate = client(handler)
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_event_snapshot("event"))


# --- get_latest_jpeg (для фото свежих эпизодов) ---

STATS_ONLINE = {"cameras": {"living_room": {"camera_fps": 5}}}


def test_get_latest_jpeg_success() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/stats":
            return httpx.Response(200, json=STATS_ONLINE)
        return httpx.Response(200, content=b"jpeg-bytes", headers={"Content-Type": "image/jpeg"})

    frigate = client(handler)
    frame = run(frigate.get_latest_jpeg("living_room"))
    assert frame == CameraFrame(data=b"jpeg-bytes", mime_type="image/jpeg")
    paths = [request.url.path for request in requests]
    assert paths[0] == "/api/stats"  # камера проверяется перед кадром
    assert paths[1] == "/api/living_room/latest.jpg"


def test_get_latest_jpeg_404_falls_back_to_webp() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/stats":
            return httpx.Response(200, json=STATS_ONLINE)
        if request.url.path == "/api/living_room/latest.jpg":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, content=b"webp-bytes", headers={"Content-Type": "image/webp"})

    frigate = client(handler)
    frame = run(frigate.get_latest_jpeg("living_room"))
    assert frame == CameraFrame(data=b"webp-bytes", mime_type="image/webp")


def test_get_latest_jpeg_offline_header_raises_camera_unavailable() -> None:
    from ai_house.frigate import CameraUnavailableError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/stats":
            return httpx.Response(200, json=STATS_ONLINE)
        return httpx.Response(200, content=b"jpg", headers={"X-Frigate-Offline": "true"})

    frigate = client(handler)
    with pytest.raises(CameraUnavailableError):
        run(frigate.get_latest_jpeg("living_room"))


@pytest.mark.parametrize("status", (500, 503, 400))
def test_get_latest_jpeg_http_error_raises_unavailable(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/stats":
            return httpx.Response(200, json=STATS_ONLINE)
        return httpx.Response(status, json={})

    frigate = client(handler)
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_latest_jpeg("living_room"))


def test_get_latest_jpeg_empty_body_raises_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/stats":
            return httpx.Response(200, json=STATS_ONLINE)
        return httpx.Response(200, content=b"")

    frigate = client(handler)
    with pytest.raises(FrigateResponseError):
        run(frigate.get_latest_jpeg("living_room"))


def test_get_latest_jpeg_unknown_camera_raises_camera_unavailable() -> None:
    from ai_house.frigate import CameraUnavailableError

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/stats":
            return httpx.Response(200, json=STATS_ONLINE)
        return httpx.Response(200, content=b"jpg")

    frigate = client(handler)
    with pytest.raises(CameraUnavailableError):
        run(frigate.get_latest_jpeg("outdoor"))  # нет в статистике


def test_get_latest_jpeg_network_error_raises_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/stats":
            return httpx.Response(200, json=STATS_ONLINE)
        raise httpx.ConnectError("connection refused")

    frigate = client(handler)
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_latest_jpeg("living_room"))


# --- get_recording_clip (клип записи за диапазон эпизода) ---


def test_get_recording_clip_success_and_url_format() -> None:
    requests: list[httpx.Request] = []
    clip = b"\x00\x00\x00\x18ftypmp42" + b"x" * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=clip, headers={"Content-Type": "video/mp4"})

    frigate = client(handler)
    data = run(frigate.get_recording_clip("living_room", 100.5, 160.25))
    assert data == clip
    # путь: /api/{camera}/start/{start:.3f}/end/{end:.3f}/clip.mp4
    raw_path = requests[0].url.raw_path.decode().split("?", 1)[0]
    assert raw_path == "/api/living_room/start/100.500/end/160.250/clip.mp4"


def test_get_recording_clip_urlencodes_camera() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"mp4")

    frigate = client(handler)
    run(frigate.get_recording_clip("front yard", 1.0, 2.0))
    raw_path = requests[0].url.raw_path.decode().split("?", 1)[0]
    assert raw_path == "/api/front%20yard/start/1.000/end/2.000/clip.mp4"


def test_get_recording_clip_no_recordings_raises_unavailable_clip() -> None:
    # Frigate отдаёт HTTP 400 «No recordings found», пока сегменты записи
    # не сохранены — это ожидаемое состояние свежего эпизода.
    frigate = client(
        lambda _: httpx.Response(400, text="No recordings found: 2026-12-26 03:00 to 03:01")
    )
    with pytest.raises(RecordingClipUnavailableError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


def test_get_recording_clip_404_no_recordings_raises_unavailable_clip() -> None:
    frigate = client(lambda _: httpx.Response(404, text="No recordings found"))
    with pytest.raises(RecordingClipUnavailableError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


def test_get_recording_clip_400_other_text_raises_unavailable() -> None:
    frigate = client(lambda _: httpx.Response(400, text="invalid range"))
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


def test_get_recording_clip_404_other_text_raises_unavailable() -> None:
    frigate = client(lambda _: httpx.Response(404, text="camera not found"))
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


@pytest.mark.parametrize("status", (500, 503))
def test_get_recording_clip_server_error_raises_unavailable(status: int) -> None:
    frigate = client(lambda _, status=status: httpx.Response(status, json={}))
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


def test_get_recording_clip_empty_body_raises_response_error() -> None:
    frigate = client(lambda _: httpx.Response(200, content=b""))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


def test_get_recording_clip_exceeds_max_bytes_raises_response_error() -> None:
    big = b"x" * 2048
    frigate = client(lambda _: httpx.Response(200, content=big))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0, max_bytes=1024))


def test_get_recording_clip_stops_reading_chunks_at_limit() -> None:
    # Многочанковый стриминг: тело из нескольких чанков читается потоково, и
    # при превышении max_bytes чтение останавливается раньше конца потока
    # (прочитано меньше всех чанков — остаток не грузится в память).
    chunks = [b"x" * 600, b"y" * 600, b"z" * 600, b"w" * 600]
    stream = CountingAsyncByteStream(chunks)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    frigate = client(handler)
    with pytest.raises(FrigateResponseError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0, max_bytes=1024))
    # 600 + 600 = 1200 > 1024: после второго чанка чтение прервано — третий
    # и четвёртый чанки не читались.
    assert stream.read_count == 2
    assert stream.read_count < len(chunks)


def test_get_recording_clip_within_max_bytes_ok() -> None:
    small = b"x" * 512
    frigate = client(lambda _: httpx.Response(200, content=small))
    assert run(frigate.get_recording_clip("living_room", 100.0, 160.0, max_bytes=1024)) == small


def test_get_recording_clip_network_error_raises_unavailable() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    frigate = client(handler)
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


def test_get_recording_clip_long_400_text_raises_unavailable() -> None:
    # Текст 4xx читается ограниченно (до 4 КиБ): длинный текст без
    # «No recordings found» — обычная ошибка, тело не грузится целиком.
    frigate = client(lambda _: httpx.Response(400, text="invalid range " * 2000))
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0))


def test_get_recording_clip_content_length_over_limit_raises_response_error() -> None:
    # Content-Length известен заранее и больше лимита — ошибка до чтения тела.
    frigate = client(
        lambda _: httpx.Response(200, content=b"x" * 2048, headers={"Content-Length": "2048"})
    )
    with pytest.raises(FrigateResponseError):
        run(frigate.get_recording_clip("living_room", 100.0, 160.0, max_bytes=1024))


def test_get_recording_clip_content_length_within_limit_ok() -> None:
    clip = b"x" * 512
    frigate = client(lambda _: httpx.Response(200, content=clip, headers={"Content-Length": "512"}))
    assert run(frigate.get_recording_clip("living_room", 100.0, 160.0, max_bytes=1024)) == clip


# --- get_event (добор одного события по id) ---


def test_get_event_success_returns_single_event_object() -> None:
    # Frigate 0.18 отдаёт один объект события (не список, без обёрток).
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=event_json("evt-1", end_time=1_800_000_015.5))

    frigate = client(handler)
    event = run(frigate.get_event("evt-1"))
    assert event is not None
    assert event.id == "evt-1"
    assert event.camera == "living_room"
    assert event.label == "person"
    assert event.start_time == 1_800_000_005.5
    assert event.end_time == 1_800_000_015.5
    assert event.in_progress is False
    assert requests[0].url.path == "/api/events/evt-1"


def test_get_event_active_event_end_time_null() -> None:
    frigate = client(lambda _: httpx.Response(200, json=event_json("live", end_time=None)))
    event = run(frigate.get_event("live"))
    assert event is not None
    assert event.in_progress is True


def test_get_event_urlencodes_event_id() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=event_json("ok"))

    frigate = client(handler)
    run(frigate.get_event("weird id/with?specials"))
    raw_path = requests[0].url.raw_path.decode().split("?", 1)[0]
    assert raw_path == "/api/events/weird%20id%2Fwith%3Fspecials"


def test_get_event_404_returns_none() -> None:
    # Неизвестный id: Frigate отдаёт 404 «Event not found» — это «события нет»,
    # а не сбой.
    frigate = client(lambda _: httpx.Response(404, text="Event not found"))
    assert run(frigate.get_event("missing")) is None


@pytest.mark.parametrize("status", (500, 503, 400))
def test_get_event_http_error_raises_unavailable(status: int) -> None:
    frigate = client(lambda _, status=status: httpx.Response(status, json={}))
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_event("event"))


def test_get_event_network_error_raises_unavailable() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    frigate = client(handler)
    with pytest.raises(FrigateUnavailableError):
        run(frigate.get_event("event"))


def test_get_event_invalid_json_raises_response_error() -> None:
    frigate = client(lambda _: httpx.Response(200, text="не json"))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_event("event"))


def test_get_event_list_payload_raises_response_error() -> None:
    # Список вместо объекта события — битый ответ (Frigate отдаёт один объект).
    frigate = client(lambda _: httpx.Response(200, json=[event_json("evt-1")]))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_event("evt-1"))


def test_get_event_broken_fields_raises_response_error() -> None:
    # 200 без обязательных полей — не «не найдено», а неожиданная структура.
    frigate = client(lambda _: httpx.Response(200, json={"id": "evt-1"}))
    with pytest.raises(FrigateResponseError):
        run(frigate.get_event("evt-1"))


# --- Неконечные значения времени (NaN/Infinity) ---


def test_get_events_infinite_start_time_skipped() -> None:
    raw = (
        '[{"id": "inf-start", "camera": "living_room", "label": "person", "start_time": Infinity}]'
    )
    frigate = client(lambda _: httpx.Response(200, text=raw))
    assert run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"])) == []


def test_get_events_infinite_end_time_treated_as_active() -> None:
    # inf end_time невалиден — событие считается ещё идущим (end_time=None).
    raw = (
        '[{"id": "inf-end", "camera": "living_room", "label": "person",'
        ' "start_time": 100.0, "end_time": Infinity}]'
    )
    frigate = client(lambda _: httpx.Response(200, text=raw))
    events = run(frigate.get_events(after=0.0, cameras=["living_room"], labels=["person"]))
    assert [event.in_progress for event in events] == [True]
    assert events[0].end_time is None
