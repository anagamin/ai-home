"""Голосовой пайплайн: PCM → wake word → VAD (pre-roll/пауза/лимит) → STT.

Чистая синхронная логика без БД/сети/LLM. Обрабатывается максимум одна
команда одновременно: повторный вход во время inference получает
`SpeechPipelineBusyError`. Аудио в результат не попадает — только статус,
текст, длительности и latency по этапам.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Literal

from ai_house.audio_io import (
    TARGET_SAMPLE_RATE,
    InvalidAudioError,
    pcm_duration_seconds,
    validate_pcm16,
)
from ai_house.config import Settings
from ai_house.stt import SpeechRecognizer
from ai_house.vad import VAD_FRAME_BYTES, VadDetector
from ai_house.wake_word import WAKE_FRAME_BYTES, WakeWordDetector

SpeechStatus = Literal["ok", "no_wake", "no_speech", "empty_transcript"]
_BYTES_PER_SAMPLE = 2
# Окно wake-поиска openWakeWord (~16 кадров по 80 мс): время обработки
# ограничиваем этим окном, чтобы не копить фон долгой тишины в wake_ms.
_WAKE_METRIC_WINDOW_FRAMES = 16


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


@dataclass(frozen=True)
class CapturedSpeech:
    """Захваченная потоковым сегментером команда (PCM16 16 кГц mono в RAM)."""

    pcm: bytes
    wake_score: float
    wake_ms: float
    vad_ms: float
    input_duration_seconds: float
    command_duration_seconds: float


def _validate_detector_config(
    *,
    wake_threshold: float,
    vad_threshold: float,
    preroll_ms: int,
    pause_ms: int,
    min_speech_ms: int,
    max_command_seconds: float,
) -> None:
    if not 0.0 <= wake_threshold <= 1.0:
        raise ValueError("wake_threshold должен быть в диапазоне 0..1")
    if not 0.0 <= vad_threshold <= 1.0:
        raise ValueError("vad_threshold должен быть в диапазоне 0..1")
    if preroll_ms < 0 or pause_ms < 0 or min_speech_ms < 0:
        raise ValueError("длительности VAD не могут быть отрицательными")
    if max_command_seconds <= 0:
        raise ValueError("max_command_seconds должен быть положительным")


def _transcribe_pcm(stt: SpeechRecognizer, pcm: bytes) -> tuple[str, float]:
    """Вызвать STT для уже захваченного PCM и нормализовать пробелы в тексте."""
    started = time.perf_counter()
    raw_transcript = stt.transcribe(pcm, TARGET_SAMPLE_RATE)
    stt_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return " ".join(raw_transcript.split()), stt_ms


def _transcribe_captured_result(stt: SpeechRecognizer, captured: CapturedSpeech) -> PipelineResult:
    """Результат STT для захваченной команды (ok/empty_transcript)."""
    if not isinstance(captured, CapturedSpeech) or not captured.pcm:
        raise InvalidAudioError("нет захваченного PCM для STT")
    transcript, stt_ms = _transcribe_pcm(stt, captured.pcm)
    latency_ms = {
        "wake_ms": captured.wake_ms,
        "vad_ms": captured.vad_ms,
        "stt_ms": stt_ms,
        "total_ms": round(captured.wake_ms + captured.vad_ms + stt_ms, 2),
    }
    if not transcript:
        return PipelineResult(
            status="empty_transcript",
            transcript=None,
            wake_score=captured.wake_score,
            wake_detected=True,
            speech_detected=True,
            input_duration_seconds=captured.input_duration_seconds,
            command_duration_seconds=captured.command_duration_seconds,
            latency_ms=latency_ms,
        )
    return PipelineResult(
        status="ok",
        transcript=transcript,
        wake_score=captured.wake_score,
        wake_detected=True,
        speech_detected=True,
        input_duration_seconds=captured.input_duration_seconds,
        command_duration_seconds=captured.command_duration_seconds,
        latency_ms=latency_ms,
    )


class StreamingSpeechSegmenter:
    """Потоковый wake word → VAD с тем же состоянием/порогами, что batch-путь.

    На вход подаются произвольные куски PCM16 mono 16 кГц (обычно кадры 80 мс);
    состояние детекторов сохраняется между вызовами `feed()`. При обнаружении
    wake word и захвате команды `feed()` возвращает `CapturedSpeech` (транскрипция —
    через `transcribe_captured()`) либо готовый `PipelineResult` со статусом
    `no_speech`; без wake word возвращает `None`. Аудио не покидает RAM.
    """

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
        _validate_detector_config(
            wake_threshold=wake_threshold,
            vad_threshold=vad_threshold,
            preroll_ms=preroll_ms,
            pause_ms=pause_ms,
            min_speech_ms=min_speech_ms,
            max_command_seconds=max_command_seconds,
        )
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
        self._pending = bytearray()
        self._listening = True
        self._wake_score: float | None = None
        self._wake_ms = 0.0
        self._wake_frame_ms: deque[float] = deque(maxlen=_WAKE_METRIC_WINDOW_FRAMES)
        self._vad_ms = 0.0
        self._window_bytes = 0
        self._speech_started = False
        self._speech_ms = 0.0
        self._silence_ms = 0.0
        self._elapsed_wait_ms = 0.0
        self._captured = bytearray()
        self._preroll = bytearray()
        self.reset()

    def reset(self) -> None:
        """Сбросить состояние wake/VAD и буферы (новый поток/переподключение)."""
        self._pending.clear()
        self._wake.reset()
        self._vad.reset()
        self._listening = True
        self._wake_score = None
        self._wake_ms = 0.0
        self._wake_frame_ms.clear()
        self._vad_ms = 0.0
        self._window_bytes = 0
        self._speech_started = False
        self._speech_ms = 0.0
        self._silence_ms = 0.0
        self._elapsed_wait_ms = 0.0
        self._captured.clear()
        self._preroll.clear()

    def feed(self, chunk: bytes) -> CapturedSpeech | PipelineResult | None:
        """Подать очередной кусок PCM; вернуть событие завершения или None."""
        if not isinstance(chunk, bytes) or len(chunk) % _BYTES_PER_SAMPLE != 0:
            raise InvalidAudioError("PCM16: пустые или нечётные данные")
        if not chunk:
            return None
        self._pending.extend(chunk)
        if self._listening:
            self._feed_wake()
            if self._listening:
                return None
        return self._feed_vad()

    def _feed_wake(self) -> None:
        while len(self._pending) >= WAKE_FRAME_BYTES:
            frame = bytes(self._pending[:WAKE_FRAME_BYTES])
            del self._pending[:WAKE_FRAME_BYTES]
            started = time.perf_counter()
            score = self._wake.process_frame(frame)
            frame_ms = (time.perf_counter() - started) * 1000.0
            self._wake_frame_ms.append(frame_ms)
            if score < self._wake_threshold:
                continue
            self._wake_score = round(score, 6)
            # Время wake — только последнее окно поиска (не вся тишина с reset()).
            self._wake_ms = sum(self._wake_frame_ms)
            self._listening = False
            self._vad.reset()
            self._window_bytes = 0
            self._speech_started = False
            self._speech_ms = 0.0
            self._silence_ms = 0.0
            self._elapsed_wait_ms = 0.0
            self._captured.clear()
            self._preroll.clear()
            self._vad_ms = 0.0
            break

    def _feed_vad(self) -> CapturedSpeech | PipelineResult | None:
        while len(self._pending) >= VAD_FRAME_BYTES:
            frame = bytes(self._pending[:VAD_FRAME_BYTES])
            del self._pending[:VAD_FRAME_BYTES]
            self._window_bytes += len(frame)
            started = time.perf_counter()
            score = self._vad.score(frame)
            self._vad_ms += (time.perf_counter() - started) * 1000.0
            frame_duration_ms = len(frame) / _BYTES_PER_SAMPLE / TARGET_SAMPLE_RATE * 1000.0
            if not self._speech_started:
                self._elapsed_wait_ms += frame_duration_ms
                if score >= self._vad_threshold:
                    self._speech_started = True
                    self._speech_ms += frame_duration_ms
                    self._captured.extend(self._preroll)
                    self._captured.extend(frame)
                    self._preroll.clear()
                else:
                    self._preroll.extend(frame)
                    if self._preroll_bytes == 0:
                        self._preroll.clear()
                    elif len(self._preroll) > self._preroll_bytes:
                        del self._preroll[: len(self._preroll) - self._preroll_bytes]
            else:
                self._captured.extend(frame)
                if score >= self._vad_threshold:
                    self._speech_ms += frame_duration_ms
                    self._silence_ms = 0.0
                else:
                    self._silence_ms += frame_duration_ms
            if self._speech_started and len(self._captured) >= self._max_command_bytes:
                del self._captured[self._max_command_bytes :]
                return self._finish_capture()
            if self._speech_started and self._silence_ms >= self._pause_ms:
                return self._finish_capture()
            if not self._speech_started and self._elapsed_wait_ms >= self._max_command_ms:
                return self._finish_capture()
        return None

    def _finish_capture(self) -> CapturedSpeech | PipelineResult:
        wake_score = self._wake_score if self._wake_score is not None else 0.0
        wake_ms = round(self._wake_ms, 2)
        vad_ms = round(self._vad_ms, 2)
        if self._speech_started and self._speech_ms >= self._min_speech_ms:
            command_audio = bytes(self._captured[: self._max_command_bytes])
            command_duration = round(pcm_duration_seconds(command_audio), 3)
            # Окно команды после wake (включая preroll), а не вся тишина прослушивания.
            input_duration = command_duration
            outcome: CapturedSpeech | PipelineResult = CapturedSpeech(
                pcm=command_audio,
                wake_score=wake_score,
                wake_ms=wake_ms,
                vad_ms=vad_ms,
                input_duration_seconds=input_duration,
                command_duration_seconds=command_duration,
            )
        else:
            window_bytes = min(self._window_bytes, self._max_command_bytes)
            input_duration = round(window_bytes / (_BYTES_PER_SAMPLE * TARGET_SAMPLE_RATE), 3)
            outcome = PipelineResult(
                status="no_speech",
                transcript=None,
                wake_score=wake_score,
                wake_detected=True,
                speech_detected=False,
                input_duration_seconds=input_duration,
                command_duration_seconds=0.0,
                latency_ms={
                    "wake_ms": wake_ms,
                    "vad_ms": vad_ms,
                    "stt_ms": 0.0,
                    "total_ms": round(wake_ms + vad_ms, 2),
                },
            )
        self.reset()
        return outcome

    def transcribe_captured(self, captured: CapturedSpeech) -> PipelineResult:
        """Транскрибировать уже захваченную команду, переиспользуя STT пайплайна."""
        return _transcribe_captured_result(self._stt, captured)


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
        _validate_detector_config(
            wake_threshold=wake_threshold,
            vad_threshold=vad_threshold,
            preroll_ms=preroll_ms,
            pause_ms=pause_ms,
            min_speech_ms=min_speech_ms,
            max_command_seconds=max_command_seconds,
        )
        self._wake = wake_word
        self._vad = vad
        self._stt = stt
        self._wake_threshold = wake_threshold
        self._vad_threshold = vad_threshold
        self._preroll_ms = preroll_ms
        self._pause_ms_config = pause_ms
        self._preroll_bytes = int(preroll_ms * TARGET_SAMPLE_RATE / 1000) * _BYTES_PER_SAMPLE
        self._pause_ms = float(pause_ms)
        self._max_command_seconds = max_command_seconds
        self._max_command_bytes = int(max_command_seconds * TARGET_SAMPLE_RATE) * _BYTES_PER_SAMPLE
        self._max_command_ms = max_command_seconds * 1000.0
        self._min_speech_ms_config = min_speech_ms
        self._min_speech_ms = float(min_speech_ms)
        self._lock = threading.Lock()

    def create_segmenter(self) -> StreamingSpeechSegmenter:
        """Потоковый сегментер с теми же детекторами/порогами (для микрофона)."""
        return StreamingSpeechSegmenter(
            wake_word=self._wake,
            vad=self._vad,
            stt=self._stt,
            wake_threshold=self._wake_threshold,
            vad_threshold=self._vad_threshold,
            preroll_ms=self._preroll_ms,
            pause_ms=self._pause_ms_config,
            max_command_seconds=self._max_command_seconds,
            min_speech_ms=self._min_speech_ms_config,
        )

    def transcribe_captured(self, captured: CapturedSpeech) -> PipelineResult:
        """Транскрибировать уже захваченную команду (без параллельного inference)."""
        if not self._lock.acquire(blocking=False):
            raise SpeechPipelineBusyError("предыдущая голосовая команда ещё обрабатывается")
        try:
            return _transcribe_captured_result(self._stt, captured)
        finally:
            self._lock.release()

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
        transcript, stt_ms = _transcribe_pcm(self._stt, command_audio)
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
