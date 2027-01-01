"""Тесты StreamingSpeechSegmenter: эквивалентность batch, границы кадров, пауза/лимит."""

from __future__ import annotations

import pytest
from speech_test_utils import FakeStt, FakeVad, FakeWakeWord, make_pcm

import ai_house.speech_pipeline as speech_pipeline_module
from ai_house.audio_io import InvalidAudioError
from ai_house.speech_pipeline import (
    CapturedSpeech,
    PipelineResult,
    SpeechPipeline,
    StreamingSpeechSegmenter,
)

FRAME_BYTES = 2560  # 80 мс PCM16 16 кГц mono


def make_segmenter(
    *,
    wake: FakeWakeWord | None = None,
    vad: FakeVad | None = None,
    stt: FakeStt | None = None,
    **kwargs: object,
) -> tuple[StreamingSpeechSegmenter, FakeWakeWord, FakeVad, FakeStt]:
    wake_word = wake or FakeWakeWord()
    vad_detector = vad or FakeVad()
    recognizer = stt or FakeStt()
    segmenter = StreamingSpeechSegmenter(
        wake_word=wake_word,
        vad=vad_detector,
        stt=recognizer,
        **kwargs,  # type: ignore[arg-type]
    )
    return segmenter, wake_word, vad_detector, recognizer


def feed_frames(
    segmenter: StreamingSpeechSegmenter,
    pcm: bytes,
    *,
    chunk_bytes: int = FRAME_BYTES,
) -> list[CapturedSpeech | PipelineResult]:
    outcomes: list[CapturedSpeech | PipelineResult] = []
    for offset in range(0, len(pcm), chunk_bytes):
        outcome = segmenter.feed(pcm[offset : offset + chunk_bytes])
        if outcome is not None:
            outcomes.append(outcome)
            break
    return outcomes


def test_streaming_equivalent_to_batch_for_ok_command() -> None:
    scores = [0.0, 0.0, 0.0, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9] + [0.0] * 60
    pcm = make_pcm(2.5, fill_byte=0x11)
    batch_stt = FakeStt("Нафаня, проверь слежение за домом")
    batch_pipeline = SpeechPipeline(
        wake_word=FakeWakeWord(trigger_on=2, trigger_score=0.87),
        vad=FakeVad(scores),
        stt=batch_stt,
    )
    batch = batch_pipeline.process(pcm)
    segmenter, _, _, stt = make_segmenter(
        wake=FakeWakeWord(trigger_on=2, trigger_score=0.87),
        vad=FakeVad(scores),
        stt=FakeStt("Нафаня, проверь слежение за домом"),
    )
    outcomes = feed_frames(segmenter, pcm)
    assert len(outcomes) == 1
    captured = outcomes[0]
    assert isinstance(captured, CapturedSpeech)
    assert batch.status == "ok"
    assert len(batch_stt.calls) == 1
    assert captured.pcm == batch_stt.calls[0]
    result = segmenter.transcribe_captured(captured)
    assert result.status == batch.status == "ok"
    assert result.transcript == batch.transcript
    assert result.wake_score == batch.wake_score
    assert result.wake_detected is True
    assert result.speech_detected is True
    assert result.command_duration_seconds == batch.command_duration_seconds
    assert set(result.latency_ms) == {"wake_ms", "vad_ms", "stt_ms", "total_ms"}
    assert stt.calls == [captured.pcm]


def test_wake_detected_across_chunk_and_frame_boundaries() -> None:
    # Кадры 80 мс собираются из кусков по 1000 байт; wake на 2-м wake-кадре
    # (после 5120 байт), речь начинается сразу после него.
    pcm = make_pcm(2.0, fill_byte=0x22)
    segmenter, _, _, _ = make_segmenter(
        wake=FakeWakeWord(trigger_on=2, trigger_score=0.9),
        vad=FakeVad(default=0.9),
        stt=FakeStt("ок"),
        min_speech_ms=100,
        pause_ms=300,
        max_command_seconds=1.0,
    )
    captured: CapturedSpeech | None = None
    for offset in range(0, len(pcm), 1000):
        outcome = segmenter.feed(pcm[offset : offset + 1000])
        if isinstance(outcome, CapturedSpeech):
            captured = outcome
            break
        if isinstance(outcome, PipelineResult):
            pytest.fail(f"неожиданный статус {outcome.status}")
        if offset + 1000 < 5120:
            assert outcome is None
    assert captured is not None
    assert captured.wake_score == pytest.approx(0.9)
    # Захват начинается ровно с байта 5120 (конец 2-го wake-кадра).
    assert captured.pcm[:1024] == pcm[5120 : 5120 + 1024]
    # max_command_seconds=1.0 → ровно 32000 байт (16000 сэмплов PCM16).
    assert len(captured.pcm) == 32000
    assert captured.command_duration_seconds == pytest.approx(1.0)


