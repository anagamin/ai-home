"""Формирование ответов веб-чата по детерминированным интентам (без HTTP)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from ai_house.frigate import FrigateError, PersonCountProvider
from ai_house.intents import WatchHomeAction, parse_count_request
from ai_house.states import WATCH_HOME, StateError, StateStore

logger = logging.getLogger(__name__)

ChatStatus = Literal["ok", "partial", "error"]


@dataclass(frozen=True)
class ChatAnswer:
    """Ответ чата: текст и честный статус (данных не выдумываем)."""

    reply: str
    status: ChatStatus


_HINT = (
    "Я пока умею только считать людей по камерам. Спросите, например: "
    "«Сколько человек в зале?» или «Сколько человек на улице?»"
)
_ALL_FAILED_REPLY = (
    "Не удалось получить данные по камерам: камеры недоступны или Frigate не отвечает."
)

# Формулировки для ответов по камерам.
_CAMERA_LOCATION = {"living_room": "в зале", "outdoor": "на улице"}
_CAMERA_DATIVE = {"living_room": "по залу", "outdoor": "по улице"}

# Формулировки для ответов о слежении за домом.
_WATCH_HOME_ENABLED_REPLY = (
    "Да, слежение за домом включено: уведомления о детекциях Frigate будут приходить в Telegram."
)
_WATCH_HOME_DISABLED_REPLY = "Слежение за домом выключено: уведомления приходить не будут."
_WATCH_HOME_ON_REPLY = "Да, слежение за домом включено."
_WATCH_HOME_OFF_REPLY = "Нет, слежение за домом выключено."
_WATCH_HOME_CHECK_FAILED_REPLY = (
    "Не удалось проверить состояние: хранилище состояний недоступно. Текущее состояние неизвестно."
)
_WATCH_HOME_CHANGE_FAILED_REPLY = "Не удалось изменить состояние: хранилище состояний недоступно."


def plural_person(count: int) -> str:
    """Русская плюрализация: 1/21 → «человек», 2–4/22–24 → «человека», 0/5–20/11–14 → «человек»."""
    if count % 10 == 1 and count % 100 != 11:
        return "человек"
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return "человека"
    return "человек"


async def answer_chat(provider: PersonCountProvider, text: str) -> ChatAnswer:
    """Ответ на сообщение пользователя. Нераспознанное — подсказка, ошибки — честные статусы."""
    request = parse_count_request(text)
    if request is None:
        return ChatAnswer(_HINT, "ok")

    ok_sentences: list[str] = []
    failed_cameras: list[str] = []
    for camera in request.cameras:
        try:
            count = await provider.count_persons(camera)
        except FrigateError as exc:
            # Недоступная камера — это unknown, не 0; текст пользователя не логируем.
            logger.warning("Данные по камере %s недоступны (%s)", camera, type(exc).__name__)
            failed_cameras.append(camera)
            continue
        location = _CAMERA_LOCATION[camera]
        if ok_sentences:
            # Второе и последующие предложения начинаются с заглавной, без повтора «Сейчас».
            ok_sentences.append(f"{location.capitalize()}: {count} {plural_person(count)}.")
        else:
            ok_sentences.append(f"Сейчас {location}: {count} {plural_person(count)}.")

    if not failed_cameras:
        return ChatAnswer(" ".join(ok_sentences), "ok")
    if ok_sentences:
        unavailable = " ".join(
            f"Данные {_CAMERA_DATIVE[camera]} сейчас недоступны." for camera in failed_cameras
        )
        return ChatAnswer(f"{' '.join(ok_sentences)} {unavailable}", "partial")
    if len(failed_cameras) == 1:
        camera = failed_cameras[0]
        return ChatAnswer(
            f"Не удалось получить данные {_CAMERA_DATIVE[camera]}: "
            "камера недоступна или Frigate не отвечает.",
            "error",
        )
    return ChatAnswer(_ALL_FAILED_REPLY, "error")


async def answer_watch_home(action: WatchHomeAction, states: StateStore) -> ChatAnswer:
    """Детерминированный ответ о слежении за домом по фактическому состоянию.

    Ошибки хранилища — честный статус error без выдуманных значений.
    """
    if action == "status":
        try:
            state = await states.get_state(WATCH_HOME)
        except StateError as exc:
            logger.warning("Состояние %s недоступно (%s)", WATCH_HOME, type(exc).__name__)
            return ChatAnswer(_WATCH_HOME_CHECK_FAILED_REPLY, "error")
        reply = _WATCH_HOME_ON_REPLY if state.value else _WATCH_HOME_OFF_REPLY
        return ChatAnswer(reply, "ok")
    value = action == "enable"
    try:
        state = await states.set_boolean(WATCH_HOME, value)
    except StateError as exc:
        logger.warning("Запись состояния %s не удалась (%s)", WATCH_HOME, type(exc).__name__)
        return ChatAnswer(_WATCH_HOME_CHANGE_FAILED_REPLY, "error")
    reply = _WATCH_HOME_ENABLED_REPLY if state.value else _WATCH_HOME_DISABLED_REPLY
    return ChatAnswer(reply, "ok")
