"""Нормализация чисел в русские слова для Silero TTS (чистый stdlib).

Silero TTS v5 (`v5_6_ru`) пропускает цифры при синтезе, поэтому числа
преобразуются в количественные числительные до передачи в модель. Текст в БД
не меняется — нормализация выполняется только в момент синтеза.

Поддерживается: целые 0..999 999 999 (включая `-5` → «минус пять»), числа с
разделителем разрядов (`1 000` → «одна тысяча»), проценты (`60%` → «шестьдесят
процентов»), время (`12:30` → «двенадцать тридцать»), диапазоны (`2-3` →
«два-три»). Буквенно-цифровые идентификаторы (`ME6S`, `v5_6_ru`, `47-АБВ`,
`A1`), дробные числа и даты не трогаются. Функция идемпотентна на тексте без
цифр.
"""

from __future__ import annotations

import re

_MAX_NUMBER = 999_999_999

_UNITS: dict[str, tuple[str, ...]] = {
    "m": (
        "ноль",
        "один",
        "два",
        "три",
        "четыре",
        "пять",
        "шесть",
        "семь",
        "восемь",
        "девять",
    ),
    "f": (
        "ноль",
        "одна",
        "две",
        "три",
        "четыре",
        "пять",
        "шесть",
        "семь",
        "восемь",
        "девять",
    ),
    "n": (
        "ноль",
        "одно",
        "два",
        "три",
        "четыре",
        "пять",
        "шесть",
        "семь",
        "восемь",
        "девять",
    ),
}

_TEENS = (
    "десять",
    "одиннадцать",
    "двенадцать",
    "тринадцать",
    "четырнадцать",
    "пятнадцать",
    "шестнадцать",
    "семнадцать",
    "восемнадцать",
    "девятнадцать",
)

_TENS = (
    "",
    "",
    "двадцать",
    "тридцать",
    "сорок",
    "пятьдесят",
    "шестьдесят",
    "семьдесят",
    "восемьдесят",
    "девяносто",
)

_HUNDREDS = (
    "",
    "сто",
    "двести",
    "триста",
    "четыреста",
    "пятьсот",
    "шестьсот",
    "семьсот",
    "восемьсот",
    "девятьсот",
)

# Существительные на -а/-я мужского рода, для которых эвристика по окончанию
# дала бы женский род («2 человека» → «два человека», не «две»).
_MASCULINE_EXCEPTIONS = frozenset({"человека", "мужчины", "юноши", "дедушки", "папы", "дяди"})

_NEXT_WORD_RE = re.compile(r"[ \t\u00a0]*([А-Яа-яЁё]+)")

_TOKEN_RE = re.compile(
    r"""
    (?P<date>(?<![\w])\d{4}[-./]\d{1,2}[-./]\d{1,2}(?![\w]))
    | (?P<word>(?=[0-9A-Za-zА-Яа-яЁё_-]*[A-Za-zА-Яа-яЁё])[0-9A-Za-zА-Яа-яЁё_-]+)
    | (?P<grouped>(?<![\w.,\-−])[-−]?\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?![\w])(?![.,]\d))
    | (?P<decimal>(?<![\w.,\-−])[-−]?\d+[.,]\d+(?![\w])(?![.,]\d))
    | (?P<time>(?<![\w:])\d{1,2}:\d{2}(?![\w:]))
    | (?P<percent>(?<![\w.,\-−])[-−]?\d+\s?%(?![\w%]))
    | (?P<range>(?<![\w.,\-−])\d+\s?[-–—]\s?\d+(?![\w\-−])(?![.,]\d))
    | (?P<integer>(?<![\w.,\-−])[-−]?\d+(?![\w])(?![.,]\d))
    """,
    re.VERBOSE,
)


