"""Тесты audio_io: WAV PCM16 mono, ресемплинг, лимиты и ошибки формата."""

from __future__ import annotations

import importlib.util

import pytest
from speech_test_utils import make_pcm, make_wav

import ai_house.audio_io as audio_io
from ai_house.audio_io import (
    TARGET_SAMPLE_RATE,
    AudioTooLargeError,
    AudioTooLongError,
    InvalidAudioError,
    ResamplingUnavailableError,
    decode_wav,
    encode_wav,
    pcm_duration_seconds,
    resample_pcm16,
    silence_pcm,
    validate_pcm16,
    write_wav,
)


def test_encode_decode_roundtrip_16k() -> None:
    pcm = make_pcm(0.5, fill_byte=0x10)
    wav = encode_wav(pcm)
    decoded = decode_wav(wav, max_bytes=1_000_000, max_duration_seconds=10.0)
    assert decoded.pcm == pcm
    assert decoded.original_sample_rate == TARGET_SAMPLE_RATE
    assert decoded.original_channels == 1
    assert decoded.bits_per_sample == 16
    assert decoded.duration_seconds == pytest.approx(0.5)


def test_decode_resamples_48k_to_16k_with_soxr_or_fails_explicitly() -> None:
    pcm48 = make_pcm(1.0, sample_rate=48000)
    wav = make_wav(pcm48, sample_rate=48000)
    has_soxr = (
        importlib.util.find_spec("soxr") is not None
        and importlib.util.find_spec("numpy") is not None
    )
    if not has_soxr:
        with pytest.raises(ResamplingUnavailableError):
            decode_wav(wav, max_bytes=1_000_000, max_duration_seconds=10.0)
        return
    decoded = decode_wav(wav, max_bytes=1_000_000, max_duration_seconds=10.0)
    assert decoded.original_sample_rate == 48000
    assert decoded.sample_rate == 16000
    assert len(decoded.pcm) == 16000 * 2
    assert pcm_duration_seconds(decoded.pcm) == pytest.approx(1.0)


def test_decode_without_target_rate_preserves_48k() -> None:
    pcm48 = make_pcm(0.5, sample_rate=48000)
    wav = make_wav(pcm48, sample_rate=48000)
    decoded = decode_wav(wav, max_bytes=1_000_000, max_duration_seconds=10.0, target_rate=None)
    assert decoded.pcm == pcm48
    assert decoded.sample_rate == 48000
    assert decoded.original_sample_rate == 48000
    assert decoded.duration_seconds == pytest.approx(0.5)


def test_resample_without_soxr_raises_explicit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> tuple[object, object]:
        raise ResamplingUnavailableError("нет soxr")

    monkeypatch.setattr(audio_io, "_load_soxr", unavailable)
    with pytest.raises(ResamplingUnavailableError):
        resample_pcm16(make_pcm(0.1, sample_rate=48000), 48000, 16000)


def test_resample_is_noop_for_same_rate_and_empty() -> None:
    pcm = make_pcm(0.1)
    assert resample_pcm16(pcm, 16000, 16000) == pcm
    assert resample_pcm16(b"", 48000, 16000) == b""


def test_decode_rejects_invalid_wav_headers() -> None:
    with pytest.raises(InvalidAudioError):
        decode_wav(b"not-a-wav", max_bytes=100, max_duration_seconds=10)
    with pytest.raises(InvalidAudioError):
        decode_wav(b"RIFF\x00\x00\x00\x00WAVE", max_bytes=100, max_duration_seconds=10)


def test_decode_rejects_stereo_float_8bit_and_bad_rate() -> None:
    pcm = make_pcm(0.2)
    stereo = make_wav(pcm * 2, channels=2)
    with pytest.raises(InvalidAudioError, match="mono"):
        decode_wav(stereo, max_bytes=1_000_000, max_duration_seconds=10)
    eight_bit = make_wav(b"\x80" * 1600, sample_width=1)
    with pytest.raises(InvalidAudioError, match="PCM16"):
        decode_wav(eight_bit, max_bytes=1_000_000, max_duration_seconds=10)
    low_rate = make_wav(silence_pcm(0.1, sample_rate=4000), sample_rate=4000)
    with pytest.raises(InvalidAudioError, match="частот"):
        decode_wav(low_rate, max_bytes=1_000_000, max_duration_seconds=10)
    # Неподдерживаемый формат аудио (mu-law, format tag=7) в fmt-чанке.
    compressed = bytearray(encode_wav(pcm))
    compressed[20:22] = (7).to_bytes(2, "little")
    with pytest.raises(InvalidAudioError):
        decode_wav(bytes(compressed), max_bytes=1_000_000, max_duration_seconds=10)


def test_decode_limits_size_and_duration() -> None:
    wav = encode_wav(make_pcm(1.0))
    with pytest.raises(AudioTooLargeError):
        decode_wav(wav, max_bytes=len(wav) - 1, max_duration_seconds=10)
    with pytest.raises(AudioTooLongError):
        decode_wav(wav, max_bytes=len(wav), max_duration_seconds=0.5)


def test_decode_rejects_empty_and_truncated_data() -> None:
    with pytest.raises(InvalidAudioError):
        decode_wav(make_wav(b""), max_bytes=1_000_000, max_duration_seconds=10)
    wav = encode_wav(make_pcm(0.5))
    with pytest.raises(InvalidAudioError):
        decode_wav(wav[:-100], max_bytes=1_000_000, max_duration_seconds=10)


def test_validate_pcm16() -> None:
    validate_pcm16(make_pcm(0.1))
    with pytest.raises(InvalidAudioError):
        validate_pcm16(b"")
    with pytest.raises(InvalidAudioError):
        validate_pcm16(b"\x00\x01\x02")
    with pytest.raises(InvalidAudioError):
        validate_pcm16(make_pcm(0.1), sample_rate=8000)


def test_write_wav_and_silence(tmp_path) -> None:
    pcm = silence_pcm(0.25) + make_pcm(0.25, fill_byte=1)
    path = tmp_path / "clip.wav"
    write_wav(str(path), pcm, 16000)
    decoded = decode_wav(path.read_bytes(), max_bytes=1_000_000, max_duration_seconds=10)
    assert decoded.pcm == pcm
