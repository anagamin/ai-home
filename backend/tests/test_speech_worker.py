"""Тесты speech_worker: цикл, heartbeat, учёт запусков, ошибки и файловый источник."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import make_settings
from speech_test_utils import make_pcm
from voice_command_run_store_contract import make_run

import ai_house.speech_worker as speech_worker_module
from ai_house.audio_io import encode_wav
from ai_house.conversation_service import ConversationResult, VoiceQueueResult
from ai_house.db import DatabaseUnavailableError
from ai_house.debug_log import DebugLogger, InMemoryDebugLogStore
from ai_house.service import ChatAnswer
from ai_house.speech_pipeline import PipelineResult
from ai_house.speech_worker import (
    AudioClip,
    DirectorySpeechSource,
    SpeechWorker,
)
from ai_house.stt import STTTranscriptionError
from ai_house.voice_command_runs import InMemoryVoiceCommandRunStore
from ai_house.wake_word import WakeWordModelError

BASE = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


class FakeSource:
    def __init__(self, clips: list[AudioClip]) -> None:
        self.clips = list(clips)
        self.completed: list[tuple[AudioClip, bool]] = []

    async def poll(self, limit: int = 1) -> list[AudioClip]:
        batch = self.clips[:limit]
        self.clips = self.clips[limit:]
        return batch

    def complete(self, clip: AudioClip, success: bool) -> None:
        self.completed.append((clip, success))


class StubPipeline:
    def __init__(
        self,
        *,
        result: PipelineResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[bytes] = []

    def process(self, pcm: bytes, sample_rate: int = 16000) -> PipelineResult:
        self.calls.append(pcm)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def ok_result(
    *, transcript: str = "проверь слежение за домом", command_seconds: float = 1.0
) -> PipelineResult:
    return PipelineResult(
        status="ok",
        transcript=transcript,
        wake_score=0.9,
        wake_detected=True,
        speech_detected=True,
        input_duration_seconds=2.0,
        command_duration_seconds=command_seconds,
        latency_ms={"wake_ms": 10.0, "vad_ms": 5.0, "stt_ms": 100.0, "total_ms": 115.0},
    )


def wav_clip(name: str = "cmd.wav", seconds: float = 1.0) -> AudioClip:
    return AudioClip(name=name, data=encode_wav(make_pcm(seconds)))


def make_worker(
    tmp_path: Path,
    *,
    pipeline_result: PipelineResult | None = None,
    pipeline_error: Exception | None = None,
    source: FakeSource | None = None,
    handler=None,
    run_store: InMemoryVoiceCommandRunStore | None = None,
    debug_store: InMemoryDebugLogStore | None = None,
    clock=lambda: BASE.timestamp(),
    settings_overrides: dict[str, object] | None = None,
):
    settings = make_settings(
        speech_heartbeat_path=str(tmp_path / "heartbeat"),
        speech_inbox_dir=str(tmp_path / "inbox"),
        **(settings_overrides or {}),
    )
    store = run_store or InMemoryVoiceCommandRunStore()
    debug = DebugLogger(debug_store or InMemoryDebugLogStore(), "speech-worker")
    handler_calls: list[str] = []

    async def default_handler(text: str) -> ConversationResult:
        handler_calls.append(text)
        return ConversationResult(
            answer=ChatAnswer("Да, слежение за домом включено.", "ok"),
            voice=VoiceQueueResult(status="queued", message_id=uuid.uuid4(), truncated=False),
        )

    worker = SpeechWorker(
        settings=settings,
        source=source or FakeSource([wav_clip()]),
        pipeline=StubPipeline(result=pipeline_result or ok_result(), error=pipeline_error),
        run_store=store,
        handle_text=handler or default_handler,
        clock=clock,
        debug_log=debug,
    )
    return worker, store, handler_calls, settings


def test_worker_happy_path_records_run_and_marks_clip_done(tmp_path) -> None:
    source = FakeSource([wav_clip()])
    debug_store = InMemoryDebugLogStore()
    worker, store, calls, settings = make_worker(tmp_path, source=source, debug_store=debug_store)
    asyncio.run(worker.run_once())
    assert calls == ["проверь слежение за домом"]
    assert len(store._runs) == 1
    run = next(iter(store._runs.values()))
    assert run.status == "ok"
    assert run.source == "file"
    assert run.transcript == "проверь слежение за домом"
    assert run.reply == "Да, слежение за домом включено."
    assert run.answer_status == "ok"
    assert run.voice_message_id is not None
    assert run.wake_model == "nafanya"
    assert run.stt_model.startswith("gigaam-v4-e2e-ctc:int8@")
    assert "brain_ms" in run.latency_ms
    assert "total_ms" in run.latency_ms
    assert run.latency_ms["stt_ms"] == 100.0
    assert source.completed == [(source.completed[0][0], True)]
    heartbeat = Path(settings.speech_heartbeat_path)
    assert heartbeat.exists()
    assert heartbeat.read_text(encoding="utf-8").startswith("ready")
    assert asyncio.run(debug_store.list(limit=10)) == []


def test_worker_no_wake_records_status_without_handler(tmp_path) -> None:
    no_wake = PipelineResult(
        status="no_wake",
        transcript=None,
        wake_score=None,
        wake_detected=False,
        speech_detected=False,
        input_duration_seconds=1.0,
        command_duration_seconds=0.0,
        latency_ms={"wake_ms": 50.0, "vad_ms": 0.0, "stt_ms": 0.0, "total_ms": 50.0},
    )
    source = FakeSource([wav_clip()])
    worker, store, calls, _ = make_worker(tmp_path, pipeline_result=no_wake, source=source)
    asyncio.run(worker.run_once())
    assert calls == []
    run = next(iter(store._runs.values()))
    assert run.status == "no_wake"
    assert run.transcript is None
    assert run.reply is None
    assert run.answer_status is None
    assert run.voice_message_id is None
    assert source.completed[-1][1] is True


def test_worker_invalid_wav_records_error(tmp_path) -> None:
    source = FakeSource([AudioClip(name="bad.wav", data=b"not-a-wav")])
    worker, store, calls, _ = make_worker(tmp_path, source=source)
    asyncio.run(worker.run_once())
    assert calls == []
    run = next(iter(store._runs.values()))
    assert run.status == "error"
    assert run.error == "invalid_audio"
    assert source.completed[-1][1] is False


def test_worker_too_large_audio_records_error(tmp_path) -> None:
    clip = AudioClip(name="big.wav", data=encode_wav(make_pcm(1.0)))
    source = FakeSource([clip])
    worker, store, _, _ = make_worker(
        tmp_path, source=source, settings_overrides={"speech_max_audio_bytes": 10}
    )
    asyncio.run(worker.run_once())
    run = next(iter(store._runs.values()))
    assert run.status == "error"
    assert run.error == "audio_too_large"  # лимит размера проверяется до разбора WAV


def test_worker_model_unavailable_records_error_and_continues(tmp_path) -> None:
    source = FakeSource([wav_clip()])
    worker, store, _, _ = make_worker(
        tmp_path, source=source, pipeline_error=WakeWordModelError("нет модели")
    )
    asyncio.run(worker.run_once())
    run = next(iter(store._runs.values()))
    assert run.status == "error"
    assert run.error == "wake_word_error"
    assert source.completed[-1][1] is False


def test_worker_stt_error_records_error(tmp_path) -> None:
    source = FakeSource([wav_clip()])
    worker, store, _, _ = make_worker(
        tmp_path, source=source, pipeline_error=STTTranscriptionError("сбой")
    )
    asyncio.run(worker.run_once())
    run = next(iter(store._runs.values()))
    assert run.status == "error"
    assert run.error == "stt_error"


def test_worker_handler_error_records_error_and_does_not_crash(tmp_path) -> None:
    async def failing_handler(text: str) -> ConversationResult:
        raise RuntimeError("llm down")

    source = FakeSource([wav_clip()])
    worker, store, _, _ = make_worker(tmp_path, source=source, handler=failing_handler)
    asyncio.run(worker.run_once())
    run = next(iter(store._runs.values()))
    assert run.status == "error"
    assert run.error == "handler_error"
    assert run.transcript == "проверь слежение за домом"
    assert source.completed[-1][1] is False


def test_worker_db_failure_does_not_break_cycle(tmp_path) -> None:
    source = FakeSource([wav_clip()])
    store = InMemoryVoiceCommandRunStore(failure=DatabaseUnavailableError("БД недоступна"))
    debug_store = InMemoryDebugLogStore()
    worker, _, calls, _ = make_worker(
        tmp_path, source=source, run_store=store, debug_store=debug_store
    )
    asyncio.run(worker.run_once())
    assert len(calls) == 1
    assert source.completed[-1][1] is True
    entries = asyncio.run(debug_store.list(limit=20))
    assert any(entry.details.get("stage") == "record_run" for entry in entries)


def test_worker_cleanup_removes_old_runs(tmp_path) -> None:
    store = InMemoryVoiceCommandRunStore()
    old_time = BASE - timedelta(days=31)
    asyncio.run(store.add(make_run(created_at=old_time)))
    worker, _, _, _ = make_worker(tmp_path, run_store=store, source=FakeSource([]))
    asyncio.run(worker.run_once())
    assert store._runs == {}


def test_worker_cleanup_failure_logged_and_retried_later(tmp_path) -> None:
    store = InMemoryVoiceCommandRunStore(failure=DatabaseUnavailableError("БД недоступна"))
    debug_store = InMemoryDebugLogStore()
    now = [BASE.timestamp()]
    worker, _, _, _ = make_worker(
        tmp_path,
        source=FakeSource([]),
        run_store=store,
        debug_store=debug_store,
        clock=lambda: now[0],
    )
    asyncio.run(worker.run_once())
    entries = asyncio.run(debug_store.list(limit=20))
    assert any(entry.details.get("stage") == "cleanup_voice_command_runs" for entry in entries)
    store._failure = None
    asyncio.run(store.add(make_run(created_at=BASE - timedelta(days=40))))
    asyncio.run(worker.run_once())  # retry не раньше чем через 60 с
    assert len(store._runs) == 1
    now[0] += 61.0
    asyncio.run(worker.run_once())
    assert store._runs == {}


def test_directory_source_poll_and_complete(tmp_path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    first = inbox / "a.wav"
    second = inbox / "b.wav"
    first.write_bytes(encode_wav(make_pcm(0.1)))
    second.write_bytes(encode_wav(make_pcm(0.1)))
    source = DirectorySpeechSource(str(inbox), max_bytes=1_000_000)
    clips = asyncio.run(source.poll(limit=1))
    assert [clip.name for clip in clips] == ["a.wav"]
    source.complete(clips[0], True)
    assert not first.exists()
    assert (inbox / "a.wav.done").exists()
    clips2 = asyncio.run(source.poll(limit=5))
    assert [clip.name for clip in clips2] == ["b.wav"]
    source.complete(clips2[0], False)
    assert (inbox / "b.wav.failed").exists()


def test_directory_source_limits_read_size(tmp_path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "big.wav").write_bytes(b"x" * 1000)
    source = DirectorySpeechSource(str(inbox), max_bytes=100)
    clips = asyncio.run(source.poll(limit=1))
    assert len(clips) == 1
    assert len(clips[0].data) == 101


def test_run_disabled_writes_heartbeat_and_returns(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(
        speech_enabled=False,
        speech_heartbeat_path=str(tmp_path / "heartbeat"),
        speech_poll_seconds=0.2,
    )
    monkeypatch.setattr(
        speech_worker_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )
    stop = asyncio.Event()

    async def fake_sleep(_: float) -> None:
        stop.set()

    code = asyncio.run(speech_worker_module.run(stop_event=stop, sleep=fake_sleep))
    assert code == 0
    heartbeat = tmp_path / "heartbeat"
    assert heartbeat.exists()
    assert heartbeat.read_text(encoding="utf-8").startswith("disabled")


def test_run_enabled_without_postgres_returns_1(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(
        speech_enabled=True,
        postgres_password="",
        speech_heartbeat_path=str(tmp_path / "heartbeat"),
    )
    monkeypatch.setattr(
        speech_worker_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )
    code = asyncio.run(speech_worker_module.run())
    assert code == 1


def test_run_enabled_missing_models_returns_1(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_settings(
        speech_enabled=True,
        postgres_password="secret",
        speech_heartbeat_path=str(tmp_path / "heartbeat"),
        speech_inbox_dir=str(tmp_path / "inbox"),
    )
    monkeypatch.setattr(
        speech_worker_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )

    class BadPipeline:
        def load(self) -> None:
            raise WakeWordModelError("нет модели")

    monkeypatch.setattr(
        speech_worker_module, "create_speech_pipeline", lambda settings: BadPipeline()
    )

    monkeypatch.setattr(
        speech_worker_module,
        "PostgresDebugLogStore",
        lambda database: InMemoryDebugLogStore(),
    )
    code = asyncio.run(speech_worker_module.run())
    assert code == 1
