"""Контрактные проверки DebugLogStore: одинаково для InMemory и PostgreSQL.

Запускаются из test_debug_log.py (InMemory, всегда) и test_debug_log_postgres.py
(PostgresDebugLogStore, marker postgres при заданном TEST_POSTGRES_DSN и БД
с суффиксом _test).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ai_house.debug_log import MAX_DETAILS_BYTES, DebugLogStore

BASE = datetime(2026, 12, 27, 10, 0, 0, tzinfo=UTC)


@dataclass
class ContractClock:
    now: datetime = BASE

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


async def check_append_list_filters(store: DebugLogStore, clock: ContractClock) -> None:
    first = await store.append(
        "info",
        "vision-scenarios",
        "Первое событие",
        {"event_id": "evt-1", "count": 1},
        created_at=BASE,
    )
    second = await store.append(
        "warning",
        "webchat",
        "Второе событие",
        {"stage": "cameras"},
        created_at=BASE + timedelta(seconds=1),
    )
    third = await store.append(
        "error",
        "webchat",
        "Третье событие",
        {"reason": "boom"},
        created_at=BASE + timedelta(seconds=2),
    )
    assert first.id < second.id < third.id
    assert first.created_at == BASE
    assert first.level == "info"
    assert first.source == "vision-scenarios"
    assert first.message == "Первое событие"
    assert first.details == {"event_id": "evt-1", "count": 1}

    all_entries = await store.list()
    assert [entry.id for entry in all_entries] == [third.id, second.id, first.id]
    assert [entry.message for entry in all_entries] == [
        "Третье событие",
        "Второе событие",
        "Первое событие",
    ]
    assert all(entry.created_at.tzinfo is not None for entry in all_entries)

    by_level = await store.list(level="error")
    assert [entry.id for entry in by_level] == [third.id]
    by_source = await store.list(source="webchat")
    assert [entry.id for entry in by_source] == [third.id, second.id]
    combined = await store.list(level="info", source="webchat")
    assert combined == []
    combined_ok = await store.list(level="warning", source="webchat")
    assert [entry.id for entry in combined_ok] == [second.id]

    before_third = await store.list(before_id=third.id)
    assert [entry.id for entry in before_third] == [second.id, first.id]
    before_second = await store.list(before_id=second.id)
    assert [entry.id for entry in before_second] == [first.id]
    before_first = await store.list(before_id=first.id)
    assert before_first == []

    limited = await store.list(limit=2)
    assert [entry.id for entry in limited] == [third.id, second.id]
    limited_cursor = await store.list(limit=1, before_id=third.id)
    assert [entry.id for entry in limited_cursor] == [second.id]
    filtered_limited = await store.list(limit=1, source="webchat")
    assert [entry.id for entry in filtered_limited] == [third.id]

    no_details = await store.append("info", "telegram-bot", "Без деталей", created_at=BASE)
    assert no_details.details == {}


async def check_normalization(store: DebugLogStore, clock: ContractClock) -> None:
    long_message = "я" * 1200
    entry = await store.append(
        "info",
        "  webchat  ",
        long_message,
        created_at=BASE,
    )
    assert entry.source == "webchat"
    assert len(entry.message) == 1000
    assert entry.message.endswith("...")

    sensitive = await store.append(
        "warning",
        "webchat",
        "Секреты не попадают",
        {
            "token": "super-token",
            "password": "super-password",
            "chat_id": 123456,
            "cookie": "aihouse_session=secret",
            "dsn": "postgresql://user:pass@host/db",
            "rtsp_url": "rtsp://user:pass@camera/stream",
            "image": b"secret-image-bytes",
            "raw_response": "x" * 20000,
            "camera": b"secret-bytes",
            "event_id": "evt-1",
            "box": [0.1, float("nan"), 0.3, 0.4],
            "zones": ("cat_await", "indoor"),
            "nested": {"token": "nested-secret", "event_id": "evt-2"},
        },
        created_at=BASE,
    )
    details = sensitive.details
    assert "truncated" in details
    for forbidden in (
        "token",
        "password",
        "chat_id",
        "cookie",
        "dsn",
        "rtsp_url",
        "image",
        "nested",
    ):
        assert forbidden not in details
    serialized = json.dumps(details, ensure_ascii=False)
    assert "super-token" not in serialized
    assert "super-password" not in serialized
    assert "123456" not in serialized
    assert "aihouse_session" not in serialized
    assert "postgresql://" not in serialized
    assert "rtsp://" not in serialized
    assert "secret-image-bytes" not in serialized
    assert "secret-bytes" not in serialized
    assert details["camera"] == "<bytes:12>"
    assert details["box"] == [0.1, "nan", 0.3, 0.4]
    assert details["zones"] == ["cat_await", "indoor"]
    assert len(json.dumps(details, ensure_ascii=False).encode("utf-8")) <= MAX_DETAILS_BYTES
    assert sensitive.level == "warning"

    non_finite = await store.append(
        "info",
        "webchat",
        "Нечисловые значения",
        {"confidence": float("inf"), "camera": object()},
        created_at=BASE,
    )
    assert non_finite.details["confidence"] == "inf"
    assert non_finite.details["camera"] == "<object>"


async def check_cleanup(store: DebugLogStore, clock: ContractClock) -> None:
    now = datetime.now(tz=UTC) + timedelta(days=400)
    old = await store.append(
        "info",
        "webchat",
        "Слишком старое",
        {"reason": "old"},
        created_at=now - timedelta(days=31),
    )
    boundary_old = await store.append(
        "info",
        "webchat",
        "Чуть старше границы",
        {"reason": "boundary_old"},
        created_at=now - timedelta(days=30, seconds=1),
    )
    boundary = await store.append(
        "info",
        "webchat",
        "Ровно на границе",
        {"reason": "boundary"},
        created_at=now - timedelta(days=30),
    )
    yesterday = await store.append(
        "info",
        "webchat",
        "Вчерашнее",
        {"reason": "yesterday"},
        created_at=now - timedelta(days=1),
    )
    fresh = await store.append("info", "webchat", "Свежее", {}, created_at=now)

    removed = await store.cleanup(30, now=now)
    assert removed == 2
    remaining = await store.list()
    assert [entry.id for entry in remaining] == [fresh.id, yesterday.id, boundary.id]
    assert old.id not in {entry.id for entry in remaining}
    assert boundary_old.id not in {entry.id for entry in remaining}
    # повторная очистка идемпотентна
    assert await store.cleanup(30, now=now) == 0

    # граница retention_days=1: ровно сутки назад ещё остаётся, старше — удаляется
    await store.append(
        "info",
        "webchat",
        "Два дня назад",
        {"reason": "two_days"},
        created_at=now - timedelta(days=2),
    )
    removed_one_day = await store.cleanup(1, now=now)
    assert removed_one_day == 2
    left = await store.list()
    assert [entry.id for entry in left] == [fresh.id, yesterday.id]
    # retention 365 дней ничего не трогает
    assert await store.cleanup(365, now=now) == 0


async def check_naive_datetime(store: DebugLogStore, clock: ContractClock) -> None:
    naive_at = datetime(2026, 12, 27, 11, 30, 0)
    entry = await store.append("info", "webchat", "Naive время", created_at=naive_at)
    assert entry.created_at.tzinfo is not None
    assert entry.created_at == naive_at.replace(tzinfo=UTC)
    listed = await store.list(limit=1)
    assert listed[0].id == entry.id
    assert listed[0].created_at == entry.created_at
    # naive `now` в cleanup тоже нормализуется в UTC
    removed = await store.cleanup(30, now=datetime(2027, 2, 1, 0, 0, 0))
    assert removed == 1
    assert await store.list() == []


CONTRACT_CHECKS = (
    ("append_list_filters", check_append_list_filters),
    ("normalization", check_normalization),
    ("cleanup", check_cleanup),
    ("naive_datetime", check_naive_datetime),
)
