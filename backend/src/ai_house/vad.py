"""VAD: контракт детектора речи и Silero VAD ONNX (без torch).

Модель `silero_vad.onnx` монтируется локально с `/models:ro`; на кадре 512
сэмплов (32 мс при 16 кГц) возвращается вероятность речи [0, 1].
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

VAD_FRAME_SAMPLES = 512  # 32 мс при 16 кГц
VAD_FRAME_BYTES = VAD_FRAME_SAMPLES * 2
_VAD_CONTEXT_SAMPLES = 64  # 64 сэмпла контекста для Silero VAD v5 (16 кГц)
_VAD_STATE_SHAPE = (2, 1, 128)


class VadError(Exception):
    """Ошибка VAD (без содержимого аудио и секретов)."""


class VadModelError(VadError):
    """Модель VAD недоступна или не загружена."""


class VadInputError(VadError):
    """Некорректный кадр PCM для VAD."""


class VadDetector(Protocol):
    """Детектор речи: кадры PCM16 16 кГц по 32 мс → вероятность речи [0, 1]."""

    def load(self) -> None: ...

    def check_available(self) -> None: ...

    def reset(self) -> None: ...

    def score(self, frame: bytes) -> float: ...


class SileroVad:
    """Silero VAD ONNX с потоковым состоянием (один inference за раз)."""

    def __init__(self, *, model_path: str, threads: int = 1) -> None:
        self._model_path = model_path
        self._threads = threads
        self._np: object | None = None
        self._session: object | None = None
        self._loaded = False
        self._state: object | None = None
        self._context: object | None = None

    def check_available(self) -> None:
        if not Path(self._model_path).is_file():
            raise VadModelError("модель VAD недоступна")

    def load(self) -> None:
        if self._loaded:
            return
        self.check_available()
        try:
            import numpy as np
            import onnxruntime as ort
        except ImportError as exc:  # pragma: no cover - проверяется в образе
            raise VadModelError("для VAD не установлены onnxruntime/numpy") from exc
        self._np = np
        options = ort.SessionOptions()
        options.inter_op_num_threads = self._threads
        options.intra_op_num_threads = self._threads
        try:
            self._session = ort.InferenceSession(
                self._model_path,
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
        except Exception as exc:  # pragma: no cover - зависит от файла модели
            raise VadModelError(f"не удалось загрузить модель VAD ({type(exc).__name__})") from exc
        self._loaded = True
        self.reset()

    def reset(self) -> None:
        if self._np is None:
            self._state = None
            self._context = None
            return
        np = self._np
        self._state = np.zeros(_VAD_STATE_SHAPE, dtype=np.float32)
        self._context = np.zeros((1, _VAD_CONTEXT_SAMPLES), dtype=np.float32)

    def score(self, frame: bytes) -> float:
        if not isinstance(frame, bytes) or len(frame) != VAD_FRAME_BYTES:
            raise VadInputError("кадр VAD должен быть PCM16 512 сэмплов")
        if not self._loaded:
            self.load()
        assert self._np is not None  # noqa: S101 - гарантировано load()
        np = self._np
        samples = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0
        samples = samples[None, :]
        model_input = np.concatenate((self._context, samples), axis=1)
        session = self._session
        assert session is not None  # noqa: S101
        outputs = session.run(  # type: ignore[attr-defined]
            None,
            {
                "input": model_input,
                "state": self._state,
                "sr": np.array([16000], dtype=np.int64),
            },
        )
        probability = float(np.asarray(outputs[0], dtype=np.float32).reshape(-1)[0])
        self._state = np.asarray(outputs[1], dtype=np.float32)
        self._context = samples[:, -_VAD_CONTEXT_SAMPLES:].copy()
        return max(0.0, min(1.0, probability))
