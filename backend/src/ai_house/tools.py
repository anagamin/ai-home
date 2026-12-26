"""Инструменты LLM: count_people (детекция Frigate) и describe_camera (облачный vision).

Generic-доступа (shell/sql/http) здесь нет и быть не может: только типизированные
действия над камерами. Ошибки наружу не пробрасываются — модель получает JSON с ok=false.
"""

from __future__ import annotations

import json
import logging

from ai_house.frigate import CameraGateway, FrigateError
from ai_house.intents import LIVING_ROOM, OUTDOOR
from ai_house.llm import AIError, AIProvider

logger = logging.getLogger(__name__)

CAMERAS = (LIVING_ROOM, OUTDOOR)
_QUESTION_MAX_LENGTH = 500

_CAMERA_HINTS = {"living_room": "зал/гостиная", "outdoor": "улица/двор"}

COUNT_PEOPLE_NAME = "count_people"
DESCRIBE_CAMERA_NAME = "describe_camera"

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


def tool_specs(cloud_vision_cameras: frozenset[str]) -> list[dict[str, object]]:
    """Спецификации инструментов для модели; describe_camera — только при непустом allowlist."""
    specs: list[dict[str, object]] = [COUNT_PEOPLE_SPEC]
    if cloud_vision_cameras:
        specs.append(describe_camera_spec(cloud_vision_cameras))
    return specs


async def execute_tool(
    name: str,
    arguments_json: str,
    *,
    frigate: CameraGateway,
    ai: AIProvider,
    cloud_vision_cameras: frozenset[str],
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
