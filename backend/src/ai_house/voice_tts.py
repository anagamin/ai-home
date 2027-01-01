"""Синтез речи для голосовых уведомлений (Silero TTS v5, локальная модель).

Модуль не импортирует torch на уровне модуля: тяжёлая библиотека и модель
загружаются лениво при первом синтезе (одна модель на процесс, один inference
за раз). Модель не скачивается в runtime — используется только локальный файл
`VOICE_TTS_MODEL_PATH`. Перед синтезом текст очищается от markdown-разметки
(Silero падает на разметке эмфазы) и разбивается на части до
`TTS_CHUNK_MAX_CHARS` символов (модель не синтезирует текст длиннее ~800
символов); WAV-части склеиваются в один файл. Ошибки типизированы:
`TTSConfigurationError` и `TTSTextError` — постоянные (ретраи бессмысленны),
`TTSError` — прочие сбои синтеза (могут быть временными). Здесь же — чистый
stdlib-разбор WAV (`inspect_wav`), общий для воркера и хост-агента.
"""

from __future__ import annotations

import os
import re
import struct
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Protocol

from ai_house.voice_numbers import numbers_to_words

# Silero TTS v5 не синтезирует текст длиннее ~800 символов за один вызов,
# поэтому подготовленный текст режется на части не длиннее этого лимита.
TTS_CHUNK_MAX_CHARS = 450

VOICE_TTS_SAMPLE_RATES: frozenset[int] = frozenset({8000, 24000, 48000})
VOICE_TTS_SPEAKER_PATTERN = r"^[a-z0-9_]{1,32}$"
VOICE_TTS_MODEL_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"
_SPEAKER_RE = re.compile(VOICE_TTS_SPEAKER_PATTERN)
_MODEL_ID_RE = re.compile(VOICE_TTS_MODEL_ID_PATTERN)

_VALID_AUDIO_FORMATS = frozenset({1, 3})  # PCM и IEEE float
_VALID_BITS_PER_SAMPLE = frozenset({8, 16, 24, 32})
_MIN_SAMPLE_RATE = 1000
_MAX_SAMPLE_RATE = 384_000

_FENCED_CODE_RE = re.compile(r"(?ms)^[ \t]*```[^\n]*\n(.*?)^[ \t]*```[ \t]*$")
_FENCE_LINE_RE = re.compile(r"(?m)^[ \t]*```[^\n]*$")
_HEADER_RE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]*")
_LIST_MARKER_RE = re.compile(r"(?m)^[ \t]*(?:[-*+•]|\d{1,3}[.)])[ \t]+")
_STRONG_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_STRONG_UNDERSCORE_RE = re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)")
_EM_STAR_RE = re.compile(r"(?<![\w*])\*(?!\*)(?=\S)(.+?)(?<=\S)(?<!\*)\*(?![\w*])")
_EM_UNDERSCORE_RE = re.compile(r"(?<![\w/])_(?!_)(?=\S)(.+?)(?<=\S)_(?![\w/])")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])(?=\s|$)")


class TTSError(Exception):
    """Ошибка синтеза речи (сообщение без путей и секретов)."""


_SENTENCE_END_CHARS = frozenset(".!?…")


def normalize_voice_text(text: str | None, max_length: int) -> tuple[str, bool]:
    """Нормализует текст для TTS: trim по краям и обрезка до лимита.

    При обрезке по возможности сохраняет границу предложения (знак конца
    предложения внутри лимита), иначе — границу слова (последний пробел),
    иначе — жёсткий срез. Возвращает ``(текст, truncated)``; пустой текст
    (или только пробелы) возвращается как ``("", False)``.
    """
    if max_length < 1:
        raise ValueError("max_length должен быть положительным")
    cleaned = (text or "").strip()
    if not cleaned:
        return "", False
    if len(cleaned) <= max_length:
        return cleaned, False
    window = cleaned[:max_length]
    for index in range(len(window) - 1, -1, -1):
        if window[index] in _SENTENCE_END_CHARS:
            after = index + 1
            if after < len(cleaned) and cleaned[after].isspace():
                candidate = window[:after].rstrip()
                if candidate:
                    return candidate, True
    if cleaned[max_length].isspace():
        return window.rstrip(), True
    last_space = -1
    for index, char in enumerate(window):
        if char.isspace():
            last_space = index
    candidate = window[:last_space] if last_space > 0 else window
    candidate = candidate.rstrip()
    if not candidate:
        candidate = window.rstrip()
    return candidate, True


