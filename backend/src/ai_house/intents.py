"""Детерминированные интенты веб-чата: разбор вопросов о количестве людей по камерам."""

from __future__ import annotations

import re
from dataclasses import dataclass

LIVING_ROOM = "living_room"
OUTDOOR = "outdoor"

DEFAULT_CAMERAS = (LIVING_ROOM, OUTDOOR)


@dataclass(frozen=True)
class CountRequest:
    """Запрошенные камеры для подсчёта людей (порядок: living_room, outdoor)."""

    cameras: tuple[str, ...]


_PUNCTUATION_RE = re.compile(r"[^\w\s]", re.UNICODE)
_HOW_MANY_RE = re.compile(r"\bсколько\b")
_PEOPLE_RE = re.compile(r"\b(?:человек|человека|людей|люди|народу|чел)\b")
_LIVING_ROOM_RE = re.compile(r"\b(?:зал(?:а|у|е|ом)?|гостин(?:ая|ой|ую))\b")
_OUTDOOR_RE = re.compile(r"\b(?:улиц(?:а|ы|е|у|ей)?|двор(?:а|е|у|ом)?|снаружи)\b")


def normalize_text(text: str) -> str:
    """lower, ё→е, пунктуация → пробел, схлопнуть пробелы."""
    lowered = text.lower().replace("ё", "е")
    without_punctuation = _PUNCTUATION_RE.sub(" ", lowered)
    return " ".join(without_punctuation.split())


def parse_count_request(text: str) -> CountRequest | None:
    """Вопрос о количестве людей → CountRequest; прочий текст → None.

    Упомянуты обе камеры или ни одна — обе (living_room, outdoor).
    """
    normalized = normalize_text(text)
    if _HOW_MANY_RE.search(normalized) is None:
        return None
    if _PEOPLE_RE.search(normalized) is None:
        return None
    living_room = _LIVING_ROOM_RE.search(normalized) is not None
    outdoor = _OUTDOOR_RE.search(normalized) is not None
    if living_room == outdoor:  # обе или ни одной
        return CountRequest(DEFAULT_CAMERAS)
    if living_room:
        return CountRequest((LIVING_ROOM,))
    return CountRequest((OUTDOOR,))