def test_silence_does_not_trigger_wake_or_stt() -> None:
    segmenter, wake, vad, stt = make_segmenter(wake=FakeWakeWord(trigger_on=None))
    outcomes = feed_frames(segmenter, make_pcm(3.2))
    assert outcomes == []
    assert wake.calls == 40  # каждый 80-мс кадр прошёл через wake
    assert vad.calls == 0
    assert stt.calls == []


def test_pause_700ms_ends_capture() -> None:
    scores = [0.9] * 8 + [0.0] * 100
    pcm = make_pcm(2.0)
    segmenter, _, _, _ = make_segmenter(
        wake=FakeWakeWord(trigger_on=1),
        vad=FakeVad(scores),
        stt=FakeStt("ок"),
        pause_ms=700,
    )
    outcomes = feed_frames(segmenter, pcm)
    assert len(outcomes) == 1
    captured = outcomes[0]
    assert isinstance(captured, CapturedSpeech)
    # 8 кадров речи + 22 кадра паузы (22*32 = 704 мс >= 700 мс).
    assert len(captured.pcm) == 30 * 1024
    assert captured.command_duration_seconds == pytest.approx(0.96)


def test_max_command_15s_limits_captured_audio() -> None:
    pcm = make_pcm(16.0)
    segmenter, _, _, _ = make_segmenter(
        wake=FakeWakeWord(trigger_on=1),
        vad=FakeVad(default=0.9),
        stt=FakeStt("длинная фраза"),
        max_command_seconds=15.0,
        min_speech_ms=200,
    )
    outcomes = feed_frames(segmenter, pcm)
    assert len(outcomes) == 1
    captured = outcomes[0]
    assert isinstance(captured, CapturedSpeech)
    assert len(captured.pcm) == 15 * 16000 * 2
    assert captured.command_duration_seconds == pytest.approx(15.0)
    result = segmenter.transcribe_captured(captured)
    assert result.status == "ok"


def test_short_speech_below_min_speech_returns_no_speech() -> None:
    segmenter, _, _, stt = make_segmenter(
        wake=FakeWakeWord(trigger_on=1),
        vad=FakeVad([0.9, 0.9] + [0.0] * 60),
        stt=FakeStt(),
        min_speech_ms=200,
    )
    outcomes = feed_frames(segmenter, make_pcm(2.0))
    assert len(outcomes) == 1
    result = outcomes[0]
    assert isinstance(result, PipelineResult)
    assert result.status == "no_speech"
    assert result.wake_detected is True
    assert result.speech_detected is False
    assert result.transcript is None
    assert stt.calls == []


def test_no_speech_after_wake_timeout_without_stt() -> None:
    segmenter, _, _, stt = make_segmenter(
        wake=FakeWakeWord(trigger_on=1),
        vad=FakeVad(default=0.0),
        stt=FakeStt(),
        max_command_seconds=1.0,
    )
    outcomes = feed_frames(segmenter, make_pcm(2.0))
    assert len(outcomes) == 1
    result = outcomes[0]
    assert isinstance(result, PipelineResult)
    assert result.status == "no_speech"
    assert result.wake_score == pytest.approx(0.9)
    assert result.speech_detected is False
    assert set(result.latency_ms) == {"wake_ms", "vad_ms", "stt_ms", "total_ms"}
    assert stt.calls == []


def test_empty_transcript_from_captured_command() -> None:
    segmenter, _, _, stt = make_segmenter(
        wake=FakeWakeWord(trigger_on=1),
        vad=FakeVad(default=0.9),
        stt=FakeStt("  \n "),
        max_command_seconds=0.5,
        min_speech_ms=100,
    )
    outcomes = feed_frames(segmenter, make_pcm(1.0))
    assert len(outcomes) == 1
    captured = outcomes[0]
    assert isinstance(captured, CapturedSpeech)
    result = segmenter.transcribe_captured(captured)
    assert result.status == "empty_transcript"
    assert result.transcript is None
    assert len(stt.calls) == 1


