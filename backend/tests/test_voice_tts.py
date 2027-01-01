"""Тесты TTS и разбора WAV: без torch и реальной модели Silero."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest
from voice_test_utils import make_wav

from ai_house.voice_numbers import numbers_to_words
from ai_house.voice_tts import (
    TTS_CHUNK_MAX_CHARS,
    InvalidWavError,
    SileroSynthesizer,
    TTSConfigurationError,
    TTSError,
    TTSTextError,
    WavTooLargeError,
    inspect_wav,
    normalize_voice_text,
)


def make_model_file(tmp_path: Path) -> Path:
    model_path = tmp_path / "v5_6_ru.pt"
    model_path.write_bytes(b"fake-model-package")
    return model_path


class FakeSileroModel:
    speakers = ("baya", "aidar")

    def __init__(
        self,
        *,
        fail_with: Exception | None = None,
        output: bytes | None = None,
        speaker_check: bool = False,
    ) -> None:
        self.fail_with = fail_with
        self.output = output
        self.speaker_check = speaker_check
        self.calls: list[dict[str, object]] = []

    def save_wav(
        self,
        *,
        text: str,
        speaker: str,
        sample_rate: int,
        audio_path: str,
    ) -> None:
        self.calls.append(
            {
                "text": text,
                "speaker": speaker,
                "sample_rate": sample_rate,
                "audio_path": audio_path,
            }
        )
        if self.speaker_check and speaker not in self.speakers:
            raise ValueError("Unknown speaker")
        if self.fail_with is not None:
            raise self.fail_with
        payload = self.output if self.output is not None else make_wav(0.1, sample_rate=sample_rate)
        Path(audio_path).write_bytes(payload)


class StrictFakeSileroModel:
    """Имитирует Silero TTS v5: падает на `**` и тексте длиннее 800 символов."""

    speakers = ("baya", "aidar")

    def __init__(self, *, max_chars: int = 800) -> None:
        self.max_chars = max_chars
        self.calls: list[str] = []
        self.durations: list[float] = []

    def save_wav(
        self,
        *,
        text: str,
        speaker: str,
        sample_rate: int,
        audio_path: str,
    ) -> None:
        if "**" in text:
            raise ValueError("Некорректная разметка эмфазы. Ожидается формат **слово**.")
        if len(text) > self.max_chars:
            raise Exception("Model couldn't generate your text, probably it's too long")
        duration = max(0.05, len(text) * 0.001)
        self.calls.append(text)
        self.durations.append(duration)
        Path(audio_path).write_bytes(make_wav(duration, sample_rate=sample_rate))


# --- inspect_wav ---


def test_inspect_wav_valid_and_duration() -> None:
    wav = make_wav(0.5, sample_rate=48000, channels=1, bits_per_sample=16)
    info = inspect_wav(wav, max_bytes=10_000_000, max_duration_seconds=60.0)
    assert info.duration_seconds == pytest.approx(0.5, abs=0.001)
    assert info.sample_rate == 48000
    assert info.channels == 1
    assert info.bits_per_sample == 16
    assert info.data_bytes > 0


def test_inspect_wav_stereo_24bit() -> None:
    wav = make_wav(0.25, sample_rate=24000, channels=2, bits_per_sample=24)
    info = inspect_wav(wav, max_bytes=10_000_000, max_duration_seconds=60.0)
    assert info.duration_seconds == pytest.approx(0.25, abs=0.001)
    assert info.channels == 2
    assert info.bits_per_sample == 24


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not a wav",
        b"RIFF\x00\x00\x00\x00AVI ",
        b"RIFF\x10\x00\x00\x00WAVE",
    ],
)
def test_inspect_wav_invalid_headers(data: bytes) -> None:
    with pytest.raises(InvalidWavError):
        inspect_wav(data, max_bytes=10_000_000, max_duration_seconds=60.0)


def test_inspect_wav_size_and_duration_limits() -> None:
    wav = make_wav(1.0, sample_rate=48000)
    with pytest.raises(WavTooLargeError):
        inspect_wav(wav, max_bytes=len(wav) - 1, max_duration_seconds=60.0)
    with pytest.raises(InvalidWavError):
        inspect_wav(wav, max_bytes=len(wav), max_duration_seconds=0.5)


def test_inspect_wav_truncated_and_extra_chunks() -> None:
    wav = make_wav(0.1)
    with pytest.raises(InvalidWavError):
        inspect_wav(wav[:-4], max_bytes=10_000_000, max_duration_seconds=60.0)

    # Посторонний чанк перед data (с выравниванием до чётного размера) допустим.
    fmt_chunk = wav[12 : 12 + 24]
    data_offset = 36
    data_chunk = wav[data_offset:]
    extra = b"LIST" + struct.pack("<I", 3) + b"abc\x00"  # нечётный размер + pad
    chunked = b"RIFF" + struct.pack("<I", 0) + b"WAVE" + fmt_chunk + extra + data_chunk
    info = inspect_wav(chunked, max_bytes=10_000_000, max_duration_seconds=60.0)
    assert info.duration_seconds == pytest.approx(0.1, abs=0.001)


def test_inspect_wav_bad_format_fields() -> None:
    wav = bytearray(make_wav(0.1))
    # audio_format в fmt-чанке (offset 20) → 99 (неизвестный)
    struct.pack_into("<H", wav, 20, 99)
    with pytest.raises(InvalidWavError):
        inspect_wav(bytes(wav), max_bytes=10_000_000, max_duration_seconds=60.0)

    wav2 = bytearray(make_wav(0.1))
    # block_align (offset 32) → 0
    struct.pack_into("<H", wav2, 32, 0)
    with pytest.raises(InvalidWavError):
        inspect_wav(bytes(wav2), max_bytes=10_000_000, max_duration_seconds=60.0)


# --- SileroSynthesizer: конфигурация ---


@pytest.mark.parametrize(
    "kwargs",
    [
        {"model_path": ""},
        {"model_path": "/models/bad\x00.pt"},
        {"model_path": "/models/a.pt", "model_id": "bad id"},
        {"model_path": "/models/a.pt", "speaker": "Baya"},
        {"model_path": "/models/a.pt", "speaker": "baya!"},
        {"model_path": "/models/a.pt", "speaker": "a" * 33},
        {"model_path": "/models/a.pt", "sample_rate": 44100},
        {"model_path": "/models/a.pt", "sample_rate": 16000},
        {"model_path": "/models/a.pt", "threads": 0},
        {"model_path": "/models/a.pt", "threads": 17},
        {"model_path": "/models/a.pt", "threads": True},
        {"model_path": "/models/a.pt", "max_text_length": 0},
        {"model_path": "/models/a.pt", "max_text_length": 5001},
    ],
)
def test_synthesizer_invalid_config_raises_configuration_error(kwargs: dict[str, object]) -> None:
    with pytest.raises(TTSConfigurationError):
        SileroSynthesizer(**kwargs)  # type: ignore[arg-type]


def test_synthesizer_valid_config_defaults() -> None:
    synth = SileroSynthesizer(model_path="/models/silero/v5_6_ru.pt")
    assert synth.model_id == "v5_6_ru"


def test_synthesizer_check_available_missing_and_present(tmp_path: Path) -> None:
    synth = SileroSynthesizer(model_path=str(tmp_path / "missing.pt"))
    with pytest.raises(TTSConfigurationError, match="VOICE_TTS_MODEL_PATH"):
        synth.check_available()

    model_path = make_model_file(tmp_path)
    SileroSynthesizer(model_path=str(model_path)).check_available()


def test_synthesizer_missing_model_fails_without_calling_loader(tmp_path: Path) -> None:
    calls: list[str] = []

    def loader(path: str) -> object:
        calls.append(path)
        return FakeSileroModel()

    synth = SileroSynthesizer(
        model_path=str(tmp_path / "missing.pt"),
        loader=loader,
        temp_dir=str(tmp_path),
    )
    with pytest.raises(TTSConfigurationError):
        synth.synthesize("Привет")
    assert calls == []


def test_synthesizer_loader_error_is_configuration_error(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)

    def loader(path: str) -> object:
        raise RuntimeError("битый пакет")

    synth = SileroSynthesizer(model_path=str(model_path), loader=loader, temp_dir=str(tmp_path))
    with pytest.raises(TTSConfigurationError, match="RuntimeError") as exc_info:
        synth.synthesize("Привет")
    assert str(tmp_path) not in str(exc_info.value)


# --- SileroSynthesizer: синтез ---


def test_synthesize_lazy_loads_once_and_removes_temp_file(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    loads: list[str] = []
    model = FakeSileroModel()

    def loader(path: str) -> object:
        loads.append(path)
        return model

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        speaker="baya",
        sample_rate=48000,
        threads=2,
        loader=loader,
        temp_dir=str(temp_dir),
    )
    assert loads == []  # ленивая загрузка
    first = synth.synthesize("Первый текст")
    second = synth.synthesize("Второй текст")
    assert loads == [str(model_path)]  # одна модель на процесс
    assert first[:4] == b"RIFF" and first[8:12] == b"WAVE"
    assert second[:4] == b"RIFF"
    assert [call["text"] for call in model.calls] == ["Первый текст", "Второй текст"]
    assert all(call["speaker"] == "baya" for call in model.calls)
    assert all(call["sample_rate"] == 48000 for call in model.calls)
    assert list(temp_dir.iterdir()) == []  # временные WAV удалены


def test_synthesize_unknown_speaker_from_model_speakers(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    model.speakers = ("aidar",)  # type: ignore[assignment]
    synth = SileroSynthesizer(
        model_path=str(model_path),
        speaker="baya",
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    with pytest.raises(TTSConfigurationError, match="голос"):
        synth.synthesize("Привет")
    assert model.calls == []


def test_synthesize_save_wav_value_error_maps_to_tts_error(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel(fail_with=ValueError("Unknown speaker"))
    synth = SileroSynthesizer(
        model_path=str(model_path),
        speaker="baya",
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    with pytest.raises(TTSError, match="ValueError"):
        synth.synthesize("Привет")
    assert list(p for p in tmp_path.iterdir() if p.name.startswith("aihouse-tts-")) == []


def test_synthesize_default_max_text_length_is_1000(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    text = "а" * 1000
    wav = synth.synthesize(text)
    assert wav[:4] == b"RIFF"
    assert len(model.calls) == 3
    assert "".join(str(call["text"]) for call in model.calls) == text
    assert all(len(str(call["text"])) <= TTS_CHUNK_MAX_CHARS for call in model.calls)
    info = inspect_wav(wav, max_bytes=10_000_000, max_duration_seconds=60.0)
    assert info.duration_seconds == pytest.approx(0.3, abs=0.01)
    with pytest.raises(TTSTextError):
        synth.synthesize("а" * 1001)


def test_synthesize_strips_markdown_before_synthesis(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = StrictFakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    markdown = (
        "## Заголовок\n"
        "**Древность.** Это _важно_ и *тоже*, смотри `код` и __жирный__.\n"
        "Осталось **2** минуты.\n"
        "- первый пункт\n"
        "+ второй пункт\n"
        "1. третий пункт\n"
        "2. четвёртый пункт\n"
        "```\n"
        "пример\n"
        "```"
    )
    wav = synth.synthesize(markdown)
    assert wav[:4] == b"RIFF"
    assert model.calls == [
        "Заголовок Древность. Это важно и тоже, смотри код и жирный. "
        "Осталось две минуты. первый пункт второй пункт третий пункт четвёртый пункт пример"
    ]


def test_synthesize_markdown_keeps_hyphens_digits_and_identifiers(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    synth.synthesize("Проверь v5_6_ru и код 47-АБВ — всё ок, 2-3 минуты.")
    assert model.calls[0]["text"] == ("Проверь v5_6_ru и код 47-АБВ — всё ок, две-три минуты.")


def test_synthesize_asterisks_between_digits_do_not_glue_them(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    synth.synthesize("Пример 2*3*4 и 5*4*3 метра, а *тоже* оставь.")
    assert model.calls[0]["text"] == (
        "Пример два три четыре и пять четыре три метра, а тоже оставь."
    )


def test_synthesize_keeps_underscores_in_urls_paths_and_names(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    synth.synthesize(
        "Открой https://host/_internal/page и файл file_, проверь v5_6_ru; _курсив_ убери."
    )
    assert model.calls[0]["text"] == (
        "Открой https://host/_internal/page и файл file_, проверь v5_6_ru; курсив убери."
    )


def test_synthesize_markdown_only_text_raises_text_error(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    loads: list[str] = []
    model = FakeSileroModel()

    def loader(path: str) -> object:
        loads.append(path)
        return model

    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=loader,
        temp_dir=str(tmp_path),
    )
    for text in ("**  **", "###", "` `", "**__**"):
        with pytest.raises(TTSTextError):
            synth.synthesize(text)
    assert model.calls == []
    assert loads == []


def test_synthesize_long_text_splits_and_merges_wav(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = StrictFakeSileroModel()
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(temp_dir),
    )
    sentence = "Сегодня в доме спокойно и все датчики показывают норму. "
    text = sentence * 17
    assert 800 < len(text) <= 1000
    wav = synth.synthesize(text)
    assert len(model.calls) >= 2
    assert all(0 < len(part) <= TTS_CHUNK_MAX_CHARS for part in model.calls)
    assert all(part.endswith(".") for part in model.calls)
    assert " ".join(model.calls) == text.strip()
    info = inspect_wav(wav, max_bytes=10_000_000, max_duration_seconds=60.0)
    assert info.sample_rate == 48000
    assert info.channels == 1
    assert info.bits_per_sample == 16
    assert info.duration_seconds == pytest.approx(sum(model.durations), abs=0.01)
    assert list(temp_dir.iterdir()) == []


def test_synthesize_long_sentence_splits_by_word_boundary(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = StrictFakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    text = "слово " * 150
    wav = synth.synthesize(text)
    assert wav[:4] == b"RIFF"
    assert len(model.calls) >= 2
    assert all(len(part) <= TTS_CHUNK_MAX_CHARS for part in model.calls)
    assert all(part == part.strip() for part in model.calls)
    assert all(set(part.split()) == {"слово"} for part in model.calls)
    assert " ".join(model.calls) == text.strip()


def test_synthesize_short_text_returns_model_bytes_unchanged(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    payload = make_wav(0.25, sample_rate=48000)
    model = FakeSileroModel(output=payload)
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    assert synth.synthesize("Привет") == payload
    assert [call["text"] for call in model.calls] == ["Привет"]


def test_synthesize_second_chunk_failure_raises_tts_error_and_cleans_temp(
    tmp_path: Path,
) -> None:
    model_path = make_model_file(tmp_path)
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()

    class FailOnSecondChunkModel:
        speakers = ("baya",)

        def __init__(self) -> None:
            self.calls: list[str] = []

        def save_wav(self, *, text: str, speaker: str, sample_rate: int, audio_path: str) -> None:
            self.calls.append(text)
            if len(self.calls) == 2:
                raise ValueError("сбой второй части")
            Path(audio_path).write_bytes(make_wav(0.1, sample_rate=sample_rate))

    model = FailOnSecondChunkModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(temp_dir),
    )
    text = "Первое предложение для проверки склейки. " * 20
    with pytest.raises(TTSError, match="ValueError"):
        synth.synthesize(text)
    assert len(model.calls) == 2
    assert list(temp_dir.iterdir()) == []


def test_synthesize_mixed_wav_formats_raises_tts_error(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)

    class FormatChangingModel:
        speakers = ("baya",)

        def __init__(self) -> None:
            self.calls = 0

        def save_wav(self, *, text: str, speaker: str, sample_rate: int, audio_path: str) -> None:
            self.calls += 1
            rate = 48000 if self.calls == 1 else 24000
            Path(audio_path).write_bytes(make_wav(0.1, sample_rate=rate))

    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: FormatChangingModel(),
        temp_dir=str(tmp_path),
    )
    text = "Предложение для проверки склейки WAV. " * 15
    with pytest.raises(TTSError, match="WAV"):
        synth.synthesize(text)
    assert list(p for p in tmp_path.iterdir() if p.name.startswith("aihouse-tts-")) == []


# --- normalize_voice_text ---


def test_normalize_voice_text_trims_and_keeps_short_text() -> None:
    assert normalize_voice_text("  Привет  ", 1000) == ("Привет", False)
    assert normalize_voice_text("Привет", 6) == ("Привет", False)
    assert normalize_voice_text("   \n ", 1000) == ("", False)
    assert normalize_voice_text(None, 1000) == ("", False)


def test_normalize_voice_text_truncates_by_word_sentence_or_hard_cut() -> None:
    # Существующий сценарий: лимит 5 без пробелов внутри окна — жёсткий срез.
    assert normalize_voice_text("Очень длинный текст уведомления", 5) == ("Очень", True)
    # Граница слова: последний пробел в окне.
    assert normalize_voice_text("Очень длинный текст", 12) == ("Очень", True)
    assert normalize_voice_text("Очень длинный текст", 13) == ("Очень длинный", True)
    # Граница предложения приоритетнее границы слова.
    assert normalize_voice_text("Привет. Это длинное предложение", 15) == ("Привет.", True)
    assert normalize_voice_text("Привет! Дальше текст", 12) == ("Привет!", True)
    # Знак без пробела после него — не граница предложения.
    assert normalize_voice_text("версия 1.2 очень длинный текст", 12) == ("версия 1.2", True)
    # Лимит 1000: длинный текст обрезается до <=1000 символов.
    long_text = "Слово " * 300
    truncated, flag = normalize_voice_text(long_text, 1000)
    assert flag is True
    assert len(truncated) <= 1000
    assert long_text.startswith(truncated)
    assert normalize_voice_text("а" * 1500, 1000) == ("а" * 1000, True)
    with pytest.raises(ValueError):
        normalize_voice_text("Текст", 0)


def test_synthesize_empty_and_too_long_text(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        max_text_length=5,
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    for text in ("", "   \n", "123456"):
        with pytest.raises(TTSTextError):
            synth.synthesize(text)
    assert model.calls == []
    wav = synth.synthesize("12345")
    assert wav[:4] == b"RIFF"


def test_synthesize_failure_cleans_temp_and_wraps_error(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    secret_path_hint = str(tmp_path)

    class FailingModel:
        def save_wav(self, *, text: str, speaker: str, sample_rate: int, audio_path: str) -> None:
            raise OSError(f"disk error {audio_path}")

    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: FailingModel(),
        temp_dir=str(tmp_path),
    )
    with pytest.raises(TTSError) as exc_info:
        synth.synthesize("Привет")
    message = str(exc_info.value)
    assert "OSError" in message
    assert secret_path_hint not in message
    assert "tmp" not in message
    assert list(p for p in tmp_path.iterdir() if p.name.startswith("aihouse-tts-")) == []


def test_synthesize_invalid_output_raises_tts_error(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel(output=b"not a wav")
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    with pytest.raises(TTSError, match="WAV"):
        synth.synthesize("Привет")


def test_synthesize_model_without_save_wav(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: object(),
        temp_dir=str(tmp_path),
    )
    with pytest.raises(TTSConfigurationError):
        synth.synthesize("Привет")


# --- numbers_to_words ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0", "ноль"),
        ("4", "четыре"),
        ("10", "десять"),
        ("11", "одиннадцать"),
        ("19", "девятнадцать"),
        ("25", "двадцать пять"),
        ("100", "сто"),
        ("101", "сто один"),
        ("2026", "две тысячи двадцать шесть"),
        ("1000", "одна тысяча"),
        ("2000", "две тысячи"),
        ("5000", "пять тысяч"),
        ("21000", "двадцать одна тысяча"),
        ("22000", "двадцать две тысячи"),
        ("25000", "двадцать пять тысяч"),
        ("1000000", "один миллион"),
        ("2000000", "два миллиона"),
        ("5000000", "пять миллионов"),
        (
            "999999999",
            "девятьсот девяносто девять миллионов "
            "девятьсот девяносто девять тысяч девятьсот девяносто девять",
        ),
        ("1 000", "одна тысяча"),
        ("1\u00a0000\u00a0000", "один миллион"),
    ],
)
def test_numbers_to_words_integers(text: str, expected: str) -> None:
    assert numbers_to_words(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1 минута", "одна минута"),
        ("2 минуты", "две минуты"),
        ("21 минута", "двадцать одна минута"),
        ("22 минуты", "двадцать две минуты"),
        ("2 человека", "два человека"),
        ("1 окно", "одно окно"),
        ("21 окно", "двадцать одно окно"),
        ("1", "один"),
        ("2", "два"),
    ],
)
def test_numbers_to_words_gender_agreement(text: str, expected: str) -> None:
    assert numbers_to_words(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-5", "минус пять"),
        ("-21 минута", "минус двадцать одна минута"),
        ("60%", "шестьдесят процентов"),
        ("1%", "один процент"),
        ("2%", "два процента"),
        ("5%", "пять процентов"),
        ("21%", "двадцать один процент"),
        ("11%", "одиннадцать процентов"),
        ("12:30", "двенадцать тридцать"),
        ("2-3", "два-три"),
        ("2-3 минуты", "две-три минуты"),
    ],
)
def test_numbers_to_words_sign_percent_time_range(text: str, expected: str) -> None:
    assert numbers_to_words(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Привет, как дела?",
        "ME6S",
        "v5_6_ru",
        "47-АБВ",
        "A1",
        "Камера ME6S, версия v5_6_ru, код 47-АБВ, метка A1.",
        "версия 1.5 и 2,5",
        "2026-01-01",
        "12345678901234567890",
    ],
)
def test_numbers_to_words_keeps_text_and_identifiers(text: str) -> None:
    assert numbers_to_words(text) == text


def test_numbers_to_words_sentence_and_idempotency() -> None:
    result = numbers_to_words("Через 2 минуты включи 4 камеры, проверь 60% и -5.")
    assert (
        result
        == "Через две минуты включи четыре камеры, проверь шестьдесят процентов и минус пять."
    )
    assert numbers_to_words(result) == result
    assert numbers_to_words(numbers_to_words("1000 рублей и 2-3 минуты")) == numbers_to_words(
        "1000 рублей и 2-3 минуты"
    )


def test_synthesize_passes_number_words_to_save_wav(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    synth.synthesize("Через 2 минуты включи 4 камеры, код 47-АБВ.")
    assert model.calls[0]["text"] == "Через две минуты включи четыре камеры, код 47-АБВ."


def test_synthesize_length_check_uses_original_text(tmp_path: Path) -> None:
    model_path = make_model_file(tmp_path)
    model = FakeSileroModel()
    synth = SileroSynthesizer(
        model_path=str(model_path),
        max_text_length=5,
        loader=lambda path: model,
        temp_dir=str(tmp_path),
    )
    wav = synth.synthesize("12345")
    assert wav[:4] == b"RIFF"
    assert model.calls[0]["text"] == "двенадцать тысяч триста сорок пять"
    with pytest.raises(TTSTextError):
        synth.synthesize("123456")
