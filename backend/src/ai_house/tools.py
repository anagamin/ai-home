"""Инструменты LLM: count_people (детекция Frigate), describe_camera (облачный vision)
и постоянные состояния дома (get_home_states, set_watch_home).

Generic-доступа (shell/sql/http) здесь нет и быть не может: только типизированные
действия. Ошибки наружу не пробрасываются — модель получает JSON с ok=false.
"""

from __future__ import annotations

import json
import logging

from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from ai_house.frigate import CameraGateway, FrigateError
from ai_house.intents import LIVING_ROOM, OUTDOOR
from ai_house.llm import AIError, AIProvider
from ai_house.states import STATE_DEFINITIONS, WATCH_HOME, StateError, StateStore

logger = logging.getLogger(__name__)

CAMERAS = (LIVING_ROOM, OUTDOOR)
_QUESTION_MAX_LENGTH = 500

_CAMERA_HINTS = {"living_room": "зал/гостиная", "outdoor": "улица/двор"}

COUNT_PEOPLE_NAME = "count_people"
DESCRIBE_CAMERA_NAME = "describe_camera"
GET_HOME_STATES_NAME = "get_home_states"
SET_WATCH_HOME_NAME = "set_watch_home"

_STATE_UNAVAILABLE_ERROR = "Хранилище состояний недоступно"

COUNT_PEOPLE_SPEC: dict[str, object] = {
    "type": "function",
    "function": {
        "name": COUNT_PEOPLE_NAME,
        "description": (
            "Сообщает, сколько человек сейчас насчитала камера (активные события "
            "детекции «человек»). Используйте для вопросов вида «сколько человек "
            "в зале / на улице»."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "camera": {
                    "type": "string",
                    "enum": [LIVING_ROOM, OUTDOOR],
                    "description": "Камера: living_room — зал/гостиная, outdoor — улица/двор.",
                },
            },
            "required": ["camera"],
            "additionalProperties": False,
        },
    },
}


def describe_camera_spec(allowed_cameras: frozenset[str]) -> dict[str, object]:
    """Спецификация describe_camera; enum — только камеры из allowlist."""
    ordered = [camera for camera in CAMERAS if camera in allowed_cameras]
    hints = ", ".join(f"{camera} — {_CAMERA_HINTS[camera]}" for camera in ordered)
    return {
        "type": "function",
        "function": {
            "name": DESCRIBE_CAMERA_NAME,
            "description": (
                "Описывает по текущему кадру камеры, что происходит в кадре. Используйте "
                "для вопросов вида «что сейчас в зале / на улице», когда важно увидеть "
                "подробности, а не только количество людей."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "camera": {
                        "type": "string",
                        "enum": ordered,
                        "description": f"Камера: {hints}.",
                    },
                    "question": {
                        "type": "string",
                        "description": (
                            "Вопрос о том, что видно в кадре (строка до 500 символов)."
                        ),
                        "maxLength": _QUESTION_MAX_LENGTH,
                    },
                },
                "required": ["camera", "question"],
                "additionalProperties": False,
            },
        },
    }


GET_HOME_STATES_SPEC: dict[str, object] = {
    "type": "function",
    "function": {
        "name": GET_HOME_STATES_NAME,
        "description": (
            "Возвращает постоянные состояния дома (ключ, значение, время "
            "обновления). Используйте для вопросов вида «следишь ли за домом», "
            "«включена ли охрана/сигнализация»."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
}

SET_WATCH_HOME_SPEC: dict[str, object] = {
    "type": "function",
    "function": {
        "name": SET_WATCH_HOME_NAME,
        "description": (
            "Включает или выключает слежение за домом — уведомления в Telegram "
            "о детекциях Frigate (не физическая охранная система). "
            "«следи за домом»/«включи охрану» → enabled=true; "
            "«перестань следить»/«выключи охрану» → enabled=false."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "true — включить слежение, false — выключить.",
                },
            },
            "required": ["enabled"],
            "additionalProperties": False,
        },
    },
}


class SetWatchHomeArgs(BaseModel):
    """Аргументы set_watch_home: строго bool, без лишних полей."""

    enabled: StrictBool
    model_config = ConfigDict(extra="forbid")


class NoArgs(BaseModel):
    """Инструмент без параметров: любые аргументы запрещены."""

    model_config = ConfigDict(extra="forbid")


def tool_specs(cloud_vision_cameras: frozenset[str]) -> list[dict[str, object]]:
    """Спецификации инструментов для модели; describe_camera — только при непустом allowlist."""
    specs: list[dict[str, object]] = [COUNT_PEOPLE_SPEC, GET_HOME_STATES_SPEC, SET_WATCH_HOME_SPEC]
    if cloud_vision_cameras:
        specs.insert(1, describe_camera_spec(cloud_vision_cameras))
    return specs


