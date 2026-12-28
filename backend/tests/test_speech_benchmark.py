"""Тесты speech_benchmark: отчёт, latency, негативы, synth и CLI-парсинг."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from conftest import make_settings
from speech_test_utils import make_pcm, make_wav

import ai_house.speech_benchmark as benchmark_module
from ai_house.audio_io import DecodedAudio, decode_wav
from ai_house.config import SettingsError
from ai_house.conversation_service import ConversationResult, VoiceQueueResult
from ai_house.conversations import InMemoryConversationStore
from ai_house.service import ChatAnswer
from ai_house.speech_benchmark import (
    BENCHMARK_CONVERSATION_KEY,
    _BenchmarkDeps,
    _parse_args,
    _parse_negative,
    run_benchmark_runs,
    run_negative_cases,
    summarize_latency,
    summarize_runs,
    synthesize_phrase,
)
from ai_house.speech_pipeline import PipelineResult
from ai_house.voice_command_runs import InMemoryVoiceCommandRunStore
from ai_house.voice_messages import InMemoryVoiceMessageStore


def _audio(seconds: float = 1.0) -> DecodedAudio:
    return DecodedAudio(
        pcm=make_pcm(seconds),
        duration_seconds=seconds,
        original_sample_rate=16000,
    )


def _ok_result(transcript: str = "проверь слежение за домом") -> PipelineResult:
    return PipelineResult(
        status="ok",
        transcript=transcript,
        wake_score=0.9,
        wake_detected=True,
        speech_detected=True,
        input_duration_seconds=1.0,
        command_duration_seconds=0.8,
        latency_ms={"wake_ms": 10.0, "vad_ms": 4.0, "stt_ms": 100.0, "total_ms": 114.0},
    )


class SequencePipeline:
    def __init__(self, results: list[PipelineResult]) -> None:
        self.results = list(results)
        self.calls = 0

    def process(self, pcm: bytes, sample_rate: int = 16000) -> PipelineResult:
        self.calls += 1
        return self.results.pop(0)


def test_run_benchmark_runs_report_and_store() -> None:
    settings = make_settings(voice_notify_enabled=True)
    store = InMemoryVoiceCommandRunStore()
    calls: list[str] = []

    async def handler(text: str) -> ConversationResult:
        calls.append(text)
        return ConversationResult(
            answer=ChatAnswer("Да, слежение за домом включено.", "ok"),
            voice=VoiceQueueResult(status="queued", message_id=__import__("uuid").uuid4()),
        )

    pipeline = SequencePipeline([_ok_result(), _ok_result()])
    reports = asyncio.run(
        run_benchmark_runs(
            audio=_audio(),
            runs=2,
            pipeline=pipeline,  # type: ignore[arg-type]
            handle_text=handler,
            settings=settings,
            run_store=store,
        )
    )
    assert calls == ["проверь слежение за домом", "проверь слежение за домом"]
    assert [item["status"] for item in reports] == ["ok", "ok"]
    assert reports[0]["transcript"] == "проверь слежение за домом"
    assert reports[0]["answer_status"] == "ok"
    assert reports[0]["voice_status"] == "queued"
    assert reports[0]["reply_len"] == len("Да, слежение за домом включено.")
    latency = reports[0]["latency_ms"]
    assert isinstance(latency, dict)
    assert "brain_ms" in latency and "total_ms" in latency and latency["stt_ms"] == 100.0
    assert "cpu_user_seconds" in reports[0] and "cpu_system_seconds" in reports[0]
    assert "pcm" not in json.dumps(reports, ensure_ascii=False)
    assert len(store._runs) == 2
    for run in store._runs.values():
        assert run.source == "synthetic"
        assert run.status == "ok"
        assert run.reply == "Да, слежение за домом включено."
        assert run.voice_message_id is not None
        assert "brain_ms" in run.latency_ms
    summary = summarize_runs(reports)
    assert summary["runs"] == 2
    assert summary["ok_runs"] == 2
    assert summary["statuses"] == {"ok": 2}
    latency_summary = summary["latency_ms"]
    assert latency_summary["stt_ms"] == {"min": 100.0, "median": 100.0, "max": 100.0}


def test_run_benchmark_records_pipeline_error_and_handler_error() -> None:
    settings = make_settings()
    no_wake = PipelineResult(
        status="no_wake",
        transcript=None,
        wake_score=None,
        wake_detected=False,
        speech_detected=False,
        input_duration_seconds=1.0,
        command_duration_seconds=0.0,
        latency_ms={"wake_ms": 5.0, "vad_ms": 0.0, "stt_ms": 0.0, "total_ms": 5.0},
    )

    async def handler_fails(text: str) -> ConversationResult:
        raise RuntimeError("llm down")

    pipeline = SequencePipeline([no_wake])
    reports = asyncio.run(
        run_benchmark_runs(
            audio=_audio(),
            runs=1,
            pipeline=pipeline,  # type: ignore[arg-type]
            handle_text=handler_fails,
            settings=settings,
        )
    )
    assert reports[0]["status"] == "no_wake"
    assert reports[0]["transcript"] is None

    pipeline2 = SequencePipeline([_ok_result()])
    reports2 = asyncio.run(
        run_benchmark_runs(
            audio=_audio(),
            runs=1,
            pipeline=pipeline2,  # type: ignore[arg-type]
            handle_text=handler_fails,
            settings=settings,
        )
    )
    assert reports2[0]["status"] == "error"
    assert reports2[0]["error"] == "RuntimeError"


def test_run_benchmark_rejects_zero_runs() -> None:
    settings = make_settings()
    with pytest.raises(ValueError):
        asyncio.run(
            run_benchmark_runs(
                audio=_audio(),
                runs=0,
                pipeline=SequencePipeline([]),  # type: ignore[arg-type]
                handle_text=lambda text: None,  # type: ignore[arg-type,return-value]
                settings=settings,
            )
        )


def test_negative_cases_report_and_expected_statuses() -> None:
    silence = PipelineResult(
        status="no_wake",
        transcript=None,
        wake_score=None,
        wake_detected=False,
        speech_detected=False,
        input_duration_seconds=1.0,
        command_duration_seconds=0.0,
        latency_ms={"wake_ms": 3.0, "vad_ms": 0.0, "stt_ms": 0.0, "total_ms": 3.0},
    )
    wake_only = PipelineResult(
        status="no_speech",
        transcript=None,
        wake_score=0.8,
        wake_detected=True,
        speech_detected=False,
        input_duration_seconds=1.0,
        command_duration_seconds=0.0,
        latency_ms={"wake_ms": 8.0, "vad_ms": 20.0, "stt_ms": 0.0, "total_ms": 28.0},
    )
    pipeline = SequencePipeline([silence, silence, wake_only])
    reports = run_negative_cases(
        {"silence": _audio(), "no_wake": _audio(), "wake_only": _audio()}, pipeline
    )
    assert [item["name"] for item in reports] == ["silence", "no_wake", "wake_only"]
    assert [item["status"] for item in reports] == ["no_wake", "no_wake", "no_speech"]
    assert all(item["ok"] is True for item in reports)
    assert [item["expected_status"] for item in reports] == [
        "no_wake",
        "no_wake",
        "no_speech",
    ]
    assert reports[2]["wake_detected"] is True
    assert "pcm" not in json.dumps(reports, ensure_ascii=False)

    # Неверный конкретный статус у известного негатива — провал.
    pipeline_wrong_status = SequencePipeline([wake_only])
    wrong = run_negative_cases({"silence": _audio()}, pipeline_wrong_status)
    assert wrong[0]["ok"] is False

    pipeline_ok = SequencePipeline([_ok_result()])
    wrong_ok = run_negative_cases({"silence": _audio()}, pipeline_ok)
    assert wrong_ok[0]["ok"] is False

    # Исключение/error — всегда провал (не считается успешным негативом).
    class RaisingPipeline:
        def process(self, pcm: bytes, sample_rate: int = 16000) -> PipelineResult:
            raise RuntimeError("boom")

    failed = run_negative_cases({"silence": _audio()}, RaisingPipeline())  # type: ignore[arg-type]
    assert failed[0]["status"] == "error"
    assert failed[0]["ok"] is False
    assert failed[0]["error"] == "RuntimeError"

    # Произвольное имя: допустимы только no_wake/no_speech/empty_transcript.
    custom = run_negative_cases({"custom": _audio()}, SequencePipeline([silence]))
    assert custom[0]["ok"] is True
    custom_error = run_negative_cases({"custom": _audio()}, RaisingPipeline())  # type: ignore[arg-type]
    assert custom_error[0]["ok"] is False


def test_summarize_latency_handles_missing_keys() -> None:
    summary = summarize_latency(
        [
            {"latency_ms": {"wake_ms": 10.0, "total_ms": 20.0}},
            {"latency_ms": {"wake_ms": 30.0, "total_ms": 40.0}},
        ]
    )
    assert summary["wake_ms"] == {"min": 10.0, "median": 20.0, "max": 30.0}
    assert summary["total_ms"]["max"] == 40.0


class FakeSynthesizer:
    def __init__(self, wav_bytes: bytes) -> None:
        self.wav_bytes = wav_bytes
        self.texts: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.texts.append(text)
        return self.wav_bytes


def test_synthesize_phrase_resamples_48k_and_adds_silence(tmp_path: Path) -> None:
    settings = make_settings(speech_max_audio_seconds=30.0)
    wav48 = make_wav(make_pcm(0.5, sample_rate=48000), sample_rate=48000)
    synth = FakeSynthesizer(wav48)
    out = tmp_path / "sub" / "phrase.wav"
    report = synthesize_phrase(
        settings,
        text="Нафаня, проверь слежение за домом",
        out_path=str(out),
        lead_silence_seconds=1.0,
        tail_silence_seconds=1.0,
        synthesizer=synth,
    )
    assert synth.texts == ["Нафаня, проверь слежение за домом"]
    assert report["status"] == "ok"
    assert report["sample_rate"] == 48000  # синтез в родной частоте Silero, без soxr
    assert report["duration_seconds"] == pytest.approx(2.5, abs=0.01)
    assert "out" not in report and str(out) not in json.dumps(report)
    decoded = decode_wav(
        out.read_bytes(), max_bytes=2_000_000, max_duration_seconds=10, target_rate=None
    )
    assert decoded.original_sample_rate == 48000
    assert decoded.sample_rate == 48000
    assert decoded.duration_seconds == pytest.approx(2.5, abs=0.01)
    pcm = decoded.pcm
    assert pcm[: 48000 * 2] == b"\x00\x00" * 48000  # lead silence
    assert pcm[-48000 * 2 :] == b"\x00\x00" * 48000  # tail silence


def test_synthesize_phrase_rejects_bad_silence_and_too_long(tmp_path: Path) -> None:
    settings = make_settings(speech_max_audio_seconds=1.0)
    wav48 = make_wav(make_pcm(0.5, sample_rate=48000), sample_rate=48000)
    synth = FakeSynthesizer(wav48)
    with pytest.raises(ValueError):
        synthesize_phrase(
            settings,
            text="x",
            out_path=str(tmp_path / "x.wav"),
            lead_silence_seconds=-1.0,
            synthesizer=synth,
        )
    with pytest.raises(ValueError, match="SPEECH_MAX_AUDIO_SECONDS"):
        synthesize_phrase(
            settings,
            text="x",
            out_path=str(tmp_path / "x.wav"),
            lead_silence_seconds=1.0,
            tail_silence_seconds=1.0,
            synthesizer=synth,
        )


def test_parse_args_run_and_negative_validation() -> None:
    args = _parse_args(
        [
            "run",
            "--wav",
            "a.wav",
            "--runs",
            "3",
            "--brain-mode",
            "deterministic",
            "--negative",
            "silence=s.wav",
        ]
    )
    assert args.command == "run"
    assert args.wav == "a.wav"
    assert args.runs == 3
    assert args.brain_mode == "deterministic"
    assert args.negative == ["silence=s.wav"]
    assert args.enqueue_voice is False
    assert args.llm is False
    assert _parse_negative(" wake_only = wake.wav ") == ("wake_only", "wake.wav")
    for raw in (
        "bad",
        "=path.wav",
        "name=",
        "bad name=path.wav",
        "a/b=path.wav",
        "..\\x=path.wav",
        "../x=path.wav",
        "x" * 65 + "=path.wav",
    ):
        with pytest.raises(ValueError):
            _parse_negative(raw)
    opt_in = _parse_args(
        [
            "run",
            "--wav",
            "a.wav",
            "--llm",
            "--enqueue-voice",
            "--record-db",
        ]
    )
    assert opt_in.llm is True
    assert opt_in.enqueue_voice is True
    assert opt_in.record_db is True
    synth_args = _parse_args(["synth", "--text", "привет", "--out", "out.wav"])
    assert synth_args.command == "synth"
    assert synth_args.lead_silence_seconds == 1.0


def test_benchmark_deps_isolated_by_default_and_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, object]] = []

    async def fake_handle_text(text: str, **kwargs: object) -> ConversationResult:
        captured.append(kwargs)
        return ConversationResult(answer=ChatAnswer("ok", "ok"))

    monkeypatch.setattr(benchmark_module, "handle_text_message", fake_handle_text)
    settings = make_settings(postgres_password="")
    deps = _BenchmarkDeps(settings, "deterministic", record_db=False, enqueue_voice=False)
    result = asyncio.run(deps.handle_text("проверь слежение за домом"))
    asyncio.run(deps.aclose())
    assert result.answer.reply == "ok"
    call = captured[0]
    assert call["speak"] is False
    assert call["conversation_key"] == BENCHMARK_CONVERSATION_KEY
    assert call["conversation_key"] != "main"
    assert isinstance(call["conversations"], InMemoryConversationStore)
    assert isinstance(call["voice_messages"], InMemoryVoiceMessageStore)
    assert call["ai"] is None
    assert deps.stores == {
        "history": "memory-isolated",
        "states": "memory",
        "voice_messages": "disabled",
        "runs": "disabled",
    }

    monkeypatch.setattr(benchmark_module, "handle_text_message", fake_handle_text)
    deps_voice = _BenchmarkDeps(settings, "deterministic", record_db=False, enqueue_voice=True)
    asyncio.run(deps_voice.handle_text("привет"))
    asyncio.run(deps_voice.aclose())
    assert captured[1]["speak"] is True
    assert captured[1]["conversation_key"] == BENCHMARK_CONVERSATION_KEY

    with pytest.raises(SettingsError, match="--record-db"):
        _BenchmarkDeps(settings, "deterministic", record_db=True)
