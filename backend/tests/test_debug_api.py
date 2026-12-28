"""Тесты HTTP API журнала отладки и логирования действий webchat (TestClient)."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import (
    DEFAULT_TEST_STATES,
    FakeCameraGateway,
    login,
    make_client,
    make_settings,
)
from fastapi.testclient import TestClient

from ai_house.api import create_app
from ai_house.db import DatabaseUnavailableError
from ai_house.debug_log import InMemoryDebugLogStore
from ai_house.frigate import (
    CameraUnavailableError,
    FrigateResponseError,
    FrigateUnavailableError,
)
from ai_house.notification_events import InMemoryNotificationEventStore
from ai_house.scenarios import InMemoryScenarioStore
from ai_house.states import InMemoryStateStore

BASE = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)

SCENARIO_PAYLOAD = {
    "name": "Секретное имя сценария",
    "camera": "living_room",
    "zone": "indoor",
    "labels": ["person"],
    "dwell_seconds": 5,
    "cooldown_seconds": 60,
    "vision_prompt": "Секретный промпт для vision",
    "notification_template": "Секретный шаблон {name}",
}


async def _seed(store: InMemoryDebugLogStore, count: int = 5) -> None:
    levels = ["info", "warning", "error"]
    sources = ["webchat", "vision-scenarios", "frigate-notifier"]
    for index in range(count):
        await store.append(
            levels[index % len(levels)],
            sources[index % len(sources)],
            f"Сообщение {index + 1}",
            {"event_id": f"evt-{index + 1}", "count": index + 1},
            created_at=BASE + timedelta(seconds=index),
        )


def _client_with_store(store: InMemoryDebugLogStore, **kwargs):
    client = make_client(debug_logs=store, **kwargs)
    login(client)
    return client


# --- HTTP API журнала ---


def test_debug_logs_without_cookie_401() -> None:
    client = make_client()
    response = client.get("/api/debug/logs")
    assert response.status_code == 401
    assert client.get("/api/debug/logs?level=info").status_code == 401


def test_debug_logs_empty_200_no_store_headers() -> None:
    store = InMemoryDebugLogStore()
    client = _client_with_store(store)
    response = client.get("/api/debug/logs")
    assert response.status_code == 200
    assert response.json() == {
        "entries": [],
        "next_before_id": None,
        "house_timezone": "Europe/Moscow",
    }
    assert response.headers["cache-control"] == "no-store"


def test_debug_logs_items_order_and_fields() -> None:
    store = InMemoryDebugLogStore()

    async def seed() -> None:
        await _seed(store, 3)

    asyncio.run(seed())
    client = _client_with_store(store)
    response = client.get("/api/debug/logs")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["house_timezone"] == "Europe/Moscow"
    assert body["next_before_id"] is None
    entries = body["entries"]
    assert [entry["id"] for entry in entries] == [3, 2, 1]
    assert [entry["message"] for entry in entries] == [
        "Сообщение 3",
        "Сообщение 2",
        "Сообщение 1",
    ]
    assert entries[0]["level"] == "error"
    assert entries[0]["source"] == "frigate-notifier"
    assert entries[0]["details"] == {"event_id": "evt-3", "count": 3}
    assert entries[0]["created_at"] == (BASE + timedelta(seconds=2)).isoformat()
    assert set(entries[0]) == {"id", "created_at", "level", "source", "message", "details"}


def test_debug_logs_filters() -> None:
    store = InMemoryDebugLogStore()

    async def seed() -> None:
        await _seed(store, 5)

    asyncio.run(seed())
    client = _client_with_store(store)

    by_level = client.get("/api/debug/logs?level=warning").json()["entries"]
    assert [entry["id"] for entry in by_level] == [5, 2]

    by_source = client.get("/api/debug/logs?source=webchat").json()["entries"]
    assert [entry["id"] for entry in by_source] == [4, 1]

    combined = client.get("/api/debug/logs?level=error&source=frigate-notifier").json()["entries"]
    assert [entry["id"] for entry in combined] == [3]
    combined_empty = client.get("/api/debug/logs?level=info&source=vision-scenarios").json()[
        "entries"
    ]
    assert combined_empty == []


def test_debug_logs_pagination_limit_plus_one() -> None:
    store = InMemoryDebugLogStore()

    async def seed() -> None:
        await _seed(store, 5)

    asyncio.run(seed())
    client = _client_with_store(store)

    first = client.get("/api/debug/logs?limit=2")
    assert first.status_code == 200
    body = first.json()
    assert [entry["id"] for entry in body["entries"]] == [5, 4]
    assert body["next_before_id"] == 4

    second = client.get(f"/api/debug/logs?limit=2&before_id={body['next_before_id']}")
    body2 = second.json()
    assert [entry["id"] for entry in body2["entries"]] == [3, 2]
    assert body2["next_before_id"] == 2

    third = client.get(f"/api/debug/logs?limit=2&before_id={body2['next_before_id']}")
    body3 = third.json()
    assert [entry["id"] for entry in body3["entries"]] == [1]
    assert body3["next_before_id"] is None

    # Ровно limit записей — следующей страницы нет (next_before_id null)
    exact = client.get("/api/debug/logs?limit=2&before_id=3").json()
    assert [entry["id"] for entry in exact["entries"]] == [2, 1]
    assert exact["next_before_id"] is None

    filtered = client.get("/api/debug/logs?limit=1&level=warning").json()
    assert [entry["id"] for entry in filtered["entries"]] == [5]
    assert filtered["next_before_id"] == 5


@pytest.mark.parametrize(
    "query",
    [
        "limit=0",
        "limit=201",
        "limit=abc",
        "before_id=0",
        "before_id=-1",
        "before_id=abc",
        "level=debug",
        "level=INFO",
        "source=",
        "source=" + "a" * 65,
        "source=web%20chat",
        "source=вебчат",
    ],
)
def test_debug_logs_validation_422(query: str) -> None:
    client = _client_with_store(InMemoryDebugLogStore())
    response = client.get(f"/api/debug/logs?{query}")
    assert response.status_code == 422


def test_debug_logs_503_store_unavailable() -> None:
    store = InMemoryDebugLogStore(failure=DatabaseUnavailableError("секретная причина"))
    client = _client_with_store(store)
    response = client.get("/api/debug/logs")
    assert response.status_code == 503
    assert response.json() == {"detail": "Журнал отладки недоступен"}
    assert "секретная причина" not in response.text


def test_debug_logs_reading_does_not_log_itself() -> None:
    store = InMemoryDebugLogStore()

    async def seed() -> None:
        await store.append("info", "webchat", "Единственная запись", created_at=BASE)

    asyncio.run(seed())
    client = _client_with_store(store)
    assert client.get("/api/debug/logs").status_code == 200
    assert client.get("/api/debug/logs").status_code == 200

    async def count() -> int:
        return len(await store.list())

    assert asyncio.run(count()) == 1


def test_debug_logs_house_timezone_custom() -> None:
    client = make_client(
        settings=make_settings(house_timezone=ZoneInfo("Asia/Omsk")),
        debug_logs=InMemoryDebugLogStore(),
    )
    login(client)
    response = client.get("/api/debug/logs")
    assert response.json()["house_timezone"] == "Asia/Omsk"


def test_index_page_has_debug_tab() -> None:
    response = make_client().get("/")
    assert response.status_code == 200
    assert 'data-page="debug"' in response.text
    assert 'id="debug-page"' in response.text
    assert "Отладка" in response.text
    assert "Обновить" in response.text
    assert "Ранее" in response.text
    assert "debug-load-more" in response.text
    assert "Intl.DateTimeFormat" in response.text
    assert "AIHouseDebugLogic" in response.text
    assert "prependDebugEntries" in response.text
    assert "applyDebugResponseMeta(data, !incremental)" in response.text
    assert ".innerHTML" not in response.text


def test_debug_ui_logic_js() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node не установлен — JS-проверка вкладки «Отладка» пропущена")
    script = Path(__file__).with_name("check_debug_ui_logic.js")
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- Логирование действий webchat (source webchat) ---


def _entries_text(entries) -> str:
    return "\n".join(f"{entry.message} {entry.details!r}" for entry in entries)


def test_cameras_online_offline_transitions_logged() -> None:
    store = InMemoryDebugLogStore()
    gateway = FakeCameraGateway(cameras={"living_room": True, "outdoor": True})
    client = _client_with_store(store, frigate=gateway)

    assert client.get("/api/cameras").status_code == 200

    assert asyncio.run(store.list()) == []  # первичное состояние — не переход

    gateway.cameras["living_room"] = False
    assert client.get("/api/cameras").status_code == 200
    assert client.get("/api/cameras").status_code == 200
    entries = asyncio.run(store.list())
    assert len(entries) == 1
    assert entries[0].level == "warning"
    assert entries[0].message == "camera_offline"
    assert entries[0].source == "webchat"
    assert entries[0].details == {"camera": "living_room"}

    gateway.cameras["living_room"] = True
    assert client.get("/api/cameras").status_code == 200
    entries = asyncio.run(store.list())
    assert len(entries) == 2
    assert entries[0].level == "info"
    assert entries[0].message == "camera_online"
    assert entries[0].details == {"camera": "living_room"}


def test_camera_frame_online_offline_transitions_logged() -> None:
    store = InMemoryDebugLogStore()
    gateway = FakeCameraGateway(cameras={"living_room": True, "outdoor": True})
    client = _client_with_store(store, frigate=gateway)

    assert client.get("/api/cameras/living_room/frame").status_code == 200
    assert asyncio.run(store.list()) == []

    gateway.frame_errors["living_room"] = CameraUnavailableError("нет камеры")
    assert client.get("/api/cameras/living_room/frame").status_code == 404
    assert client.get("/api/cameras/living_room/frame").status_code == 404
    entries = asyncio.run(store.list())
    assert len(entries) == 1
    assert entries[0].level == "warning"
    assert entries[0].message == "camera_offline"
    assert entries[0].details == {"camera": "living_room"}

    del gateway.frame_errors["living_room"]
    assert client.get("/api/cameras/living_room/frame").status_code == 200
    entries = asyncio.run(store.list())
    assert len(entries) == 2
    assert entries[0].level == "info"
    assert entries[0].message == "camera_online"
    assert entries[0].details == {"camera": "living_room"}


def test_cameras_frigate_errors_logged_with_endpoint_and_type() -> None:
    store = InMemoryDebugLogStore()
    gateway = FakeCameraGateway(cameras_error=FrigateUnavailableError("нет связи"))
    client = _client_with_store(store, frigate=gateway)

    assert client.get("/api/cameras").status_code == 503
    assert client.get("/api/cameras").status_code == 503
    entries = asyncio.run(store.list())
    assert len(entries) == 1
    assert entries[0].level == "warning"
    assert entries[0].message == "frigate_error"
    assert entries[0].details == {
        "endpoint": "/api/cameras",
        "error_type": "FrigateUnavailableError",
    }
    assert "нет связи" not in _entries_text(entries)

    gateway.cameras_error = FrigateResponseError("битый ответ")
    # другой error_type — отдельная запись (дедуп по типу)
    assert client.get("/api/cameras").status_code == 502
    entries = asyncio.run(store.list())
    assert entries[0].details["error_type"] == "FrigateResponseError"

    gateway.frame_errors["living_room"] = FrigateUnavailableError("нет связи")
    assert client.get("/api/cameras/living_room/frame").status_code == 503
    entries = asyncio.run(store.list())
    assert entries[0].message == "frigate_error"
    assert entries[0].details == {
        "endpoint": "/api/cameras/{camera}/frame",
        "camera": "living_room",
        "error_type": "FrigateUnavailableError",
    }


def test_watch_home_change_logged() -> None:
    store = InMemoryDebugLogStore()
    client = _client_with_store(store)

    response = client.patch("/api/states/watch_home", json={"value": True})
    assert response.status_code == 200
    entries = asyncio.run(store.list())
    assert len(entries) == 1
    assert entries[0].level == "info"
    assert entries[0].message == "watch_home_changed"
    assert entries[0].details == {"key": "watch_home", "watch_home": True}

    other = client.patch("/api/states/unknown", json={"value": True})
    assert other.status_code == 404
    assert len(asyncio.run(store.list())) == 1


def test_scenarios_frigate_config_errors_logged_with_endpoint_and_type() -> None:
    store = InMemoryDebugLogStore()
    gateway = FakeCameraGateway(config_error=FrigateUnavailableError("нет связи"))
    client = _client_with_store(store, frigate=gateway)

    assert client.get("/api/scenarios/options").status_code == 503
    assert client.get("/api/scenarios/options").status_code == 503
    entries = asyncio.run(store.list())
    assert len(entries) == 1
    assert entries[0].level == "warning"
    assert entries[0].message == "frigate_error"
    assert entries[0].details == {
        "endpoint": "/api/scenarios/options",
        "error_type": "FrigateUnavailableError",
    }
    assert "нет связи" not in _entries_text(entries)

    gateway.config_error = FrigateResponseError("битый конфиг")
    assert client.post("/api/scenarios", json=SCENARIO_PAYLOAD).status_code == 502
    entries = asyncio.run(store.list())
    assert entries[0].details == {
        "endpoint": "/api/scenarios",
        "error_type": "FrigateResponseError",
    }

    gateway.config_error = None
    created = client.post("/api/scenarios", json=SCENARIO_PAYLOAD)
    assert created.status_code == 201
    scenario_id = created.json()["scenario"]["id"]
    gateway.config_error = FrigateUnavailableError("нет связи")
    assert client.put(f"/api/scenarios/{scenario_id}", json=SCENARIO_PAYLOAD).status_code == 503
    entries = asyncio.run(store.list())
    assert entries[0].level == "warning"
    assert entries[0].message == "frigate_error"
    assert entries[0].details == {
        "endpoint": "/api/scenarios/{scenario_id}",
        "error_type": "FrigateUnavailableError",
    }


def test_scenario_crud_logged_without_request_content() -> None:
    store = InMemoryDebugLogStore()
    client = _client_with_store(store)

    created = client.post("/api/scenarios", json=SCENARIO_PAYLOAD)
    assert created.status_code == 201
    scenario_id = created.json()["scenario"]["id"]
    updated_payload = dict(SCENARIO_PAYLOAD, enabled=False)
    updated = client.put(f"/api/scenarios/{scenario_id}", json=updated_payload)
    assert updated.status_code == 200
    deleted = client.delete(f"/api/scenarios/{scenario_id}")
    assert deleted.status_code == 204

    entries = asyncio.run(store.list())
    assert [entry.message for entry in entries] == [
        "scenario_deleted",
        "scenario_updated",
        "scenario_created",
    ]
    assert all(entry.level == "info" and entry.source == "webchat" for entry in entries)
    assert entries[2].details == {
        "scenario_id": scenario_id,
        "enabled": True,
        "camera": "living_room",
        "zone": "indoor",
        "action": "notify",
        "actions": ["telegram"],
    }
    assert entries[1].details["scenario_id"] == scenario_id
    assert entries[1].details["enabled"] is False
    assert entries[1].details["actions"] == ["telegram"]
    assert entries[0].details == {"scenario_id": scenario_id}
    text = _entries_text(entries)
    assert "Секретное имя" not in text
    assert "Секретный промпт" not in text
    assert "Секретный шаблон" not in text


# --- Фоновая очистка журнала в lifespan webchat ---


def test_lifespan_cleanup_runs_at_start_and_cancels_on_shutdown() -> None:
    class RecordingStore(InMemoryDebugLogStore):
        cleanup_calls = 0

        async def cleanup(self, retention_days: int, now=None) -> int:
            RecordingStore.cleanup_calls += 1
            return await super().cleanup(retention_days, now)

    RecordingStore.cleanup_calls = 0
    store = RecordingStore()
    app = create_app(
        make_settings(debug_log_retention_days=7),
        FakeCameraGateway(),
        ai=None,
        states=InMemoryStateStore(dict(DEFAULT_TEST_STATES)),
        scenarios=InMemoryScenarioStore(),
        debug_logs=store,
        notification_events=InMemoryNotificationEventStore(),
    )
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        deadline = time.time() + 1.0
        while store.cleanup_calls < 1 and time.time() < deadline:
            time.sleep(0.02)
        assert store.cleanup_calls >= 1
    calls_after_shutdown = store.cleanup_calls
    time.sleep(0.05)
    assert store.cleanup_calls == calls_after_shutdown


def test_lifespan_cleanup_error_goes_to_stdout_and_api_works(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FailingStore(InMemoryDebugLogStore):
        async def cleanup(self, retention_days: int, now=None) -> int:
            raise RuntimeError("секретная причина")

    app = create_app(
        make_settings(),
        FakeCameraGateway(),
        ai=None,
        states=InMemoryStateStore(dict(DEFAULT_TEST_STATES)),
        scenarios=InMemoryScenarioStore(),
        debug_logs=FailingStore(),
        notification_events=InMemoryNotificationEventStore(),
    )
    with TestClient(app) as client:
        deadline = time.time() + 1.0
        output = ""
        while time.time() < deadline:
            output = capsys.readouterr().out
            if "очистка журнала отладки не удалась" in output:
                break
            time.sleep(0.02)
        assert client.get("/api/health").status_code == 200
        login(client)
        assert client.get("/api/debug/logs").status_code == 200
    out = output + capsys.readouterr().out
    assert "очистка журнала отладки не удалась" in out
    assert "RuntimeError" in out
    assert "секретная причина" not in out
