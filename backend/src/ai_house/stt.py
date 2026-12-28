"""STT: контракт распознавания речи и GigaAM через onnx-asr (без torch).

Модель загружается только с локального каталога (`/models/stt/...`),
в рантайме не скачивается (совместимо с HF_HUB_OFFLINE=1). Поддерживаются
GigaAM v4/v3 CTC и E2E-CTC (INT8/FP16/FP32) — конкретная модель задаётся
именем каталога/квантизацией в конфигурации.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

TARGET_SAMPLE_RATE = 16000


class STTError(Exception):
    """Ошибка распознавания речи (без содержимого аудио и секретов)."""


class STTModelError(STTError):
    """Модель STT недоступна или не загружена."""


class STTInputError(STTError):
    """Некорректный PCM для STT."""


class STTTranscriptionError(STTError):
    """Сбой inference STT."""


class SpeechRecognizer(Protocol):
    """Распознаватель речи: PCM16 mono 16 кГц → текст."""

    def load(self) -> None: ...

    def check_available(self) -> None: ...

    def transcribe(self, pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> str: ...


@dataclass(frozen=True)
class _ModelLayout:
    stem: str
    vocab: str


_KNOWN_LAYOUTS: dict[str, _ModelLayout] = {
    "gigaam-v4-e2e-ctc": _ModelLayout("v4_ctc", "v4_ctc_e2e_vocab.txt"),
    "gigaam-v4-ctc": _ModelLayout("v4_ctc", "v4_ctc_vocab.txt"),
    "gigaam-v3-e2e-ctc": _ModelLayout("v3_e2e_ctc", "v3_e2e_ctc_vocab.txt"),
    "gigaam-v3-ctc": _ModelLayout("v3_ctc", "v3_vocab.txt"),
}


def _model_filename_stem(layout: _ModelLayout, quantization: str) -> str:
    if quantization:
        return f"{layout.stem}.{quantization}.onnx"
    return f"{layout.stem}.onnx"


class GigaAmOnnxRecognizer:
    """GigaAM E2E CTC INT8 ONNX через `onnx-asr` (локальный каталог модели)."""

    def __init__(
        self,
        *,
        model_path: str,
        model_name: str = "gigaam-v4-e2e-ctc",
        quantization: str = "int8",
        threads: int = 1,
    ) -> None:
        self._model_path = model_path
        self._model_name = model_name
        self._quantization = quantization
        self._threads = threads
        self._np: object | None = None
        self._model: object | None = None
        self._loaded = False

    @property
    def model_label(self) -> str:
        suffix = f":{self._quantization}" if self._quantization else ""
        return f"{self._model_name}{suffix}"

    def _expected_files(self) -> list[Path]:
        root = Path(self._model_path)
        files = [root / "config.json"]
        layout = _KNOWN_LAYOUTS.get(self._model_name)
        if layout is not None:
            files.append(root / _model_filename_stem(layout, self._quantization))
            files.append(root / layout.vocab)
        return files

    def check_available(self) -> None:
        root = Path(self._model_path)
        if not root.is_dir():
            raise STTModelError("каталог модели STT недоступен")
        layout = _KNOWN_LAYOUTS.get(self._model_name)
        if layout is not None:
            missing = [path.name for path in self._expected_files() if not path.is_file()]
            if missing:
                raise STTModelError("файлы модели STT недоступны: " + ", ".join(missing))
        elif not (root / "config.json").is_file():
            raise STTModelError("в каталоге модели STT нет config.json")

    def load(self) -> None:
        if self._loaded:
            return
        self.check_available()
        # Модель берётся только с локального пути; запрещаем сетевые загрузки HF.
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        try:
            import numpy as np
            import onnx_asr
            import onnxruntime as ort
        except ImportError as exc:  # pragma: no cover - проверяется в образе
            raise STTModelError("для STT не установлены onnxruntime/onnx-asr/numpy") from exc
        options = ort.SessionOptions()
        options.inter_op_num_threads = self._threads
        options.intra_op_num_threads = self._threads
        quantization = self._quantization or None
        try:
            self._model = onnx_asr.load_model(
                self._model_name,
                path=self._model_path,
                quantization=quantization,
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
        except Exception as exc:  # pragma: no cover - зависит от файлов модели
            raise STTModelError(f"не удалось загрузить модель STT ({type(exc).__name__})") from exc
        self._np = np
        self._loaded = True

    def transcribe(self, pcm: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> str:
        if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2 != 0:
            raise STTInputError("PCM16: пустые или нечётные данные")
        if sample_rate != TARGET_SAMPLE_RATE:
            raise STTInputError("STT принимает только PCM 16 кГц")
        if not self._loaded:
            self.load()
        assert self._np is not None  # noqa: S101 - гарантировано load()
        np = self._np
        waveform = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        model = self._model
        assert model is not None  # noqa: S101
        try:
            text = model.recognize(waveform, sample_rate=TARGET_SAMPLE_RATE)  # type: ignore[attr-defined]
        except Exception as exc:
            raise STTTranscriptionError(
                f"ошибка распознавания речи ({type(exc).__name__})"
            ) from exc
        if not isinstance(text, str):
            raise STTTranscriptionError("неожиданный ответ STT")
        return text.strip()