def _strip_markdown(text: str) -> str:
    """Убирает markdown-разметку, ломающую Silero TTS (эмфазу, заголовки, списки).

    Обычные дефисы/тире, цифры и знаки препинания сохраняются; подчёркивания
    внутри идентификаторов (`v5_6_ru`, `snake_case`) не считаются разметкой.
    """
    if not text:
        return ""
    cleaned = _FENCED_CODE_RE.sub(r"\1", text)
    cleaned = _FENCE_LINE_RE.sub("", cleaned)
    cleaned = _HEADER_RE.sub("", cleaned)
    cleaned = _LIST_MARKER_RE.sub("", cleaned)
    cleaned = cleaned.replace("`", "")
    cleaned = _STRONG_STAR_RE.sub(r"\1", cleaned)
    cleaned = _STRONG_UNDERSCORE_RE.sub(r"\1", cleaned)
    cleaned = _EM_STAR_RE.sub(r"\1", cleaned)
    cleaned = _EM_UNDERSCORE_RE.sub(r"\1", cleaned)
    cleaned = cleaned.replace("**", "")
    cleaned = cleaned.replace("__", "")
    cleaned = cleaned.replace("*", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


def _split_text_for_tts(text: str, max_chars: int) -> list[str]:
    """Режет подготовленный текст на части ≤ `max_chars` символов.

    Сначала по границам предложений (`.!?…` + пробел/конец), длинное
    предложение — по последнему пробелу в окне, а слишком длинный токен —
    жёстким срезом по лимиту.
    """
    if max_chars < 1:
        raise ValueError("max_chars должен быть положительным")
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current:
            chunks.append(current)
            current = ""

    for raw_sentence in _SENTENCE_SPLIT_RE.split(text):
        sentence = raw_sentence.strip()
        if not sentence:
            continue
        while len(sentence) > max_chars:
            flush()
            window = sentence[:max_chars]
            split_at = window.rfind(" ")
            if split_at > 0:
                piece = window[:split_at].rstrip()
                rest = sentence[split_at + 1 :].lstrip()
            else:
                piece = window
                rest = sentence[max_chars:]
            if piece:
                chunks.append(piece)
            sentence = rest
        if not sentence:
            continue
        if current and len(current) + 1 + len(sentence) <= max_chars:
            current = f"{current} {sentence}"
        else:
            flush()
            current = sentence
    flush()
    return chunks


class TTSConfigurationError(TTSError):
    """Постоянная ошибка конфигурации TTS: нет модели, неизвестный голос и т.п."""


class TTSTextError(TTSError):
    """Постоянная ошибка входного текста: пустой или длиннее лимита."""


class InvalidWavError(ValueError):
    """Данные не являются корректным WAV-файлом (или вне лимитов)."""


class WavTooLargeError(InvalidWavError):
    """WAV превышает допустимый размер."""


@dataclass(frozen=True)
class WavInfo:
    """Параметры проверенного WAV-файла."""

    duration_seconds: float
    sample_rate: int
    channels: int
    bits_per_sample: int
    data_bytes: int


def _iter_wav_chunks(data: bytes | bytearray | memoryview) -> Iterator[tuple[bytes, int, int]]:
    """Перебирает чанки WAV (id, начало payload, размер) после RIFF/WAVE."""
    size = len(data)
    position = 12
    while position + 8 <= size:
        chunk_id = bytes(data[position : position + 4])
        chunk_size = struct.unpack_from("<I", data, position + 4)[0]
        payload_start = position + 8
        yield chunk_id, payload_start, chunk_size
        next_position = payload_start + chunk_size + (chunk_size & 1)
        if next_position <= position:
            raise InvalidWavError("некорректный размер чанка WAV")
        position = next_position


def inspect_wav(data: bytes, *, max_bytes: int, max_duration_seconds: float) -> WavInfo:
    """Проверяет RIFF/WAVE-заголовок и возвращает длительность.

    Поддерживаются PCM (format=1) и IEEE float (format=3), 8/16/24/32 бит.
    Проверяются размер файла, целостность чанков `fmt `/`data`, длительность
    в пределах `(0, max_duration_seconds]`.
    """
    if not isinstance(data, bytes | bytearray | memoryview):
        raise InvalidWavError("WAV должен быть байтами")
    size = len(data)
    if size > max_bytes:
        raise WavTooLargeError("WAV превышает допустимый размер")
    if size < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise InvalidWavError("файл не является WAV (RIFF/WAVE)")

    fmt: tuple[int, int, int, int, int, int] | None = None
    data_size: int | None = None
    for chunk_id, payload_start, chunk_size in _iter_wav_chunks(data):
        if chunk_id == b"fmt ":
            if chunk_size < 16 or payload_start + 16 > size:
                raise InvalidWavError("некорректный чанк fmt WAV")
            fmt = struct.unpack_from("<HHIIHH", data, payload_start)
        elif chunk_id == b"data":
            if data_size is not None:
                raise InvalidWavError("несколько чанков data WAV")
            if payload_start + chunk_size > size:
                raise InvalidWavError("усечённые данные WAV")
            data_size = chunk_size

    if fmt is None:
        raise InvalidWavError("в WAV отсутствует чанк fmt")
    if data_size is None:
        raise InvalidWavError("в WAV отсутствует чанк data")
    audio_format, channels, sample_rate, _byte_rate, block_align, bits = fmt
    if audio_format not in _VALID_AUDIO_FORMATS:
        raise InvalidWavError("неподдерживаемый формат аудио WAV")
    if not 1 <= channels <= 8:
        raise InvalidWavError("некорректное число каналов WAV")
    if not _MIN_SAMPLE_RATE <= sample_rate <= _MAX_SAMPLE_RATE:
        raise InvalidWavError("некорректная частота дискретизации WAV")
    if bits not in _VALID_BITS_PER_SAMPLE:
        raise InvalidWavError("некорректная разрядность WAV")
    expected_align = channels * bits // 8
    if block_align != expected_align:
        raise InvalidWavError("некорректный block_align WAV")
    if data_size == 0 or data_size % block_align != 0:
        raise InvalidWavError("некорректный размер данных WAV")
    duration = data_size / (sample_rate * block_align)
    if duration <= 0 or duration > max_duration_seconds:
        raise InvalidWavError("длительность WAV вне допустимого диапазона")
    return WavInfo(
        duration_seconds=duration,
        sample_rate=sample_rate,
        channels=channels,
        bits_per_sample=bits,
        data_bytes=data_size,
    )


def _read_wav_format_and_data(data: bytes) -> tuple[bytes, bytes]:
    """Извлекает 16-байтовый `fmt ` и аудиоданные `data` из WAV-файла."""
    size = len(data)
    if size < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise InvalidWavError("файл не является WAV (RIFF/WAVE)")
    fmt_payload: bytes | None = None
    pcm: bytes | None = None
    for chunk_id, payload_start, chunk_size in _iter_wav_chunks(data):
        if chunk_id == b"fmt ":
            if chunk_size < 16 or payload_start + 16 > size:
                raise InvalidWavError("некорректный чанк fmt WAV")
            fmt_payload = bytes(data[payload_start : payload_start + 16])
        elif chunk_id == b"data":
            if pcm is not None:
                raise InvalidWavError("несколько чанков data WAV")
            if payload_start + chunk_size > size:
                raise InvalidWavError("усечённые данные WAV")
            pcm = bytes(data[payload_start : payload_start + chunk_size])
    if fmt_payload is None:
        raise InvalidWavError("в WAV отсутствует чанк fmt")
    if pcm is None:
        raise InvalidWavError("в WAV отсутствует чанк data")
    return fmt_payload, pcm


def _concat_wav_parts(parts: list[bytes]) -> bytes:
    """Склеивает WAV-части с одинаковым `fmt ` в один каноничный WAV."""
    fmt_payload, pcm = _read_wav_format_and_data(parts[0])
    pieces = [pcm]
    for part in parts[1:]:
        part_fmt, part_pcm = _read_wav_format_and_data(part)
        if part_fmt != fmt_payload:
            raise TTSError("части синтеза TTS имеют разные параметры WAV")
        pieces.append(part_pcm)
    merged = b"".join(pieces)
    if len(merged) > 0xFFFFFFFF - 36:
        raise TTSError("результат синтеза TTS слишком длинный")
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(merged))
        + b"WAVEfmt "
        + struct.pack("<I", 16)
        + fmt_payload
        + b"data"
        + struct.pack("<I", len(merged))
    )
    return header + merged


