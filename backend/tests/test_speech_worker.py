"""Тесты speech_worker: цикл, retry, heartbeat, учёт запусков, ошибки и inbox."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections import deque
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
from ai_house.speech_microphone import MicrophoneFrame
from ai_house.speech_pipeline import CapturedSpeech, PipelineResult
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
    def __init__(
        self, clips: list[AudioClip], *, poll_errors: list[Exception] | None = None
    ) -> None:
        self.pending = list(clips)
        self.poll_errors = list(poll_errors or [])
        self.completed: list[tuple[AudioClip, bool]] = []
        self.cleaned: list[tuple[int, datetime]] = []

    async def poll(self, limit: int = 1) -> list[AudioClip]:
        if self.poll_errors:
            raise self.poll_errors.pop(0)
        return self.pending[:limit]

    def complete(self, clip: AudioClip, success: bool) -> None:
        self.completed.append((clip, success))
        self.pending = [item for item in self.pending if item.name != clip.name]

    def cleanup_processed(self, retention_days: int, now: datetime) -> int:
        self.cleaned.append((retention_days, now))
        return 0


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


class FlakyPipeline:
    def __init__(self, outcomes: list[PipelineResult | Exception]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def process(self, pcm: bytes, sample_rate: int = 16000) -> PipelineResult:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def ok_result(
    *,
    transcript: str = "проверь слежение за домом",
    command_seconds: float = 1.0,
    wake_ms: float = 10.0,
    vad_ms: float = 5.0,
    stt_ms: float = 100.0,
) -> PipelineResult:
    return PipelineResult(
        status="ok",
        transcript=transcript,
        wake_score=0.9,
        wake_detected=True,
        speech_detected=True,
        input_duration_seconds=2.0,
        command_duration_seconds=command_seconds,
        latency_ms={
            "wake_ms": wake_ms,
            "vad_ms": vad_ms,
            "stt_ms": stt_ms,
            "total_ms": round(wake_ms + vad_ms + stt_ms, 2),
        },
    )


def assert_microphone_total_includes_brain(latency: dict[str, float]) -> None:
    brain_ms = latency["brain_ms"]
    assert brain_ms > 0.0
    expected = latency["wake_ms"] + latency["vad_ms"] + latency["stt_ms"] + brain_ms
    assert latency["total_ms"] == pytest.approx(expected, abs=0.011)


def wav_clip(name: str = "cmd.wav", seconds: float = 1.0) -> AudioClip:
    return AudioClip(name=name, data=encode_wav(make_pcm(seconds)))


def make_worker(
    tmp_path: Path,
    *,
    pipeline=None,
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
        pipeline=(
            pipeline
            if pipeline is not None
            else StubPipeline(result=pipeline_result or ok_result(), error=pipeline_error)
        ),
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
    assert [(clip.name, success) for clip, success in source.completed] == [("cmd.wav", True)]
    assert len(source.cleaned) == 1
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
    assert run.error == "audio_too_large"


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


def test_worker_stt_error_exhausts_attempts_and_records_error(tmp_path) -> None:
    source = FakeSource([wav_clip()])
    worker, store, _, _ = make_worker(
        tmp_path,
        source=source,
        pipeline_error=STTTranscriptionError("сбой"),
        settings_overrides={"speech_max_attempts": 1},
    )
    asyncio.run(worker.run_once())
    run = next(iter(store._runs.values()))
    assert run.status == "error"
    assert run.error == "stt_error"
    assert source.completed[-1][1] is False


def test_worker_stt_transient_error_retries_with_backoff_then_succeeds(tmp_path) -> None:
    now = [BASE.timestamp()]
    pipeline = FlakyPipeline([STTTranscriptionError("временный сбой"), ok_result()])
    source = FakeSource([wav_clip()])
    worker, store, calls, _ = make_worker(
        tmp_path,
        pipeline=pipeline,
        source=source,
        clock=lambda: now[0],
    )
    asyncio.run(worker.run_once())
    assert pipeline.calls == 1
    assert source.completed == []
    assert store._runs == {}
    # До истечения backoff (5 с по умолчанию) повторного inference нет.
    asyncio.run(worker.run_once())
    assert pipeline.calls == 1
    now[0] += 5.0
    asyncio.run(worker.run_once())
    assert pipeline.calls == 2
    assert calls == ["проверь слежение за домом"]
    assert [(clip.name, success) for clip, success in source.completed] == [("cmd.wav", True)]
    assert len(store._runs) == 1
    assert next(iter(store._runs.values())).status == "ok"


def test_worker_stt_retry_backoff_grows_until_max_attempts(tmp_path) -> None:
    now = [BASE.timestamp()]
    pipeline = FlakyPipeline([STTTranscriptionError("1"), STTTranscriptionError("2"), ok_result()])
    source = FakeSource([wav_clip()])
    worker, store, _, _ = make_worker(
        tmp_path,
        pipeline=pipeline,
        source=source,
        clock=lambda: now[0],
        settings_overrides={"speech_max_attempts": 2, "speech_retry_backoff_seconds": 5.0},
    )
    asyncio.run(worker.run_once())  # попытка 1 → retry через 5 c
    assert pipeline.calls == 1
    now[0] += 5.0
    asyncio.run(worker.run_once())  # попытка 2 → исчерпано, фиксируем error
    assert pipeline.calls == 2
    run = next(iter(store._runs.values()))
    assert run.status == "error"
    assert run.error == "stt_error"
    assert [(clip.name, success) for clip, success in source.completed] == [("cmd.wav", False)]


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


def test_worker_db_failure_keeps_wav_for_retry_and_does_not_mark_done(tmp_path) -> None:
    now = [BASE.timestamp()]
    source = FakeSource([wav_clip()])
    store = InMemoryVoiceCommandRunStore(failure=DatabaseUnavailableError("БД недоступна"))
    debug_store = InMemoryDebugLogStore()
    worker, _, calls, _ = make_worker(
        tmp_path,
        source=source,
        run_store=store,
        debug_store=debug_store,
        clock=lambda: now[0],
    )
    asyncio.run(worker.run_once())
    assert len(calls) == 1
    assert source.completed == []  # не .done при ошибке записи run
    entries = asyncio.run(debug_store.list(limit=20))
    assert any(entry.details.get("stage") == "record_run" for entry in entries)
    assert store._runs == {}
    # После восстановления БД и backoff тот же WAV обрабатывается и помечается .done.
    store._failure = None
    now[0] += 5.0
    asyncio.run(worker.run_once())
    assert len(calls) == 2
    assert [(clip.name, success) for clip, success in source.completed] == [("cmd.wav", True)]
    assert len(store._runs) == 1
    assert next(iter(store._runs.values())).status == "ok"


def test_worker_source_poll_error_retried_next_cycle(tmp_path) -> None:
    source = FakeSource([wav_clip()], poll_errors=[RuntimeError("source down")])
    debug_store = InMemoryDebugLogStore()
    worker, store, calls, _ = make_worker(tmp_path, source=source, debug_store=debug_store)
    asyncio.run(worker.run_once())
    assert calls == []
    assert source.completed == []
    asyncio.run(worker.run_once())
    assert calls == ["проверь слежение за домом"]
    assert len(store._runs) == 1
    entries = asyncio.run(debug_store.list(limit=20))
    assert any(entry.details.get("stage") == "source_poll" for entry in entries)


def test_worker_cleanup_removes_old_runs_and_processed_files(tmp_path) -> None:
    source = FakeSource([])
    store = InMemoryVoiceCommandRunStore()
    old_time = BASE - timedelta(days=31)
    asyncio.run(store.add(make_run(created_at=old_time)))
    worker, _, _, _ = make_worker(tmp_path, run_store=store, source=source)
    asyncio.run(worker.run_once())
    assert store._runs == {}
    assert len(source.cleaned) == 1
    assert source.cleaned[0][0] == 30


def test_worker_cleanup_failure_logged_and_retried_later(tmp_path) -> None:
    source = FakeSource([])
    store = InMemoryVoiceCommandRunStore(failure=DatabaseUnavailableError("БД недоступна"))
    debug_store = InMemoryDebugLogStore()
    now = [BASE.timestamp()]
    worker, _, _, _ = make_worker(
        tmp_path,
        source=source,
        run_store=store,
        debug_store=debug_store,
        clock=lambda: now[0],
    )
    asyncio.run(worker.run_once())
    assert source.cleaned == []
    entries = asyncio.run(debug_store.list(limit=20))
    assert any(entry.details.get("stage") == "cleanup_voice_command_runs" for entry in entries)
    store._failure = None
    asyncio.run(store.add(make_run(created_at=BASE - timedelta(days=40))))
    asyncio.run(worker.run_once())  # retry не раньше чем через 60 с
    assert len(store._runs) == 1
    now[0] += 61.0
    asyncio.run(worker.run_once())
    assert store._runs == {}
    assert len(source.cleaned) == 1


def test_directory_source_accepts_only_stable_wav_and_ignores_tmp(tmp_path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    first = inbox / "a.wav"
    tmp = inbox / "b.wav.tmp"
    first.write_bytes(encode_wav(make_pcm(0.1)))
    tmp.write_bytes(encode_wav(make_pcm(0.1)))
    source = DirectorySpeechSource(str(inbox), max_bytes=1_000_000)
    # Первый poll только фиксирует размер/mtime — файл мог ещё дописываться.
    assert asyncio.run(source.poll(limit=1)) == []
    clips = asyncio.run(source.poll(limit=1))
    assert [clip.name for clip in clips] == ["a.wav"]
    source.complete(clips[0], True)
    assert not first.exists()
    assert (inbox / "a.wav.done").exists()

    # Новый файл тоже принимается только после стабильности двух poll.
    second = inbox / "b.wav"
    second.write_bytes(encode_wav(make_pcm(0.2)))
    assert asyncio.run(source.poll(limit=5)) == []
    clips2 = asyncio.run(source.poll(limit=5))
    assert [clip.name for clip in clips2] == ["b.wav"]
    source.complete(clips2[0], False)
    assert (inbox / "b.wav.failed").exists()
    assert tmp.exists()


def test_directory_source_limits_read_size(tmp_path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "big.wav").write_bytes(b"x" * 1000)
    source = DirectorySpeechSource(str(inbox), max_bytes=100)
    assert asyncio.run(source.poll(limit=1)) == []
    clips = asyncio.run(source.poll(limit=1))
    assert len(clips) == 1
    assert len(clips[0].data) == 101


def test_directory_source_cleanup_processed_by_retention(tmp_path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    old_ts = (BASE - timedelta(days=40)).timestamp()
    new_ts = (BASE - timedelta(days=2)).timestamp()
    old_done = inbox / "old.wav.done"
    old_failed = inbox / "old2.wav.failed"
    new_done = inbox / "new.wav.done"
    pending = inbox / "pending.wav"
    for path in (old_done, old_failed, new_done, pending):
        path.write_bytes(b"x")
    os.utime(old_done, (old_ts, old_ts))
    os.utime(old_failed, (old_ts, old_ts))
    os.utime(new_done, (new_ts, new_ts))
    os.utime(pending, (old_ts, old_ts))
    source = DirectorySpeechSource(str(inbox), max_bytes=1000)
    assert source.cleanup_processed(30, BASE) == 2
    assert not old_done.exists()
    assert not old_failed.exists()
    assert new_done.exists()
    assert pending.exists()  # необработанные WAV не удаляются
    with pytest.raises(ValueError):
        source.cleanup_processed(0, BASE)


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


class FakeMicrophone:
    def __init__(self, frames: list[MicrophoneFrame] | None = None) -> None:
        self.frames = deque(frames or [])
        self.stop_event: asyncio.Event | None = None
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def get_frame(self, timeout: float | None = None) -> MicrophoneFrame | None:
        if self.frames:
            return self.frames.popleft()
        if self.stop_event is not None:
            self.stop_event.set()
        return None


class FakeSegmenter:
    def __init__(
        self,
        outcomes: list[CapturedSpeech | PipelineResult | None] | None = None,
        *,
        transcribe_outcomes: list[PipelineResult | Exception] | None = None,
    ) -> None:
        self.outcomes = deque(outcomes or [])
        self.transcribe_outcomes = deque(transcribe_outcomes or [])
        self.feed_calls: list[bytes] = []
        self.transcribed: list[CapturedSpeech] = []
        self.reset_calls = 0
        self._validated = False

    def reset(self) -> None:
        self.reset_calls += 1

    def feed(self, chunk: bytes) -> CapturedSpeech | PipelineResult | None:
        self.feed_calls.append(chunk)
        if self.outcomes:
            return self.outcomes.popleft()
        return None

    def transcribe_captured(self, captured: CapturedSpeech) -> PipelineResult:
        self.transcribed.append(captured)
        if self.transcribe_outcomes:
            outcome = self.transcribe_outcomes.popleft()
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return ok_result()


def captured_speech() -> CapturedSpeech:
    return CapturedSpeech(
        pcm=make_pcm(0.5),
        wake_score=0.9,
        wake_ms=5.0,
        vad_ms=3.0,
        input_duration_seconds=1.0,
        command_duration_seconds=0.5,
    )


def no_speech_result() -> PipelineResult:
    return PipelineResult(
        status="no_speech",
        transcript=None,
        wake_score=0.9,
        wake_detected=True,
        speech_detected=False,
        input_duration_seconds=1.0,
        command_duration_seconds=0.0,
        latency_ms={"wake_ms": 5.0, "vad_ms": 10.0, "stt_ms": 0.0, "total_ms": 15.0},
    )


def make_micro_worker(
    tmp_path: Path,
    *,
    microphone: FakeMicrophone | None = None,
    segmenter: FakeSegmenter | None = None,
    run_store: InMemoryVoiceCommandRunStore | None = None,
    handler=None,
    handler_delay: float = 0.0,
    settings_overrides: dict[str, object] | None = None,
    monotonic=None,
):
    settings = make_settings(
        speech_heartbeat_path=str(tmp_path / "heartbeat"),
        speech_inbox_dir=str(tmp_path / "inbox"),
        speech_audio_source="microphone",
        **(settings_overrides or {}),
    )
    store = run_store or InMemoryVoiceCommandRunStore()
    debug = DebugLogger(InMemoryDebugLogStore(), "speech-worker")
    handler_calls: list[str] = []

    async def default_handler(text: str) -> ConversationResult:
        handler_calls.append(text)
        if handler_delay:
            await asyncio.sleep(handler_delay)
        return ConversationResult(
            answer=ChatAnswer("Да, слежение за домом включено.", "ok"),
            voice=VoiceQueueResult(status="queued", message_id=uuid.uuid4(), truncated=False),
        )

    worker = SpeechWorker(
        settings=settings,
        source=None,
        microphone=microphone,  # type: ignore[arg-type]
        segmenter=segmenter,  # type: ignore[arg-type]
        pipeline=StubPipeline(result=ok_result()),
        run_store=store,
        handle_text=handler or default_handler,
        clock=lambda: BASE.timestamp(),
        monotonic=monotonic,
        debug_log=debug,
    )
    return worker, store, handler_calls


def test_microphone_loop_records_ok_run_with_stable_event_id(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(speech_worker_module.uuid, "uuid4", lambda: fixed_id)
    stop = asyncio.Event()
    microphone = FakeMicrophone([MicrophoneFrame(epoch=1, data=make_pcm(0.08))])
    microphone.stop_event = stop
    segmenter = FakeSegmenter(
        outcomes=[captured_speech()],
        transcribe_outcomes=[
            ok_result(
                transcript="проверь слежение за домом",
                wake_ms=7.0,
                vad_ms=3.0,
                stt_ms=50.0,
            )
        ],
    )
    worker, store, calls = make_micro_worker(
        tmp_path, microphone=microphone, segmenter=segmenter, handler_delay=0.03
    )

    async def fake_sleep(_: float) -> None:
        return None

    asyncio.run(worker.run_forever(stop_event=stop, sleep=fake_sleep))
    assert calls == ["проверь слежение за домом"]
    assert len(store._runs) == 1
    run = next(iter(store._runs.values()))
    assert run.id == fixed_id
    assert run.source == "microphone"
    assert run.status == "ok"
    assert run.transcript == "проверь слежение за домом"
    assert run.reply == "Да, слежение за домом включено."
    assert run.voice_message_id is not None
    assert_microphone_total_includes_brain(run.latency_ms)
    assert microphone.started is True
    assert microphone.stopped is True
    assert segmenter.feed_calls == [make_pcm(0.08)]


def test_microphone_loop_silence_does_not_write_no_wake_runs(tmp_path) -> None:
    stop = asyncio.Event()
    frames = [MicrophoneFrame(epoch=1, data=make_pcm(0.08)) for _ in range(3)]
    microphone = FakeMicrophone(frames)
    microphone.stop_event = stop
    segmenter = FakeSegmenter(outcomes=[None, None, None])
    worker, store, calls = make_micro_worker(tmp_path, microphone=microphone, segmenter=segmenter)

    async def fake_sleep(_: float) -> None:
        return None

    asyncio.run(worker.run_forever(stop_event=stop, sleep=fake_sleep))
    assert calls == []
    assert store._runs == {}
    assert len(segmenter.feed_calls) == 3


def test_microphone_loop_resets_segmenter_on_new_epoch(tmp_path) -> None:
    stop = asyncio.Event()
    frames = [
        MicrophoneFrame(epoch=1, data=make_pcm(0.08)),
        MicrophoneFrame(epoch=2, data=make_pcm(0.08)),
    ]
    microphone = FakeMicrophone(frames)
    microphone.stop_event = stop
    segmenter = FakeSegmenter(outcomes=[None, None])
    worker, _, _ = make_micro_worker(tmp_path, microphone=microphone, segmenter=segmenter)

    async def fake_sleep(_: float) -> None:
        return None

    asyncio.run(worker.run_forever(stop_event=stop, sleep=fake_sleep))
    assert segmenter.reset_calls == 1


def test_microphone_loop_marks_heartbeat_degraded_without_frames(tmp_path) -> None:
    stop = asyncio.Event()
    now = [0.0]

    class StallingMicrophone(FakeMicrophone):
        def __init__(self) -> None:
            super().__init__([])
            self.calls = 0

        async def get_frame(self, timeout: float | None = None) -> MicrophoneFrame | None:
            self.calls += 1
            if self.calls == 1:
                now[0] = 16.0
                return None
            stop.set()
            return None

    microphone = StallingMicrophone()
    worker, store, calls = make_micro_worker(
        tmp_path,
        microphone=microphone,  # type: ignore[arg-type]
        segmenter=FakeSegmenter(),
        monotonic=lambda: now[0],
    )

    async def fake_sleep(_: float) -> None:
        return None

    asyncio.run(worker.run_forever(stop_event=stop, sleep=fake_sleep))
    assert microphone.calls == 2
    assert calls == []
    assert store._runs == {}
    heartbeat = (tmp_path / "heartbeat").read_text(encoding="utf-8")
    assert heartbeat.startswith("degraded")


def test_microphone_no_speech_outcome_recorded_without_handler(tmp_path) -> None:
    worker, store, calls = make_micro_worker(tmp_path, segmenter=FakeSegmenter())
    event_id = uuid.UUID("22222222-2222-4222-8222-222222222222")

    async def fake_sleep(_: float) -> None:
        return None

    asyncio.run(
        worker._handle_microphone_outcome(  # noqa: SLF001
            event_id=event_id, outcome=no_speech_result(), sleep=fake_sleep
        )
    )
    assert calls == []
    assert len(store._runs) == 1
    run = next(iter(store._runs.values()))
    assert run.id == event_id
    assert run.source == "microphone"
    assert run.status == "no_speech"
    assert run.transcript is None


def test_microphone_stt_transient_retry_uses_same_event_id_without_duplicates(
    tmp_path,
) -> None:
    event_id = uuid.UUID("33333333-3333-4333-8333-333333333333")
    segmenter = FakeSegmenter(transcribe_outcomes=[STTTranscriptionError("temp"), ok_result()])
    worker, store, calls = make_micro_worker(tmp_path, segmenter=segmenter)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    asyncio.run(
        worker._handle_microphone_outcome(  # noqa: SLF001
            event_id=event_id, outcome=captured_speech(), sleep=fake_sleep
        )
    )
    assert len(segmenter.transcribed) == 2
    assert sleeps == [5.0]
    assert calls == ["проверь слежение за домом"]
    assert len(store._runs) == 1
    run = next(iter(store._runs.values()))
    assert run.id == event_id
    assert run.source == "microphone"
    assert run.status == "ok"


def test_microphone_stt_retry_exhausted_records_single_error_run(tmp_path) -> None:
    event_id = uuid.UUID("44444444-4444-4444-8444-444444444444")
    segmenter = FakeSegmenter(
        transcribe_outcomes=[
            STTTranscriptionError("1"),
            STTTranscriptionError("2"),
            STTTranscriptionError("3"),
        ]
    )
    worker, store, calls = make_micro_worker(tmp_path, segmenter=segmenter)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    asyncio.run(
        worker._handle_microphone_outcome(  # noqa: SLF001
            event_id=event_id, outcome=captured_speech(), sleep=fake_sleep
        )
    )
    assert sleeps == [5.0, 10.0]
    assert calls == []
    assert len(store._runs) == 1
    run = next(iter(store._runs.values()))
    assert run.id == event_id
    assert run.status == "error"
    assert run.error == "stt_error"


def test_microphone_db_retry_keeps_same_run_id_and_no_duplicate(tmp_path) -> None:
    event_id = uuid.UUID("55555555-5555-4555-8555-555555555555")
    attempts: list[uuid.UUID] = []

    class FlakyStore(InMemoryVoiceCommandRunStore):
        def __init__(self) -> None:
            super().__init__()
            self.failures = 1

        async def add(self, run) -> bool:  # type: ignore[no-untyped-def]
            attempts.append(run.id)
            if self.failures > 0:
                self.failures -= 1
                raise DatabaseUnavailableError("БД недоступна")
            return await super().add(run)

    store = FlakyStore()
    segmenter = FakeSegmenter(transcribe_outcomes=[ok_result()])
    worker, _, calls = make_micro_worker(tmp_path, segmenter=segmenter, run_store=store)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    asyncio.run(
        worker._handle_microphone_outcome(  # noqa: SLF001
            event_id=event_id, outcome=captured_speech(), sleep=fake_sleep
        )
    )
    assert attempts == [event_id, event_id]
    assert sleeps == [5.0]
    assert calls == ["проверь слежение за домом"]
    assert len(store._runs) == 1
    assert next(iter(store._runs.values())).id == event_id


def test_microphone_handler_error_records_error_run(tmp_path) -> None:
    event_id = uuid.UUID("66666666-6666-4666-8666-666666666666")

    async def failing_handler(_text: str) -> ConversationResult:
        await asyncio.sleep(0.03)
        raise RuntimeError("llm down")

    segmenter = FakeSegmenter(transcribe_outcomes=[ok_result(wake_ms=7.0, vad_ms=3.0, stt_ms=50.0)])
    worker, store, _ = make_micro_worker(tmp_path, segmenter=segmenter, handler=failing_handler)

    async def fake_sleep(_: float) -> None:
        return None

    asyncio.run(
        worker._handle_microphone_outcome(  # noqa: SLF001
            event_id=event_id, outcome=captured_speech(), sleep=fake_sleep
        )
    )
    assert len(store._runs) == 1
    run = next(iter(store._runs.values()))
    assert run.id == event_id
    assert run.source == "microphone"
    assert run.status == "error"
    assert run.error == "handler_error"
    assert run.transcript == "проверь слежение за домом"
    assert_microphone_total_includes_brain(run.latency_ms)


def test_microphone_empty_transcript_recorded_without_handler(tmp_path) -> None:
    event_id = uuid.UUID("77777777-7777-4777-8777-777777777777")
    empty = PipelineResult(
        status="empty_transcript",
        transcript=None,
        wake_score=0.9,
        wake_detected=True,
        speech_detected=True,
        input_duration_seconds=1.0,
        command_duration_seconds=0.5,
        latency_ms={"wake_ms": 5.0, "vad_ms": 3.0, "stt_ms": 10.0, "total_ms": 18.0},
    )
    segmenter = FakeSegmenter(transcribe_outcomes=[empty])
    worker, store, calls = make_micro_worker(tmp_path, segmenter=segmenter)

    async def fake_sleep(_: float) -> None:
        return None

    asyncio.run(
        worker._handle_microphone_outcome(  # noqa: SLF001
            event_id=event_id, outcome=captured_speech(), sleep=fake_sleep
        )
    )
    assert calls == []
    assert len(store._runs) == 1
    run = next(iter(store._runs.values()))
    assert run.id == event_id
    assert run.status == "empty_transcript"


def test_run_microphone_source_does_not_touch_inbox(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(
        speech_enabled=True,
        postgres_password="secret",
        speech_audio_source="microphone",
        speech_heartbeat_path=str(tmp_path / "heartbeat"),
        speech_inbox_dir=str(tmp_path / "missing-inbox"),
        speech_poll_seconds=0.2,
    )
    stop = asyncio.Event()
    microphone = FakeMicrophone()

    async def get_frame(timeout: float | None = None) -> MicrophoneFrame | None:
        stop.set()
        return None

    microphone.get_frame = get_frame  # type: ignore[method-assign]
    created: dict[str, object] = {}

    class StubPipeline:
        def load(self) -> None:
            return None

        def create_segmenter(self) -> FakeSegmenter:
            segmenter = FakeSegmenter()
            created["segmenter"] = segmenter
            return segmenter

    def make_microphone(*args: object, **kwargs: object) -> FakeMicrophone:
        created["microphone"] = microphone
        created["args"] = args
        created["kwargs"] = kwargs
        return microphone

    monkeypatch.setattr(
        speech_worker_module.Settings,
        "from_env",
        classmethod(lambda cls, env=None: settings),
    )
    monkeypatch.setattr(
        speech_worker_module, "create_speech_pipeline", lambda settings: StubPipeline()
    )
    monkeypatch.setattr(speech_worker_module, "MicrophoneSpeechSource", make_microphone)
    monkeypatch.setattr(
        speech_worker_module,
        "PostgresDebugLogStore",
        lambda database: InMemoryDebugLogStore(),
    )
    code = asyncio.run(speech_worker_module.run(stop_event=stop))
    assert code == 0
    assert microphone.started is True
    assert microphone.stopped is True
    assert "segmenter" in created
    assert not (tmp_path / "missing-inbox").exists()
