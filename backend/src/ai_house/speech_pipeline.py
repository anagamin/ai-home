"""Голосовой пайплайн: PCM → wake word → VAD (pre-roll/пауза/лимит) → STT.

Чистая синхронная логика без БД/сети/LLM. Обрабатывается максимум одна
команда одновременно: повторный вход во время inference получает
`SpeechPipelineBusyError`. Аудио в результат не попадает — только статус,
текст, длительности и latency по этапам.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Literal

from ai_house.audio_io import (
    TARGET_SAMPLE_RATE,
    pcm_duration_seconds,
    validate_pcm16,
)
from ai_house.config import Settings
from ai_house.stt import SpeechRecognizer
from ai_house.vad import VAD_FRAME_BYTES, VadDetector
from ai_house.wake_word import WAKE_FRAME_BYTES, WakeWordDetector

SpeechStatus = Literal["ok", "no_wake", "no_speech", "empty_transcript"]
_BYTES_PER_SAMPLE = 2


class SpeechPipelineBusyError(Exception):
    """Предыдущая команда ещё обрабатывается (параллельный inference запрещён)."""


@dataclass(frozen=True)
class PipelineResult:
    """Результат обработки одного аудиоклипа (без аудиоданных)."""

    status: SpeechStatus
    transcript: str | None
    wake_score: float | None
    wake_detected: bool
    speech_detected: bool
    input_duration_seconds: float
    command_duration_seconds: float
    latency_ms: dict[str, float]

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "transcript": self.transcript,
            "wake_score": self.wake_score,
            "wake_detected": self.wake_detected,
            "speech_detected": self.speech_detected,
            "input_duration_seconds": self.input_duration_seconds,
            "command_duration_seconds": self.command_duration_seconds,
            "latency_ms": dict(self.latency_ms),
        }


def _ms_since(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 2)


class SpeechPipeline:
    """Wake word → VAD → STT с bounded-захватом команды."""

    def __init__(
        self,
        *,
        wake_word: WakeWordDetector,
        vad: VadDetector,
        stt: SpeechRecognizer,
        wake_threshold: float = 0.5,
        vad_threshold: float = 0.5,
        preroll_ms: int = 300,
        pause_ms: int = 700,
        max_command_seconds: float = 15.0,
        min_speech_ms: int = 200,
    ) -> None:
        if not 0.0 <= wake_threshold <= 1.0:
            raise ValueError("wake_threshold должен быть в диапазоне 0..1")
        if not 0.0 <= vad_threshold <= 1.0:
            raise ValueError("vad_threshold должен быть в диапазоне 0..1")
        if preroll_ms < 0 or pause_ms < 0 or min_speech_ms < 0:
            raise ValueError("длительности VAD не могут быть отрицательными")
        if max_command_seconds <= 0:
            raise ValueError("max_command_seconds должен быть положительным")
        self._wake = wake_word
        self._vad = vad
        self._stt = stt
        self._wake_threshold = wake_threshold
        self._vad_threshold = vad_threshold
        self._preroll_bytes = int(preroll_ms * TARGET_SAMPLE_RATE / 1000) * _BYTES_PER_SAMPLE
        self._pause_ms = float(pause_ms)
        self._max_command_bytes = int(max_command_seconds * TARGET_SAMPLE_RATE) * _BYTES_PER_SAMPLE
        self._max_command_ms = max_command_seconds * 1000.0
        self._min_speech_ms = float(min_speech_ms)
        self._lock = threading.Lock()

    def load(self) -> None:
        """Загрузить/проверить модели заранее (готовность воркера)."""
        self._wake.load()
        self._vad.load()
        self._stt.load()

    def process(self, pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> PipelineResult:
        """Обработать PCM16 mono 16 кГц; вернуть результат без аудиоданных."""
        validate_pcm16(pcm, sample_rate=sample_rate)
        if not self._lock.acquire(blocking=False):
            raise SpeechPipelineBusyError("предыдущая голосовая команда ещё обрабатывается")
        try:
            return self._process_locked(pcm)
        finally:
            self._lock.release()

    def _process_locked(self, pcm: bytes) -> PipelineResult:
        started = time.perf_counter()
        total = len(pcm)
        input_duration = pcm_duration_seconds(pcm)
        self._wake.reset()

        wake_detected = False
        wake_score: float | None = None
        wake_end_offset = 0
        for offset in range(0, total, WAKE_FRAME_BYTES):
            chunk = pcm[offset : offset + WAKE_FRAME_BYTES]
            actual_end = min(offset + WAKE_FRAME_BYTES, total)
            padded = (
                chunk
                if len(chunk) == WAKE_FRAME_BYTES
                else chunk + b"\x00" * (WAKE_FRAME_BYTES - len(chunk))
            )
            score = self._wake.process_frame(padded)
            if score >= self._wake_threshold:
                wake_detected = True
                wake_score = round(score, 6)
                wake_end_offset = actual_end
                break
        if not wake_detected:
            total_ms = _ms_since(started)
            return PipelineResult(
                status="no_wake",
                transcript=None,
                wake_score=None,
                wake_detected=False,
                speech_detected=False,
                input_duration_seconds=round(input_duration, 3),
                command_duration_seconds=0.0,
                latency_ms={
                    "wake_ms": total_ms,
                    "vad_ms": 0.0,
                    "stt_ms": 0.0,
                    "total_ms": total_ms,
                },
            )
        wake_ms = _ms_since(started)

        self._vad.reset()
        vad_started = time.perf_counter()
        speech_started = False
        speech_ms = 0.0
        silence_ms = 0.0
        captured = bytearray()
        preroll = bytearray()
        position = wake_end_offset
        elapsed_wait_ms = 0.0
        while position < total:
            chunk = pcm[position : position + VAD_FRAME_BYTES]
            chunk_end = min(position + VAD_FRAME_BYTES, total)
            frame_duration_ms = len(chunk) / _BYTES_PER_SAMPLE / TARGET_SAMPLE_RATE * 1000.0
            padded = (
                chunk
                if len(chunk) == VAD_FRAME_BYTES
                else chunk + b"\x00" * (VAD_FRAME_BYTES - len(chunk))
            )
            score = self._vad.score(padded)
            if not speech_started:
                elapsed_wait_ms += frame_duration_ms
                if score >= self._vad_threshold:
                    speech_started = True
                    speech_ms += frame_duration_ms
                    captured.extend(preroll)
                    captured.extend(chunk)
                    preroll.clear()
                else:
                    preroll.extend(chunk)
                    if self._preroll_bytes == 0:
                        preroll.clear()
                    elif len(preroll) > self._preroll_bytes:
                        del preroll[: len(preroll) - self._preroll_bytes]
            else:
                captured.extend(chunk)
                if score >= self._vad_threshold:
                    speech_ms += frame_duration_ms
                    silence_ms = 0.0
                else:
                    silence_ms += frame_duration_ms
            position = chunk_end
            if speech_started and len(captured) >= self._max_command_bytes:
                del captured[self._max_command_bytes :]
                break
            if speech_started and silence_ms >= self._pause_ms:
                break
            if not speech_started and elapsed_wait_ms >= self._max_command_ms:
                break
        vad_ms = round((time.perf_counter() - vad_started) * 1000.0, 2)

        if not speech_started or speech_ms < self._min_speech_ms:
            total_ms = _ms_since(started)
            return PipelineResult(
                status="no_speech",
                transcript=None,
                wake_score=wake_score,
                wake_detected=True,
                speech_detected=False,
                input_duration_seconds=round(input_duration, 3),
                command_duration_seconds=0.0,
                latency_ms={
                    "wake_ms": wake_ms,
                    "vad_ms": vad_ms,
                    "stt_ms": 0.0,
                    "total_ms": total_ms,
                },
            )

        if len(captured) > self._max_command_bytes:
            del captured[self._max_command_bytes :]
        command_audio = bytes(captured)
        command_duration = pcm_duration_seconds(command_audio)
        stt_started = time.perf_counter()
        raw_transcript = self._stt.transcribe(command_audio, TARGET_SAMPLE_RATE)
        stt_ms = round((time.perf_counter() - stt_started) * 1000.0, 2)
        transcript = " ".join(raw_transcript.split())
        total_ms = _ms_since(started)
        latency_ms = {
            "wake_ms": wake_ms,
            "vad_ms": vad_ms,
            "stt_ms": stt_ms,
            "total_ms": total_ms,
        }
        if not transcript:
            return PipelineResult(
                status="empty_transcript",
                transcript=None,
                wake_score=wake_score,
                wake_detected=True,
                speech_detected=True,
                input_duration_seconds=round(input_duration, 3),
                command_duration_seconds=round(command_duration, 3),
                latency_ms=latency_ms,
            )
        return PipelineResult(
            status="ok",
            transcript=transcript,
            wake_score=wake_score,
            wake_detected=True,
            speech_detected=True,
            input_duration_seconds=round(input_duration, 3),
            command_duration_seconds=round(command_duration, 3),
            latency_ms=latency_ms,
        )


def create_speech_pipeline(settings: Settings) -> SpeechPipeline:
    """Собрать боевой пайплайн из настроек (локальные ONNX-модели)."""
    from ai_house.stt import GigaAmOnnxRecognizer
    from ai_house.vad import SileroVad
    from ai_house.wake_word import OpenWakeWordDetector

    wake = OpenWakeWordDetector(
        mel_model_path=settings.speech_wake_mel_model_path,
        embedding_model_path=settings.speech_wake_embedding_model_path,
        wake_model_path=settings.speech_wake_model_path,
        threads=settings.speech_threads,
    )
    vad = SileroVad(model_path=settings.speech_vad_model_path, threads=settings.speech_threads)
    stt = GigaAmOnnxRecognizer(
        model_path=settings.speech_stt_model_path,
        model_name=settings.speech_stt_model_name,
        quantization=settings.speech_stt_quantization,
        threads=settings.speech_threads,
    )
    return SpeechPipeline(
        wake_word=wake,
        vad=vad,
        stt=stt,
        wake_threshold=settings.speech_wake_threshold,
        vad_threshold=settings.speech_vad_threshold,
        preroll_ms=settings.speech_vad_preroll_ms,
        pause_ms=settings.speech_vad_pause_ms,
        max_command_seconds=settings.speech_max_command_seconds,
        min_speech_ms=settings.speech_min_speech_ms,
    )
