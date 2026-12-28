"""Wake word: контракт детектора и ONNX-реализация openWakeWord.

Пакет `openwakeword` не используется напрямую: на Linux он тянет
`tflite-runtime`, для которого нет wheel под Python 3.13. Здесь реализована
та же последовательность ONNX-моделей openWakeWord (melspectrogram →
embedding → wake word) на `onnxruntime` + `numpy`; модели монтируются
локально с `/models:ro` и в рантайме не скачиваются.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Protocol

WAKE_FRAME_SAMPLES = 1280  # 80 мс при 16 кГц
WAKE_FRAME_BYTES = WAKE_FRAME_SAMPLES * 2
_MEL_BINS = 32
_MEL_WINDOW_FRAMES = 76
_MEL_STEP_FRAMES = 8
_MEL_BUFFER_MAX = 970
_MEL_CONTEXT_SAMPLES = 160 * 3  # 3 кадра по 10 мс — как в openWakeWord
_EMBEDDING_FEATURE_DIM = 96
_FEATURE_BUFFER_MAX = 120
_WARMUP_FRAMES = 5
_WARMUP_AUDIO_SECONDS = 4  # как в openWakeWord AudioFeatures (feature_buffer ~4 c)


class WakeWordError(Exception):
    """Ошибка детектора wake word (без содержимого аудио и секретов)."""


class WakeWordModelError(WakeWordError):
    """Модель wake word недоступна или не загружена."""


class WakeWordInputError(WakeWordError):
    """Некорректный кадр PCM для детектора."""


class WakeWordDetector(Protocol):
    """Детектор wake word: кадры PCM16 16 кГц по 80 мс → score [0, 1]."""

    def load(self) -> None: ...

    def check_available(self) -> None: ...

    def reset(self) -> None: ...

    def process_frame(self, frame: bytes) -> float: ...


class OpenWakeWordDetector:
    """ONNX-пайплайн openWakeWord для локальной модели (например, «Нафаня»)."""

    def __init__(
        self,
        *,
        mel_model_path: str,
        embedding_model_path: str,
        wake_model_path: str,
        threads: int = 1,
    ) -> None:
        self._mel_model_path = mel_model_path
        self._embedding_model_path = embedding_model_path
        self._wake_model_path = wake_model_path
        self._threads = threads
        self._np: object | None = None
        self._ort: object | None = None
        self._mel_session: object | None = None
        self._embedding_session: object | None = None
        self._wake_session: object | None = None
        self._mel_input_name = "input"
        self._embedding_input_name = "input_1"
        self._wake_input_name = "input"
        self._wake_output_index = 0
        self._feature_dim = _EMBEDDING_FEATURE_DIM
        self._n_feature_frames = 16
        self._warmup_embeddings: object | None = None
        self._loaded = False
        self._reset_buffers()

    def check_available(self) -> None:
        missing: list[str] = []
        for label, path in (
            ("melspectrogram", self._mel_model_path),
            ("embedding", self._embedding_model_path),
            ("wake word", self._wake_model_path),
        ):
            if not Path(path).is_file():
                missing.append(label)
        if missing:
            raise WakeWordModelError("модели wake word недоступны: " + ", ".join(missing))

    def load(self) -> None:
        if self._loaded:
            return
        self.check_available()
        try:
            import numpy as np
            import onnxruntime as ort
        except ImportError as exc:  # pragma: no cover - проверяется в образе
            raise WakeWordModelError("для wake word не установлены onnxruntime/numpy") from exc
        self._np = np
        self._ort = ort
        options = ort.SessionOptions()
        options.inter_op_num_threads = self._threads
        options.intra_op_num_threads = self._threads
        providers = ["CPUExecutionProvider"]
        try:
            self._mel_session = ort.InferenceSession(
                self._mel_model_path, sess_options=options, providers=providers
            )
            self._embedding_session = ort.InferenceSession(
                self._embedding_model_path, sess_options=options, providers=providers
            )
            self._wake_session = ort.InferenceSession(
                self._wake_model_path, sess_options=options, providers=providers
            )
        except Exception as exc:  # pragma: no cover - зависит от файлов моделей
            raise WakeWordModelError(
                f"не удалось загрузить модели wake word ({type(exc).__name__})"
            ) from exc
        mel_input = self._mel_session.get_inputs()[0]
        self._mel_input_name = str(mel_input.name)
        embedding_input = self._embedding_session.get_inputs()[0]
        self._embedding_input_name = str(embedding_input.name)
        wake_input = self._wake_session.get_inputs()[0]
        self._wake_input_name = str(wake_input.name)
        shape = getattr(wake_input, "shape", None)
        if isinstance(shape, list | tuple) and len(shape) >= 2:
            frames = shape[1]
            if isinstance(frames, int) and frames > 0:
                self._n_feature_frames = frames
        output_shape = getattr(self._embedding_session.get_outputs()[0], "shape", None)
        if isinstance(output_shape, list | tuple) and output_shape:
            dim = output_shape[-1]
            if isinstance(dim, int) and dim > 0:
                self._feature_dim = dim
        try:
            self._warmup_embeddings = self._compute_warmup_embeddings()
        except Exception as exc:  # pragma: no cover - зависит от моделей
            raise WakeWordModelError(
                f"не удалось прогреть модели wake word ({type(exc).__name__})"
            ) from exc
        self._loaded = True
        self._reset_buffers()

    def _compute_warmup_embeddings(self) -> object:
        """Эмбеддинги детерминированного 4-секундного шума (аналог openWakeWord)."""
        assert self._np is not None  # noqa: S101
        np = self._np
        mel_session = self._mel_session
        embedding_session = self._embedding_session
        if mel_session is None or embedding_session is None:  # pragma: no cover
            raise WakeWordModelError("модели wake word не загружены")
        generator = np.random.default_rng(0)
        samples = generator.integers(
            -1000, 1001, size=16000 * _WARMUP_AUDIO_SECONDS, dtype=np.int16
        ).astype(np.float32)
        mel_output = mel_session.run(  # type: ignore[attr-defined]
            None, {self._mel_input_name: samples[None, :]}
        )[0]
        spec = np.asarray(mel_output, dtype=np.float32).squeeze()
        if spec.ndim == 1:
            spec = spec.reshape(1, -1)
        if spec.shape[1] != _MEL_BINS:
            raise WakeWordModelError("неожиданная форма выхода melspectrogram")
        spec = spec / 10.0 + 2.0
        windows = [
            spec[index : index + _MEL_WINDOW_FRAMES]
            for index in range(0, spec.shape[0], _MEL_STEP_FRAMES)
            if index + _MEL_WINDOW_FRAMES <= spec.shape[0]
        ]
        if not windows:
            raise WakeWordModelError("недостаточно mel-кадров для прогрева wake word")
        batch = np.stack(windows).astype(np.float32)[..., None]
        embedding_output = embedding_session.run(  # type: ignore[attr-defined]
            None, {self._embedding_input_name: batch}
        )[0]
        embeddings = np.asarray(embedding_output, dtype=np.float32)
        if embeddings.ndim == 3 and embeddings.shape[-1] == 1:
            embeddings = embeddings[..., 0]
        embeddings = embeddings.reshape(len(windows), -1)
        if embeddings.shape[1] != self._feature_dim:
            self._feature_dim = int(embeddings.shape[1])
        return embeddings

    def _reset_buffers(self) -> None:
        if self._np is None:
            self._mel_buffer: object | None = None
            self._feature_buffer: object | None = None
        else:
            np = self._np
            self._mel_buffer = np.ones((_MEL_WINDOW_FRAMES, _MEL_BINS), dtype=np.float32)
            if self._warmup_embeddings is None:
                self._feature_buffer = np.zeros((0, self._feature_dim), dtype=np.float32)
            else:
                self._feature_buffer = np.array(
                    self._warmup_embeddings, dtype=np.float32, copy=True
                )
        self._tail: object | None = None
        self._frame_count = 0
        self._recent_scores: deque[float] = deque(maxlen=30)

    def reset(self) -> None:
        self._reset_buffers()

    def process_frame(self, frame: bytes) -> float:
        if not isinstance(frame, bytes) or len(frame) != WAKE_FRAME_BYTES:
            raise WakeWordInputError("кадр wake word должен быть PCM16 1280 сэмплов")
        if not self._loaded:
            self.load()
        assert self._np is not None  # noqa: S101 - гарантировано load()
        np = self._np
        samples = np.frombuffer(frame, dtype="<i2").astype(np.float32)
        if self._tail is None:
            audio_in = samples
        else:
            audio_in = np.concatenate((self._tail, samples))
        self._tail = samples[-_MEL_CONTEXT_SAMPLES:].copy()

        mel_session = self._mel_session
        assert mel_session is not None  # noqa: S101
        mel_output = mel_session.run(  # type: ignore[attr-defined]
            None, {self._mel_input_name: audio_in[None, :]}
        )[0]
        spec = np.asarray(mel_output, dtype=np.float32).squeeze()
        if spec.ndim == 1:
            spec = spec.reshape(1, -1)
        if spec.shape[1] != _MEL_BINS:
            raise WakeWordModelError("неожиданная форма выхода melspectrogram")
        spec = spec / 10.0 + 2.0
        self._mel_buffer = np.vstack((self._mel_buffer, spec))
        if self._mel_buffer.shape[0] > _MEL_BUFFER_MAX:
            self._mel_buffer = self._mel_buffer[-_MEL_BUFFER_MAX:, :]

        window = self._mel_buffer[-_MEL_WINDOW_FRAMES:]
        if window.shape[0] == _MEL_WINDOW_FRAMES:
            embedding_session = self._embedding_session
            assert embedding_session is not None  # noqa: S101
            embedding_output = embedding_session.run(  # type: ignore[attr-defined]
                None, {self._embedding_input_name: window.astype(np.float32)[None, :, :, None]}
            )[0]
            embedding = np.asarray(embedding_output, dtype=np.float32).squeeze()
            embedding = embedding.reshape(-1)
            if embedding.shape[0] != self._feature_dim:
                self._feature_dim = int(embedding.shape[0])
            self._feature_buffer = np.vstack(
                (self._feature_buffer, embedding.astype(np.float32)[None, :])
            )
            if self._feature_buffer.shape[0] > _FEATURE_BUFFER_MAX:
                self._feature_buffer = self._feature_buffer[-_FEATURE_BUFFER_MAX:, :]

        features = self._feature_buffer[-self._n_feature_frames :, :]
        if features.shape[0] < self._n_feature_frames:
            pad = np.zeros(
                (self._n_feature_frames - features.shape[0], self._feature_dim),
                dtype=np.float32,
            )
            features = np.vstack((pad, features))
        wake_session = self._wake_session
        assert wake_session is not None  # noqa: S101
        output = wake_session.run(  # type: ignore[attr-defined]
            None, {self._wake_input_name: features.astype(np.float32)[None, :, :]}
        )[0]
        score = float(np.asarray(output, dtype=np.float32).reshape(-1)[0])
        self._frame_count += 1
        if self._frame_count <= _WARMUP_FRAMES:
            score = 0.0
        self._recent_scores.append(score)
        return max(0.0, min(1.0, score))
