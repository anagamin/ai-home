"""Детерминированные интенты веб-чата: подсчёт людей по камерам и слежение за домом."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

LIVING_ROOM = "living_room"
LIVING_ROOM_CAT = "living_room_cat"
OUTDOOR = "outdoor"

DEFAULT_CAMERAS = (LIVING_ROOM, OUTDOOR)

# Названия известных камер для сообщений и Web UI; неизвестная — как есть.
CAMERA_TITLES: dict[str, str] = {
    LIVING_ROOM: "Зал",
    LIVING_ROOM_CAT: "Окно",
    OUTDOOR: "Улица",
}

WatchHomeAction = Literal["enable", "disable", "status"]


@dataclass(frozen=True)
class CountRequest:
    """Запрошенные камеры для подсчёта людей (порядок: living_room, outdoor)."""

    cameras: tuple[str, ...]


_PUNCTUATION_RE = re.compile(r"[^\w\s]", re.UNICODE)
_HOW_MANY_RE = re.compile(r"\bсколько\b")
_PEOPLE_RE = re.compile(r"\b(?:человек|человека|людей|люди|народу|чел)\b")
_LIVING_ROOM_RE = re.compile(r"\b(?:зал(?:а|у|е|ом)?|гостин(?:ая|ой|ую))\b")
_OUTDOOR_RE = re.compile(r"\b(?:улиц(?:а|ы|е|у|ей)?|двор(?:а|е|у|ом)?|снаружи)\b")

# Порядок проверок важен: сначала выключение («не следи…» содержит «следи за домом»),
# затем включение, затем вопросы о состоянии.
_WATCH_DISABLE_RE = re.compile(
    r"\b(?:переста\w*|хватит)\b.*\bследить\b"
    r"|\b(?:выключи|отключи)(?:те)?\b.*\b(?:слежени\w*|охран\w*|сигнализацию)\b"
    r"|\b(?:сними|снимите|снять)\b.*\bс охран\w*\b"
    r"|\bне следи(?:те)?\b.*\bза домом\b"
)
_WATCH_ENABLE_RE = re.compile(
    r"\bследи\b.*\bза домом\b"
    r"|\bвключи(?:те)?\b.*\b(?:слежени\w*|охрану|сигнализацию)\b"
    r"|\bпостав\w*\b.*\bна охрану\b"
    r"|\bначн\w*\b.*\bследить\b"
)
_WATCH_STATUS_RE = re.compile(
    r"\bследи(?:шь|т|те)\b.*\bза домом\b"
    r"|\bпровер\w*\b.*\b(?:слежени\w*|охран\w*|сигнализаци\w*)\b"
    r"|\b(?:слежени\w*|охран\w*|сигнализаци\w*)\b.*\b(?:включен|выключен)\w*\b"
    r"|\b(?:включен|выключен)\w*\b.*\b(?:слежени\w*|охран\w*|сигнализаци\w*)\b"
)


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


def parse_watch_home_request(text: str) -> WatchHomeAction | None:
    """Фраза о слежении за домом → enable/disable/status; прочий текст → None.

    Включение: «следи за домом», «включи слежение/охрану/сигнализацию»,
    «поставь на охрану». Выключение: «перестань следить», «выключи слежение»,
    «сними с охраны», «не следи за домом». Вопрос: «ты следишь за домом»,
    «слежение/охрана/сигнализация включена», «включена ли сигнализация».
    """
    normalized = normalize_text(text)
    if _WATCH_DISABLE_RE.search(normalized):
        return "disable"
    if _WATCH_ENABLE_RE.search(normalized):
        return "enable"
    if _WATCH_STATUS_RE.search(normalized):
        return "status"
    return None
