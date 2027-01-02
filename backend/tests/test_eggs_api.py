"""Тесты HTTP API учёта яиц: auth, overview, collected, pending, фото, ошибки."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from conftest import login, make_client
from PIL import Image

from ai_house.db import DatabaseUnavailableError
from ai_house.egg_photos import EggPhotoStore
from ai_house.eggs import InMemoryEggStore

MISSING_UUID = "11111111-1111-1111-1111-111111111111"


def _jpeg(color: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    image = Image.new("RGB", (16, 12), color)
    out = io.BytesIO()
    image.save(out, format="JPEG")
    return out.getvalue()


async def _bootstrap(store: InMemoryEggStore, now: datetime, eggs: int) -> None:
    claim = await store.claim_count(now=now, max_calls_per_hour=100, next_count_at=now)
    assert claim is not None
    await store.complete_count(
        claim.id,
        now=now,
        eggs=eggs,
        confidence=0.9,
        hen_present=False,
        occluded=False,
        reason="ok",
        raw={},
        finalize=False,
    )
    await store.apply_count(claim.id, now=now, min_confidence=0.7, next_count_at=now)


def _make_env(tmp_path, *, eggs: InMemoryEggStore | None = None, photos=None):
    store = eggs or InMemoryEggStore(house_timezone=UTC)
    photo_store = photos or EggPhotoStore(tmp_path / "eggs")
    client = make_client(eggs=store, egg_photos=photo_store)
    return client, store, photo_store


def test_coop_endpoints_require_auth(tmp_path) -> None:
    client, _, _ = _make_env(tmp_path)
    assert client.get("/api/coop/overview").status_code == 401
    assert client.post("/api/coop/collected").status_code == 401
    assert (
        client.post(f"/api/coop/pending/{MISSING_UUID}/confirm", json={"accept": True}).status_code
        == 401
    )
    assert (
        client.get("/api/coop/photos/visit_11111111-1111-4111-8111-111111111111.jpg").status_code
        == 401
    )


def test_overview_initial_and_no_store_cache(tmp_path) -> None:
    client, _, _ = _make_env(tmp_path)
    login(client)
    response = client.get("/api/coop/overview")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert set(body) == {"state", "pending", "visits", "lays", "days", "house_timezone"}
    assert body["pending"] is None
    assert body["visits"] == []
    assert body["lays"] == []
    state = body["state"]
    assert set(state) == {
        "initialized",
        "current_eggs",
        "laid_today",
        "day",
        "dirty",
        "last_count_at",
        "last_visit_end_at",
        "next_count_at",
    }
    assert state["initialized"] is False
    assert state["current_eggs"] == 0
    assert state["laid_today"] == 0
    assert body["house_timezone"] == "Europe/Moscow"


def test_overview_pending_lays_and_days_with_photos(tmp_path) -> None:
    store = InMemoryEggStore(house_timezone=UTC, clock=datetime(2027, 1, 1, 9, 0, tzinfo=UTC))
    photos = EggPhotoStore(tmp_path / "eggs")
    photos.ensure_ready()
    now = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    async def seed() -> None:
        await _bootstrap(store, now, 2)
        visit = await store.record_visit(await _draft("evt-api-1", now), now)
        visit_photo = f"visit_{visit.id}.jpg"
        photos.save(visit_photo, _jpeg())
        await store.set_visit_photo(visit.id, visit_photo, now)
        t1 = now + timedelta(minutes=5)
        claim = await store.claim_count(
            now=t1,
            max_calls_per_hour=100,
            next_count_at=t1 + timedelta(seconds=300),
            visit_id=visit.id,
        )
        assert claim is not None
        count_photo = f"count_{claim.id}.jpg"
        photos.save(count_photo, _jpeg((50, 60, 70)))
        await store.complete_count(
            claim.id,
            now=t1,
            eggs=4,
            confidence=0.95,
            hen_present=False,
            occluded=False,
            reason="четыре яйца",
            raw={},
            photo_file=count_photo,
            finalize=False,
        )
        applied = await store.apply_count(
            claim.id, now=t1, min_confidence=0.7, laid_at=visit.ended_at, next_count_at=t1
        )
        assert applied.outcome == "lay"
        # Следующая проверка с низкой уверенностью → pending с фото кадра.
        t2 = t1 + timedelta(minutes=10)
        pending_claim = await store.claim_count(
            now=t2, max_calls_per_hour=100, next_count_at=t2, visit_id=visit.id
        )
        assert pending_claim is not None
        pending_photo = f"count_{pending_claim.id}.jpg"
        photos.save(pending_photo, _jpeg((70, 80, 90)))
        await store.complete_count(
            pending_claim.id,
            now=t2,
            eggs=6,
            confidence=0.4,
            hen_present=False,
            occluded=False,
            reason="сомнительно",
            raw={},
            photo_file=pending_photo,
            finalize=False,
        )
        await store.apply_count(pending_claim.id, now=t2, min_confidence=0.7, next_count_at=t2)

    async def _draft(event_id: str, at: datetime):
        from ai_house.eggs import CoopVisitDraft

        return CoopVisitDraft(
            frigate_event_id=event_id,
            camera="coop",
            started_at=at - timedelta(minutes=2),
            ended_at=at - timedelta(minutes=1),
        )

    asyncio.run(seed())
    client, _, _ = _make_env(tmp_path, eggs=store, photos=photos)
    login(client)
    response = client.get("/api/coop/overview")
    assert response.status_code == 200
    body = response.json()
    state = body["state"]
    assert state["initialized"] is True
    assert state["current_eggs"] == 4
    assert state["laid_today"] == 2
    assert state["last_count_at"] is not None
    pending = body["pending"]
    assert pending is not None
    assert pending["eggs"] == 6
    assert pending["confidence"] == 0.4
    assert pending["current_before"] == 4
    assert pending["reason"] == "сомнительно"
    assert pending["photo_url"].startswith("/api/coop/photos/count_")
    pending_visits = pending["visits"]
    assert len(pending_visits) == 1
    assert set(pending_visits[0]) == {"id", "started_at", "ended_at", "photo_url"}
    assert pending_visits[0]["id"] == body["visits"][0]["id"]
    assert pending_visits[0]["photo_url"].startswith("/api/coop/photos/visit_")
    lays = body["lays"]
    assert len(lays) == 1
    lay = lays[0]
    assert lay["delta"] == 2
    assert lay["eggs_after"] == 4
    assert lay["visit_id"] is not None
    assert lay["photo_url"].startswith("/api/coop/photos/visit_")
    visits = body["visits"]
    assert len(visits) == 1
    visit_item = visits[0]
    assert set(visit_item) == {"id", "started_at", "ended_at", "photo_url"}
    assert visit_item["id"] == lay["visit_id"]
    assert visit_item["photo_url"].startswith("/api/coop/photos/visit_")
    days = body["days"]
    assert len(days) == 1
    assert days[0]["day"] == "2027-01-01"
    assert days[0]["laid_count"] == 2
    assert days[0]["final_eggs"] == 4


def test_overview_visits_limit_sort_iso_and_photo_null(tmp_path) -> None:
    store = InMemoryEggStore(house_timezone=UTC, clock=datetime(2027, 1, 1, 9, 0, tzinfo=UTC))
    photos = EggPhotoStore(tmp_path / "eggs")
    photos.ensure_ready()
    base = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    async def seed() -> list[str]:
        from ai_house.eggs import CoopVisitDraft

        created: list[str] = []
        for index in range(14):
            ended = base + timedelta(minutes=index)
            visit = await store.record_visit(
                CoopVisitDraft(
                    frigate_event_id=f"evt-{index}",
                    camera="coop",
                    started_at=ended - timedelta(seconds=30),
                    ended_at=ended,
                ),
                ended,
            )
            if index % 2 == 0:
                name = f"visit_{visit.id}.jpg"
                photos.save(name, _jpeg((index, index, index)))
                await store.set_visit_photo(visit.id, name, ended)
            created.append(str(visit.id))
        return created

    created_ids = asyncio.run(seed())
    client, _, _ = _make_env(tmp_path, eggs=store, photos=photos)
    login(client)
    response = client.get("/api/coop/overview")
    assert response.status_code == 200
    visits = response.json()["visits"]
    # Не больше 12 последних визитов, новые первыми.
    assert len(visits) == 12
    expected_ids = list(reversed(created_ids))[:12]
    assert [item["id"] for item in visits] == expected_ids
    for item in visits:
        assert set(item) == {"id", "started_at", "ended_at", "photo_url"}
        started = datetime.fromisoformat(item["started_at"])
        ended = datetime.fromisoformat(item["ended_at"])
        assert started.tzinfo is not None and ended.tzinfo is not None
        assert ended == started + timedelta(seconds=30)
        index = int(ended.minute)
        if index % 2 == 0:
            assert item["photo_url"] == f"/api/coop/photos/visit_{item['id']}.jpg"
        else:
            assert item["photo_url"] is None


def test_overview_list_visits_error_returns_503(tmp_path) -> None:
    class FailingVisitsStore(InMemoryEggStore):
        async def list_visits(self, limit: int = 12):
            raise DatabaseUnavailableError("secret-dsn-detail")

    client, _, _ = _make_env(tmp_path, eggs=FailingVisitsStore())
    login(client)
    response = client.get("/api/coop/overview")
    assert response.status_code == 503
    assert response.json() == {"detail": "Хранилище курятника недоступно"}
    assert "secret-dsn-detail" not in response.text


def test_overview_pending_visits_selection_photos_and_independence(tmp_path) -> None:
    store = InMemoryEggStore(house_timezone=UTC, clock=datetime(2027, 1, 1, 9, 0, tzinfo=UTC))
    photos = EggPhotoStore(tmp_path / "eggs")
    photos.ensure_ready()
    t0 = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    async def seed() -> dict[str, str]:
        from ai_house.eggs import CoopVisitDraft

        await _bootstrap(store, t0, 2)

        async def visit(event_id: str, ended: datetime):
            return await store.record_visit(
                CoopVisitDraft(
                    frigate_event_id=event_id,
                    camera="coop",
                    started_at=ended - timedelta(seconds=20),
                    ended_at=ended,
                ),
                t0,
            )

        old = await visit("evt-old", t0 - timedelta(minutes=5))
        at_prev = await visit("evt-at-prev", t0)
        in1 = await visit("evt-in-1", t0 + timedelta(minutes=1))
        photo_name = f"visit_{in1.id}.jpg"
        photos.save(photo_name, _jpeg())
        await store.set_visit_photo(in1.id, photo_name, t0)
        in2 = await visit("evt-in-2", t0 + timedelta(minutes=2))
        at_count = await visit("evt-at-count", t0 + timedelta(minutes=3))
        t1 = t0 + timedelta(minutes=5)
        claim = await store.claim_count(
            now=t1,
            max_calls_per_hour=100,
            next_count_at=t1,
            visit_id=old.id,
        )
        assert claim is not None
        await store.complete_count(
            claim.id,
            now=t1,
            eggs=5,
            confidence=0.3,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        await store.apply_count(claim.id, now=t1, min_confidence=0.7, next_count_at=t1)
        # Визит после counted_at pending (записан, пока проверка ждёт решения).
        after = await visit("evt-after", t0 + timedelta(minutes=6))
        return {
            "old": str(old.id),
            "at_prev": str(at_prev.id),
            "in1": str(in1.id),
            "in2": str(in2.id),
            "at_count": str(at_count.id),
            "after": str(after.id),
            "photo": photo_name,
        }

    ids = asyncio.run(seed())
    client, _, _ = _make_env(tmp_path, eggs=store, photos=photos)
    login(client)
    body = client.get("/api/coop/overview").json()
    pending = body["pending"]
    assert pending is not None
    # Интервал (previous=last_count_at=t0, counted_at=t0+5мин] + обязательный связанный
    # визит old (вне интервала); at_prev (граница) и after (позже counted_at) исключены.
    assert [item["id"] for item in pending["visits"]] == [
        ids["at_count"],
        ids["in2"],
        ids["in1"],
        ids["old"],
    ]
    by_id = {item["id"]: item for item in pending["visits"]}
    assert by_id[ids["in1"]]["photo_url"] == f"/api/coop/photos/{ids['photo']}"
    assert by_id[ids["in2"]]["photo_url"] is None
    assert by_id[ids["old"]]["photo_url"] is None
    for item in pending["visits"]:
        assert set(item) == {"id", "started_at", "ended_at", "photo_url"}
    # Верхнеуровневый visits не зависит от pending.visits (включает after и границу).
    top_ids = [item["id"] for item in body["visits"]]
    assert top_ids == [
        ids["after"],
        ids["at_count"],
        ids["in2"],
        ids["in1"],
        ids["at_prev"],
        ids["old"],
    ]


def test_overview_pending_visits_error_returns_503(tmp_path) -> None:
    class FailingPendingVisitsStore(InMemoryEggStore):
        async def list_pending_visits(self, count, previous_counted_at, limit=12):
            raise DatabaseUnavailableError("secret-dsn-detail")

    store = FailingPendingVisitsStore(
        house_timezone=UTC, clock=datetime(2027, 1, 1, 9, 0, tzinfo=UTC)
    )
    now = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    async def seed() -> None:
        await _bootstrap(store, now, 2)
        t1 = now + timedelta(minutes=5)
        claim = await store.claim_count(now=t1, max_calls_per_hour=100, next_count_at=t1)
        assert claim is not None
        await store.complete_count(
            claim.id,
            now=t1,
            eggs=4,
            confidence=0.3,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        await store.apply_count(claim.id, now=t1, min_confidence=0.7, next_count_at=t1)

    asyncio.run(seed())
    client, _, _ = _make_env(tmp_path, eggs=store)
    login(client)
    response = client.get("/api/coop/overview")
    assert response.status_code == 503
    assert response.json() == {"detail": "Хранилище курятника недоступно"}
    assert "secret-dsn-detail" not in response.text


def test_collected_resets_and_invalidates_pending(tmp_path) -> None:
    store = InMemoryEggStore(house_timezone=UTC, clock=datetime(2027, 1, 1, 9, 0, tzinfo=UTC))
    client, _, _ = _make_env(tmp_path, eggs=store)
    login(client)
    now = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    async def seed() -> str:
        await _bootstrap(store, now, 4)
        # pending на 5 яиц с низкой уверенностью
        t1 = now + timedelta(minutes=5)
        claim = await store.claim_count(
            now=t1, max_calls_per_hour=100, next_count_at=t1 + timedelta(seconds=300)
        )
        assert claim is not None
        await store.complete_count(
            claim.id,
            now=t1,
            eggs=5,
            confidence=0.3,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        await store.apply_count(claim.id, now=t1, min_confidence=0.7, next_count_at=t1)
        return str(claim.id)

    pending_id = asyncio.run(seed())
    response = client.post("/api/coop/collected")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert set(body) == {"state"}
    assert body["state"]["current_eggs"] == 0
    assert body["state"]["laid_today"] == 0
    overview = client.get("/api/coop/overview").json()
    assert overview["pending"] is None
    assert overview["state"]["current_eggs"] == 0
    # Старый pending инвалидирован: подтверждение невозможно (конфликт).
    confirm = client.post(f"/api/coop/pending/{pending_id}/confirm", json={"accept": True})
    assert confirm.status_code == 409


def test_pending_confirm_reject_idempotency_and_errors(tmp_path) -> None:
    store = InMemoryEggStore(house_timezone=UTC, clock=datetime(2027, 1, 1, 9, 0, tzinfo=UTC))
    client, _, _ = _make_env(tmp_path, eggs=store)
    login(client)

    async def create_pending(eggs: int) -> str:
        state = await store.get_state()
        base = datetime(2027, 1, 1, 10, 0, tzinfo=UTC) + timedelta(seconds=len(store._counts) * 400)
        if not state.initialized:
            await _bootstrap(store, base, 2)
        tick = max(
            base,
            state.last_count_at + timedelta(seconds=1) if state.last_count_at else base,
        )
        claim = await store.claim_count(
            now=tick, max_calls_per_hour=100, next_count_at=tick + timedelta(seconds=300)
        )
        assert claim is not None
        await store.complete_count(
            claim.id,
            now=tick,
            eggs=eggs,
            confidence=0.3,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        await store.apply_count(claim.id, now=tick, min_confidence=0.7, next_count_at=tick)
        return str(claim.id)

    pending_id = asyncio.run(create_pending(4))
    # Валидация тела: strict bool, лишние поля и отсутствие запрещены.
    assert client.post(f"/api/coop/pending/{pending_id}/confirm", json={}).status_code == 422
    assert (
        client.post(f"/api/coop/pending/{pending_id}/confirm", json={"accept": "true"}).status_code
        == 422
    )
    assert (
        client.post(f"/api/coop/pending/{pending_id}/confirm", json={"accept": 1}).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/coop/pending/{pending_id}/confirm",
            json={"accept": True, "extra": 1},
        ).status_code
        == 422
    )
    response = client.post(f"/api/coop/pending/{pending_id}/confirm", json={"accept": True})
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert body["resolution"] == "accepted"
    assert body["state"]["current_eggs"] == 4
    assert body["state"]["laid_today"] == 2
    # Повтор того же решения идемпотентен.
    again = client.post(f"/api/coop/pending/{pending_id}/confirm", json={"accept": True})
    assert again.status_code == 200
    assert again.json()["resolution"] == "already_resolved"
    # Противоположное решение — 409.
    opposite = client.post(f"/api/coop/pending/{pending_id}/confirm", json={"accept": False})
    assert opposite.status_code == 409
    # Неизвестный id — 404.
    missing = client.post(f"/api/coop/pending/{MISSING_UUID}/confirm", json={"accept": True})
    assert missing.status_code == 404
    not_uuid = client.post("/api/coop/pending/not-a-uuid/confirm", json={"accept": True})
    assert not_uuid.status_code == 404

    # Второй pending: отклонение не меняет baseline/статистику и ставит retry-границу.
    pending2 = asyncio.run(create_pending(7))
    before_reject = client.get("/api/coop/overview").json()["state"]
    rejected = client.post(f"/api/coop/pending/{pending2}/confirm", json={"accept": False})
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["resolution"] == "rejected"
    assert body["state"]["current_eggs"] == 4
    assert body["state"]["initialized"] is True
    assert body["state"]["laid_today"] == 2
    assert body["state"]["dirty"] is True
    assert body["state"]["last_count_at"] == before_reject["last_count_at"]
    next_count = datetime.fromisoformat(body["state"]["next_count_at"])
    last_count = datetime.fromisoformat(body["state"]["last_count_at"])
    prev_next = datetime.fromisoformat(before_reject["next_count_at"])
    assert next_count > last_count
    assert next_count >= prev_next
    overview_after = client.get("/api/coop/overview").json()
    assert overview_after["pending"] is None
    assert overview_after["state"]["current_eggs"] == 4
    assert (
        client.post(f"/api/coop/pending/{pending2}/confirm", json={"accept": False}).json()[
            "resolution"
        ]
        == "already_resolved"
    )
    assert (
        client.post(f"/api/coop/pending/{pending2}/confirm", json={"accept": True}).status_code
        == 409
    )


def test_pending_reject_uses_settings_retry_seconds(tmp_path) -> None:
    from conftest import make_settings

    base = datetime.now(tz=UTC) - timedelta(hours=1)
    store = InMemoryEggStore(house_timezone=UTC, clock=base)
    settings = make_settings(egg_retry_seconds=42.0)

    async def seed() -> str:
        await _bootstrap(store, base, 2)
        claim = await store.claim_count(
            now=base + timedelta(seconds=1),
            max_calls_per_hour=100,
            next_count_at=base + timedelta(seconds=2),
        )
        assert claim is not None
        await store.complete_count(
            claim.id,
            now=base + timedelta(seconds=1),
            eggs=4,
            confidence=0.3,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        await store.apply_count(
            claim.id,
            now=base + timedelta(seconds=1),
            min_confidence=0.7,
            next_count_at=base + timedelta(seconds=2),
        )
        return str(claim.id)

    pending_id = asyncio.run(seed())
    client = make_client(settings=settings, eggs=store)
    login(client)
    before = client.get("/api/coop/overview").json()["state"]
    prev_next = datetime.fromisoformat(before["next_count_at"])
    called_at = datetime.now(tz=UTC)
    response = client.post(f"/api/coop/pending/{pending_id}/confirm", json={"accept": False})
    finished_at = datetime.now(tz=UTC)
    assert response.status_code == 200
    body = response.json()
    assert body["resolution"] == "rejected"
    expected_next = datetime.fromisoformat(body["state"]["next_count_at"])
    assert called_at + timedelta(seconds=42) <= expected_next <= finished_at + timedelta(seconds=42)
    assert expected_next >= prev_next
    assert abs((expected_next - called_at).total_seconds() - 42) < 5
    assert body["state"]["current_eggs"] == 2
    assert body["state"]["last_count_at"] == before["last_count_at"]
    assert body["state"]["dirty"] is True


def test_photo_endpoint_serves_and_hides_invalid_names(tmp_path) -> None:
    photos = EggPhotoStore(tmp_path / "eggs")
    photos.ensure_ready()
    name = f"visit_{uuid4()}.jpg"
    data = _jpeg()
    photos.save(name, data)
    client, _, _ = _make_env(tmp_path, photos=photos)
    login(client)
    response = client.get(f"/api/coop/photos/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers.get("cache-control") == "no-store"
    assert response.content == data

    missing = client.get(f"/api/coop/photos/visit_{uuid4()}.jpg")
    assert missing.status_code == 404
    invalid = client.get("/api/coop/photos/not-a-photo.jpg")
    assert invalid.status_code == 404
    traversal = client.get("/api/coop/photos/..%2Fsecret.jpg")
    assert traversal.status_code == 404
    encoded = client.get(f"/api/coop/photos/visit_..%2F{uuid4()}.jpg")
    assert encoded.status_code == 404
    nested = client.get("/api/coop/photos/a/b.jpg")
    assert nested.status_code == 404
    # Одинаковый 404 для невалидного имени, траверсала и отсутствующего файла.
    assert missing.json() == invalid.json() == traversal.json() == encoded.json() == nested.json()
    assert missing.json() == {"detail": "Фото не найдено"}


def test_coop_store_errors_503_without_internal_details(tmp_path) -> None:
    class FailingStore(InMemoryEggStore):
        async def get_state(self):
            raise DatabaseUnavailableError("secret-dsn-detail")

        async def collect_manual(self, now):
            raise DatabaseUnavailableError("secret-dsn-detail")

        async def resolve_pending(self, count_id, accept, now, retry_seconds):
            raise DatabaseUnavailableError("secret-dsn-detail")

    client, _, _ = _make_env(tmp_path, eggs=FailingStore())
    login(client)
    for response in (
        client.get("/api/coop/overview"),
        client.post("/api/coop/collected"),
        client.post(f"/api/coop/pending/{MISSING_UUID}/confirm", json={"accept": True}),
    ):
        assert response.status_code == 503
        assert response.json() == {"detail": "Хранилище курятника недоступно"}
        assert "secret-dsn-detail" not in response.text
