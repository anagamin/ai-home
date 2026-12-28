"""Общие тестовые помощники для голосового ввода (без реальных моделей)."""

from __future__ import annotations

import io
import wave
from collections.abc import Callable, Sequence

from ai_house.audio_io import TARGET_SAMPLE_RATE
from ai_house.vad import VAD_FRAME_BYTES
from ai_house.wake_word import WAKE_FRAME_BYTES


def make_pcm(
    seconds: float,
    *,
    sample_rate: int = TARGET_SAMPLE_RATE,
    fill_byte: int | None = None,
) -> bytes:
    samples = int(round(seconds * sample_rate))
    if fill_byte is None:
        return b"\x00\x00" * samples
    return bytes([fill_byte, 0]) * samples


def make_wav(
    pcm: bytes,
    *,
    sample_rate: int = TARGET_SAMPLE_RATE,
    channels: int = 1,
    sample_width: int = 2,
) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(sample_width)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


class FakeWakeWord:
    """Фейковый детектор wake word: score на выбранном по счёту кадре (1-based)."""

    def __init__(self, *, trigger_on: int | None = 2, trigger_score: float = 0.9) -> None:
        self.trigger_on = trigger_on
        self.trigger_score = trigger_score
        self.calls = 0
        self.frames: list[bytes] = []
        self.loaded = False
        self.load_calls = 0
        self.reset_calls = 0

    def load(self) -> None:
        self.loaded = True
        self.load_calls += 1

    def check_available(self) -> None:
        return None

    def reset(self) -> None:
        self.reset_calls += 1
        self.calls = 0
        self.frames.clear()

    def process_frame(self, frame: bytes) -> float:
        assert len(frame) == WAKE_FRAME_BYTES
        self.calls += 1
        self.frames.append(frame)
        if self.trigger_on is not None and self.calls == self.trigger_on:
            return self.trigger_score
        return 0.0


class FakeVad:
    """Фейковый VAD: последовательность score по кадрам (32 мс), затем default."""

    def __init__(self, scores: Sequence[float] | None = None, *, default: float = 0.0) -> None:
        self.scores = list(scores or [])
        self.default = default
        self.calls = 0
        self.frames: list[bytes] = []
        self.loaded = False
        self.reset_calls = 0

    def load(self) -> None:
        self.loaded = True

    def check_available(self) -> None:
        return None

    def reset(self) -> None:
        self.reset_calls += 1
        self.calls = 0
        self.frames.clear()

    def score(self, frame: bytes) -> float:
        assert len(frame) == VAD_FRAME_BYTES
        value = self.scores[self.calls] if self.calls < len(self.scores) else self.default
        self.calls += 1
        self.frames.append(frame)
        return value


class FakeStt:
    """Фейковый STT: возвращает заданный текст или бросает ошибку."""

    def __init__(
        self,
        text: str = "проверь слежение за домом",
        *,
        error: Exception | None = None,
        on_transcribe: Callable[[bytes], None] | None = None,
    ) -> None:
        self.text = text
        self.error = error
        self.on_transcribe = on_transcribe
        self.calls: list[bytes] = []
        self.loaded = False

    def load(self) -> None:
        self.loaded = True

    def check_available(self) -> None:
        return None

    def transcribe(self, pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> str:
        assert sample_rate == TARGET_SAMPLE_RATE
        self.calls.append(pcm)
        if self.on_transcribe is not None:
            self.on_transcribe(pcm)
        if self.error is not None:
            raise self.error
        return self.text
