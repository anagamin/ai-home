"""Тесты моделей и InMemoryEggStore (включая общий контракт и пример владельца)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from egg_store_contract import CONTRACT_CHECKS, ContractClock
from pydantic import ValidationError

from ai_house.eggs import (
    CoopEggCount,
    CoopEggState,
    CoopVisitDraft,
    EggConflictError,
    EggNotFoundError,
    InMemoryEggStore,
)


@pytest.mark.parametrize(("name", "check"), CONTRACT_CHECKS)
def test_inmemory_store_contract(name: str, check) -> None:
    store = InMemoryEggStore(house_timezone=UTC, clock=ContractClock().now)
    clock = ContractClock()
    try:
        asyncio.run(check(store, clock))
    except Exception as exc:  # pragma: no cover - сообщение с именем проверки
        raise AssertionError(f"контрактный тест {name} упал: {exc}") from exc


def _now() -> datetime:
    return datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


async def _claim_and_complete(store: InMemoryEggStore, now: datetime, eggs: int | None, **kwargs):
    claim = await store.claim_count(
        now=now,
        max_calls_per_hour=100,
        next_count_at=kwargs.pop("next_count_at", now + timedelta(seconds=300)),
        visit_id=kwargs.pop("visit_id", None),
    )
    assert claim is not None
    if eggs is not None:
        await store.complete_count(
            claim.id,
            now=now,
            eggs=eggs,
            confidence=kwargs.pop("confidence", 0.9),
            hen_present=kwargs.pop("hen_present", False),
            occluded=kwargs.pop("occluded", False),
            reason="тест",
            raw={"reason": "тест"},
            photo_file=kwargs.pop("photo_file", None),
            finalize=False,
        )
    else:
        await store.complete_count(
            claim.id,
            now=now,
            error=kwargs.pop("error", "ошибка"),
            finalize=False,
            **kwargs,
        )
    return claim


def test_owner_example_4_collect_plus1() -> None:
    async def scenario() -> None:
        store = InMemoryEggStore(house_timezone=UTC, clock=_now())
        now = _now()
        # Bootstrap 0 → четыре кладки по +1 → current=4, laid_today=4.
        claim = await _claim_and_complete(store, now, 0)
        await store.apply_count(claim.id, now=now, min_confidence=0.7, next_count_at=now)
        for expected in range(1, 5):
            tick = now + timedelta(minutes=expected)
            visit = await store.record_visit(
                CoopVisitDraft(
                    frigate_event_id=f"evt-{expected}",
                    camera="coop",
                    started_at=tick - timedelta(minutes=2),
                    ended_at=tick - timedelta(minutes=1),
                ),
                tick,
            )
            claim = await _claim_and_complete(store, tick, expected, visit_id=visit.id)
            applied = await store.apply_count(
                claim.id,
                now=tick,
                min_confidence=0.7,
                laid_at=visit.ended_at,
                next_count_at=tick,
            )
            assert applied.status == "accepted"
            assert applied.outcome == "lay"
        state = await store.get_state()
        assert state.current_eggs == 4
        assert state.laid_today == 4
        assert len(await store.list_lays()) == 4

        # Собрал яйца: current=0, laid_today не меняется, запись manual.
        tick = now + timedelta(minutes=10)
        state = await store.collect_manual(tick)
        assert state.current_eggs == 0
        assert state.laid_today == 4
        assert state.dirty is True
        manual = [c for c in store._collections.values() if c.method == "manual"]
        assert len(manual) == 1
        assert manual[0].eggs_before == 4
        assert manual[0].current_after == 0
        assert manual[0].count_id is None

        # +1 после сбора: current=1, laid_today=5.
        tick = now + timedelta(minutes=15)
        visit = await store.record_visit(
            CoopVisitDraft(
                frigate_event_id="evt-5",
                camera="coop",
                started_at=tick - timedelta(minutes=2),
                ended_at=tick - timedelta(minutes=1),
            ),
            tick,
        )
        claim = await _claim_and_complete(store, tick, 1, visit_id=visit.id)
        applied = await store.apply_count(
            claim.id, now=tick, min_confidence=0.7, laid_at=visit.ended_at, next_count_at=tick
        )
        assert applied.outcome == "lay"
        assert applied.delta == 1
        state = await store.get_state()
        assert state.current_eggs == 1
        assert state.laid_today == 5
        lays = await store.list_lays()
        assert len(lays) == 5

    asyncio.run(scenario())


def test_models_are_frozen_and_validate() -> None:
    now = _now()
    state = CoopEggState(day=now.date(), updated_at=now)
    with pytest.raises(ValidationError):
        state.current_eggs = 5  # type: ignore[misc]
    count = CoopEggCount(
        id="00000000-0000-4000-8000-000000000001", counted_at=now, current_before=0
    )  # type: ignore[arg-type]
    assert count.status == "ignored"
    assert count.outcome == "unknown"
    with pytest.raises(ValidationError):
        CoopEggCount(
            id="00000000-0000-4000-8000-000000000002",
            counted_at=now,
            current_before=-1,
        )


def test_inmemory_concurrent_claim_last_budget_slot() -> None:
    async def scenario() -> None:
        store = InMemoryEggStore(house_timezone=UTC, clock=_now())
        now = _now()
        first = await store.claim_count(now=now, max_calls_per_hour=2, next_count_at=now)
        assert first is not None
        results = await asyncio.gather(
            store.claim_count(now=now, max_calls_per_hour=2, next_count_at=now),
            store.claim_count(now=now, max_calls_per_hour=2, next_count_at=now),
        )
        won = [item for item in results if item is not None]
        assert len(won) == 1
        assert await store.claim_count(now=now, max_calls_per_hour=2, next_count_at=now) is None
        assert len(store._counts) == 2

    asyncio.run(scenario())


def test_inmemory_concurrent_resolve_and_collect() -> None:
    async def scenario() -> None:
        store = InMemoryEggStore(house_timezone=UTC, clock=_now())
        now = _now()
        claim = await _claim_and_complete(store, now, 2)
        await store.apply_count(claim.id, now=now, min_confidence=0.7, next_count_at=now)
        tick = now + timedelta(minutes=10)
        pending_claim = await store.claim_count(
            now=tick,
            max_calls_per_hour=100,
            next_count_at=tick + timedelta(seconds=300),
        )
        assert pending_claim is not None
        await store.complete_count(
            pending_claim.id,
            now=tick,
            eggs=4,
            confidence=0.2,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        await store.apply_count(pending_claim.id, now=tick, min_confidence=0.7, next_count_at=tick)
        result = await asyncio.gather(
            store.resolve_pending(
                pending_claim.id,
                accept=True,
                now=tick + timedelta(seconds=1),
                retry_seconds=300.0,
            ),
            store.collect_manual(tick + timedelta(seconds=1)),
            return_exceptions=True,
        )
        state = await store.get_state()
        assert state.current_eggs == 0
        assert state.pending_count_id is None
        lays = await store.list_lays()
        if isinstance(result[0], EggConflictError):
            assert all(lay.count_id != pending_claim.id for lay in lays)
        else:
            assert result[0].resolution == "accepted"
            assert [lay.count_id for lay in lays].count(pending_claim.id) == 1

    asyncio.run(scenario())


def test_inmemory_concurrent_double_resolve() -> None:
    async def scenario() -> None:
        store = InMemoryEggStore(house_timezone=UTC, clock=_now())
        now = _now()
        claim = await _claim_and_complete(store, now, 2)
        await store.apply_count(claim.id, now=now, min_confidence=0.7, next_count_at=now)
        tick = now + timedelta(minutes=10)
        pending_claim = await store.claim_count(
            now=tick,
            max_calls_per_hour=100,
            next_count_at=tick + timedelta(seconds=300),
        )
        assert pending_claim is not None
        await store.complete_count(
            pending_claim.id,
            now=tick,
            eggs=4,
            confidence=0.2,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        await store.apply_count(pending_claim.id, now=tick, min_confidence=0.7, next_count_at=tick)
        results = await asyncio.gather(
            store.resolve_pending(
                pending_claim.id,
                accept=True,
                now=tick + timedelta(seconds=1),
                retry_seconds=300.0,
            ),
            store.resolve_pending(
                pending_claim.id,
                accept=True,
                now=tick + timedelta(seconds=1),
                retry_seconds=300.0,
            ),
        )
        assert sorted(item.resolution for item in results) == ["accepted", "already_resolved"]
        lays = await store.list_lays()
        assert [lay.count_id for lay in lays].count(pending_claim.id) == 1

    asyncio.run(scenario())


def test_inmemory_duplicate_pending_and_baseline_conflict() -> None:
    async def scenario() -> None:
        store = InMemoryEggStore(house_timezone=UTC, clock=_now())
        now = _now()
        claim = await _claim_and_complete(store, now, 2)
        await store.apply_count(claim.id, now=now, min_confidence=0.7, next_count_at=now)

        # Устаревший baseline: claim при current=2, ручной сбор → current=0, apply → конфликт.
        tick2 = now + timedelta(seconds=30)
        stale = await _claim_and_complete(store, tick2, 1)
        await store.collect_manual(tick2 + timedelta(seconds=1))
        with pytest.raises(EggConflictError):
            await store.apply_count(stale.id, now=tick2 + timedelta(seconds=2), min_confidence=0.7)
        assert (await store.get_state()).current_eggs == 0

        tick = now + timedelta(minutes=10)
        pending_claim = await store.claim_count(
            now=tick,
            max_calls_per_hour=100,
            next_count_at=tick + timedelta(seconds=300),
        )
        assert pending_claim is not None
        await store.complete_count(
            pending_claim.id,
            now=tick,
            eggs=3,
            confidence=0.3,
            hen_present=False,
            occluded=False,
            reason="?",
            raw={},
            finalize=False,
        )
        pending = await store.apply_count(
            pending_claim.id, now=tick, min_confidence=0.7, next_count_at=tick
        )
        assert pending.status == "pending"
        # Ручной сбор инвалидирует pending → решение по нему конфликт.
        await store.collect_manual(tick + timedelta(seconds=1))
        with pytest.raises(EggConflictError):
            await store.resolve_pending(
                pending_claim.id,
                accept=True,
                now=tick + timedelta(seconds=2),
                retry_seconds=300.0,
            )
        with pytest.raises(EggNotFoundError):
            await store.resolve_pending(
                "00000000-0000-4000-8000-0000000000ff",  # type: ignore[arg-type]
                accept=False,
                now=tick,
                retry_seconds=300.0,
            )

    asyncio.run(scenario())