def test_reset_drops_pending_state() -> None:
    segmenter, wake, _, _ = make_segmenter(
        wake=FakeWakeWord(trigger_on=2),
        vad=FakeVad(default=0.9),
        stt=FakeStt("ок"),
        min_speech_ms=100,
        pause_ms=300,
        max_command_seconds=1.0,
    )
    frame = make_pcm(0.08, fill_byte=0x33)
    assert segmenter.feed(frame) is None
    assert wake.calls == 1
    segmenter.reset()
    assert wake.calls == 0
    # После сброса первый кадр снова считается первым (wake не срабатывает).
    assert segmenter.feed(frame) is None
    assert wake.calls == 1


def test_invalid_chunk_rejected() -> None:
    segmenter, _, _, _ = make_segmenter()
    with pytest.raises(InvalidAudioError):
        segmenter.feed(b"\x00\x01\x02")


def test_pipeline_transcribe_captured_uses_stt_and_normalizes_text() -> None:
    stt = FakeStt("  привет   дом ")
    pipeline = SpeechPipeline(wake_word=FakeWakeWord(trigger_on=None), vad=FakeVad(), stt=stt)
    captured = CapturedSpeech(
        pcm=make_pcm(0.5),
        wake_score=0.8,
        wake_ms=12.0,
        vad_ms=34.0,
        input_duration_seconds=0.5,
        command_duration_seconds=0.5,
    )
    result = pipeline.transcribe_captured(captured)
    assert result.status == "ok"
    assert result.transcript == "привет дом"
    assert result.latency_ms["wake_ms"] == 12.0
    assert result.latency_ms["vad_ms"] == 34.0
    assert result.latency_ms["total_ms"] == pytest.approx(12.0 + 34.0 + result.latency_ms["stt_ms"])
    assert stt.calls == [captured.pcm]


def test_long_silence_does_not_inflate_command_metrics(monkeypatch) -> None:
    ticks = [0.0]

    def fake_perf_counter() -> float:
        ticks[0] += 0.002
        return ticks[0]

    monkeypatch.setattr(speech_pipeline_module.time, "perf_counter", fake_perf_counter)
    scores = [0.9] * 8 + [0.0] * 40
    pcm = make_pcm(10.0)
    segmenter, _, _, _ = make_segmenter(
        wake=FakeWakeWord(trigger_on=101, trigger_score=0.9),
        vad=FakeVad(scores),
        stt=FakeStt("ок"),
        min_speech_ms=100,
    )
    outcomes = feed_frames(segmenter, pcm)
    assert len(outcomes) == 1
    captured = outcomes[0]
    assert isinstance(captured, CapturedSpeech)
    # audio_duration_seconds — окно захваченной команды, а не 8 с тишины до wake.
    assert captured.input_duration_seconds == pytest.approx(len(captured.pcm) / 32000, abs=0.001)
    assert captured.input_duration_seconds < 2.0
    # wake_ms — последнее окно поиска (≤16 кадров по ~2 мс), не копится фон.
    assert captured.wake_ms <= 40.0


def test_long_silence_no_speech_metrics_bounded(monkeypatch) -> None:
    ticks = [0.0]

    def fake_perf_counter() -> float:
        ticks[0] += 0.002
        return ticks[0]

    monkeypatch.setattr(speech_pipeline_module.time, "perf_counter", fake_perf_counter)
    pcm = make_pcm(9.2)
    segmenter, _, _, _ = make_segmenter(
        wake=FakeWakeWord(trigger_on=101, trigger_score=0.9),
        vad=FakeVad(default=0.0),
        stt=FakeStt(),
        max_command_seconds=1.0,
    )
    outcomes = feed_frames(segmenter, pcm)
    assert len(outcomes) == 1
    result = outcomes[0]
    assert isinstance(result, PipelineResult)
    assert result.status == "no_speech"
    assert result.input_duration_seconds == pytest.approx(1.0, abs=0.05)
    assert result.latency_ms["wake_ms"] <= 40.0
