"""Тесты сервиса ответов: плюрализация, форматы ok/partial/error, unknown ≠ 0."""

from __future__ import annotations

import asyncio

import pytest
from conftest import FakeCameraGateway

from ai_house.frigate import CameraUnavailableError, FrigateUnavailableError
from ai_house.service import answer_chat, plural_person


def answer(text: str, provider: FakeCameraGateway) -> str:
    return asyncio.run(answer_chat(provider, text)).reply


def status(text: str, provider: FakeCameraGateway) -> str:
    return asyncio.run(answer_chat(provider, text)).status


@pytest.mark.parametrize(
    ("count", "expected_word"),
    [
        (0, "человек"),
        (1, "человек"),
        (2, "человека"),
        (4, "человека"),
        (5, "человек"),
        (11, "человек"),
        (14, "человек"),
        (21, "человек"),
        (22, "человека"),
        (100, "человек"),
    ],
)
def test_plural_person(count: int, expected_word: str) -> None:
    assert plural_person(count) == expected_word
    reply = answer("Сколько человек в зале?", FakeCameraGateway({"living_room": count}))
    assert reply == f"Сейчас в зале: {count} {expected_word}."


def test_single_camera_ok_outdoor() -> None:
    reply = answer("Сколько человек на улице?", FakeCameraGateway({"outdoor": 2}))
    assert reply == "Сейчас на улице: 2 человека."
    assert status("Сколько человек на улице?", FakeCameraGateway({"outdoor": 2})) == "ok"


def test_both_cameras_ok() -> None:
    provider = FakeCameraGateway({"living_room": 1, "outdoor": 0})
    assert answer("сколько человек?", provider) == "Сейчас в зале: 1 человек. На улице: 0 человек."
    assert status("сколько человек?", provider) == "ok"


def test_unknown_intent_returns_hint() -> None:
    for text in ("включи свет в зале", "   ", "привет"):
        result = asyncio.run(answer_chat(FakeCameraGateway(), text))
        assert result.status == "ok"
        assert "Я пока умею только считать людей по камерам" in result.reply


def test_partial_failure() -> None:
    provider = FakeCameraGateway(
        {"living_room": 1},
        {"outdoor": CameraUnavailableError("камера outdoor не работает")},
    )
    result = asyncio.run(answer_chat(provider, "Сколько человек в зале и на улице?"))
    assert result.status == "partial"
    assert result.reply == "Сейчас в зале: 1 человек. Данные по улице сейчас недоступны."


def test_partial_failure_symmetric() -> None:
    provider = FakeCameraGateway(
        {"outdoor": 3},
        {"living_room": FrigateUnavailableError("Frigate не отвечает")},
    )
    result = asyncio.run(answer_chat(provider, "сколько человек?"))
    assert result.status == "partial"
    assert result.reply == "Сейчас на улице: 3 человека. Данные по залу сейчас недоступны."


def test_single_camera_error() -> None:
    provider = FakeCameraGateway(errors={"outdoor": CameraUnavailableError("нет камеры")})
    result = asyncio.run(answer_chat(provider, "Сколько человек на улице?"))
    assert result.status == "error"
    assert result.reply == (
        "Не удалось получить данные по улице: камера недоступна или Frigate не отвечает."
    )


def test_all_cameras_error() -> None:
    provider = FakeCameraGateway(
        errors={
            "living_room": FrigateUnavailableError("Frigate не отвечает"),
            "outdoor": CameraUnavailableError("нет камеры"),
        }
    )
    result = asyncio.run(answer_chat(provider, "сколько человек?"))
    assert result.status == "error"
    assert result.reply == (
        "Не удалось получить данные по камерам: камеры недоступны или Frigate не отвечает."
    )


def test_unavailable_is_not_zero() -> None:
    provider = FakeCameraGateway(errors={"outdoor": CameraUnavailableError("нет камеры")})
    reply = answer("Сколько человек на улице?", provider)
    assert "0" not in reply
    assert "недоступн" in reply
