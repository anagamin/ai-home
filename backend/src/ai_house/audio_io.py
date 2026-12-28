"""Аудио для голосового ввода: WAV PCM16 mono, ресемплинг и лимиты.

Внутренний формат голосового контура — PCM16 mono 16 кГц (little-endian).
Модуль использует только stdlib для базовых операций; качественный ресемплинг
выполняется через `soxr`, если пакет установлен (в образе speech-worker он
закреплён), иначе используется простой линейный fallback (тесты/разработка).
"""

from __future__ import annotations

import io
import sys
import wave
from array import array
from dataclasses import dataclass

TARGET_SAMPLE_RATE = 16000
TARGET_CHANNELS = 1
TARGET_SAMPLE_WIDTH_BYTES = 2  # PCM16
MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 96000


class SpeechAudioError(Exception):
    """Ошибка аудиовхода (сообщение без содержимого аудио и секретов)."""


class InvalidAudioError(SpeechAudioError):
    """Данные не являются корректным WAV PCM16 mono или вне допустимого формата."""


class AudioTooLargeError(InvalidAudioError):
    """WAV превышает допустимый размер."""


class AudioTooLongError(InvalidAudioError):
    """Аудио превышает допустимую длительность."""


@dataclass(frozen=True)
class DecodedAudio:
    """Проверенное аудио, приведённое к PCM16 mono 16 кГц."""

    pcm: bytes
    duration_seconds: float
    original_sample_rate: int
    original_channels: int = 1
    bits_per_sample: int = 16


def pcm_duration_seconds(pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> float:
    """Длительность PCM16 mono в секундах."""
    if sample_rate <= 0:
        raise ValueError("sample_rate должен быть положительным")
    return len(pcm) / (TARGET_SAMPLE_WIDTH_BYTES * sample_rate)


def validate_pcm16(pcm: bytes, *, sample_rate: int = TARGET_SAMPLE_RATE) -> None:
    """Проверяет, что PCM пригоден для голосового пайплайна."""
    if not isinstance(pcm, bytes):
        raise InvalidAudioError("PCM должен быть bytes")
    if not pcm or len(pcm) % TARGET_SAMPLE_WIDTH_BYTES != 0:
        raise InvalidAudioError("PCM16: пустые или нечётные данные")
    if sample_rate != TARGET_SAMPLE_RATE:
        raise InvalidAudioError("PCM для голосового пайплайна должен быть 16 кГц")


def resample_pcm16(pcm: bytes, from_rate: int, to_rate: int) -> bytes:
    """Ресемплинг PCM16 mono. В образе используется soxr, в тестах — линейный fallback."""
    if from_rate == to_rate:
        return pcm
    if not pcm:
        return b""
    if len(pcm) % TARGET_SAMPLE_WIDTH_BYTES != 0:
        raise InvalidAudioError("PCM16: нечётное число байт")
    try:
        import numpy as np
        import soxr
    except ImportError:
        return _resample_linear(pcm, from_rate, to_rate)

    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    resampled = soxr.resample(samples, from_rate, to_rate)
    result = np.clip(np.round(resampled * 32768.0), -32768, 32767).astype("<i2")
    return result.tobytes()


def _resample_linear(pcm: bytes, from_rate: int, to_rate: int) -> bytes:
    """Линейная интерполяция PCM16 — fallback без numpy/soxr (только для dev/тестов)."""
    source = array("h")
    source.frombytes(pcm)
    if sys.byteorder != "little":
        source.byteswap()
    in_count = len(source)
    if in_count == 0:
        return b""
    out_count = max(1, round(in_count * to_rate / from_rate))
    ratio = from_rate / to_rate
    output = array("h")
    last = in_count - 1
    for index in range(out_count):
        position = index * ratio
        left = int(position)
        if left >= last:
            output.append(source[last])
            continue
        fraction = position - left
        value = source[left] + (source[left + 1] - source[left]) * fraction
        output.append(max(-32768, min(32767, round(value))))
    if sys.byteorder != "little":
        output.byteswap()
    return output.tobytes()


def decode_wav(
    data: bytes,
    *,
    max_bytes: int,
    max_duration_seconds: float,
    target_rate: int = TARGET_SAMPLE_RATE,
) -> DecodedAudio:
    """Проверяет WAV PCM16 mono и приводит его к PCM16 mono 16 кГц.

    Лимиты проверяются до ресемплинга: размер файла и длительность исходника.
    """
    if not isinstance(data, bytes):
        raise InvalidAudioError("WAV должен быть bytes")
    if max_bytes <= 0 or max_duration_seconds <= 0:
        raise ValueError("лимиты аудио должны быть положительными")
    if len(data) > max_bytes:
        raise AudioTooLargeError("WAV превышает допустимый размер")
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise InvalidAudioError("файл не является WAV (RIFF/WAVE)")

    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
            sample_rate = wav.getframerate()
            compression = wav.getcomptype()
            frames = wav.getnframes()
            if compression != "NONE":
                raise InvalidAudioError("WAV должен быть без сжатия (PCM)")
            if channels != TARGET_CHANNELS:
                raise InvalidAudioError("WAV должен быть mono")
            if sample_width != TARGET_SAMPLE_WIDTH_BYTES:
                raise InvalidAudioError("WAV должен быть PCM16")
            if not MIN_SAMPLE_RATE <= sample_rate <= MAX_SAMPLE_RATE:
                raise InvalidAudioError("частота дискретизации WAV вне допустимого диапазона")
            if frames <= 0:
                raise InvalidAudioError("пустой WAV")
            duration = frames / sample_rate
            if duration > max_duration_seconds:
                raise AudioTooLongError("длительность аудио превышает допустимую")
            raw = wav.readframes(frames)
    except (wave.Error, EOFError, ValueError, OSError) as exc:
        if isinstance(exc, SpeechAudioError):
            raise
        raise InvalidAudioError("некорректный WAV-файл") from exc

    if len(raw) != frames * TARGET_SAMPLE_WIDTH_BYTES:
        raise InvalidAudioError("усечённые данные WAV")
    pcm = raw if sample_rate == target_rate else resample_pcm16(raw, sample_rate, target_rate)
    if not pcm:
        raise InvalidAudioError("пустой WAV")
    return DecodedAudio(
        pcm=pcm,
        duration_seconds=duration,
        original_sample_rate=sample_rate,
        original_channels=channels,
        bits_per_sample=16,
    )


def encode_wav(pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    """PCM16 mono → WAV-байты."""
    if not isinstance(pcm, bytes) or not pcm or len(pcm) % TARGET_SAMPLE_WIDTH_BYTES != 0:
        raise InvalidAudioError("PCM16: пустые или нечётные данные")
    if not MIN_SAMPLE_RATE <= sample_rate <= MAX_SAMPLE_RATE:
        raise InvalidAudioError("частота дискретизации вне допустимого диапазона")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(TARGET_CHANNELS)
        wav.setsampwidth(TARGET_SAMPLE_WIDTH_BYTES)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


def silence_pcm(seconds: float, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    """Сгенерировать тишину PCM16 mono."""
    if seconds < 0:
        raise ValueError("seconds не может быть отрицательным")
    if sample_rate <= 0:
        raise ValueError("sample_rate должен быть положительным")
    samples = int(round(seconds * sample_rate))
    return b"\x00\x00" * samples


def write_wav(path: str, pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> None:
    """Записать PCM16 mono в WAV-файл."""
    with open(path, "wb") as stream:
        stream.write(encode_wav(pcm, sample_rate))
