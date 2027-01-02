"""Контрактные проверки EggStore: одинаково для InMemory и PostgreSQL.

Запускаются из test_eggs.py (InMemoryEggStore, всегда) и
test_eggs_postgres.py (PostgresEggStore, marker postgres при заданном
TEST_POSTGRES_DSN и БД с суффиксом _test).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

import pytest

from ai_house.eggs import (
    CoopEggCount,
    CoopVisitDraft,
    EggConflictError,
    EggNotFoundError,
    EggStore,
)

BASE_DAY_TIME = time(12, 0, 0)


@dataclass
class ContractClock:
    now: datetime = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _base(day) -> datetime:
    return datetime.combine(day, BASE_DAY_TIME, tzinfo=UTC)


async def _make_count(
    store: EggStore,
    *,
    now: datetime,
    eggs: int | None,
    confidence: float | None = 0.9,
    hen_present: bool | None = False,
    occluded: bool | None = False,
    visit_id=None,
    verification_of=None,
    photo_file: str | None = None,
    error: str | None = None,
    max_calls: int = 100,
    next_count_at: datetime | None = None,
):
    claim = await store.claim_count(
        now=now,
        max_calls_per_hour=max_calls,
        next_count_at=next_count_at or now + timedelta(seconds=300),
        visit_id=visit_id,
        photo_file=photo_file,
        verification_of=verification_of,
    )
    assert claim is not None
    if error is None and eggs is not None:
        await store.complete_count(
            claim.id,
            now=now,
            eggs=eggs,
            confidence=confidence,
            hen_present=hen_present,
            occluded=occluded,
            reason="тест",
            raw={"reason": "тест"},
            photo_file=photo_file,
            finalize=False,
        )
    else:
        await store.complete_count(
            claim.id, now=now, error=error, photo_file=photo_file, finalize=False
        )
    return claim


async def check_bootstrap_collection_lay(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    assert state.initialized is False
    assert state.current_eggs == 0
    assert state.laid_today == 0

    # Bootstrap: первый достоверный подсчёт задаёт baseline без кладки.
    claim = await _make_count(store, now=base, eggs=3)
    applied = await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)
    assert applied.status == "accepted"
    assert applied.outcome == "unchanged"
    assert applied.delta == 0
    state = await store.get_state()
    assert state.initialized is True
    assert state.current_eggs == 3
    assert state.laid_today == 0
    assert state.dirty is False
    assert state.last_count_at == base
    assert await store.list_lays() == []

    # Уменьшение: авто-сбор без изменения laid_today.
    t1 = base + timedelta(minutes=1)
    claim = await _make_count(store, now=t1, eggs=1)
    applied = await store.apply_count(claim.id, now=t1, min_confidence=0.7, next_count_at=t1)
    assert applied.status == "accepted"
    assert applied.outcome == "collection"
    assert applied.delta == -2
    state = await store.get_state()
    assert state.current_eggs == 1
    assert state.laid_today == 0
    assert state.dirty is False
    assert await store.list_lays() == []

    # Рост с визитом: кладка, laid_at = ended_at визита, фото из визита.
    visit = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-1",
            camera="coop",
            started_at=base + timedelta(minutes=2),
            ended_at=base + timedelta(minutes=3),
        ),
        t1,
    )
    photo = "visit_11111111-1111-4111-8111-111111111111.jpg"
    assert await store.set_visit_photo(visit.id, photo, t1) is True
    assert await store.set_visit_photo(visit.id, photo, t1) is False
    t2 = base + timedelta(minutes=5)
    claim = await _make_count(store, now=t2, eggs=3, visit_id=visit.id)
    applied = await store.apply_count(
        claim.id, now=t2, min_confidence=0.7, laid_at=visit.ended_at, next_count_at=t2
    )
    assert applied.status == "accepted"
    assert applied.outcome == "lay"
    assert applied.delta == 2
    state = await store.get_state()
    assert state.current_eggs == 3
    assert state.laid_today == 2
    assert state.dirty is False
    lays = await store.list_lays()
    assert len(lays) == 1
    assert lays[0].count_id == claim.id
    assert lays[0].visit_id == visit.id
    assert lays[0].photo_file == photo
    assert lays[0].eggs_after == 3
    assert lays[0].delta == 2
    assert lays[0].laid_at == visit.ended_at


async def check_hen_occluded_errors_and_pending(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    claim = await _make_count(store, now=base, eggs=2)
    await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)
    assert (await store.get_state()).current_eggs == 2

    # hen_present / occluded без роста → ignored, счётчики не меняются, dirty сохраняется.
    t1 = base + timedelta(minutes=1)
    visit = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-2",
            camera="coop",
            started_at=t1,
            ended_at=t1 + timedelta(seconds=10),
        ),
        t1,
    )
    assert visit.id is not None
    assert (await store.get_state()).dirty is True
    t2 = t1 + timedelta(minutes=1)
    claim = await _make_count(
        store, now=t2, eggs=2, hen_present=True, next_count_at=t2 + timedelta(seconds=300)
    )
    ignored = await store.apply_count(
        claim.id, now=t2, min_confidence=0.7, next_count_at=t2 + timedelta(seconds=300)
    )
    assert ignored.status == "ignored"
    assert ignored.outcome == "unknown"
    state = await store.get_state()
    assert state.current_eggs == 2
    assert state.dirty is True
    assert state.next_count_at == t2 + timedelta(seconds=300)
    assert state.pending_count_id is None

    t3 = t2 + timedelta(minutes=6)
    claim = await _make_count(store, now=t3, eggs=1, occluded=True, next_count_at=t3)
    ignored = await store.apply_count(claim.id, now=t3, min_confidence=0.7, next_count_at=t3)
    assert ignored.status == "ignored"
    assert (await store.get_state()).current_eggs == 2

    t4 = t3 + timedelta(minutes=1)
    claim = await _make_count(store, now=t4, eggs=None, error="сбой AI", next_count_at=t4)
    ignored = await store.apply_count(claim.id, now=t4, min_confidence=0.7, next_count_at=t4)
    assert ignored.status == "ignored"
    assert ignored.error == "сбой AI"

    # Низкая уверенность → pending; pending блокирует новые claim.
    t5 = t4 + timedelta(minutes=1)
    pending_claim = await _make_count(
        store, now=t5, eggs=4, confidence=0.4, next_count_at=t5 + timedelta(seconds=300)
    )
    pending = await store.apply_count(
        pending_claim.id,
        now=t5,
        min_confidence=0.7,
        next_count_at=t5 + timedelta(seconds=300),
    )
    assert pending.status == "pending"
    assert pending.delta == 2
    state = await store.get_state()
    assert state.pending_count_id == pending_claim.id
    assert state.dirty is False
    assert state.current_eggs == 2
    assert (await store.get_pending()).id == pending_claim.id
    blocked = await store.claim_count(
        now=t5, max_calls_per_hour=100, next_count_at=t5 + timedelta(seconds=300)
    )
    assert blocked is None

    # Подтверждение pending: применяет current_before → N (кладка), ровно один раз.
    resolved = await store.resolve_pending(
        pending_claim.id, accept=True, now=t5 + timedelta(seconds=5), retry_seconds=300.0
    )
    assert resolved.resolution == "accepted"
    state = await store.get_state()
    assert state.current_eggs == 4
    assert state.laid_today == 2
    assert state.pending_count_id is None
    assert state.dirty is False
    lays = await store.list_lays()
    assert len(lays) == 1 and lays[0].count_id == pending_claim.id
    repeated = await store.resolve_pending(
        pending_claim.id, accept=True, now=t5 + timedelta(seconds=10), retry_seconds=300.0
    )
    assert repeated.resolution == "already_resolved"
    assert len(await store.list_lays()) == 1
    with pytest.raises(EggConflictError):
        await store.resolve_pending(
            pending_claim.id, accept=False, now=t5 + timedelta(seconds=11), retry_seconds=300.0
        )
    with pytest.raises(EggNotFoundError):
        await store.resolve_pending(
            "00000000-0000-4000-8000-000000000000",
            accept=True,
            now=t5,  # type: ignore[arg-type]
            retry_seconds=300.0,
        )

    # Отклонение pending: baseline/статистика не меняются, dirty=true, retry-граница.
    t6 = t5 + timedelta(minutes=10)
    claim = await _make_count(
        store, now=t6, eggs=6, confidence=0.3, next_count_at=t6 + timedelta(seconds=300)
    )
    pending = await store.apply_count(
        claim.id, now=t6, min_confidence=0.7, next_count_at=t6 + timedelta(seconds=300)
    )
    assert pending.status == "pending"
    state_before = await store.get_state()
    days_before = await store.list_days()
    reject_time = t6 + timedelta(seconds=1)
    rejected = await store.resolve_pending(
        claim.id, accept=False, now=reject_time, retry_seconds=300.0
    )
    assert rejected.resolution == "rejected"
    state = await store.get_state()
    assert state.current_eggs == 4
    assert state.initialized is True
    assert state.laid_today == 2
    assert state.last_count_at == state_before.last_count_at
    assert state.pending_count_id is None
    assert state.dirty is True
    assert state.next_count_at == t6 + timedelta(seconds=301)
    assert len(await store.list_lays()) == 1
    assert await store.list_days() == days_before
    assert (
        await store.resolve_pending(
            claim.id, accept=False, now=t6 + timedelta(seconds=2), retry_seconds=300.0
        )
    ).resolution == "already_resolved"
    with pytest.raises(EggConflictError):
        await store.resolve_pending(
            claim.id, accept=True, now=t6 + timedelta(seconds=3), retry_seconds=300.0
        )
    assert (await store.get_state()).next_count_at == t6 + timedelta(seconds=301)


async def check_growth_verification_and_manual_collect(
    store: EggStore, clock: ContractClock
) -> None:
    state = await store.get_state()
    base = _base(state.day)
    claim = await _make_count(store, now=base, eggs=1)
    await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)

    # Рост: первая попытка сохраняется ignored, вторая — verification_of.
    t1 = base + timedelta(minutes=1)
    first = await _make_count(store, now=t1, eggs=3)
    again = await store.claim_count(
        now=t1,
        max_calls_per_hour=100,
        next_count_at=t1 + timedelta(seconds=300),
        verification_of=first.id,
    )
    assert again is not None and again.verification_of == first.id
    assert again.current_before == 1
    await store.complete_count(
        again.id,
        now=t1,
        eggs=2,
        confidence=0.9,
        hen_present=False,
        occluded=False,
        reason="расхождение",
        raw={},
        finalize=False,
    )
    pending = await store.complete_count(
        again.id,
        now=t1,
        eggs=2,
        confidence=0.9,
        hen_present=False,
        occluded=False,
        reason="расхождение",
        raw={},
        status="pending",
        outcome="unknown",
        delta=1,
        next_count_at=t1 + timedelta(seconds=300),
    )
    assert pending.status == "pending"
    assert pending.verification_of == first.id
    assert pending.delta == 1
    assert (await store.get_state()).pending_count_id == again.id

    # Ручной сбор во время pending: pending инвалидируется, dirty=true.
    collected = await store.collect_manual(t1 + timedelta(seconds=5))
    assert collected.current_eggs == 0
    assert collected.pending_count_id is None
    assert collected.dirty is True
    assert collected.laid_today == 0
    assert await store.get_pending() is None
    with pytest.raises(EggConflictError):
        await store.resolve_pending(
            again.id, accept=True, now=t1 + timedelta(seconds=6), retry_seconds=300.0
        )

    # Рост, подтверждённый второй проверкой: lay ровно один раз.
    t2 = t1 + timedelta(minutes=10)
    first2 = await _make_count(store, now=t2, eggs=2)
    second = await store.claim_count(
        now=t2,
        max_calls_per_hour=100,
        next_count_at=t2 + timedelta(seconds=300),
        verification_of=first2.id,
    )
    assert second is not None
    await store.complete_count(
        second.id,
        now=t2,
        eggs=2,
        confidence=0.9,
        hen_present=False,
        occluded=False,
        reason="подтверждено",
        raw={},
        finalize=False,
    )
    applied = await store.apply_count(
        second.id, now=t2, min_confidence=0.7, laid_at=t2, next_count_at=t2
    )
    assert applied.status == "accepted"
    assert applied.outcome == "lay"
    assert applied.delta == 2
    state = await store.get_state()
    assert state.current_eggs == 2
    assert state.laid_today == 2
    assert len(await store.list_lays()) == 1


async def check_claim_budget_cursor_and_quiet(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    assert state.event_cursor_start_at is None
    assert await store.advance_event_cursor(base, base) == base
    assert await store.advance_event_cursor(base - timedelta(seconds=5), base) == base
    later = base + timedelta(seconds=10)
    assert await store.advance_event_cursor(later, base) == later
    assert (await store.get_state()).event_cursor_start_at == later

    # Тишина: next_count_at не раньше observed + quiet и не уменьшается.
    t = base + timedelta(minutes=1)
    assert await store.note_bird_activity(t, t, 120.0) == t + timedelta(seconds=120)
    assert await store.note_bird_activity(t - timedelta(seconds=10), t, 120.0) == t + timedelta(
        seconds=120
    )
    shifted = await store.note_bird_activity(t + timedelta(seconds=30), t, 120.0)
    assert shifted == t + timedelta(seconds=150)

    # До next_count_at обычный claim запрещён, verification — разрешён.
    too_early = t + timedelta(seconds=10)
    assert (
        await store.claim_count(
            now=too_early, max_calls_per_hour=10, next_count_at=too_early + timedelta(seconds=300)
        )
        is None
    )
    due = shifted
    first = await store.claim_count(
        now=due, max_calls_per_hour=2, next_count_at=due + timedelta(seconds=300)
    )
    assert first is not None
    assert first.current_before == 0
    # Вторая verification-попытка не проверяет next_count_at, но расходует бюджет.
    second = await store.claim_count(
        now=due,
        max_calls_per_hour=2,
        next_count_at=due + timedelta(seconds=300),
        verification_of=first.id,
    )
    assert second is not None and second.verification_of == first.id
    third = await store.claim_count(
        now=due + timedelta(seconds=1),
        max_calls_per_hour=2,
        next_count_at=due + timedelta(seconds=300),
    )
    assert third is None
    fourth = await store.claim_count(
        now=due + timedelta(seconds=1),
        max_calls_per_hour=2,
        next_count_at=due + timedelta(seconds=300),
        verification_of=first.id,
    )
    assert fourth is None
    # Через час окно освобождается.
    after_hour = due + timedelta(hours=1, seconds=1)
    fifth = await store.claim_count(now=after_hour, max_calls_per_hour=2, next_count_at=after_hour)
    assert fifth is not None


async def check_visits_rollover_daily_and_night(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    assert state.day == base.date()

    # Bootstrap 0, затем кладка +2 через визит.
    claim = await _make_count(store, now=base, eggs=0)
    await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)
    draft = CoopVisitDraft(
        frigate_event_id="evt-roll",
        camera="coop",
        started_at=base + timedelta(hours=10),
        ended_at=base + timedelta(hours=10, minutes=50),
    )
    visit = await store.record_visit(draft, base)
    duplicate = await store.record_visit(draft, base + timedelta(minutes=1))
    assert duplicate.id == visit.id
    assert len(await store.list_visits_missing_photos()) == 1
    t1 = base + timedelta(hours=11)
    claim = await _make_count(store, now=t1, eggs=2, visit_id=visit.id)
    await store.apply_count(
        claim.id, now=t1, min_confidence=0.7, laid_at=visit.ended_at, next_count_at=t1
    )
    state = await store.get_state()
    assert state.laid_today == 2

    # Смена суток: вчерашний день фиксируется, laid_today=0.
    next_day = state.day + timedelta(days=1)
    next_base = _base(next_day)
    rolled = await store.rollover_day(next_base, next_day)
    assert rolled.day == next_day
    assert rolled.laid_today == 0
    days = await store.list_days()
    assert days[0].day == state.day
    assert days[0].laid_count == 2
    assert days[0].final_eggs == 2

    # Поздний визит вчера: дельта уходит во вчерашнюю статистику, laid_today не растёт.
    day_start = datetime.combine(state.day, time(0, 0), tzinfo=UTC)
    late_visit = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-late",
            camera="coop",
            started_at=day_start + timedelta(hours=23, minutes=40),
            ended_at=day_start + timedelta(hours=23, minutes=55),
        ),
        next_base,
    )
    t2 = next_base + timedelta(minutes=30)
    claim = await _make_count(store, now=t2, eggs=3, visit_id=late_visit.id)
    applied = await store.apply_count(
        claim.id,
        now=t2,
        min_confidence=0.7,
        laid_at=late_visit.ended_at,
        next_count_at=t2,
    )
    assert applied.outcome == "lay"
    state = await store.get_state()
    assert state.current_eggs == 3
    assert state.laid_today == 0
    days = await store.list_days()
    by_day = {item.day: item for item in days}
    assert by_day[base.date()].laid_count == 3
    assert by_day[base.date()].final_eggs == 3

    # Рост без визита (idle/night): visit_id/photo_file NULL, laid_at = время обнаружения.
    t3 = next_base + timedelta(hours=8)
    claim = await _make_count(store, now=t3, eggs=5, visit_id=None)
    applied = await store.apply_count(
        claim.id, now=t3, min_confidence=0.7, laid_at=t3, next_count_at=t3
    )
    assert applied.outcome == "lay"
    lays = await store.list_lays()
    assert lays[0].visit_id is None
    assert lays[0].photo_file is None
    assert lays[0].laid_at == t3
    assert lays[0].delta == 2
    state = await store.get_state()
    assert state.laid_today == 2

    finalized = await store.finalize_night_recount(next_day, t3 + timedelta(minutes=1))
    assert finalized.night_recount_day == next_day
    days = await store.list_days()
    by_day = {item.day: item for item in days}
    assert by_day[next_day].final_eggs == 5


async def check_cleanup_and_references(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    # Старый принятый подсчёт с визитом, кладкой и фото.
    old_visit = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-old",
            camera="coop",
            started_at=base,
            ended_at=base + timedelta(seconds=5),
        ),
        base,
    )
    old_photo = "visit_22222222-2222-4222-8222-222222222222.jpg"
    assert await store.set_visit_photo(old_visit.id, old_photo, base) is True
    claim = await _make_count(
        store, now=base + timedelta(seconds=10), eggs=0, visit_id=old_visit.id
    )
    await store.apply_count(
        claim.id, now=base + timedelta(seconds=10), min_confidence=0.7, next_count_at=base
    )
    claim = await _make_count(
        store,
        now=base + timedelta(minutes=1),
        eggs=2,
        visit_id=old_visit.id,
        photo_file="count_33333333-3333-4333-8333-333333333333.jpg",
    )
    await store.apply_count(
        claim.id,
        now=base + timedelta(minutes=1),
        min_confidence=0.7,
        laid_at=base + timedelta(seconds=5),
        next_count_at=base + timedelta(minutes=1),
    )
    # Старый pending, который должен быть инвалидирован очисткой.
    old_pending = await _make_count(store, now=base + timedelta(minutes=2), eggs=5, confidence=0.2)
    await store.complete_count(
        old_pending.id,
        now=base + timedelta(minutes=2),
        eggs=5,
        confidence=0.2,
        hen_present=False,
        occluded=False,
        reason="низкая",
        raw={},
        status="pending",
        outcome="unknown",
        delta=5,
        next_count_at=base + timedelta(minutes=2),
    )
    assert (await store.get_state()).dirty is False
    refs = await store.list_photo_references()
    assert old_photo in refs
    assert "count_33333333-3333-4333-8333-333333333333.jpg" in refs

    # После сдвига времени старые записи (включая старый pending) удаляются.
    later = base + timedelta(days=31)
    removed = await store.cleanup(30, now=later + timedelta(minutes=1))
    assert removed >= 4
    state = await store.get_state()
    assert state.pending_count_id is None
    assert state.dirty is True
    assert await store.get_pending() is None
    lays_after = await store.list_lays()
    assert all(lay.count_id != claim.id for lay in lays_after)
    assert all(lay.count_id != old_pending.id for lay in lays_after)
    refs_after = await store.list_photo_references()
    assert old_photo not in refs_after
    assert "count_33333333-3333-4333-8333-333333333333.jpg" not in refs_after
    # Свежая попытка после очистки создаётся и переживает повторный cleanup.
    fresh = await _make_count(store, now=later + timedelta(minutes=2), eggs=1)
    assert fresh is not None
    assert await store.cleanup(30, now=later + timedelta(minutes=3)) == 0


async def check_photo_retry_and_lay_backfill(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    claim = await _make_count(store, now=base, eggs=0)
    await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)

    # Кладка без фото визита: фото докачивается позже и подтягивается в lay.
    visit = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-lay-photo",
            camera="coop",
            started_at=base + timedelta(seconds=1),
            ended_at=base + timedelta(seconds=10),
        ),
        base + timedelta(seconds=1),
    )
    t_lay = base + timedelta(seconds=20)
    claim = await _make_count(store, now=t_lay, eggs=2, visit_id=visit.id)
    await store.apply_count(
        claim.id,
        now=t_lay,
        min_confidence=0.7,
        laid_at=visit.ended_at,
        next_count_at=t_lay,
    )
    assert (await store.list_lays())[0].photo_file is None
    photo = "visit_44444444-4444-4444-8444-444444444444.jpg"
    assert await store.set_visit_photo(visit.id, photo, base + timedelta(seconds=25)) is True
    assert (await store.list_lays())[0].photo_file == photo

    # has_snapshot=False не выбирается для ретраев.
    no_snapshot = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-no-snapshot",
            camera="coop",
            started_at=base + timedelta(seconds=2),
            ended_at=base + timedelta(seconds=3),
            has_snapshot=False,
        ),
        base + timedelta(seconds=2),
    )
    old_visit = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-old-photo",
            camera="coop",
            started_at=base + timedelta(seconds=4),
            ended_at=base + timedelta(seconds=5),
        ),
        base + timedelta(seconds=4),
    )
    t_fail = base + timedelta(seconds=30)
    missing = await store.list_visits_missing_photos(t_fail, 10, max_attempts=2)
    missing_ids = {item.id for item in missing}
    assert no_snapshot.id not in missing_ids
    assert old_visit.id in missing_ids

    # Backoff: после неудачи визит не выбирается до next_attempt_at.
    assert await store.mark_visit_photo_failed(old_visit.id, t_fail + timedelta(seconds=30))
    assert old_visit.id not in {
        item.id
        for item in await store.list_visits_missing_photos(
            t_fail + timedelta(seconds=10), 10, max_attempts=2
        )
    }
    fresh = await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-fresh-photo",
            camera="coop",
            started_at=base + timedelta(seconds=40),
            ended_at=base + timedelta(seconds=50),
        ),
        t_fail + timedelta(seconds=15),
    )
    due_ids = {
        item.id
        for item in await store.list_visits_missing_photos(
            t_fail + timedelta(seconds=10), 10, max_attempts=2
        )
    }
    # Неудачный старый визит на backoff не блокирует свежий.
    assert fresh.id in due_ids
    assert old_visit.id not in due_ids

    # Второй неудачный заход достигает max_attempts=2 → больше не выбирается.
    assert await store.mark_visit_photo_failed(old_visit.id, t_fail + timedelta(seconds=60))
    assert old_visit.id not in {
        item.id
        for item in await store.list_visits_missing_photos(
            t_fail + timedelta(seconds=1000), 10, max_attempts=2
        )
    }
    assert fresh.id in {
        item.id
        for item in await store.list_visits_missing_photos(
            t_fail + timedelta(seconds=1000), 10, max_attempts=2
        )
    }
    # Отсрочка (недоступность Frigate) не расходует попытки, только сдвигает дату.
    defer_until = t_fail + timedelta(seconds=1200)
    assert await store.defer_visit_photo(fresh.id, defer_until) is True
    assert fresh.id not in {
        item.id
        for item in await store.list_visits_missing_photos(
            t_fail + timedelta(seconds=1000), 10, max_attempts=2
        )
    }
    deferred = {
        item.id: item
        for item in await store.list_visits_missing_photos(
            t_fail + timedelta(seconds=1300), 10, max_attempts=2
        )
    }
    assert fresh.id in deferred
    assert deferred[fresh.id].photo_attempts == 0
    assert deferred[fresh.id].photo_next_attempt_at == defer_until


async def check_reject_bootstrap_pending(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    claim = await _make_count(store, now=base, eggs=4, confidence=0.3)
    pending = await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)
    assert pending.status == "pending"
    assert (await store.get_state()).initialized is False
    days_before = await store.list_days()
    reject_time = base + timedelta(seconds=1)
    resolved = await store.resolve_pending(
        claim.id, accept=False, now=reject_time, retry_seconds=300.0
    )
    assert resolved.resolution == "rejected"
    state = await store.get_state()
    assert state.initialized is False
    assert state.current_eggs == 0
    assert state.laid_today == 0
    assert state.dirty is True
    assert state.pending_count_id is None
    assert state.last_count_at is None
    assert state.next_count_at == reject_time + timedelta(seconds=300)
    assert await store.list_lays() == []
    assert await store.list_days() == days_before
    # До retry новый подсчёт не разрешён.
    assert (
        await store.claim_count(
            now=reject_time + timedelta(seconds=1),
            max_calls_per_hour=100,
            next_count_at=reject_time + timedelta(seconds=300),
        )
        is None
    )
    # Повторное отклонение идемпотентно, подтверждение отклонённого — конфликт.
    assert (
        await store.resolve_pending(
            claim.id, accept=False, now=reject_time + timedelta(seconds=2), retry_seconds=300.0
        )
    ).resolution == "already_resolved"
    with pytest.raises(EggConflictError):
        await store.resolve_pending(
            claim.id, accept=True, now=reject_time + timedelta(seconds=3), retry_seconds=300.0
        )
    assert (await store.get_state()).next_count_at == reject_time + timedelta(seconds=300)
    # После retry подсчёт снова разрешён; bootstrap остаётся неинициализированным.
    next_claim = await store.claim_count(
        now=reject_time + timedelta(seconds=300),
        max_calls_per_hour=100,
        next_count_at=reject_time + timedelta(seconds=600),
    )
    assert next_claim is not None


async def check_reject_preserves_late_visit_dirty(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    boot = await _make_count(store, now=base, eggs=2)
    await store.apply_count(boot.id, now=base, min_confidence=0.7, next_count_at=base)
    pending_claim = await _make_count(store, now=base, eggs=4, confidence=0.3)
    pending = await store.apply_count(
        pending_claim.id, now=base, min_confidence=0.7, next_count_at=base
    )
    assert pending.status == "pending"
    # Визит во время ожидания pending (10:20) поднимает dirty и quiet-границу.
    visit_time = base + timedelta(minutes=20)
    await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-during-pending",
            camera="coop",
            started_at=visit_time - timedelta(minutes=1),
            ended_at=visit_time,
        ),
        visit_time,
    )
    quiet_until = await store.note_bird_activity(visit_time, visit_time, 120.0)
    assert quiet_until == visit_time + timedelta(seconds=120)
    # Reject в 10:30: retry=30s даёт 10:30:30 (quiet-граница 10:22 раньше и не мешает).
    reject_time = base + timedelta(minutes=30)
    resolved = await store.resolve_pending(
        pending_claim.id, accept=False, now=reject_time, retry_seconds=30.0
    )
    assert resolved.resolution == "rejected"
    state = await store.get_state()
    assert state.initialized is True
    assert state.current_eggs == 2
    assert state.laid_today == 0
    assert state.dirty is True
    assert state.pending_count_id is None
    assert state.last_count_at == base
    assert state.last_count_at != reject_time
    assert state.next_count_at == reject_time + timedelta(seconds=30)
    # Более поздняя quiet-граница не уменьшается reject'ом.
    assert state.next_count_at != visit_time + timedelta(seconds=120)
    assert await store.list_lays() == []

    # Второй сценарий: quiet-граница позже now+retry сохраняется.
    t1 = reject_time + timedelta(seconds=40)
    second_claim = await _make_count(store, now=t1, eggs=5, confidence=0.3)
    second_pending = await store.apply_count(
        second_claim.id, now=t1, min_confidence=0.7, next_count_at=t1
    )
    assert second_pending.status == "pending"
    later_visit = t1 + timedelta(minutes=2)
    await store.record_visit(
        CoopVisitDraft(
            frigate_event_id="evt-during-pending-2",
            camera="coop",
            started_at=later_visit - timedelta(seconds=30),
            ended_at=later_visit,
        ),
        later_visit,
    )
    later_quiet = await store.note_bird_activity(later_visit, later_visit, 120.0)
    assert later_quiet == later_visit + timedelta(seconds=120)
    second_reject = later_visit + timedelta(seconds=10)
    resolved2 = await store.resolve_pending(
        second_claim.id, accept=False, now=second_reject, retry_seconds=30.0
    )
    assert resolved2.resolution == "rejected"
    state = await store.get_state()
    assert state.current_eggs == 2
    assert state.last_count_at == base
    assert state.dirty is True
    assert state.next_count_at == later_quiet
    assert state.next_count_at == max(second_reject + timedelta(seconds=30), later_quiet)


async def check_bootstrap_pending_accept(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    claim = await _make_count(store, now=base, eggs=4, confidence=0.3)
    pending = await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)
    assert pending.status == "pending"
    resolved = await store.resolve_pending(
        claim.id, accept=True, now=base + timedelta(seconds=1), retry_seconds=300.0
    )
    assert resolved.resolution == "accepted"
    state = await store.get_state()
    assert state.initialized is True
    assert state.current_eggs == 4
    assert state.laid_today == 0
    assert state.pending_count_id is None
    assert await store.list_lays() == []


async def check_hen_occluded_growth_pending(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    # Bootstrap с перекрытием и ростом (0 → 3): pending, затем accept → baseline без кладки.
    claim = await _make_count(store, now=base, eggs=3, occluded=True, confidence=0.9)
    pending = await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)
    assert pending.status == "pending"
    assert pending.delta == 3
    state = await store.get_state()
    assert state.initialized is False
    assert state.current_eggs == 0
    assert state.pending_count_id == pending.id
    assert state.dirty is False
    resolved = await store.resolve_pending(
        claim.id, accept=True, now=base + timedelta(seconds=1), retry_seconds=300.0
    )
    assert resolved.resolution == "accepted"
    state = await store.get_state()
    assert state.initialized is True
    assert state.current_eggs == 3
    assert state.laid_today == 0
    assert state.pending_count_id is None
    assert await store.list_lays() == []
    assert (
        await store.resolve_pending(
            claim.id, accept=True, now=base + timedelta(seconds=2), retry_seconds=300.0
        )
    ).resolution == "already_resolved"

    # Рост при курице (3 → 5): pending, accept → lay на 2 один раз, без collection.
    t1 = base + timedelta(minutes=1)
    claim = await _make_count(
        store,
        now=t1,
        eggs=5,
        hen_present=True,
        confidence=0.9,
        next_count_at=t1 + timedelta(seconds=300),
    )
    pending = await store.apply_count(
        claim.id, now=t1, min_confidence=0.7, next_count_at=t1 + timedelta(seconds=300)
    )
    assert pending.status == "pending"
    assert pending.delta == 2
    state = await store.get_state()
    assert state.pending_count_id == pending.id
    assert state.current_eggs == 3
    resolved = await store.resolve_pending(
        claim.id, accept=True, now=t1 + timedelta(seconds=1), retry_seconds=300.0
    )
    assert resolved.resolution == "accepted"
    state = await store.get_state()
    assert state.current_eggs == 5
    assert state.laid_today == 2
    assert state.pending_count_id is None
    lays = await store.list_lays()
    assert len(lays) == 1
    assert lays[0].count_id == claim.id
    assert lays[0].delta == 2
    assert lays[0].eggs_after == 5
    assert (
        await store.resolve_pending(
            claim.id, accept=True, now=t1 + timedelta(seconds=2), retry_seconds=300.0
        )
    ).resolution == "already_resolved"
    assert len(await store.list_lays()) == 1
    assert (await store.get_state()).laid_today == 2

    # Равенство и уменьшение при перекрытии → ignored; низкая уверенность → ignored.
    t2 = t1 + timedelta(minutes=10)
    for eggs, flagged in (
        (5, {"occluded": True}),
        (4, {"hen_present": True}),
        (6, {"occluded": True, "confidence": 0.3}),
    ):
        claim = await _make_count(
            store, now=t2, eggs=eggs, next_count_at=t2 + timedelta(seconds=300), **flagged
        )
        ignored = await store.apply_count(
            claim.id, now=t2, min_confidence=0.7, next_count_at=t2 + timedelta(seconds=300)
        )
        assert ignored.status == "ignored"
        state = await store.get_state()
        assert state.current_eggs == 5
        assert state.pending_count_id is None
        assert state.dirty is False
        t2 += timedelta(seconds=301)


async def check_list_visits(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    assert await store.list_visits() == []
    assert await store.list_visits(0) == []
    assert await store.list_visits(-5) == []

    def draft(event_id: str, ended_at: datetime) -> CoopVisitDraft:
        return CoopVisitDraft(
            frigate_event_id=event_id,
            camera="coop",
            started_at=ended_at - timedelta(seconds=10),
            ended_at=ended_at,
        )

    v1 = await store.record_visit(draft("evt-v1", base + timedelta(minutes=1)), base)
    v2 = await store.record_visit(draft("evt-v2", base + timedelta(minutes=5)), base)
    v3 = await store.record_visit(draft("evt-v3", base + timedelta(minutes=3)), base)
    # Тот же ended_at, что у v3, но позже created_at → выше в выдаче.
    v4 = await store.record_visit(
        draft("evt-v4", base + timedelta(minutes=3)), base + timedelta(minutes=4)
    )
    photo = "visit_55555555-5555-4555-8555-555555555555.jpg"
    assert await store.set_visit_photo(v2.id, photo, base) is True

    visits = await store.list_visits()
    assert [visit.id for visit in visits] == [v2.id, v4.id, v3.id, v1.id]
    assert visits[0].photo_file == photo
    assert visits[1].photo_file is None
    assert visits[2].photo_file is None
    assert visits[3].photo_file is None
    limited = await store.list_visits(2)
    assert [visit.id for visit in limited] == [v2.id, v4.id]
    assert [visit.id for visit in await store.list_visits(1)] == [v2.id]
    assert await store.list_visits(0) == []


async def check_count_transition_guards(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    claim = await _make_count(store, now=base, eggs=0)
    await store.apply_count(claim.id, now=base, min_confidence=0.7, next_count_at=base)

    t1 = base + timedelta(seconds=1)
    second = await store.claim_count(
        now=t1, max_calls_per_hour=100, next_count_at=t1 + timedelta(seconds=300)
    )
    assert second is not None
    await store.complete_count(
        second.id,
        now=t1,
        eggs=1,
        confidence=0.9,
        hen_present=False,
        occluded=False,
        reason="1",
        raw={},
        finalize=False,
    )
    applied = await store.apply_count(
        second.id, now=t1, min_confidence=0.7, laid_at=t1, next_count_at=t1
    )
    assert applied.status == "accepted"
    # Терминальный accepted нельзя перезаписать complete_count/apply_count.
    with pytest.raises(EggConflictError):
        await store.complete_count(
            second.id,
            now=t1 + timedelta(seconds=1),
            eggs=9,
            confidence=0.9,
            hen_present=False,
            occluded=False,
            reason="нельзя",
            raw={},
        )
    with pytest.raises(EggConflictError):
        await store.apply_count(second.id, now=t1 + timedelta(seconds=1), min_confidence=0.7)

    # pending: повторный complete_count(status='pending') с тем же id допустим.
    t2 = t1 + timedelta(seconds=2)
    third = await store.claim_count(
        now=t2, max_calls_per_hour=100, next_count_at=t2 + timedelta(seconds=300)
    )
    assert third is not None
    await store.complete_count(
        third.id,
        now=t2,
        eggs=1,
        confidence=0.3,
        hen_present=False,
        occluded=False,
        reason="p",
        raw={},
        finalize=False,
    )
    pending = await store.complete_count(
        third.id,
        now=t2,
        eggs=1,
        confidence=0.3,
        hen_present=False,
        occluded=False,
        reason="p",
        raw={},
        status="pending",
        outcome="unknown",
        next_count_at=t2 + timedelta(seconds=300),
    )
    assert pending.status == "pending"
    pending_again = await store.complete_count(
        third.id,
        now=t2 + timedelta(seconds=1),
        eggs=1,
        confidence=0.25,
        hen_present=False,
        occluded=False,
        reason="p2",
        raw={},
        status="pending",
        outcome="unknown",
        next_count_at=t2 + timedelta(seconds=301),
    )
    assert pending_again.id == third.id
    assert pending_again.status == "pending"
    assert pending_again.confidence == 0.25


async def check_concurrency(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)
    boot = await _make_count(store, now=base, eggs=0)
    await store.apply_count(boot.id, now=base, min_confidence=0.7, next_count_at=base)
    t1 = base + timedelta(seconds=1)
    first = await store.claim_count(now=t1, max_calls_per_hour=3, next_count_at=t1)
    assert first is not None
    # Последний слот бюджета: из двух одновременных claim проходит ровно один.
    results = await asyncio.gather(
        store.claim_count(now=t1, max_calls_per_hour=3, next_count_at=t1),
        store.claim_count(now=t1, max_calls_per_hour=3, next_count_at=t1),
    )
    won = [item for item in results if item is not None]
    assert len(won) == 1
    assert await store.claim_count(now=t1, max_calls_per_hour=3, next_count_at=t1) is None
    winner = won[0]
    await store.complete_count(
        winner.id,
        now=t1,
        eggs=1,
        confidence=0.3,
        hen_present=False,
        occluded=False,
        reason="?",
        raw={},
        finalize=False,
    )
    pending = await store.apply_count(winner.id, now=t1, min_confidence=0.7, next_count_at=t1)
    assert pending.status == "pending"
    # Параллельные resolve_pending(accept) и collect_manual: один из порядков,
    # итоговое состояние согласовано (current=0, pending снят, lay не дублируется).
    resolve_result, _collect_result = await asyncio.gather(
        store.resolve_pending(
            winner.id, accept=True, now=t1 + timedelta(seconds=1), retry_seconds=300.0
        ),
        store.collect_manual(t1 + timedelta(seconds=1)),
        return_exceptions=True,
    )
    final_state = await store.get_state()
    assert final_state.current_eggs == 0
    assert final_state.pending_count_id is None
    assert await store.get_pending() is None
    lays = await store.list_lays()
    if isinstance(resolve_result, EggConflictError):
        assert all(lay.count_id != winner.id for lay in lays)
    else:
        assert resolve_result.resolution == "accepted"
        assert [lay.count_id for lay in lays if lay.count_id == winner.id] == [winner.id]


async def check_list_pending_visits(store: EggStore, clock: ContractClock) -> None:
    state = await store.get_state()
    base = _base(state.day)

    def draft(event_id: str, ended_at: datetime) -> CoopVisitDraft:
        return CoopVisitDraft(
            frigate_event_id=event_id,
            camera="coop",
            started_at=ended_at - timedelta(seconds=10),
            ended_at=ended_at,
        )

    before_prev = await store.record_visit(draft("evt-pv-1", base + timedelta(minutes=1)), base)
    at_prev = await store.record_visit(draft("evt-pv-2", base + timedelta(minutes=2)), base)
    in1 = await store.record_visit(draft("evt-pv-3", base + timedelta(minutes=3)), base)
    in2 = await store.record_visit(draft("evt-pv-4", base + timedelta(minutes=4)), base)
    at_count = await store.record_visit(draft("evt-pv-5", base + timedelta(minutes=5)), base)
    after_count = await store.record_visit(draft("evt-pv-6", base + timedelta(minutes=6)), base)
    photo = "visit_66666666-6666-4666-8666-666666666666.jpg"
    assert await store.set_visit_photo(in1.id, photo, base) is True

    previous = base + timedelta(minutes=2)
    counted_at = base + timedelta(minutes=5)
    # Без связанного визита: (previous, counted_at], без фото тоже попадают.
    bare = CoopEggCount(id=uuid.uuid4(), counted_at=counted_at, current_before=0, visit_id=None)
    selected = await store.list_pending_visits(bare, previous)
    assert [visit.id for visit in selected] == [at_count.id, in2.id, in1.id]
    assert selected[0].photo_file is None
    assert selected[1].photo_file is None
    assert selected[2].photo_file == photo
    # previous_counted_at=None (bootstrap): завершившиеся до counted_at включительно.
    bootstrap = await store.list_pending_visits(bare, None)
    assert [visit.id for visit in bootstrap] == [
        at_count.id,
        in2.id,
        in1.id,
        at_prev.id,
        before_prev.id,
    ]
    assert after_count.id not in {visit.id for visit in bootstrap}
    # Обязательный связанный визит вне интервала добавляется.
    linked_old = CoopEggCount(
        id=uuid.uuid4(), counted_at=counted_at, current_before=0, visit_id=before_prev.id
    )
    selected = await store.list_pending_visits(linked_old, previous)
    assert [visit.id for visit in selected] == [at_count.id, in2.id, in1.id, before_prev.id]
    # Связанный визит внутри интервала не дублируется.
    linked_inside = CoopEggCount(
        id=uuid.uuid4(), counted_at=counted_at, current_before=0, visit_id=in2.id
    )
    selected = await store.list_pending_visits(linked_inside, previous)
    assert [visit.id for visit in selected] == [at_count.id, in2.id, in1.id]
    assert len({visit.id for visit in selected}) == len(selected)
    assert await store.list_pending_visits(bare, previous, limit=0) == []

    # Лимит: обязательный связанный визит сохраняется, даже если он вне лимита.
    new_base = base + timedelta(hours=1)
    extras = []
    for index in range(14):
        ended = new_base + timedelta(minutes=10 + index)
        extras.append(await store.record_visit(draft(f"evt-pv-many-{index}", ended), new_base))
    many_linked = CoopEggCount(
        id=uuid.uuid4(),
        counted_at=new_base + timedelta(minutes=30),
        current_before=0,
        visit_id=extras[0].id,
    )
    limited = await store.list_pending_visits(many_linked, new_base + timedelta(minutes=9), limit=5)
    assert len(limited) == 5
    assert [visit.id for visit in limited[:-1]] == [
        extras[13].id,
        extras[12].id,
        extras[11].id,
        extras[10].id,
    ]
    assert limited[-1].id == extras[0].id
    assert len({visit.id for visit in limited}) == 5
    default_limited = await store.list_pending_visits(many_linked, new_base + timedelta(minutes=9))
    assert len(default_limited) == 12
    assert default_limited[0].id == extras[13].id
    assert default_limited[-1].id == extras[0].id
    assert len({visit.id for visit in default_limited}) == 12


CONTRACT_CHECKS = (
    ("bootstrap_collection_lay", check_bootstrap_collection_lay),
    ("hen_occluded_errors_pending", check_hen_occluded_errors_and_pending),
    ("hen_occluded_growth_pending", check_hen_occluded_growth_pending),
    ("list_visits", check_list_visits),
    ("list_pending_visits", check_list_pending_visits),
    ("growth_verification_manual_collect", check_growth_verification_and_manual_collect),
    ("claim_budget_cursor_quiet", check_claim_budget_cursor_and_quiet),
    ("visits_rollover_daily_night", check_visits_rollover_daily_and_night),
    ("cleanup_and_references", check_cleanup_and_references),
    ("photo_retry_and_lay_backfill", check_photo_retry_and_lay_backfill),
    ("reject_bootstrap_pending", check_reject_bootstrap_pending),
    ("reject_preserves_late_visit_dirty", check_reject_preserves_late_visit_dirty),
    ("bootstrap_pending_accept", check_bootstrap_pending_accept),
    ("count_transition_guards", check_count_transition_guards),
    ("concurrency", check_concurrency),
)
