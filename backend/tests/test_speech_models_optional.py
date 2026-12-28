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
from speech_test_utils import make_pcm

from ai_house.speech_pipeline import create_speech_pipeline
from ai_house.stt import GigaAmOnnxRecognizer
from ai_house.vad import SileroVad
from ai_house.wake_word import WAKE_FRAME_BYTES, OpenWakeWordDetector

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

    # Реальный smoke inference каждого этапа (без требования к тексту/детекции).
    wake = OpenWakeWordDetector(
        mel_model_path=str(models / "wake" / "melspectrogram.onnx"),
        embedding_model_path=str(models / "wake" / "embedding_model.onnx"),
        wake_model_path=str(models / "wake" / "nafanya.onnx"),
        threads=1,
    )
    wake.load()
    wake.reset()
    wake_score = wake.process_frame(b"\x00" * WAKE_FRAME_BYTES)
    assert 0.0 <= wake_score <= 1.0

    vad = SileroVad(model_path=str(models / "wake" / "silero_vad.onnx"), threads=1)
    vad.load()
    vad.reset()
    vad_score = vad.score(b"\x00" * (512 * 2))
    assert 0.0 <= vad_score <= 1.0

    stt = GigaAmOnnxRecognizer(
        model_path=str(models / "stt" / "gigaam-v4-e2e-ctc-int8"),
        model_name="gigaam-v4-e2e-ctc",
        quantization="int8",
        threads=1,
    )
    stt.load()
    transcript = stt.transcribe(make_pcm(0.5))
    assert isinstance(transcript, str)
