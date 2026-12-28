"""Тесты SpeechPipeline с фейковыми wake/VAD/STT (без real моделей)."""

from __future__ import annotations

import threading

import pytest
from speech_test_utils import FakeStt, FakeVad, FakeWakeWord, make_pcm

from ai_house.audio_io import InvalidAudioError
from ai_house.speech_pipeline import SpeechPipeline, SpeechPipelineBusyError


def make_pipeline(
    *,
    wake: FakeWakeWord | None = None,
    vad: FakeVad | None = None,
    stt: FakeStt | None = None,
    **kwargs: object,
) -> tuple[SpeechPipeline, FakeWakeWord, FakeVad, FakeStt]:
    wake_word = wake or FakeWakeWord()
    vad_detector = vad or FakeVad()
    recognizer = stt or FakeStt()
    pipeline = SpeechPipeline(
        wake_word=wake_word,
        vad=vad_detector,
        stt=recognizer,
        **kwargs,  # type: ignore[arg-type]
    )
    return pipeline, wake_word, vad_detector, recognizer


def test_happy_path_captures_speech_with_preroll_and_calls_stt() -> None:
    # wake на 2-м кадре (80 мс) → start VAD со смещения 5120 байт.
    vad = FakeVad([0.0, 0.0, 0.0, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9] + [0.0] * 30)
    wake = FakeWakeWord(trigger_on=2, trigger_score=0.87)
    stt = FakeStt("Нафаня, проверь слежение за домом")
    pipeline, _, _, _ = make_pipeline(wake=wake, vad=vad, stt=stt)
    pcm = make_pcm(2.0, fill_byte=0x11)
    result = pipeline.process(pcm)
    assert result.status == "ok"
    assert result.transcript == "Нафаня, проверь слежение за домом"
    assert result.wake_detected is True
    assert result.wake_score == pytest.approx(0.87)
    assert result.speech_detected is True
    assert result.command_duration_seconds > 0
    assert set(result.latency_ms) == {"wake_ms", "vad_ms", "stt_ms", "total_ms"}
    assert len(stt.calls) == 1
    captured = stt.calls[0]
    # 3 тихих VAD-кадра до речи попали в pre-roll (300 мс).
    expected_preroll = 3 * 1024
    assert len(captured) >= expected_preroll + 7 * 1024
    assert captured[:expected_preroll] == pcm[5120 : 5120 + expected_preroll]
    assert wake.loaded is False  # pipeline.load() не вызывался
    pipeline.load()
    assert wake.loaded and vad.loaded and stt.loaded


def test_false_wake_returns_no_wake_without_vad_or_stt() -> None:
    wake = FakeWakeWord(trigger_on=None)
    vad = FakeVad(default=0.9)
    stt = FakeStt()
    pipeline, _, _, _ = make_pipeline(wake=wake, vad=vad, stt=stt)
    result = pipeline.process(make_pcm(1.0, fill_byte=1))
    assert result.status == "no_wake"
    assert result.transcript is None
    assert result.wake_detected is False
    assert result.wake_score is None
    assert vad.calls == 0
    assert stt.calls == []


def test_silence_after_wake_returns_no_speech_without_stt() -> None:
    wake = FakeWakeWord(trigger_on=1)
    vad = FakeVad(default=0.0)
    stt = FakeStt()
    pipeline, _, _, _ = make_pipeline(wake=wake, vad=vad, stt=stt)
    result = pipeline.process(make_pcm(1.0))
    assert result.status == "no_speech"
    assert result.wake_detected is True
    assert result.speech_detected is False
    assert stt.calls == []


def test_short_speech_below_min_speech_returns_no_speech() -> None:
    wake = FakeWakeWord(trigger_on=1)
    # 2 кадра речи = 64 мс < min_speech_ms=200, затем тишина.
    vad = FakeVad([0.9, 0.9] + [0.0] * 30)
    stt = FakeStt()
    pipeline, _, _, _ = make_pipeline(wake=wake, vad=vad, stt=stt)
    result = pipeline.process(make_pcm(1.5))
    assert result.status == "no_speech"
    assert stt.calls == []