class VoiceSynthesizer(Protocol):
    """Интерфейс синтеза речи: текст → WAV-байты (блокирующий вызов)."""

    def synthesize(self, text: str) -> bytes: ...


ModelLoader = Callable[[str], object]


class SileroSynthesizer:
    """Silero TTS v5 через torch.package (локальный файл модели, ленивая загрузка).

    Один экземпляр — одна модель на процесс; загрузка и inference
    сериализуются внутренним lock. Перед синтезом текст очищается от
    markdown-разметки и режется на части ≤ `TTS_CHUNK_MAX_CHARS` символов,
    WAV-части склеиваются в один файл. Временный WAV создаётся в `temp_dir`
    (по умолчанию системный temp) и удаляется в `finally`.
    """

    def __init__(
        self,
        *,
        model_path: str,
        model_id: str = "v5_6_ru",
        speaker: str = "baya",
        sample_rate: int = 48000,
        threads: int = 1,
        max_text_length: int = 1000,
        temp_dir: str | None = None,
        loader: ModelLoader | None = None,
    ) -> None:
        if not isinstance(model_path, str) or not model_path.strip():
            raise TTSConfigurationError("VOICE_TTS_MODEL_PATH не задан")
        if "\x00" in model_path or any(not ch.isprintable() for ch in model_path):
            raise TTSConfigurationError("VOICE_TTS_MODEL_PATH содержит недопустимые символы")
        if not isinstance(model_id, str) or _MODEL_ID_RE.fullmatch(model_id) is None:
            raise TTSConfigurationError("VOICE_TTS_MODEL_ID имеет недопустимый формат")
        if not isinstance(speaker, str) or _SPEAKER_RE.fullmatch(speaker) is None:
            raise TTSConfigurationError("VOICE_TTS_SPEAKER имеет недопустимый формат")
        if sample_rate not in VOICE_TTS_SAMPLE_RATES:
            raise TTSConfigurationError(
                "VOICE_TTS_SAMPLE_RATE должен быть одним из: 8000, 24000, 48000"
            )
        if not isinstance(threads, int) or isinstance(threads, bool) or not 1 <= threads <= 16:
            raise TTSConfigurationError("VOICE_TTS_THREADS должен быть в диапазоне 1..16")
        if (
            not isinstance(max_text_length, int)
            or isinstance(max_text_length, bool)
            or not 1 <= max_text_length <= 5000
        ):
            raise TTSConfigurationError("VOICE_TTS_MAX_TEXT_LENGTH должен быть в диапазоне 1..5000")
        self._model_path = model_path
        self._model_id = model_id
        self._speaker = speaker
        self._sample_rate = sample_rate
        self._threads = threads
        self._max_text_length = max_text_length
        self._temp_dir = temp_dir
        self._loader = loader
        self._lock = threading.Lock()
        self._model: object | None = None

    @property
    def model_id(self) -> str:
        return self._model_id

    def check_available(self) -> None:
        """Быстрая проверка наличия локального файла модели (без загрузки torch)."""
        if not os.path.isfile(self._model_path):
            raise TTSConfigurationError("файл модели TTS не найден (VOICE_TTS_MODEL_PATH)")

    def _load_model(self) -> object:
        self.check_available()
        if self._loader is not None:
            try:
                model = self._loader(self._model_path)
            except TTSConfigurationError:
                raise
            except Exception as exc:
                raise TTSConfigurationError(
                    f"не удалось загрузить модель TTS ({type(exc).__name__})"
                ) from exc
        else:
            try:
                import torch
                import torch.package
            except ImportError as exc:
                raise TTSConfigurationError("PyTorch недоступен (установите torch CPU)") from exc
            try:
                torch.set_num_threads(self._threads)
                package = torch.package.PackageImporter(self._model_path)
                model = package.load_pickle("tts_models", "model")
                to_device = getattr(model, "to", None)
                if callable(to_device):
                    to_device("cpu")
            except Exception as exc:
                raise TTSConfigurationError(
                    f"не удалось загрузить модель TTS ({type(exc).__name__})"
                ) from exc
        if model is None:
            raise TTSConfigurationError("модель TTS вернула пустой объект")
        speakers = getattr(model, "speakers", None)
        if speakers is not None and self._speaker not in speakers:
            raise TTSConfigurationError("неизвестный голос TTS (VOICE_TTS_SPEAKER)")
        return model

    def synthesize(self, text: str) -> bytes:
        """Синтезирует текст в WAV-байты; блокирующий вызов (для to_thread)."""
        if not isinstance(text, str) or not text.strip():
            raise TTSTextError("пустой текст для синтеза")
        if len(text) > self._max_text_length:
            raise TTSTextError("текст превышает VOICE_TTS_MAX_TEXT_LENGTH")
        # Silero TTS v5 пропускает цифры и падает на markdown-разметке эмфазы:
        # в модель идёт текст без чисел и разметки (лимит длины — по исходному).
        # Разметку чистим до замены чисел (чтобы убрать нумерованные списки и
        # эмфазу вокруг чисел) и после — на случай оставшихся маркеров.
        prepared = _strip_markdown(text)
        speech_text = _strip_markdown(numbers_to_words(prepared))
        if not speech_text:
            raise TTSTextError("текст пуст после очистки разметки")
        chunks = _split_text_for_tts(speech_text, TTS_CHUNK_MAX_CHARS)
        if not chunks:
            raise TTSTextError("текст пуст после очистки разметки")
        with self._lock:
            if self._model is None:
                self._model = self._load_model()
            model = self._model
            save_wav = getattr(model, "save_wav", None)
            if not callable(save_wav):
                raise TTSConfigurationError("модель TTS не поддерживает save_wav")
            parts = [self._synthesize_chunk(save_wav, chunk) for chunk in chunks]
        if len(parts) == 1:
            return parts[0]
        try:
            return _concat_wav_parts(parts)
        except InvalidWavError as exc:
            raise TTSError("синтез вернул некорректный WAV") from exc

    def _synthesize_chunk(self, save_wav: Callable[..., object], chunk: str) -> bytes:
        """Синтезирует одну часть текста во временный WAV и возвращает байты."""
        path: str | None = None
        try:
            try:
                fd, path = tempfile.mkstemp(
                    prefix="aihouse-tts-",
                    suffix=".wav",
                    dir=self._temp_dir,
                )
                os.close(fd)
            except OSError as exc:
                raise TTSError("не удалось создать временный файл для синтеза") from exc
            try:
                save_wav(
                    text=chunk,
                    speaker=self._speaker,
                    sample_rate=self._sample_rate,
                    audio_path=path,
                )
            except (TTSConfigurationError, TTSTextError):
                raise
            except Exception as exc:
                raise TTSError(f"ошибка синтеза TTS ({type(exc).__name__})") from exc
            try:
                with open(path, "rb") as handle:
                    data = handle.read()
            except OSError as exc:
                raise TTSError("не удалось прочитать результат синтеза") from exc
            if not data or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
                raise TTSError("синтез вернул некорректный WAV")
            return data
        finally:
            if path is not None:
                try:
                    os.unlink(path)
                except OSError:
                    pass
