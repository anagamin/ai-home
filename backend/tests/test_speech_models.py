"""Тесты контрактов и проверок доступности speech-моделей (без весов)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_house.stt import GigaAmOnnxRecognizer, STTInputError, STTModelError
from ai_house.vad import SileroVad, VadInputError, VadModelError
from ai_house.wake_word import (
    WAKE_FRAME_BYTES,
    OpenWakeWordDetector,
    WakeWordInputError,
    WakeWordModelError,
)


def _wake(tmp_path: Path) -> OpenWakeWordDetector:
    return OpenWakeWordDetector(
        mel_model_path=str(tmp_path / "mel.onnx"),
        embedding_model_path=str(tmp_path / "emb.onnx"),
        wake_model_path=str(tmp_path / "wake.onnx"),
        threads=1,
    )


def test_wake_word_check_available_reports_missing_models(tmp_path: Path) -> None:
    detector = _wake(tmp_path)
    with pytest.raises(WakeWordModelError, match="melspectrogram"):
        detector.check_available()
    for name in ("mel.onnx", "emb.onnx", "wake.onnx"):
        (tmp_path / name).write_bytes(b"dummy")
    detector.check_available()
    with pytest.raises(WakeWordInputError):
        detector.process_frame(b"too-short")
    with pytest.raises(WakeWordModelError):
        detector.load()


def test_wake_word_process_frame_validates_length_before_load(tmp_path: Path) -> None:
    detector = _wake(tmp_path)
    with pytest.raises(WakeWordInputError):
        detector.process_frame(b"\x00" * (WAKE_FRAME_BYTES - 2))
    detector.reset()


def test_vad_check_available_and_input_validation(tmp_path: Path) -> None:
    vad = SileroVad(model_path=str(tmp_path / "vad.onnx"), threads=1)
    with pytest.raises(VadModelError):
        vad.check_available()
    with pytest.raises(VadInputError):
        vad.score(b"short")
    (tmp_path / "vad.onnx").write_bytes(b"dummy")
    vad.check_available()
    vad.reset()
    with pytest.raises(VadModelError):
        vad.load()


def test_stt_check_available_and_input_validation(tmp_path: Path) -> None:
    model_dir = tmp_path / "stt"
    recognizer = GigaAmOnnxRecognizer(model_path=str(model_dir), model_name="gigaam-v4-e2e-ctc")
    assert recognizer.model_label == "gigaam-v4-e2e-ctc:int8"
    with pytest.raises(STTModelError, match="каталог"):
        recognizer.check_available()
    model_dir.mkdir()
    with pytest.raises(STTModelError, match="config.json"):
        recognizer.check_available()
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "v4_ctc.int8.onnx").write_bytes(b"dummy")
    with pytest.raises(STTModelError, match="v4_ctc_e2e_vocab.txt"):
        recognizer.check_available()
    (model_dir / "v4_ctc_e2e_vocab.txt").write_text("a\nb\n", encoding="utf-8")
    recognizer.check_available()
    with pytest.raises(STTInputError):
        recognizer.transcribe(b"")
    with pytest.raises(STTInputError):
        recognizer.transcribe(b"\x00\x01\x02")
    with pytest.raises(STTInputError):
        recognizer.transcribe(b"\x00\x00" * 10, sample_rate=8000)
    with pytest.raises(STTModelError):
        recognizer.load()


def test_stt_v3_fallback_layout(tmp_path: Path) -> None:
    model_dir = tmp_path / "v3"
    model_dir.mkdir()
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "v3_e2e_ctc.int8.onnx").write_bytes(b"dummy")
    (model_dir / "v3_e2e_ctc_vocab.txt").write_text("a\n", encoding="utf-8")
    recognizer = GigaAmOnnxRecognizer(
        model_path=str(model_dir),
        model_name="gigaam-v3-e2e-ctc",
        quantization="int8",
    )
    recognizer.check_available()
