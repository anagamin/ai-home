"""Тесты Speech-настроек Settings.from_env (безопасный дефолт и валидация)."""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from conftest import TEST_PASSWORD, TEST_SECRET

from ai_house.config import Settings, SettingsError

BASE_ENV: Mapping[str, str] = {
    "WEBCHAT_PASSWORD": TEST_PASSWORD,
    "WEBCHAT_SESSION_SECRET": TEST_SECRET,
}


def settings_from(extra: Mapping[str, str]) -> Settings:
    merged = dict(BASE_ENV)
    merged.update(extra)
    return Settings.from_env(merged)


def test_speech_defaults_disabled_and_local_paths() -> None:
    settings = settings_from({})
    assert settings.speech_enabled is False
    assert settings.speech_poll_seconds == 1.0
    assert settings.speech_threads == 1
    assert settings.speech_brain_mode == "deterministic"
    assert settings.speech_enqueue_voice is False
    assert settings.speech_max_attempts == 3
    assert settings.speech_retry_backoff_seconds == 5.0
    assert settings.speech_wake_model_name == "nafanya"
    assert settings.speech_wake_model_path == "/models/wake/nafanya.onnx"
    assert settings.speech_wake_mel_model_path == "/models/wake/melspectrogram.onnx"
    assert settings.speech_wake_embedding_model_path == "/models/wake/embedding_model.onnx"
    assert settings.speech_vad_model_path == "/models/wake/silero_vad.onnx"
    assert settings.speech_stt_model_name == "gigaam-v4-e2e-ctc"
    assert settings.speech_stt_model_path == "/models/stt/gigaam-v4-e2e-ctc-int8"
    assert settings.speech_stt_model_revision == "8dc5855a691fb7f77081a46bf74c33980647c137"
    assert settings.speech_stt_quantization == "int8"
    assert settings.speech_wake_threshold == 0.5
    assert settings.speech_vad_threshold == 0.5
    assert settings.speech_vad_preroll_ms == 300
    assert settings.speech_vad_pause_ms == 700
    assert settings.speech_min_speech_ms == 200
    assert settings.speech_max_command_seconds == 15.0
    assert settings.speech_max_audio_seconds == 30.0
    assert settings.speech_max_audio_bytes == 16 * 1024 * 1024
    assert settings.speech_inbox_dir == "/run/speech-worker/inbox"
    assert settings.speech_heartbeat_path == "/run/speech-worker/heartbeat"
    assert settings.speech_retention_days == 30