def _plural_form(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def _triad_to_words(n: int, gender: str) -> str:
    """Число 1..999 прописью с указанным родом для единиц 1/2."""
    parts: list[str] = []
    hundreds, rest = divmod(n, 100)
    if hundreds:
        parts.append(_HUNDREDS[hundreds])
    if rest >= 20:
        tens, rest = divmod(rest, 10)
        parts.append(_TENS[tens])
        if rest:
            parts.append(_UNITS[gender][rest])
    elif rest >= 10:
        parts.append(_TEENS[rest - 10])
    elif rest:
        parts.append(_UNITS[gender][rest])
    return " ".join(parts)


def _int_to_words(n: int, gender: str = "m") -> str:
    """Целое 0..999 999 999 прописью (без знака)."""
    if n == 0:
        return "ноль"
    millions, rest = divmod(n, 1_000_000)
    thousands, units = divmod(rest, 1000)
    parts: list[str] = []
    if millions:
        parts.append(_triad_to_words(millions, "m"))
        parts.append(_plural_form(millions, "миллион", "миллиона", "миллионов"))
    if thousands:
        parts.append(_triad_to_words(thousands, "f"))
        parts.append(_plural_form(thousands, "тысяча", "тысячи", "тысяч"))
    if units:
        parts.append(_triad_to_words(units, gender))
    return " ".join(parts)


def _split_sign(token: str) -> tuple[bool, str]:
    if token.startswith(("-", "−")):
        return True, token[1:]
    return False, token


def _with_sign(negative: bool, words: str) -> str:
    return f"минус {words}" if negative else words


def _gender_after(text: str, position: int) -> str:
    match = _NEXT_WORD_RE.match(text, position)
    if match is None:
        return "m"
    word = match.group(1).lower()
    if word in _MASCULINE_EXCEPTIONS:
        return "m"
    if word.endswith(("а", "я", "ы", "и")):
        return "f"
    if word.endswith(("о", "е")):
        return "n"
    return "m"


def _convert_integer(token: str, gender: str) -> str | None:
    negative, digits = _split_sign(token)
    cleaned = digits.replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
    if not cleaned.isdigit():
        return None
    value = int(cleaned)
    if value > _MAX_NUMBER:
        return None
    return _with_sign(negative, _int_to_words(value, gender))


def _convert_percent(token: str) -> str | None:
    body = token.rstrip().rstrip("%").rstrip()
    negative, digits = _split_sign(body)
    if not digits.isdigit():
        return None
    value = int(digits)
    if value > _MAX_NUMBER:
        return None
    words = _int_to_words(value, "m")
    form = _plural_form(value, "процент", "процента", "процентов")
    return _with_sign(negative, f"{words} {form}")


def _time_part_words(part: str) -> str:
    value = int(part)
    words = _int_to_words(value, "m")
    if len(part) == 2 and part.startswith("0") and value != 0:
        return f"ноль {words}"
    return words


def _convert_time(token: str) -> str:
    hours, minutes = token.split(":")
    return f"{_time_part_words(hours)} {_time_part_words(minutes)}"


def _convert_range(token: str, gender: str) -> str | None:
    match = re.fullmatch(r"(\d+)\s?[-–—]\s?(\d+)", token)
    if match is None:
        return None
    first, second = int(match.group(1)), int(match.group(2))
    if first > _MAX_NUMBER or second > _MAX_NUMBER:
        return None
    return f"{_int_to_words(first, gender)}-{_int_to_words(second, gender)}"


def numbers_to_words(text: str) -> str:
    """Заменяет числа в тексте русскими словами (для Silero TTS).

    Идентификаторы с буквами, дробные числа, даты и слишком большие числа
    остаются как есть; пустая строка возвращается без изменений.
    """
    if not text:
        return text

    def replace(match: re.Match[str]) -> str:
        kind = match.lastgroup
        token = match.group(0)
        if kind in {"date", "word", "decimal"}:
            return token
        if kind == "grouped":
            gender = _gender_after(match.string, match.end())
            return _convert_integer(token, gender) or token
        if kind == "time":
            return _convert_time(token)
        if kind == "percent":
            return _convert_percent(token) or token
        if kind == "range":
            gender = _gender_after(match.string, match.end())
            return _convert_range(token, gender) or token
        if kind == "integer":
            gender = _gender_after(match.string, match.end())
            return _convert_integer(token, gender) or token
        return token

    return _TOKEN_RE.sub(replace, text)