async def execute_tool(
    name: str,
    arguments_json: str,
    *,
    frigate: CameraGateway,
    ai: AIProvider,
    cloud_vision_cameras: frozenset[str],
    states: StateStore,
) -> str:
    """Исполняет вызов инструмента и возвращает JSON-результат; исключений не бросает."""
    try:
        arguments: object = json.loads(arguments_json) if arguments_json.strip() else {}
    except ValueError:
        logger.warning("Инструмент %s: невалидный JSON аргументов", name)
        return _error_result("невалидные аргументы инструмента")
    if not isinstance(arguments, dict):
        logger.warning("Инструмент %s: аргументы не являются объектом", name)
        return _error_result("невалидные аргументы инструмента")

    if name == COUNT_PEOPLE_NAME:
        return await _count_people(arguments, frigate)
    if name == DESCRIBE_CAMERA_NAME:
        return await _describe_camera(arguments, frigate, ai, cloud_vision_cameras)
    if name == GET_HOME_STATES_NAME:
        return await _get_home_states(arguments, states)
    if name == SET_WATCH_HOME_NAME:
        return await _set_watch_home(arguments, states)
    logger.warning("Вызван неизвестный инструмент %s", name)
    return _error_result("неизвестный инструмент")


def _error_result(error: str, camera: str | None = None) -> str:
    payload: dict[str, object] = {"ok": False}
    if camera is not None:
        payload["camera"] = camera
    payload["error"] = error
    return json.dumps(payload, ensure_ascii=False)


def _camera_argument(arguments: dict[str, object]) -> str | None:
    camera = arguments.get("camera")
    return camera if isinstance(camera, str) else None


async def _count_people(arguments: dict[str, object], frigate: CameraGateway) -> str:
    camera = _camera_argument(arguments)
    if camera not in CAMERAS:
        return _error_result("неизвестная камера")
    try:
        count = await frigate.count_persons(camera)
    except FrigateError as exc:
        logger.warning("count_people: камера %s недоступна (%s)", camera, type(exc).__name__)
        return _error_result("камера недоступна или Frigate не отвечает", camera)
    return json.dumps({"ok": True, "camera": camera, "count": count}, ensure_ascii=False)


async def _describe_camera(
    arguments: dict[str, object],
    frigate: CameraGateway,
    ai: AIProvider,
    cloud_vision_cameras: frozenset[str],
) -> str:
    question = arguments.get("question")
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= _QUESTION_MAX_LENGTH:
        return _error_result("аргумент question обязателен (строка 1..500 символов)")
    camera = _camera_argument(arguments)
    # Повторная проверка allowlist: кадры в облако уходят только для разрешённых камер.
    if camera is None or camera not in cloud_vision_cameras:
        logger.warning("describe_camera: камера не разрешена allowlist'ом")
        return _error_result("камера не разрешена для облачного анализа кадров")
    try:
        frame = await frigate.get_latest_frame(camera)
    except FrigateError as exc:
        logger.warning("describe_camera: кадр %s недоступен (%s)", camera, type(exc).__name__)
        return _error_result(
            "не удалось получить кадр: камера недоступна или Frigate не отвечает", camera
        )
    try:
        description = await ai.analyze_image(frame.data, frame.mime_type, question.strip())
    except AIError as exc:
        logger.warning(
            "describe_camera: анализ кадра %s не удался (%s)", camera, type(exc).__name__
        )
        return _error_result(
            "не удалось проанализировать кадр: облачная модель недоступна или ответила ошибкой",
            camera,
        )
    return json.dumps(
        {"ok": True, "camera": camera, "description": description}, ensure_ascii=False
    )


async def _get_home_states(arguments: dict[str, object], states: StateStore) -> str:
    try:
        NoArgs.model_validate(arguments)
    except ValidationError:
        logger.warning("get_home_states: невалидные аргументы")
        return _error_result("невалидные аргументы инструмента")
    try:
        items = await states.list_states()
    except StateError as exc:
        logger.warning("get_home_states: хранилище недоступно (%s)", type(exc).__name__)
        return _error_result(_STATE_UNAVAILABLE_ERROR)
    payload: dict[str, object] = {
        "ok": True,
        "states": {
            item.key: {"value": item.value, "updated_at": item.updated_at.isoformat()}
            for item in items
        },
    }
    return json.dumps(payload, ensure_ascii=False)


async def _set_watch_home(arguments: dict[str, object], states: StateStore) -> str:
    try:
        parsed = SetWatchHomeArgs.model_validate(arguments)
    except ValidationError:
        logger.warning("set_watch_home: невалидные аргументы")
        return _error_result("невалидные аргументы инструмента")
    definition = STATE_DEFINITIONS.get(WATCH_HOME)
    if definition is None or not definition.llm_writable:
        # Реестр состояний запрещает LLM менять это состояние. Канал человека
        # (REST PATCH /api/states) этой проверкой не ограничивается.
        logger.warning("set_watch_home: состояние недоступно LLM для записи")
        return _error_result("Изменение этого состояния недоступно")
    try:
        state = await states.set_boolean(WATCH_HOME, parsed.enabled)
    except StateError as exc:
        logger.warning("set_watch_home: хранилище недоступно (%s)", type(exc).__name__)
        return _error_result(_STATE_UNAVAILABLE_ERROR)
    return json.dumps(
        {
            "ok": True,
            "state": {
                "key": state.key,
                "value": state.value,
                "updated_at": state.updated_at.isoformat(),
            },
        },
        ensure_ascii=False,
    )