def test_speech_custom_values() -> None:
    settings = settings_from(
        {
            "SPEECH_ENABLED": "true",
            "SPEECH_POLL_SECONDS": "2.5",
            "SPEECH_THREADS": "2",
            "SPEECH_BRAIN_MODE": "normal",
            "SPEECH_ENQUEUE_VOICE": "true",
            "SPEECH_MAX_ATTEMPTS": "5",
            "SPEECH_RETRY_BACKOFF_SECONDS": "2.5",
            "SPEECH_WAKE_MODEL_NAME": "custom_wake",
            "SPEECH_WAKE_MODEL_PATH": "/models/wake/custom.onnx",
            "SPEECH_WAKE_MEL_MODEL_PATH": "/models/wake/mel.onnx",
            "SPEECH_WAKE_EMBEDDING_MODEL_PATH": "/models/wake/emb.onnx",
            "SPEECH_VAD_MODEL_PATH": "/models/wake/vad.onnx",
            "SPEECH_STT_MODEL_NAME": "gigaam-v3-e2e-ctc",
            "SPEECH_STT_MODEL_PATH": "/models/stt/v3-int8",
            "SPEECH_STT_MODEL_REVISION": "7f6d12bba540bd0b3bb1c198ad18d7e5b0f043c2",
            "SPEECH_STT_QUANTIZATION": "fp16",
            "SPEECH_WAKE_THRESHOLD": "0.65",
            "SPEECH_VAD_THRESHOLD": "0.4",
            "SPEECH_VAD_PREROLL_MS": "250",
            "SPEECH_VAD_PAUSE_MS": "800",
            "SPEECH_MIN_SPEECH_MS": "150",
            "SPEECH_MAX_COMMAND_SECONDS": "10",
            "SPEECH_MAX_AUDIO_SECONDS": "20",
            "SPEECH_MAX_AUDIO_BYTES": "5000000",
            "SPEECH_INBOX_DIR": "/data/inbox",
            "SPEECH_HEARTBEAT_PATH": "/data/heartbeat",
            "SPEECH_RETENTION_DAYS": "7",
        }
    )
    assert settings.speech_enabled is True
    assert settings.speech_poll_seconds == 2.5
    assert settings.speech_threads == 2
    assert settings.speech_brain_mode == "normal"
    assert settings.speech_enqueue_voice is True
    assert settings.speech_max_attempts == 5
    assert settings.speech_retry_backoff_seconds == 2.5
    assert settings.speech_wake_model_name == "custom_wake"
    assert settings.speech_stt_model_name == "gigaam-v3-e2e-ctc"
    assert settings.speech_stt_quantization == "fp16"
    assert settings.speech_wake_threshold == 0.65
    assert settings.speech_vad_preroll_ms == 250
    assert settings.speech_vad_pause_ms == 800
    assert settings.speech_max_command_seconds == 10.0
    assert settings.speech_inbox_dir == "/data/inbox"
    assert settings.speech_retention_days == 7


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SPEECH_ENABLED", "maybe"),
        ("SPEECH_THREADS", "0"),
        ("SPEECH_THREADS", "17"),
        ("SPEECH_POLL_SECONDS", "0"),
        ("SPEECH_BRAIN_MODE", "llm"),
        ("SPEECH_ENQUEUE_VOICE", "maybe"),
        ("SPEECH_MAX_ATTEMPTS", "0"),
        ("SPEECH_MAX_ATTEMPTS", "21"),
        ("SPEECH_RETRY_BACKOFF_SECONDS", "0"),
        ("SPEECH_RETRY_BACKOFF_SECONDS", "301"),
        ("SPEECH_WAKE_THRESHOLD", "1.5"),
        ("SPEECH_VAD_THRESHOLD", "-0.1"),
        ("SPEECH_VAD_PREROLL_MS", "0"),
        ("SPEECH_VAD_PAUSE_MS", "50"),
        ("SPEECH_MIN_SPEECH_MS", "0"),
        ("SPEECH_MAX_COMMAND_SECONDS", "61"),
        ("SPEECH_MAX_AUDIO_SECONDS", "0.5"),
        ("SPEECH_MAX_AUDIO_BYTES", "100"),
        ("SPEECH_RETENTION_DAYS", "0"),
        ("SPEECH_WAKE_MODEL_PATH", "relative/path.onnx"),
        ("SPEECH_WAKE_MODEL_PATH", "/models/with space.onnx"),
        ("SPEECH_STT_MODEL_PATH", "models/stt"),
        ("SPEECH_VAD_MODEL_PATH", "/models/vad\n.onnx"),
        ("SPEECH_INBOX_DIR", "/run/speech worker"),
        ("SPEECH_HEARTBEAT_PATH", "heartbeat"),
        ("SPEECH_WAKE_MODEL_NAME", "bad name!"),
        ("SPEECH_STT_MODEL_NAME", "bad/name"),
        ("SPEECH_STT_MODEL_REVISION", "bad revision!"),
        ("SPEECH_STT_QUANTIZATION", "INT8!"),
    ],
)
def test_speech_invalid_values(name: str, value: str) -> None:
    with pytest.raises(SettingsError, match=name):
        settings_from({name: value})


def test_speech_wake_model_can_be_gigaam_v4_plus_v3_revision() -> None:
    settings = settings_from({"SPEECH_STT_MODEL_REVISION": "7f6d12bb"})
    assert settings.speech_stt_model_revision == "7f6d12bb"
