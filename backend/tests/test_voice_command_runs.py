"""Тесты InMemoryVoiceCommandRunStore и контракта (без реальной БД)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from voice_command_run_store_contract import (
    BASE,
    CONTRACT_CHECKS,
    ContractClock,
    make_run,
)

from ai_house.db import DatabaseError, DatabaseUnavailableError
from ai_house.voice_command_runs import (
    InMemoryVoiceCommandRunStore,
    PostgresVoiceCommandRunStore,
    VoiceCommandRun,
    validate_run,
)


@pytest.mark.parametrize(("name", "check"), CONTRACT_CHECKS)
def test_in_memory_voice_command_run_store_contract(name, check) -> None:
    store = InMemoryVoiceCommandRunStore()
    asyncio.run(check(store, ContractClock()))


def test_failure_injection_raises_database_error() -> None:
    error = DatabaseUnavailableError("БД недоступна")
    store = InMemoryVoiceCommandRunStore(failure=error)
    with pytest.raises(DatabaseError):
        asyncio.run(store.add(make_run()))
    with pytest.raises(DatabaseError):
        asyncio.run(store.get(uuid.uuid4()))
    with pytest.raises(DatabaseError):
        asyncio.run(store.cleanup(30, now=BASE))


def test_cleanup_uses_clock_when_now_not_given() -> None:
    now = [BASE]
    store = InMemoryVoiceCommandRunStore(clock=lambda: now[0])
    old = make_run(created_at=BASE)
    asyncio.run(store.add(old))
    now[0] = BASE + timedelta(days=31)
    assert asyncio.run(store.cleanup(30)) == 1
    assert asyncio.run(store.get(old.id)) is None


class _FakePool:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    async def execute(self, sql: str, *args: object) -> str:
        self.calls.append((sql, args))
        return "DELETE 1"


class _FakeDatabase:
    def __init__(self) -> None:
        self.pool = _FakePool()

    async def get_pool(self) -> _FakePool:
        return self.pool


def test_postgres_cleanup_sql_subtracts_retention_from_explicit_now() -> None:
    database = _FakeDatabase()
    store = PostgresVoiceCommandRunStore(database)  # type: ignore[arg-type]
    explicit_now = BASE + timedelta(days=31)
    assert asyncio.run(store.cleanup(30, now=explicit_now)) == 1
    assert asyncio.run(store.cleanup(30, now=None)) == 1
    sql, args = database.pool.calls[0]
    assert "COALESCE($2::timestamptz, now()) - make_interval(days => $1::integer)" in sql
    assert "created_at <" in sql
    assert args == (30, explicit_now)
    sql_default, args_default = database.pool.calls[1]
    assert sql_default == sql
    assert args_default == (30, None)


def test_validate_run_accepts_minimal_and_rejects_invalid() -> None:
    validate_run(
        VoiceCommandRun(
            id=uuid.uuid4(),
            source="microphone",
            status="no_speech",
            wake_model="nafanya",
            stt_model="gigaam-v4-e2e-ctc:int8",
            created_at=datetime(2026, 12, 28, tzinfo=UTC),
        )
    )
    base = dict(
        id=uuid.uuid4(),
        source="synthetic",
        status="ok",
        wake_model="nafanya",
        stt_model="gigaam-v4-e2e-ctc:int8",
    )
    invalid_kwargs: list[dict[str, object]] = [
        {"source": "other"},
        {"status": "pending"},
        {"answer_status": "maybe"},
        {"wake_model": ""},
        {"stt_model": "x" * 129},
        {"transcript": "x" * 20001},
        {"reply": "x" * 20001},
        {"error": "x" * 501},
        {"wake_score": 1.5},
        {"audio_duration_seconds": -1.0},
        {"command_duration_seconds": float("nan")},
        {"latency_ms": {"Bad-Key": 1.0}},
        {"latency_ms": {"wake_ms": -1.0}},
        {"latency_ms": {"wake_ms": float("inf")}},
        {"latency_ms": {"wake_ms": True}},
        {"latency_ms": {f"k{i}": 1.0 for i in range(17)}},
    ]
    for overrides in invalid_kwargs:
        with pytest.raises(ValueError):
            validate_run(VoiceCommandRun(**{**base, **overrides}))  # type: ignore[arg-type]


def test_in_memory_normalizes_naive_datetime_and_copies_latency() -> None:
    store = InMemoryVoiceCommandRunStore()
    latency = {"wake_ms": 1.0}
    run = VoiceCommandRun(
        id=uuid.uuid4(),
        source="file",
        status="ok",
        wake_model="nafanya",
        stt_model="gigaam-v4-e2e-ctc:int8",
        latency_ms=latency,
        created_at=datetime(2026, 12, 28, 10, 0, 0),
    )
    asyncio.run(store.add(run))
    stored = asyncio.run(store.get(run.id))
    assert stored is not None
    assert stored.created_at.tzinfo is not None
    assert stored.created_at == BASE
    latency["wake_ms"] = 999.0
    assert stored.latency_ms == {"wake_ms": 1.0}
