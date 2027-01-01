"""Детерминированные интенты веб-чата: подсчёт людей по камерам и слежение за домом."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

LIVING_ROOM = "living_room"
LIVING_ROOM_CAT = "living_room_cat"
OUTDOOR = "outdoor"
COOP = "coop"

DEFAULT_CAMERAS = (LIVING_ROOM, OUTDOOR)

# Названия известных камер для сообщений и Web UI; неизвестная — как есть.
CAMERA_TITLES: dict[str, str] = {
    LIVING_ROOM: "Зал",
    LIVING_ROOM_CAT: "Окно",
    OUTDOOR: "Улица",
    COOP: "Курятник",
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

# Порядок проверок важен: сначала отрицания и вопросы, затем выключение
# («не следи…» содержит «следи за домом»), включение и вопросы о состоянии.
_WATCH_OBJECT_RE = r"(?:слежени\w*|охран\w*|сигнализаци\w*)"
_WATCH_OBJECT_PATTERN_RE = re.compile(rf"\b{_WATCH_OBJECT_RE}\b")
_WATCH_VERB_SUFFIX = r"(?:и(?:те)?|ить|ай(?:те)?|ать)"
_WATCH_DISABLE_VERB_RE = rf"(?:выключ|отключ){_WATCH_VERB_SUFFIX}"
_WATCH_ENABLE_VERB_RE = rf"включ{_WATCH_VERB_SUFFIX}"
_WATCH_CHANGE_VERB_RE = rf"(?:выключ|отключ|включ){_WATCH_VERB_SUFFIX}"
_WATCH_CHANGE_VERB_PATTERN_RE = re.compile(rf"\b{_WATCH_CHANGE_VERB_RE}\b")
# Отрицание команды в любом порядке слов клаузы: «не выключай…»,
# «не надо/не нужно/не стоит выключать…», «выключить слежение нельзя».
_WATCH_NEGATED_VERB_RE = re.compile(
    rf"\bне\s+(?:(?:надо|нужно|стоит|следует|будем|будьте|смей(?:те)?)\s+)?"
    rf"{_WATCH_CHANGE_VERB_RE}\b"
)
_WATCH_NEGATION_RE = re.compile(
    r"\bнельзя\b"
    r"|\bне\s+(?:надо|нужно|стоит|следует|будем|будьте|смей(?:те)?)\b"
)
_WATCH_DISABLE_RE = re.compile(
    r"\b(?:переста\w*|хватит)\b.*\bследить\b"
    rf"|\b{_WATCH_DISABLE_VERB_RE}\b.*\b{_WATCH_OBJECT_RE}\b"
    r"|\b(?:сними|снимите|снять)\b.*\bс охран\w*\b"
    r"|\bне следи(?:те)?\b.*\bза домом\b"
    rf"|\b{_WATCH_OBJECT_RE}\b.*\b{_WATCH_DISABLE_VERB_RE}\b"
)
_WATCH_ENABLE_RE = re.compile(
    r"\bследи\b.*\bза домом\b"
    rf"|\b{_WATCH_ENABLE_VERB_RE}\b.*\b{_WATCH_OBJECT_RE}\b"
    r"|\bпостав\w*\b.*\bна охрану\b"
    r"|\bначн\w*\b.*\bследить\b"
    rf"|\b{_WATCH_OBJECT_RE}\b.*\b{_WATCH_ENABLE_VERB_RE}\b"
)
_WATCH_STATUS_RE = re.compile(
    r"\bследи(?:шь|т|те)\b.*\bза домом\b"
    r"|\bпровер\w*\b.*\b(?:слежени\w*|охран\w*|сигнализаци\w*)\b"
    r"|\b(?:слежени\w*|охран\w*|сигнализаци\w*)\b.*\b(?:включен|выключен)\w*\b"
    r"|\b(?:включен|выключен)\w*\b.*\b(?:слежени\w*|охран\w*|сигнализаци\w*)\b"
)
_WATCH_QUESTION_RE = re.compile(r"\b(?:ли|как)\b")
_WATCH_LEADING_ADVICE_RE = re.compile(r"^(?:можно|стоит|нужно|надо|следует)\b")
_POLITENESS_RE = re.compile(r"[\s,]*\bпожалуйста\b[\s,]*", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"[,\.!\?;:]+")


def _watch_clauses(cleaned_text: str) -> list[str]:
    """Нормализованные клаузы: действия и отрицания не связываются через знаки."""
    clauses: list[str] = []
    for part in _CLAUSE_SPLIT_RE.split(cleaned_text):
        normalized_part = normalize_text(part)
        if normalized_part:
            clauses.append(normalized_part)
    return clauses


def _is_watch_advice_clause(clause: str) -> bool:
    """Клауза-вопрос/совет («выключить ли…», «можно выключить…», «как выключить…»)."""
    return (
        _WATCH_QUESTION_RE.search(clause) is not None
        or _WATCH_LEADING_ADVICE_RE.search(clause) is not None
    )


def _is_watch_negated_clause(clause: str) -> bool:
    """Отрицание команды изменения в клаузе при наличии объекта слежения."""
    if _WATCH_OBJECT_PATTERN_RE.search(clause) is None:
        return False
    if _WATCH_CHANGE_VERB_PATTERN_RE.search(clause) is None:
        return False
    return (
        _WATCH_NEGATED_VERB_RE.search(clause) is not None
        or _WATCH_NEGATION_RE.search(clause) is not None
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

    Включение: «следи за домом», «включи/включить слежение/охрану/сигнализацию»,
    «поставь на охрану». Выключение: «перестань следить»,
    «выключи/выключить/отключить слежение», «сними с охраны», «не следи за домом».
    Вопрос: «ты следишь за домом», «слежение/охрана/сигнализация включена»,
    «включена ли сигнализация». Вопросы-советы («выключить ли слежение»,
    «можно выключить слежение», «как выключить слежение») и отрицания команд
    («не выключай слежение», «не надо выключить слежение», «нельзя выключить
    слежение», «выключить слежение нельзя», «слежение выключать нельзя»)
    действиями не считаются. Отрицание, вопрос-совет и действие проверяются
    в пределах одной клаузы (знаки препинания разделяют клаузы); вопросительный
    знак делает вопросом весь текст.
    """
    cleaned_text = _POLITENESS_RE.sub(" ", text)
    normalized = normalize_text(cleaned_text)
    clauses = _watch_clauses(cleaned_text)
    if "?" not in text:
        for clause in clauses:
            if _is_watch_negated_clause(clause) or _is_watch_advice_clause(clause):
                continue
            if _WATCH_DISABLE_RE.search(clause):
                return "disable"
            if _WATCH_ENABLE_RE.search(clause):
                return "enable"
    if _WATCH_STATUS_RE.search(normalized):
        return "status"
    return None
