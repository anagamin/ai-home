"""Вспомогательные генераторы WAV для тестов голосового контура (без сети)."""

from __future__ import annotations

import io
import wave


def make_wav(
    duration_seconds: float = 0.1,
    *,
    sample_rate: int = 48000,
    channels: int = 1,
    bits_per_sample: int = 16,
) -> bytes:
    """Собирает валидный PCM WAV заданной длительности/параметров."""
    frames = max(1, int(round(sample_rate * duration_seconds)))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(bits_per_sample // 8)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00" * frames * channels * (bits_per_sample // 8))
    return buffer.getvalue()
