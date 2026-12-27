"""Тесты журнала отладки: InMemory-контракт, нормализация, дедупликация, fail-safe."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest
from debug_log_contract import CONTRACT_CHECKS, ContractClock

from ai_house.db import DatabaseError, DatabaseUnavailableError
from ai_house.debug_log import (
    MAX_DETAILS_BYTES,
    DebugLogEntry,
    DebugLogger,
    InMemoryDebugLogStore,
    normalize_details,
    normalize_level,
    normalize_message,
    normalize_source,
)


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def run(coro):
    return asyncio.run(coro)


# --- Контракт InMemory ---


@pytest.mark.parametrize(("name", "check"), CONTRACT_CHECKS, ids=[c[0] for c in CONTRACT_CHECKS])
def test_in_memory_store_contract(name: str, check) -> None:
    clock = ContractClock()
    store = InMemoryDebugLogStore(clock=clock)
    run(check(store, clock))


def test_in_memory_invalid_level_source_and_limit() -> None:
    store = InMemoryDebugLogStore()

    async def scenario() -> None:
        with pytest.raises(ValueError, match="level"):
            await store.append("debug", "webchat", "сообщение")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="source"):
            await store.append("info", "web chat!", "сообщение")
        with pytest.raises(ValueError, match="source"):
            await store.append("info", "x" * 65, "сообщение")
        with pytest.raises(ValueError, match="limit"):
            await store.list(limit=0)
        with pytest.raises(ValueError, match="retention_days"):
            await store.cleanup(0)
        assert await store.list() == []

    run(scenario())


def test_in_memory_failure_injection() -> None:
    store = InMemoryDebugLogStore(failure=DatabaseUnavailableError("БД недоступна"))

    async def scenario() -> None:
        with pytest.raises(DatabaseUnavailableError):
            await store.append("info", "webchat", "сообщение")
        with pytest.raises(DatabaseUnavailableError):
            await store.list()
        with pytest.raises(DatabaseUnavailableError):
            await store.cleanup(30)

    run(scenario())


def test_in_memory_cleanup_default_clock() -> None:
    clock = ContractClock()
    store = InMemoryDebugLogStore(clock=clock)

    async def scenario() -> None:
        await store.append("info", "webchat", "старое", created_at=clock.now)
        clock.advance(31 * 86400)
        await store.append("info", "webchat", "новое", created_at=clock.now)
        assert await store.cleanup(30) == 1
        remaining = await store.list()
        assert [entry.message for entry in remaining] == ["новое"]

    run(scenario())


# --- Нормализация ---


def test_normalize_level_source_message() -> None:
    assert normalize_level("info") == "info"
    assert normalize_level("warning") == "warning"
    assert normalize_level("error") == "error"
    with pytest.raises(ValueError):
        normalize_level("debug")
    with pytest.raises(ValueError):
        normalize_level(None)

    assert normalize_source("  vision-scenarios ") == "vision-scenarios"
    assert normalize_source("webchat_1") == "webchat_1"
    for bad in ("", "a b", "источник", "x" * 65, "bad!"):
        with pytest.raises(ValueError):
            normalize_source(bad)

    assert normalize_message("  привет  ") == "привет"
    assert normalize_message("") == "(пусто)"
    assert normalize_message(None) == "<NoneType>"
    truncated = normalize_message("x" * 1500)
    assert len(truncated) == 1000
    assert truncated.endswith("...")


def test_normalize_details_filters_allowlist_and_json() -> None:
    details = normalize_details(
        {
            "token": "secret",
            "password": "secret",
            "cookie": "secret",
            "chat_id": 1,
            "camera": "living_room",
            "box": [0.1, 0.2, 0.3, 0.4],
            "raw_bytes": b"abc",
            "unknown_key": "value",
            "zones": ("cat_await", "indoor"),
            "snapshot_size": 100,
            "reason": {"token": "nested", "error_type": "X"},
        }
    )
    assert set(details) == {"camera", "box", "zones", "snapshot_size", "reason"}
    assert details["camera"] == "living_room"
    assert details["box"] == [0.1, 0.2, 0.3, 0.4]
    assert details["zones"] == ["cat_await", "indoor"]
    assert details["reason"] == {"error_type": "X"}
    assert "secret" not in json.dumps(details)
    assert normalize_details(None) == {}
    assert normalize_details([("camera", "x")]) == {}  # type: ignore[arg-type]


def test_normalize_details_allows_voice_and_actions_fields() -> None:
    details = normalize_details(
        {
            "actions": ["telegram", "voice"],
            "action": "notify",
            "alice_connected": True,
            "channel": "voice",
            "token": "secret",
            "chat_id": 111,
        }
    )
    assert details == {
        "actions": ["telegram", "voice"],
        "action": "notify",
        "alice_connected": True,
        "channel": "voice",
    }
    assert "secret" not in json.dumps(details)
    assert "111" not in json.dumps(details)


def test_normalize_details_truncates_bytes_and_marks_truncated() -> None:
    details = normalize_details(
        {
            "raw_response": "а" * 30000,
            "prompt": "б" * 5000,
            "event_id": "evt-1",
            "extra": "в" * 5000,
        }
    )
    encoded = json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(encoded) <= MAX_DETAILS_BYTES
    assert details.get("truncated") is True
    assert "а" * 30000 not in json.dumps(details, ensure_ascii=False)


def test_normalize_details_huge_nested_list_fits_limit() -> None:
    details = normalize_details({"zones": ["зона-" + str(i) + "x" * 100 for i in range(200)]})
    encoded = json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(encoded) <= MAX_DETAILS_BYTES
    assert details.get("truncated") is True


# --- DebugLogger: дедупликация/TTL/LRU/suppressed_count/fail-safe ---


def test_logger_dedup_ttl_and_suppressed_count() -> None:
    clock = FakeClock()
    store = InMemoryDebugLogStore(clock=lambda: datetime.fromtimestamp(clock.now, tz=UTC))
    logger = DebugLogger(store, "vision-scenarios", clock=clock, dedup_ttl_seconds=10.0)

    async def scenario() -> None:
        await logger.warning("Ошибка", {"event_id": "e1"}, dedup_key="poll")
        await logger.warning("Ошибка", {"event_id": "e1"}, dedup_key="poll")
        await logger.warning("Ошибка", {"event_id": "e1"}, dedup_key="poll")
        await logger.info("Другое", {}, dedup_key="other")
        entries = await store.list()
        assert len(entries) == 2
        assert logger.suppressed_count == 2
        assert entries[1].details == {"event_id": "e1"}

        clock.advance(10.0)  # TTL истёк ровно на границе
        await logger.warning("Ошибка", {"event_id": "e1"}, dedup_key="poll")
        entries = await store.list()
        assert len(entries) == 3
        assert entries[0].details["suppressed_count"] == 2
        assert entries[0].message == "Ошибка"
        assert logger.suppressed_count == 2

    run(scenario())


def test_logger_dedup_lru_limit() -> None:
    clock = FakeClock()
    store = InMemoryDebugLogStore(clock=lambda: datetime.fromtimestamp(clock.now, tz=UTC))
    logger = DebugLogger(
        store,
        "webchat",
        clock=clock,
        dedup_ttl_seconds=600.0,
        dedup_max_entries=2,
    )

    async def scenario() -> None:
        await logger.info("a", {}, dedup_key="a")
        await logger.info("b", {}, dedup_key="b")
        assert logger.dedup_size == 2
        await logger.info("c", {}, dedup_key="c")
        assert logger.dedup_size == 2
        # ключ a вытеснен LRU — повторное сообщение с ним пишется снова
        await logger.info("a2", {}, dedup_key="a")
        assert logger.dedup_size == 2
        entries = await store.list()
        assert [entry.message for entry in entries] == ["a2", "c", "b", "a"]
        assert logger.suppressed_count == 0
        # b вытеснен, c ещё активен
        await logger.info("c2", {}, dedup_key="c")
        assert logger.suppressed_count == 1

    run(scenario())


def test_logger_none_store_is_noop(capsys: pytest.CaptureFixture[str]) -> None:
    logger = DebugLogger(None, "test")
    run(logger.info("сообщение", {"event_id": "1"}))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert logger.suppressed_count == 0


def test_logger_fail_safe_database_error_and_stdout_throttle(
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = FakeClock()
    store = InMemoryDebugLogStore(failure=DatabaseUnavailableError("секретная причина"))
    logger = DebugLogger(
        store,
        "webchat",
        clock=clock,
        fail_report_interval_seconds=60.0,
    )

    async def scenario() -> None:
        await logger.warning("Первая", {"event_id": "e1"})
        await logger.warning("Вторая", {"event_id": "e2"})
        await logger.error("Третья", {"event_id": "e3"})
        clock.advance(59.0)
        await logger.warning("Четвёртая", {"event_id": "e4"})
        clock.advance(1.0)
        await logger.warning("Пятая", {"event_id": "e5"})

    run(scenario())
    output = capsys.readouterr().out
    lines = [line for line in output.splitlines() if "debug_log" in line]
    assert len(lines) == 2
    assert "DatabaseUnavailableError" in lines[0]
    assert "секретная причина" not in output
    assert "Первая" not in output


def test_logger_failed_append_does_not_set_dedup_key() -> None:
    class FailOnceStore:
        def __init__(self, inner: InMemoryDebugLogStore) -> None:
            self.inner = inner
            self.calls = 0

        async def append(self, level, source, message, details=None, *, created_at=None):
            self.calls += 1
            if self.calls == 1:
                raise DatabaseUnavailableError("первый сбой")
            return await self.inner.append(level, source, message, details, created_at=created_at)

        async def list(self, limit=100, before_id=None, level=None, source=None):
            return await self.inner.list(limit, before_id, level, source)

        async def cleanup(self, retention_days, now=None):
            return await self.inner.cleanup(retention_days, now)

    clock = FakeClock()
    inner = InMemoryDebugLogStore(clock=lambda: datetime.fromtimestamp(clock.now, tz=UTC))
    store = FailOnceStore(inner)
    logger = DebugLogger(store, "webchat", clock=clock, dedup_ttl_seconds=60.0)

    async def scenario() -> None:
        await logger.warning("Ошибка", {"event_id": "e1"}, dedup_key="same")
        assert store.calls == 1
        assert await inner.list() == []
        assert logger.dedup_size == 0
        # Первый append упал — повтор в пределах TTL снова пытается писать.
        await logger.warning("Ошибка", {"event_id": "e1"}, dedup_key="same")
        assert store.calls == 2
        assert logger.dedup_size == 1
        entries = await inner.list()
        assert [entry.message for entry in entries] == ["Ошибка"]
        # И только теперь ключ реально дедуплицирует.
        await logger.warning("Ошибка", {"event_id": "e1"}, dedup_key="same")
        assert store.calls == 2
        assert logger.suppressed_count == 1

    run(scenario())


def test_logger_suppressed_count_survives_failed_append_after_ttl() -> None:
    class FlakyStore:
        def __init__(self, inner: InMemoryDebugLogStore) -> None:
            self.inner = inner
            self.fail_next = False
            self.calls = 0

        async def append(self, level, source, message, details=None, *, created_at=None):
            self.calls += 1
            if self.fail_next:
                self.fail_next = False
                raise DatabaseUnavailableError("сбой")
            return await self.inner.append(level, source, message, details, created_at=created_at)

        async def list(self, limit=100, before_id=None, level=None, source=None):
            return await self.inner.list(limit, before_id, level, source)

        async def cleanup(self, retention_days, now=None):
            return await self.inner.cleanup(retention_days, now)

    clock = FakeClock()
    inner = InMemoryDebugLogStore(clock=lambda: datetime.fromtimestamp(clock.now, tz=UTC))
    store = FlakyStore(inner)
    logger = DebugLogger(store, "webchat", clock=clock, dedup_ttl_seconds=10.0)

    async def scenario() -> None:
        await logger.warning("Ошибка", {}, dedup_key="k")
        await logger.warning("Ошибка", {}, dedup_key="k")
        await logger.warning("Ошибка", {}, dedup_key="k")
        clock.advance(10.0)
        store.fail_next = True
        await logger.warning("Ошибка", {}, dedup_key="k")
        assert len(await inner.list()) == 1
        # Следующая успешная запись после TTL несёт накопленные suppressed.
        await logger.warning("Ошибка", {}, dedup_key="k")
        entries = await inner.list()
        assert len(entries) == 2
        assert entries[0].details["suppressed_count"] == 2

    run(scenario())


def test_logger_fail_safe_timeout_and_unexpected_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class HangingStore:
        async def append(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            await asyncio.sleep(5)

        async def list(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return []

        async def cleanup(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return 0

    class BrokenStore:
        async def append(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("boom")

        async def list(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return []

        async def cleanup(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return 0

    hanging = DebugLogger(HangingStore(), "webchat", write_timeout_seconds=0.02)
    broken = DebugLogger(BrokenStore(), "webchat")

    async def scenario() -> None:
        await hanging.warning("зависание")
        await broken.warning("ошибка")

    run(scenario())
    output = capsys.readouterr().out
    assert "TimeoutError" in output
    assert "RuntimeError" in output
    assert "boom" not in output


def test_logger_invalid_data_does_not_raise(capsys: pytest.CaptureFixture[str]) -> None:
    store = InMemoryDebugLogStore()
    logger = DebugLogger(store, "webchat")

    async def scenario() -> None:
        await logger.log("debug", "неверный уровень")  # type: ignore[arg-type]
        await logger.info("ok")
        entries = await store.list()
        assert [entry.message for entry in entries] == ["ok"]

    run(scenario())
    assert "ValueError" in capsys.readouterr().out


def test_in_memory_entry_immutable_contract() -> None:
    store = InMemoryDebugLogStore()

    async def scenario() -> None:
        entry = await store.append("info", "webchat", "текст", {"event_id": "e1"})
        assert isinstance(entry, DebugLogEntry)
        assert entry.details == {"event_id": "e1"}
        assert await store.list(limit=10, level="info", source="webchat") == [entry]

    run(scenario())


def test_store_cleanup_database_error_propagates() -> None:
    store = InMemoryDebugLogStore(failure=DatabaseError("нет БД"))

    async def scenario() -> None:
        with pytest.raises(DatabaseError):
            await store.cleanup(30)

    run(scenario())
