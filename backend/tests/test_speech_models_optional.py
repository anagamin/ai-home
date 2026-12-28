"""Опциональный smoke-тест реальных ONNX-моделей (marker models).

Запускается только при TEST_SPEECH_MODELS_DIR, указывающем на каталог
`/models` с `wake/{nafanya,melspectrogram,embedding_model,silero_vad}.onnx`
и `stt/gigaam-v4-e2e-ctc-int8/{config.json,v4_ctc.int8.onnx,v4_ctc_e2e_vocab.txt}`.
В обычных прогонах (без моделей) тест пропускается.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import make_settings

from ai_house.speech_pipeline import create_speech_pipeline

pytestmark = pytest.mark.models


def test_real_speech_models_load() -> None:
    root = os.environ.get("TEST_SPEECH_MODELS_DIR", "")
    if not root:
        pytest.skip("TEST_SPEECH_MODELS_DIR не задан - реальные модели не проверяются")
    models = Path(root)
    required = [
        models / "wake" / "nafanya.onnx",
        models / "wake" / "melspectrogram.onnx",
        models / "wake" / "embedding_model.onnx",
        models / "wake" / "silero_vad.onnx",
        models / "stt" / "gigaam-v4-e2e-ctc-int8" / "config.json",
        models / "stt" / "gigaam-v4-e2e-ctc-int8" / "v4_ctc.int8.onnx",
        models / "stt" / "gigaam-v4-e2e-ctc-int8" / "v4_ctc_e2e_vocab.txt",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        pytest.skip("каталог моделей неполный - пропуск")
    settings = make_settings(
        speech_wake_model_path=str(models / "wake" / "nafanya.onnx"),
        speech_wake_mel_model_path=str(models / "wake" / "melspectrogram.onnx"),
        speech_wake_embedding_model_path=str(models / "wake" / "embedding_model.onnx"),
        speech_vad_model_path=str(models / "wake" / "silero_vad.onnx"),
        speech_stt_model_path=str(models / "stt" / "gigaam-v4-e2e-ctc-int8"),
    )
    pipeline = create_speech_pipeline(settings)
    pipeline.load()