def test_empty_transcript_status() -> None:
    wake = FakeWakeWord(trigger_on=1)
    vad = FakeVad([0.9] * 10 + [0.0] * 30)
    stt = FakeStt("   \n ")
    pipeline, _, _, _ = make_pipeline(wake=wake, vad=vad, stt=stt)
    result = pipeline.process(make_pcm(2.0))
    assert result.status == "empty_transcript"
    assert result.transcript is None
    assert len(stt.calls) == 1


def test_pause_ms_controls_capture_end() -> None:
    wake = FakeWakeWord(trigger_on=1)
    scores = [0.9] * 8 + [0.0] * 60
    stt = FakeStt("ок")
    pipeline, _, vad, _ = make_pipeline(
        wake=wake, vad=FakeVad(scores), stt=stt, pause_ms=300, min_speech_ms=100
    )
    result = pipeline.process(make_pcm(2.5))
    assert result.status == "ok"
    # 300 мс паузы ≈ 10 VAD-кадров (32 мс) после 8 кадров речи.
    assert vad.calls <= 8 + 11
    assert vad.calls >= 8 + 9


def test_max_command_duration_bounds_stt_audio() -> None:
    wake = FakeWakeWord(trigger_on=1)
    vad = FakeVad(default=0.9)
    stt = FakeStt("длинная фраза")
    pipeline, _, _, _ = make_pipeline(
        wake=wake, vad=vad, stt=stt, max_command_seconds=0.5, min_speech_ms=100
    )
    result = pipeline.process(make_pcm(3.0))
    assert result.status == "ok"
    assert len(stt.calls[0]) == 16000  # 0.5 c * 16000 * 2 байта
    assert result.command_duration_seconds == pytest.approx(0.5)


def test_invalid_pcm_rejected() -> None:
    pipeline, _, _, _ = make_pipeline()
    with pytest.raises(InvalidAudioError):
        pipeline.process(b"")
    with pytest.raises(InvalidAudioError):
        pipeline.process(b"\x00\x01\x02")
    with pytest.raises(InvalidAudioError):
        pipeline.process(make_pcm(0.1), sample_rate=8000)


def test_parallel_inference_is_forbidden() -> None:
    entered = threading.Event()
    release = threading.Event()

    def block(_: bytes) -> None:
        entered.set()
        assert release.wait(timeout=5.0)

    wake = FakeWakeWord(trigger_on=1)
    vad = FakeVad([0.9] * 8 + [0.0] * 30)
    stt = FakeStt("ок", on_transcribe=block)
    pipeline, _, _, _ = make_pipeline(wake=wake, vad=vad, stt=stt, min_speech_ms=100)
    first_result: list[object] = []

    def first_call() -> None:
        first_result.append(pipeline.process(make_pcm(1.5)))

    thread = threading.Thread(target=first_call)
    thread.start()
    assert entered.wait(timeout=5.0)
    try:
        with pytest.raises(SpeechPipelineBusyError):
            pipeline.process(make_pcm(1.5))
    finally:
        release.set()
        thread.join(timeout=5.0)
    assert len(first_result) == 1
    assert first_result[0].status == "ok"  # type: ignore[attr-defined]
    # После завершения lock освобождён — следующий вызов проходит.
    assert pipeline.process(make_pcm(1.5)).status == "ok"


def test_stt_error_propagates_and_lock_released() -> None:
    wake = FakeWakeWord(trigger_on=1)
    vad = FakeVad([0.9] * 8 + [0.0] * 30)
    stt = FakeStt(error=RuntimeError("stt down"))
    pipeline, _, _, _ = make_pipeline(wake=wake, vad=vad, stt=stt, min_speech_ms=100)
    with pytest.raises(RuntimeError):
        pipeline.process(make_pcm(1.5))
    stt.error = None
    assert pipeline.process(make_pcm(1.5)).status == "ok"
