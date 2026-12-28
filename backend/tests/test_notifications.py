"""Тесты хранилища уведомлений: InMemory, путь «БД не настроена», интеграция с PostgreSQL.

Интеграционный сценарий (marker postgres) запускается только при заданном
TEST_POSTGRES_DSN и требует, чтобы имя БД заканчивалось на `_test`.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlparse

import pytest
from conftest import make_settings

from ai_house import migrate as migrate_module
from ai_house.db import Database, DatabaseError, DatabaseNotConfiguredError
from ai_house.migrate import apply_migrations
from ai_house.notification_events import InMemoryNotificationEventStore
from ai_house.notifications import (
    InMemoryNotificationStore,
    PostgresNotificationStore,
)

NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
LATER = NOW + timedelta(minutes=5)
EVENT_ID = "1735219025.123456-abcdef"


def store(
    clock: datetime = NOW,
    *,
    failure: DatabaseError | None = None,
) -> InMemoryNotificationStore:
    counter = {"tick": 0}

    def ticking_clock() -> datetime:
        counter["tick"] += 1
        return clock + timedelta(seconds=counter["tick"])

    return InMemoryNotificationStore(failure=failure, clock=ticking_clock)


def run(coro):
    return asyncio.run(coro)


# --- Курсор ---


def test_cursor_absent_by_default() -> None:
    assert run(store().get_cursor()) is None


def test_init_cursor_sets_value_once() -> None:
    state_store = store()
    run(state_store.init_cursor(100.0))
    assert run(state_store.get_cursor()) == 100.0
    run(state_store.init_cursor(200.0))  # повторная инициализация — no-op
    assert run(state_store.get_cursor()) == 100.0


def test_advance_cursor_moves_forward_only() -> None:
    state_store = store()
    run(state_store.advance_cursor(100.0))  # курсора не было — upsert
    assert run(state_store.get_cursor()) == 100.0
    run(state_store.advance_cursor(50.0))  # назад не двигаемся
    assert run(state_store.get_cursor()) == 100.0
    run(state_store.advance_cursor(150.0))
    assert run(state_store.get_cursor()) == 150.0


# --- Receipts: терминальные блокируют, queued — только аудит ---


def test_record_receipt_queued_is_not_terminal() -> None:
    state_store = store()
    run(state_store.record_receipt(EVENT_ID, "living_room", "person", 1_800_000_000.0, "queued"))
    assert run(state_store.has_receipt(EVENT_ID)) is True
    # queued не блокирует обработку события (эпизоды продолжают работу)
    assert run(state_store.has_terminal_receipt(EVENT_ID)) is None


def test_terminal_receipts_block_event() -> None:
    for decision in ("watch_disabled", "stale", "unsupported", "false_positive"):
        state_store = store()
        event_id = f"event-{decision}"
        run(
            state_store.record_receipt(event_id, "living_room", "person", 1_800_000_000.0, decision)
        )
        assert run(state_store.has_terminal_receipt(event_id)) == decision


def test_record_receipt_duplicate_is_noop() -> None:
    state_store = store()
    run(state_store.record_receipt(EVENT_ID, "living_room", "person", 1_800_000_000.0, "stale"))
    # Повторная запись (например, рестарт воркера) не меняет терминальное решение.
    run(state_store.record_receipt(EVENT_ID, "living_room", "person", 1_800_000_000.0, "queued"))
    assert run(state_store.has_terminal_receipt(EVENT_ID)) == "stale"


def test_record_receipt_queued_upgraded_to_terminal() -> None:
    # queued → терминальное разрешено (событие стало false_positive после
    # начала отслеживания); терминальное дальше не перезаписывается.
    state_store = store()
    run(state_store.record_receipt(EVENT_ID, "living_room", "person", 1_800_000_000.0, "queued"))
    run(
        state_store.record_receipt(
            EVENT_ID, "living_room", "person", 1_800_000_000.0, "false_positive"
        )
    )
    assert run(state_store.has_terminal_receipt(EVENT_ID)) == "false_positive"
    run(state_store.record_receipt(EVENT_ID, "living_room", "person", 1_800_000_000.0, "stale"))
    assert run(state_store.has_terminal_receipt(EVENT_ID)) == "false_positive"


def test_has_receipt_unknown_event() -> None:
    state_store = store()
    assert run(state_store.has_receipt("unknown")) is False
    assert run(state_store.has_terminal_receipt("unknown")) is None


# --- Эпизоды ---


def test_create_episode_returns_existing_on_conflict() -> None:
    state_store = store()
    first = run(state_store.create_episode(EVENT_ID, 0, "living_room", "person", 100.0))
    assert first.episode_id == f"{EVENT_ID}:0"
    assert first.status == "open"
    assert first.ended_at is None
    # Повторное создание (повторный цикл/рестарт) — тот же эпизод, без дубля.
    second = run(state_store.create_episode(EVENT_ID, 0, "living_room", "person", 100.0))
    assert second == first
    assert len(run(state_store.get_episodes(EVENT_ID))) == 1


def test_get_open_episode_and_episodes_sorted_by_index() -> None:
    state_store = store()
    run(state_store.create_episode(EVENT_ID, 0, "living_room", "person", 100.0))
    run(state_store.close_episode(f"{EVENT_ID}:0", 160.0, "max_duration"))
    run(state_store.create_episode(EVENT_ID, 1, "living_room", "person", 160.0))
    episodes = run(state_store.get_episodes(EVENT_ID))
    assert [episode.episode_index for episode in episodes] == [0, 1]
    open_episode = run(state_store.get_open_episode(EVENT_ID))
    assert open_episode is not None
    assert open_episode.episode_index == 1


def test_get_open_episode_none_when_absent() -> None:
    state_store = store()
    assert run(state_store.get_open_episode("unknown")) is None
    run(state_store.create_episode(EVENT_ID, 0, "living_room", "person", 100.0))
    run(state_store.close_episode(f"{EVENT_ID}:0", 150.0, "event_ended"))
    assert run(state_store.get_open_episode(EVENT_ID)) is None


def test_close_episode_only_open() -> None:
    state_store = store()
    run(state_store.create_episode(EVENT_ID, 0, "living_room", "person", 100.0))
    assert run(state_store.close_episode(f"{EVENT_ID}:0", 150.0, "event_ended")) is True
    episode = run(state_store.get_open_episode(EVENT_ID))
    assert episode is None
    # уже закрытый не перезаписывается
    assert run(state_store.close_episode(f"{EVENT_ID}:0", 999.0, "max_duration")) is False
    episodes = run(state_store.get_episodes(EVENT_ID))
    assert episodes[0].ended_at == 150.0
    assert episodes[0].end_reason == "event_ended"


def test_close_all_open_episodes_sets_ended_at() -> None:
    state_store = store()
    for index in range(3):
        run(state_store.create_episode(f"event-{index}", 0, "living_room", "person", 100.0))
    run(state_store.close_episode("event-0:0", 150.0, "event_ended"))
    assert run(state_store.close_all_open_episodes("watch_disabled", 200.0)) == 2
    # повторный вызов — no-op
    assert run(state_store.close_all_open_episodes("watch_disabled", 300.0)) == 0
    for index in range(3):
        episodes = run(state_store.get_episodes(f"event-{index}"))
        assert episodes[0].status == "closed"
    # ended_at обязателен: эпизод без времени конца ломает цепочку следующих
    assert run(state_store.get_episodes("event-1"))[0].ended_at == 200.0
    assert run(state_store.get_episodes("event-2"))[0].ended_at == 200.0
    # закрытый ранее эпизод не перезатрагивается
    assert run(state_store.get_episodes("event-0"))[0].ended_at == 150.0


def test_list_open_episodes_returns_event_ids() -> None:
    state_store = store()
    run(state_store.create_episode("event-a", 0, "living_room", "person", 100.0))
    run(state_store.create_episode("event-b", 0, "living_room", "person", 110.0))
    run(state_store.close_episode("event-b:0", 120.0, "max_duration"))
    run(state_store.create_episode("event-b", 1, "living_room", "person", 120.0))
    open_episodes = run(state_store.list_open_episodes())
    assert [(episode.event_id, episode.episode_index) for episode in open_episodes] == [
        ("event-a", 0),
        ("event-b", 1),
    ]
    assert all(episode.status == "open" for episode in open_episodes)


# --- Атомарные операции: эпизод + доставки ---


def test_start_episode_with_photo_idempotent() -> None:
    state_store = store()
    first = run(
        state_store.start_episode_with_photo(
            EVENT_ID, 0, "living_room", "person", 100.0, (111, 222), NOW
        )
    )
    assert first.episode_id == f"{EVENT_ID}:0"
    assert first.status == "open"
    # Повторный вызов (повторный цикл/рестарт) — тот же эпизод, без дубля
    # фото-доставок.
    second = run(
        state_store.start_episode_with_photo(
            EVENT_ID, 0, "living_room", "person", 100.0, (111, 222), NOW
        )
    )
    assert second == first
    due = run(state_store.due_deliveries(NOW))
    assert sorted(delivery.chat_id for delivery in due) == [111, 222]
    assert all(delivery.kind == "photo" for delivery in due)


def test_start_episode_with_photo_closed_episode_no_deliveries() -> None:
    # Эпизод уже закрыт — доставки не добавляются (повторная попытка создать
    # эпизод после его закрытия не воскрешает уведомления).
    state_store = store()
    run(state_store.start_episode_with_photo(EVENT_ID, 0, "living_room", "person", 100.0, (), NOW))
    run(state_store.close_episode(f"{EVENT_ID}:0", 150.0, "event_ended"))
    episode = run(
        state_store.start_episode_with_photo(
            EVENT_ID, 0, "living_room", "person", 100.0, (111,), NOW
        )
    )
    assert episode.status == "closed"
    assert run(state_store.due_deliveries(NOW)) == []


def test_finish_episode_with_media_closes_and_enqueues_video_once() -> None:
    state_store = store()
    run(state_store.start_episode_with_photo(EVENT_ID, 0, "living_room", "person", 100.0, (), NOW))
    closed = run(
        state_store.finish_episode_with_media(
            f"{EVENT_ID}:0",
            160.0,
            "max_duration",
            video=True,
            video_next_attempt_at=LATER,
            chat_ids=(111, 222),
        )
    )
    assert closed is True
    episode = run(state_store.get_episodes(EVENT_ID))[0]
    assert (episode.status, episode.ended_at, episode.end_reason) == (
        "closed",
        160.0,
        "max_duration",
    )
    # видео запланировано обоим чатам с передачей next_attempt_at
    video = run(state_store.due_deliveries(LATER))
    assert sorted((delivery.chat_id, delivery.kind) for delivery in video) == [
        (111, "video"),
        (222, "video"),
    ]
    assert all(delivery.ended_at == 160.0 for delivery in video)

    # Повторный вызов — False, видео не дублируется.
    closed_again = run(
        state_store.finish_episode_with_media(
            f"{EVENT_ID}:0",
            999.0,
            "event_ended",
            video=True,
            video_next_attempt_at=LATER,
            chat_ids=(111, 222),
        )
    )
    assert closed_again is False
    assert episode.ended_at == 160.0  # уже закрытый не перезаписывается
    assert len(run(state_store.due_deliveries(LATER))) == 2


def test_finish_episode_with_media_without_video() -> None:
    state_store = store()
    run(
        state_store.start_episode_with_photo(
            EVENT_ID, 0, "living_room", "person", 100.0, (111,), NOW
        )
    )
    run(state_store.mark_sent(f"{EVENT_ID}:0", "photo", 111, NOW))
    closed = run(
        state_store.finish_episode_with_media(
            f"{EVENT_ID}:0", 103.0, "event_ended", video=False, chat_ids=(111,)
        )
    )
    assert closed is True
    # видео не планировалось — новых доставок нет
    assert run(state_store.due_deliveries(NOW)) == []


# --- Прекращение эпизодов события (abandon_event_episodes) ---


def test_abandon_event_episodes_closes_open_and_cancels_all_pending() -> None:
    # M2: атомарное прекращение — открытый эпизод закрывается, pending-доставки
    # ВСЕХ эпизодов события (включая уже закрытые) отменяются; отправленное и
    # соседние события не затрагиваются.
    state_store = store()
    run(
        state_store.start_episode_with_photo(
            EVENT_ID, 0, "living_room", "person", 100.0, (111, 222), NOW
        )
    )
    run(
        state_store.finish_episode_with_media(
            f"{EVENT_ID}:0",
            160.0,
            "max_duration",
            video=True,
            video_next_attempt_at=LATER,
            chat_ids=(111, 222),
        )
    )
    run(
        state_store.start_episode_with_photo(
            EVENT_ID, 1, "living_room", "person", 160.0, (111,), NOW
        )
    )
    run(state_store.mark_sent(f"{EVENT_ID}:0", "photo", 111, NOW))
    other_id = make_episode(state_store, "event-other")
    run(state_store.enqueue_media(other_id, "photo", (111,), NOW))

    closed = run(state_store.abandon_event_episodes(EVENT_ID, 200.0, "false_positive"))
    assert closed == 1  # закрыт только открытый эпизод 1
    episodes = run(state_store.get_episodes(EVENT_ID))
    assert [(ep.episode_index, ep.status, ep.end_reason, ep.ended_at) for ep in episodes] == [
        (0, "closed", "max_duration", 160.0),  # уже закрытый не перезаписывается
        (1, "closed", "false_positive", 200.0),
    ]
    # pending отменены у всех эпизодов события: видео закрытого эпизода 0 и
    # фото открытого эпизода 1; отправленное не откатывается.
    assert state_store._deliveries[(f"{EVENT_ID}:0", "photo", 111)].status == "sent"
    assert state_store._deliveries[(f"{EVENT_ID}:0", "photo", 222)].status == "cancelled"
    assert state_store._deliveries[(f"{EVENT_ID}:0", "video", 111)].status == "cancelled"
    assert state_store._deliveries[(f"{EVENT_ID}:0", "video", 222)].status == "cancelled"
    assert state_store._deliveries[(f"{EVENT_ID}:1", "photo", 111)].status == "cancelled"
    # соседнее событие не тронуто
    assert state_store._deliveries[(other_id, "photo", 111)].status == "pending"
    # доставок события evt больше нет в выборке due
    due_ids = {item.episode_id for item in run(state_store.due_deliveries(NOW))}
    assert due_ids == {other_id}


def test_abandon_event_episodes_idempotent_cleans_leftovers() -> None:
    # M2(в): повторный abandon после имитации сбоя дочищает — новых эпизодов
    # не закрывает (0), но отменяет заново появившиеся pending-доставки.
    state_store = store()
    run(
        state_store.start_episode_with_photo(
            EVENT_ID, 0, "living_room", "person", 100.0, (111,), NOW
        )
    )
    assert run(state_store.abandon_event_episodes(EVENT_ID, 150.0, "event_ended")) == 1
    # повторный вызов идемпотентен
    assert run(state_store.abandon_event_episodes(EVENT_ID, 160.0, "event_ended")) == 0
    # «Сбой» оставил новую pending-доставку у закрытого эпизода события
    run(state_store.enqueue_media(f"{EVENT_ID}:0", "video", (111,), NOW))
    assert state_store._deliveries[(f"{EVENT_ID}:0", "video", 111)].status == "pending"
    assert run(state_store.abandon_event_episodes(EVENT_ID, 170.0, "event_ended")) == 0
    assert state_store._deliveries[(f"{EVENT_ID}:0", "video", 111)].status == "cancelled"


# --- Медиа-доставки ---


def make_episode(
    state_store: InMemoryNotificationStore,
    event_id: str = EVENT_ID,
    *,
    index: int = 0,
    started_at: float = 1_800_000_000.0,
) -> str:
    episode = run(state_store.create_episode(event_id, index, "living_room", "person", started_at))
    return episode.episode_id


def test_enqueue_media_creates_pending_deliveries_per_chat() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "photo", (111, 222), NOW))
    due = run(state_store.due_deliveries(NOW))
    assert [(delivery.kind, delivery.chat_id, delivery.status) for delivery in due] == [
        ("photo", 111, "pending"),
        ("photo", 222, "pending"),
    ]
    # В доставках — данные эпизода для подписи
    assert due[0].camera == "living_room"
    assert due[0].label == "person"
    assert due[0].started_at == 1_800_000_000.0
    assert due[0].event_id == EVENT_ID
    assert due[0].episode_index == 0


def test_enqueue_media_duplicate_is_noop() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "photo", (111, 222), NOW))
    run(state_store.enqueue_media(episode_id, "photo", (111, 222), NOW))
    due = run(state_store.due_deliveries(NOW))
    assert sorted(delivery.chat_id for delivery in due) == [111, 222]


def test_enqueue_media_next_attempt_at_respected() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "video", (111,), LATER))
    assert run(state_store.due_deliveries(NOW)) == []  # LATER ещё не наступил
    due = run(state_store.due_deliveries(LATER))
    assert [delivery.kind for delivery in due] == ["video"]


def test_due_deliveries_photo_before_video_on_full_tie() -> None:
    state_store = store()
    video_id = make_episode(state_store, "event-video")
    photo_id = make_episode(state_store, "event-photo")
    run(state_store.enqueue_media(video_id, "video", (111,), NOW))
    run(state_store.enqueue_media(photo_id, "photo", (111,), NOW))
    # Полный дубль по (next_attempt_at, created_at): tiebreaker по kind —
    # фото раньше видео (как ORDER BY ... CASE kind в PostgreSQL-версии).
    from dataclasses import replace as dc_replace

    for key in list(state_store._deliveries):
        state_store._deliveries[key] = dc_replace(state_store._deliveries[key], created_at=NOW)
    due = run(state_store.due_deliveries(NOW))
    assert [(delivery.kind, delivery.episode_id) for delivery in due] == [
        ("photo", photo_id),
        ("video", video_id),
    ]


def test_due_deliveries_photo_before_video_even_if_video_earlier() -> None:
    # Политика приоритета: фото всегда раньше видео (в том числе старых
    # видео-ретраев) — свежие уведомления не вытесняются повторами.
    state_store = store()
    video_id = make_episode(state_store, "event-video")
    photo_id = make_episode(state_store, "event-photo")
    run(state_store.enqueue_media(video_id, "video", (111,), NOW))
    run(state_store.enqueue_media(photo_id, "photo", (111,), LATER))
    due = run(state_store.due_deliveries(LATER))
    assert [(delivery.kind, delivery.episode_id) for delivery in due] == [
        ("photo", photo_id),
        ("video", video_id),
    ]


def test_due_deliveries_many_old_videos_do_not_crowd_out_fresh_photo() -> None:
    # 60 старых видео-pending не вытесняют свежее фото из выборки LIMIT 50.
    state_store = store()
    for index in range(60):
        video_id = make_episode(state_store, f"event-video-{index:02d}")
        run(state_store.enqueue_media(video_id, "video", (111,), NOW))
    photo_id = make_episode(state_store, "event-photo")
    run(state_store.enqueue_media(photo_id, "photo", (111,), NOW))
    due = run(state_store.due_deliveries(NOW, limit=50))
    assert len(due) == 50
    assert due[0].kind == "photo"
    assert due[0].episode_id == photo_id
    assert all(delivery.kind == "video" for delivery in due[1:])


def test_due_deliveries_only_pending_and_due() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "photo", (111, 222), NOW))
    run(state_store.mark_sent(episode_id, "photo", 111, NOW))
    due = run(state_store.due_deliveries(NOW))
    assert [delivery.chat_id for delivery in due] == [222]

    # pending с будущим next_attempt_at не выбирается
    run(state_store.mark_retry(episode_id, "photo", 222, 1, LATER, "сбой"))
    assert run(state_store.due_deliveries(NOW)) == []


def test_due_deliveries_limited() -> None:
    state_store = store()
    for index in range(3):
        episode_id = make_episode(state_store, f"event-{index:02d}")
        run(state_store.enqueue_media(episode_id, "photo", (111,), NOW))
    due = run(state_store.due_deliveries(NOW, limit=2))
    assert [delivery.event_id for delivery in due] == ["event-00", "event-01"]


def test_mark_sent_sets_status_and_sent_at() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "photo", (111,), NOW))
    assert run(state_store.mark_sent(episode_id, "photo", 111, NOW)) is True
    delivery = state_store._deliveries[(episode_id, "photo", 111)]
    assert delivery.status == "sent"
    assert delivery.sent_at == NOW
    assert delivery.last_error is None
    assert run(state_store.due_deliveries(NOW)) == []  # sent больше не выбирается


def test_mark_failed_stores_short_error_and_attempts() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "photo", (111,), NOW))
    assert (
        run(state_store.mark_failed(episode_id, "photo", 111, "Telegram API вернул HTTP 400", 1))
        is True
    )
    delivery = state_store._deliveries[(episode_id, "photo", 111)]
    assert delivery.status == "failed"
    assert delivery.last_error == "Telegram API вернул HTTP 400"
    assert delivery.attempts == 1  # фактическое число попыток отправки


def test_mark_retry_reschedules() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "video", (111,), NOW))
    assert (
        run(state_store.mark_retry(episode_id, "video", 111, 2, LATER, "Telegram API не отвечает"))
        is True
    )
    delivery = state_store._deliveries[(episode_id, "video", 111)]
    assert delivery.status == "pending"
    assert delivery.attempts == 2
    assert delivery.next_attempt_at == LATER
    assert delivery.last_error == "Telegram API не отвечает"
    assert run(state_store.due_deliveries(NOW)) == []  # LATER ещё не наступил


def test_cancel_pending_deliveries_only_pending() -> None:
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "photo", (111, 222), NOW))
    run(state_store.mark_sent(episode_id, "photo", 111, NOW))
    assert run(state_store.cancel_pending_deliveries()) == 1
    assert run(state_store.due_deliveries(NOW)) == []
    statuses = {delivery.status for delivery in state_store._deliveries.values()}
    assert statuses == {"sent", "cancelled"}
    assert run(state_store.cancel_pending_deliveries()) == 0  # повторная отмена — no-op


def test_cancel_episode_deliveries_only_this_episode() -> None:
    state_store = store()
    kept_id = make_episode(state_store, "event-keep")
    dropped_id = make_episode(state_store, "event-drop")
    run(state_store.enqueue_media(kept_id, "photo", (111,), NOW))
    run(state_store.enqueue_media(dropped_id, "photo", (111, 222), NOW))
    run(state_store.mark_sent(dropped_id, "photo", 111, NOW))
    assert run(state_store.cancel_episode_deliveries(dropped_id)) == 1  # только pending
    kept = state_store._deliveries[(kept_id, "photo", 111)]
    dropped_pending = state_store._deliveries[(dropped_id, "photo", 222)]
    dropped_sent = state_store._deliveries[(dropped_id, "photo", 111)]
    assert kept.status == "pending"  # соседний эпизод не тронут
    assert dropped_pending.status == "cancelled"
    assert dropped_sent.status == "sent"  # отправленное не откатывается
    assert run(state_store.cancel_episode_deliveries(dropped_id)) == 0


def test_terminal_status_is_not_overwritten() -> None:
    # Терминальные статусы не перезаписываются: отменённая доставка не
    # «воскрешается» mark_sent/mark_retry/mark_failed, sent не становится
    # failed/pending при повторных вызовах.
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "photo", (111, 222), NOW))

    # cancelled: повторные mark_* — no-op
    assert run(state_store.cancel_pending_deliveries()) == 2
    run(state_store.mark_sent(episode_id, "photo", 111, NOW))
    run(state_store.mark_retry(episode_id, "photo", 111, 5, LATER, "сбой"))
    run(state_store.mark_failed(episode_id, "photo", 111, "err", 5))
    delivery = state_store._deliveries[(episode_id, "photo", 111)]
    assert delivery.status == "cancelled"
    assert delivery.attempts == 0
    assert delivery.last_error is None

    # sent: повторный mark_sent и mark_failed/mark_retry — no-op
    state_store = store()
    episode_id = make_episode(state_store)
    run(state_store.enqueue_media(episode_id, "video", (111,), NOW))
    run(state_store.mark_sent(episode_id, "video", 111, NOW))
    first = state_store._deliveries[(episode_id, "video", 111)]
    run(state_store.mark_sent(episode_id, "video", 111, LATER))
    run(state_store.mark_failed(episode_id, "video", 111, "поздняя ошибка", 9))
    run(state_store.mark_retry(episode_id, "video", 111, 9, LATER, "сбой"))
    assert state_store._deliveries[(episode_id, "video", 111)] == first
    assert first.status == "sent"
    assert first.last_error is None
    assert first.attempts == 0


def test_cleanup_removes_old_receipts_and_episodes_with_deliveries() -> None:
    state_store = store()
    old_episode_id = make_episode(state_store, "old-event")
    run(state_store.enqueue_media(old_episode_id, "photo", (111,), NOW))
    new_episode_id = make_episode(state_store, "new-event", index=0)
    run(state_store.enqueue_media(new_episode_id, "photo", (111,), NOW))
    run(state_store.record_receipt("old-receipt", "living_room", "person", 1.0, "stale"))

    # «Старим» created_at/processed_at напрямую (имитация времени).
    from dataclasses import replace as dc_replace

    state_store._episodes[old_episode_id] = dc_replace(
        state_store._episodes[old_episode_id], created_at=NOW - timedelta(days=31)
    )
    state_store._receipts["old-receipt"] = dc_replace(
        state_store._receipts["old-receipt"], processed_at=NOW - timedelta(days=31)
    )

    removed = run(state_store.cleanup(30))
    assert removed == 2  # старый эпизод + старый receipt
    assert run(state_store.has_receipt("old-receipt")) is False
    assert run(state_store.get_episodes("old-event")) == []
    assert (old_episode_id, "photo", 111) not in state_store._deliveries  # каскадно
    assert (new_episode_id, "photo", 111) in state_store._deliveries


def test_failure_injection_raises_database_error() -> None:
    state_store = store(failure=DatabaseNotConfiguredError("БД не настроена"))
    with pytest.raises(DatabaseError):
        run(state_store.get_cursor())
    with pytest.raises(DatabaseError):
        run(state_store.init_cursor(1.0))
    with pytest.raises(DatabaseError):
        run(state_store.advance_cursor(1.0))
    with pytest.raises(DatabaseError):
        run(state_store.has_receipt("x"))
    with pytest.raises(DatabaseError):
        run(state_store.has_terminal_receipt("x"))
    with pytest.raises(DatabaseError):
        run(state_store.record_receipt("x", "cam", "person", 1.0, "queued"))
    with pytest.raises(DatabaseError):
        run(state_store.get_episodes("x"))
    with pytest.raises(DatabaseError):
        run(state_store.get_open_episode("x"))
    with pytest.raises(DatabaseError):
        run(state_store.create_episode("x", 0, "cam", "person", 1.0))
    with pytest.raises(DatabaseError):
        run(state_store.close_episode("x:0", 2.0, "event_ended"))
    with pytest.raises(DatabaseError):
        run(state_store.close_all_open_episodes("watch_disabled", 2.0))
    with pytest.raises(DatabaseError):
        run(state_store.abandon_event_episodes("x", 2.0, "event_ended"))
    with pytest.raises(DatabaseError):
        run(state_store.list_open_episodes())
    with pytest.raises(DatabaseError):
        run(state_store.start_episode_with_photo("x", 0, "cam", "person", 1.0, (111,), NOW))
    with pytest.raises(DatabaseError):
        run(
            state_store.finish_episode_with_media(
                "x:0", 2.0, "event_ended", video=True, chat_ids=(111,)
            )
        )
    with pytest.raises(DatabaseError):
        run(state_store.enqueue_media("x:0", "photo", (111,), NOW))
    with pytest.raises(DatabaseError):
        run(state_store.due_deliveries(NOW))
    with pytest.raises(DatabaseError):
        run(state_store.mark_sent("x:0", "photo", 1, NOW))
    with pytest.raises(DatabaseError):
        run(state_store.mark_failed("x:0", "photo", 1, "err", 1))
    with pytest.raises(DatabaseError):
        run(state_store.mark_retry("x:0", "photo", 1, 1, NOW, "err"))
    with pytest.raises(DatabaseError):
        run(state_store.cancel_pending_deliveries())
    with pytest.raises(DatabaseError):
        run(state_store.cleanup(30))


# --- Запись в ленту уведомлений при mark_sent ---


def test_mark_sent_records_feed_event_and_dedups_recipients() -> None:
    events = InMemoryNotificationEventStore()
    state_store = InMemoryNotificationStore(clock=lambda: NOW, notification_events=events)
    started_at = 1_800_000_000.0
    episode = run(
        state_store.start_episode_with_photo(
            "evt-feed", 0, "living_room", "person", started_at, (111, 222), NOW
        )
    )
    caption = "Обнаружено: человек\nКамера: Зал\nВремя: 15.01.2027 08:00:00"
    assert run(state_store.mark_sent(episode.episode_id, "photo", 111, NOW, caption=caption))
    assert run(state_store.mark_sent(episode.episode_id, "photo", 222, NOW, caption=caption))
    assert not run(state_store.mark_sent(episode.episode_id, "photo", 111, NOW, caption=caption))

    listed = run(events.list_recent(NOW + timedelta(hours=1), 24, 10))
    assert len(listed) == 1
    event = listed[0]
    assert event.dedup_key == f"frigate:{episode.episode_id}:photo:telegram"
    assert event.source == "frigate"
    assert event.channel == "telegram"
    assert event.text == caption
    assert event.camera == "living_room"
    assert event.label == "person"
    assert event.zone is None
    assert event.media_kind == "photo"
    assert event.occurred_at == datetime.fromtimestamp(started_at, tz=UTC)
    assert event.delivered_at == NOW

    run(
        state_store.finish_episode_with_media(
            episode.episode_id,
            started_at + 10.0,
            "event_ended",
            video=True,
            chat_ids=(111,),
            video_next_attempt_at=NOW,
        )
    )
    video_caption = "Видео: человек"
    assert run(
        state_store.mark_sent(episode.episode_id, "video", 111, LATER, caption=video_caption)
    )
    assert not run(
        state_store.mark_sent(episode.episode_id, "video", 111, LATER, caption=video_caption)
    )
    listed = run(events.list_recent(LATER + timedelta(hours=1), 24, 10))
    assert len(listed) == 2
    assert listed[0].media_kind == "video"
    assert listed[0].text == video_caption
    assert listed[0].delivered_at == LATER
    assert listed[0].dedup_key == f"frigate:{episode.episode_id}:video:telegram"


def test_failed_retry_cancelled_do_not_write_feed_events() -> None:
    events = InMemoryNotificationEventStore()
    state_store = InMemoryNotificationStore(clock=lambda: NOW, notification_events=events)
    run(state_store.start_episode_with_photo("evt-err", 0, "outdoor", "cat", 1.0, (111, 222), NOW))
    assert run(state_store.mark_retry("evt-err:0", "photo", 111, 1, LATER, "сбой"))
    assert run(state_store.mark_failed("evt-err:0", "photo", 222, "ошибка", 2))
    assert run(state_store.cancel_pending_deliveries()) == 1
    assert run(events.list_recent(NOW + timedelta(hours=1), 24, 10)) == []


def test_mark_sent_feed_failure_keeps_delivery_pending() -> None:
    events = InMemoryNotificationEventStore()
    events._failure = DatabaseError("секрет БД")
    state_store = InMemoryNotificationStore(clock=lambda: NOW, notification_events=events)
    run(state_store.start_episode_with_photo("evt-fail", 0, "outdoor", "cat", 1.0, (111,), NOW))
    with pytest.raises(DatabaseError):
        run(state_store.mark_sent("evt-fail:0", "photo", 111, NOW, caption="Подпись"))
    pending = state_store._deliveries[("evt-fail:0", "photo", 111)]
    assert pending.status == "pending"
    assert [item.kind for item in run(state_store.due_deliveries(NOW))] == ["photo"]
    events._failure = None
    assert run(state_store.mark_sent("evt-fail:0", "photo", 111, NOW, caption="Подпись"))
    listed = run(events.list_recent(NOW + timedelta(hours=1), 24, 10))
    assert len(listed) == 1 and listed[0].text == "Подпись"


# --- PostgresNotificationStore без реальной БД: путь «БД не настроена» ---


def make_db_settings(password: str = ""):
    return make_settings(postgres_password=password)


def test_postgres_store_not_configured_raises_database_error() -> None:
    state_store = PostgresNotificationStore(Database(make_db_settings()))
    with pytest.raises(DatabaseError):
        run(state_store.get_cursor())
    with pytest.raises(DatabaseError):
        run(state_store.init_cursor(1.0))
    with pytest.raises(DatabaseError):
        run(state_store.advance_cursor(1.0))
    with pytest.raises(DatabaseError):
        run(state_store.has_receipt("x"))
    with pytest.raises(DatabaseError):
        run(state_store.has_terminal_receipt("x"))
    with pytest.raises(DatabaseError):
        run(state_store.record_receipt("x", "cam", "person", 1.0, "queued"))
    with pytest.raises(DatabaseError):
        run(state_store.get_episodes("x"))
    with pytest.raises(DatabaseError):
        run(state_store.get_open_episode("x"))
    with pytest.raises(DatabaseError):
        run(state_store.create_episode("x", 0, "cam", "person", 1.0))
    with pytest.raises(DatabaseError):
        run(state_store.close_episode("x:0", 2.0, "event_ended"))
    with pytest.raises(DatabaseError):
        run(state_store.close_all_open_episodes("watch_disabled", 2.0))
    with pytest.raises(DatabaseError):
        run(state_store.abandon_event_episodes("x", 2.0, "event_ended"))
    with pytest.raises(DatabaseError):
        run(state_store.list_open_episodes())
    with pytest.raises(DatabaseError):
        run(state_store.start_episode_with_photo("x", 0, "cam", "person", 1.0, (111,), NOW))
    with pytest.raises(DatabaseError):
        run(
            state_store.finish_episode_with_media(
                "x:0", 2.0, "event_ended", video=True, chat_ids=(111,)
            )
        )
    with pytest.raises(DatabaseError):
        run(state_store.enqueue_media("x:0", "photo", (111,), datetime.now(tz=UTC)))
    with pytest.raises(DatabaseError):
        run(state_store.due_deliveries(datetime.now(tz=UTC)))
    with pytest.raises(DatabaseError):
        run(state_store.mark_sent("x:0", "photo", 1, datetime.now(tz=UTC)))
    with pytest.raises(DatabaseError):
        run(state_store.mark_failed("x:0", "photo", 1, "err", 1))
    with pytest.raises(DatabaseError):
        run(state_store.mark_retry("x:0", "photo", 1, 1, datetime.now(tz=UTC), "err"))
    with pytest.raises(DatabaseError):
        run(state_store.cancel_pending_deliveries())
    with pytest.raises(DatabaseError):
        run(state_store.cleanup(30))


# --- Интеграция с реальным PostgreSQL (marker postgres) ---


def _dsn_or_skip() -> str:
    dsn = os.environ.get("TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("TEST_POSTGRES_DSN не задан — пропуск интеграционного теста PostgreSQL")
    parsed = urlparse(dsn)
    db_name = parsed.path.lstrip("/").split("?")[0]
    if not db_name.endswith("_test"):
        pytest.fail(
            f"Имя БД в TEST_POSTGRES_DSN должно заканчиваться на '_test' "
            f"(защита от prod): получено {db_name!r}"
        )
    return dsn


def _settings_from_dsn(dsn: str):
    parsed = urlparse(dsn)
    return make_settings(
        postgres_host=parsed.hostname or "localhost",
        postgres_port=parsed.port or 5432,
        postgres_db=parsed.path.lstrip("/").split("?")[0],
        postgres_user=unquote(parsed.username or "ai_house"),
        postgres_password=unquote(parsed.password or ""),
    )


async def _drop_tables(database: Database) -> None:
    pool = await database.get_pool()
    async with pool.acquire() as connection:
        # в порядке зависимостей (deliveries → episodes/receipts), CASCADE не нужен
        await connection.execute("DROP TABLE IF EXISTS frigate_media_deliveries")
        await connection.execute("DROP TABLE IF EXISTS frigate_event_episodes")
        await connection.execute("DROP TABLE IF EXISTS frigate_notification_deliveries")
        await connection.execute("DROP TABLE IF EXISTS frigate_notification_cursor")
        await connection.execute("DROP TABLE IF EXISTS frigate_event_receipts")
        await connection.execute("DROP TABLE IF EXISTS voice_messages")
        await connection.execute("DROP TABLE IF EXISTS conversation_messages")
        await connection.execute("DROP TABLE IF EXISTS notification_events")
        await connection.execute("DROP TABLE IF EXISTS app_states")
        await connection.execute("DROP TABLE IF EXISTS schema_migrations")


@pytest.mark.postgres
def test_postgres_notification_store_roundtrip() -> None:
    dsn = _dsn_or_skip()
    asyncio.run(_scenario(dsn))


async def _scenario(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)  # чистый старт для повторных запусков

        applied = await apply_migrations(database)
        assert "0004_notification_episodes" in applied
        assert "0005_episode_safety" in applied

        state_store = PostgresNotificationStore(database)

        # Миграция 0005: CHECK end_reason включает false_positive
        pool = await database.get_pool()
        constraint = await pool.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'frigate_event_episodes_end_reason_check'"
        )
        assert constraint is not None
        assert "false_positive" in constraint

        # Курсор: первый запуск инициализируется «сейчас», дальше — только вперёд
        assert await state_store.get_cursor() is None
        await state_store.init_cursor(1_800_000_000.0)
        assert await state_store.get_cursor() == 1_800_000_000.0
        await state_store.init_cursor(9.0)  # no-op
        assert await state_store.get_cursor() == 1_800_000_000.0
        await state_store.advance_cursor(1_800_000_050.0)
        await state_store.advance_cursor(1_800_000_010.0)  # назад — игнорируется
        assert await state_store.get_cursor() == 1_800_000_050.0

        # Receipt: queued не терминальный, терминальный блокирует
        await state_store.record_receipt("evt-1", "outdoor", "cat", 1_800_000_060.0, "queued")
        assert await state_store.has_receipt("evt-1") is True
        assert await state_store.has_terminal_receipt("evt-1") is None
        await state_store.record_receipt("evt-2", "living_room", "person", 1.0, "stale")
        assert await state_store.has_terminal_receipt("evt-2") == "stale"
        await state_store.record_receipt("evt-2", "living_room", "person", 1.0, "queued")  # no-op
        assert await state_store.has_terminal_receipt("evt-2") == "stale"
        # queued → терминальное разрешено (как в InMemory-версии)
        await state_store.record_receipt(
            "evt-1", "outdoor", "cat", 1_800_000_060.0, "false_positive"
        )
        assert await state_store.has_terminal_receipt("evt-1") == "false_positive"

        # Эпизоды: создание идемпотентно, закрытие — только открытого
        episode = await state_store.create_episode("evt-1", 0, "outdoor", "cat", 1_800_000_060.0)
        assert episode.episode_id == "evt-1:0"
        again = await state_store.create_episode("evt-1", 0, "outdoor", "cat", 1_800_000_060.0)
        assert again == episode
        assert await state_store.get_open_episode("evt-1") == episode
        assert await state_store.close_episode("evt-1:0", 1_800_000_068.0, "event_ended") is True
        assert await state_store.close_episode("evt-1:0", 1_800_000_099.0, "max_duration") is False
        assert (await state_store.get_open_episode("evt-1")) is None

        # Медиа-доставки: pending по умолчанию, дубликаты — no-op
        now = datetime.now(tz=UTC)
        await state_store.enqueue_media("evt-1:0", "photo", (111, 222), now)
        await state_store.enqueue_media("evt-1:0", "photo", (111, 222), now)  # дубликат
        due = await state_store.due_deliveries(now)
        assert [(d.kind, d.chat_id, d.status, d.attempts) for d in due] == [
            ("photo", 111, "pending", 0),
            ("photo", 222, "pending", 0),
        ]
        assert due[0].camera == "outdoor"
        assert due[0].label == "cat"
        assert due[0].started_at == 1_800_000_060.0
        assert due[0].event_id == "evt-1"

        # retry/sent/failed — только pending
        later = now + timedelta(hours=1)
        assert await state_store.mark_retry("evt-1:0", "photo", 111, 1, later, "сбой") is True
        assert await state_store.due_deliveries(now) == []
        assert (
            await state_store.mark_sent("evt-1:0", "photo", 222, now, caption="Фото кота") is True
        )
        assert (
            await state_store.mark_failed("evt-1:0", "photo", 111, "исчерпаны попытки", 2) is True
        )
        assert await state_store.mark_sent("evt-1:0", "photo", 111, now) is False
        pool = await database.get_pool()
        feed_row = await pool.fetchrow(
            "SELECT dedup_key, source, channel, text, camera, label, media_kind, "
            "occurred_at, delivered_at FROM notification_events "
            "WHERE dedup_key = 'frigate:evt-1:0:photo:telegram'"
        )
        assert feed_row is not None
        assert feed_row["source"] == "frigate"
        assert feed_row["channel"] == "telegram"
        assert feed_row["text"] == "Фото кота"
        assert feed_row["camera"] == "outdoor"
        assert feed_row["label"] == "cat"
        assert feed_row["media_kind"] == "photo"
        assert feed_row["occurred_at"] == datetime.fromtimestamp(1_800_000_060.0, tz=UTC)
        assert feed_row["delivered_at"] == now
        row = await pool.fetchrow(
            "SELECT status, attempts FROM frigate_media_deliveries "
            "WHERE episode_id = 'evt-1:0' AND kind = 'photo' AND chat_id = 111"
        )
        assert (row["status"], row["attempts"]) == ("failed", 2)
        row = await pool.fetchrow(
            "SELECT status, attempts FROM frigate_media_deliveries "
            "WHERE episode_id = 'evt-1:0' AND kind = 'photo' AND chat_id = 222"
        )
        assert (row["status"], row["attempts"]) == ("sent", 0)

        # отмена: pending нет (111 failed, 222 sent) — no-op
        assert await state_store.cancel_pending_deliveries() == 0

        # Атомарные операции и прекращение эпизодов события (M2): эпизод+доставки
        # одной транзакцией, abandon закрывает открытые эпизоды события и
        # отменяет pending-доставки ВСЕХ его эпизодов (включая закрытые).
        await state_store.start_episode_with_photo(
            "evt-3", 0, "living_room", "person", 1_800_000_100.0, (111, 222), now
        )
        await state_store.finish_episode_with_media(
            "evt-3:0",
            1_800_000_160.0,
            "max_duration",
            video=True,
            video_next_attempt_at=later,
            chat_ids=(111, 222),
        )
        await state_store.start_episode_with_photo(
            "evt-3", 1, "living_room", "person", 1_800_000_160.0, (111,), now
        )
        assert (
            await state_store.abandon_event_episodes("evt-3", 1_800_000_200.0, "false_positive")
            == 1
        )
        episodes3 = await state_store.get_episodes("evt-3")
        assert [(ep.episode_index, ep.status, ep.end_reason, ep.ended_at) for ep in episodes3] == [
            (0, "closed", "max_duration", 1_800_000_160.0),
            (1, "closed", "false_positive", 1_800_000_200.0),
        ]
        rows3 = await pool.fetch(
            "SELECT kind, chat_id, status FROM frigate_media_deliveries "
            "WHERE episode_id LIKE 'evt-3:%'"
        )
        assert rows3 and {row["status"] for row in rows3} == {"cancelled"}
        assert len(rows3) == 5  # фото+видео эпизода 0 (2 чата) и фото эпизода 1
        # повторный вызов идемпотентен: не закрывает и не находит pending
        assert (
            await state_store.abandon_event_episodes("evt-3", 1_800_000_210.0, "false_positive")
            == 0
        )

        # Терминальный receipt блокирует, доставок для evt-2 нет
        assert await state_store.get_episodes("evt-2") == []

        # cleanup: «старим» processed_at/created_at
        await pool.execute(
            "UPDATE frigate_event_receipts SET processed_at = now() - interval '40 days'"
        )
        await pool.execute(
            "UPDATE frigate_event_episodes SET created_at = now() - interval '40 days'"
        )
        removed = await state_store.cleanup(30)
        # 2 receipts (evt-1, evt-2) + 3 эпизода (evt-1:0, evt-3:0, evt-3:1)
        assert removed == 5
        assert await state_store.has_receipt("evt-1") is False
        assert await state_store.get_episodes("evt-1") == []
        # доставки удалены каскадно
        rows = await pool.fetch("SELECT count(*) AS n FROM frigate_media_deliveries")
        assert rows[0]["n"] == 0

        # Повторный запуск миграций — no-op
        assert await apply_migrations(database) == []
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()


@pytest.mark.postgres
def test_postgres_migration_0005_normalizes_closed_episodes_and_abandon_cancels() -> None:
    # M2/m5: миграция 0005 на реальных строках — накат 0001–0004, вставка
    # closed-эпизода с ended_at IS NULL (возможен до правки закрытия),
    # применение 0005 (ended_at = started_at) и abandon_event_episodes,
    # отменяющий pending-доставки всех эпизодов события.
    dsn = _dsn_or_skip()
    asyncio.run(_migration_0005_scenario(dsn))


async def _migration_0005_scenario(dsn: str) -> None:
    database = Database(_settings_from_dsn(dsn))
    try:
        await _drop_tables(database)  # чистый старт для повторных запусков

        # Накатываем только 0001–0004: подменяем загрузчик миграций.
        original_load = migrate_module.load_migrations

        def load_without_0005(directory=None) -> dict[str, str]:
            return {
                version: sql
                for version, sql in original_load(directory).items()
                if version != "0005_episode_safety"
            }

        migrate_module.load_migrations = load_without_0005
        try:
            applied = await apply_migrations(database)
        finally:
            migrate_module.load_migrations = original_load
        assert "0004_notification_episodes" in applied
        assert "0005_episode_safety" not in applied

        pool = await database.get_pool()
        # «Старая» строка: закрытый эпизод без ended_at (до правки
        # close_all_open_episodes ended_at не проставлялся).
        await pool.execute(
            "INSERT INTO frigate_event_episodes"
            " (episode_id, event_id, episode_index, camera, label, started_at,"
            "  status, end_reason)"
            " VALUES ('evt-x:0', 'evt-x', 0, 'living_room', 'person', 100.0,"
            "         'closed', 'watch_disabled')"
        )

        # Применяем 0005: закрытый эпизод без ended_at получает ended_at = started_at.
        applied = await apply_migrations(database)
        assert applied == ["0005_episode_safety"]
        row = await pool.fetchrow(
            "SELECT ended_at FROM frigate_event_episodes WHERE episode_id = 'evt-x:0'"
        )
        assert float(row["ended_at"]) == 100.0

        # abandon_event_episodes: открытый эпизод закрывается, pending-доставки
        # ВСЕХ эпизодов события (включая закрытый эпизод 0) отменяются.
        store = PostgresNotificationStore(database)
        now = datetime.now(tz=UTC)
        await store.create_episode("evt-x", 1, "living_room", "person", 160.0)
        await store.enqueue_media("evt-x:0", "video", (111,), now)
        await store.enqueue_media("evt-x:1", "photo", (222,), now)
        assert await store.abandon_event_episodes("evt-x", 200.0, "event_ended") == 1
        rows = await pool.fetch(
            "SELECT episode_id, kind, status FROM frigate_media_deliveries"
            " ORDER BY episode_id, kind"
        )
        assert [(row["episode_id"], row["kind"], row["status"]) for row in rows] == [
            ("evt-x:0", "video", "cancelled"),
            ("evt-x:1", "photo", "cancelled"),
        ]
        row = await pool.fetchrow(
            "SELECT status, end_reason, ended_at FROM frigate_event_episodes"
            " WHERE episode_id = 'evt-x:1'"
        )
        assert (row["status"], row["end_reason"]) == ("closed", "event_ended")
        assert float(row["ended_at"]) == 200.0
    finally:
        try:
            await _drop_tables(database)
        finally:
            await database.close()
