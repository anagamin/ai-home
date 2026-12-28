"""Контрактные проверки VoiceCommandRunStore: InMemory и PostgreSQL.

Запускаются из test_voice_command_runs.py (InMemory, всегда) и
test_voice_command_runs_postgres.py (marker postgres при TEST_POSTGRES_DSN
и БД с суффиксом _test).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from ai_house.voice_command_runs import VoiceCommandRun, VoiceCommandRunStore

BASE = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)


@dataclass
class ContractClock:
    now: datetime = BASE

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def make_run(
    *,
    run_id: uuid.UUID | None = None,
    status: str = "ok",
    created_at: datetime = BASE,
    transcript: str | None = "проверь слежение за домом",
    reply: str | None = "Да, слежение за домом включено.",
    voice_message_id: uuid.UUID | None = None,
) -> VoiceCommandRun:
    return VoiceCommandRun(
        id=run_id or uuid.uuid4(),
        source="synthetic",
        status=status,  # type: ignore[arg-type]
        wake_model="nafanya",
        stt_model="gigaam-v4-e2e-ctc:int8@8dc5855a691fb7f77081a46bf74c33980647c137",
        transcript=transcript,
        reply=reply,
        answer_status="ok" if status == "ok" else None,
        voice_message_id=voice_message_id,
        error=None if status == "ok" else "error",
        wake_score=0.91,
        audio_duration_seconds=2.5,
        command_duration_seconds=1.25,
        latency_ms={"wake_ms": 12.5, "vad_ms": 3.0, "stt_ms": 450.25, "total_ms": 465.75},
        created_at=created_at,
    )


async def check_add_get_and_duplicate(store: VoiceCommandRunStore, clock: ContractClock) -> None:
    voice_message_id = uuid.uuid4()
    run = make_run(voice_message_id=voice_message_id)
    assert await store.add(run) is True
    stored = await store.get(run.id)
    assert stored is not None
    assert stored.id == run.id
    assert stored.source == "synthetic"
    assert stored.status == "ok"
    assert stored.wake_model == run.wake_model
    assert stored.stt_model == run.stt_model
    assert stored.transcript == run.transcript
    assert stored.reply == run.reply
    assert stored.answer_status == "ok"
    assert stored.voice_message_id == voice_message_id
    assert stored.error is None
    assert stored.wake_score == pytest.approx(0.91)
    assert stored.audio_duration_seconds == pytest.approx(2.5)
    assert stored.command_duration_seconds == pytest.approx(1.25)
    assert stored.latency_ms == run.latency_ms
    assert stored.created_at == BASE

    # Повторный run_id идемпотентен и не перезаписывает первую запись.
    duplicate = make_run(run_id=run.id, transcript="другой текст", reply="другой ответ")
    assert await store.add(duplicate) is False
    unchanged = await store.get(run.id)
    assert unchanged is not None
    assert unchanged.transcript == run.transcript
    assert unchanged.reply == run.reply

    assert await store.get(uuid.uuid4()) is None


async def check_negative_and_error_runs(store: VoiceCommandRunStore, clock: ContractClock) -> None:
    no_wake = make_run(status="no_wake", transcript=None, reply=None)
    assert await store.add(no_wake) is True
    stored_no_wake = await store.get(no_wake.id)
    assert stored_no_wake is not None
    assert stored_no_wake.status == "no_wake"
    assert stored_no_wake.transcript is None
    assert stored_no_wake.answer_status is None
    assert stored_no_wake.error == "error"

    error_run = VoiceCommandRun(
        id=uuid.uuid4(),
        source="file",
        status="error",
        wake_model="nafanya",
        stt_model="gigaam-v4-e2e-ctc:int8",
        error="invalid_audio",
        latency_ms={"total_ms": 1.0},
        created_at=clock.now,
    )
    assert await store.add(error_run) is True
    stored_error = await store.get(error_run.id)
    assert stored_error is not None
    assert stored_error.source == "file"
    assert stored_error.status == "error"
    assert stored_error.error == "invalid_audio"
    assert stored_error.transcript is None
    assert stored_error.reply is None
    assert stored_error.latency_ms == {"total_ms": 1.0}


async def check_cleanup(store: VoiceCommandRunStore, clock: ContractClock) -> None:
    old = make_run(created_at=BASE)
    boundary = make_run(created_at=BASE + timedelta(days=1))
    kept = make_run(created_at=BASE + timedelta(days=29))
    for run in (old, boundary, kept):
        assert await store.add(run) is True
    now = BASE + timedelta(days=31)  # cutoff = BASE + 1 день; boundary ровно на cutoff
    assert await store.cleanup(30, now=now) == 1
    assert await store.get(old.id) is None
    assert await store.get(boundary.id) is not None
    assert await store.get(kept.id) is not None
    assert await store.cleanup(30, now=now) == 0
    with pytest.raises(ValueError):
        await store.cleanup(0, now=now)


CONTRACT_CHECKS = (
    ("add_get_and_duplicate", check_add_get_and_duplicate),
    ("negative_and_error_runs", check_negative_and_error_runs),
    ("cleanup", check_cleanup),
)
