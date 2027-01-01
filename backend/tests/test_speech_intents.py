"""Детерминированный интент для голосовой READ-команды «проверь слежение за домом»."""

from __future__ import annotations

import pytest

from ai_house.intents import parse_watch_home_request


@pytest.mark.parametrize(
    "text",
    [
        "проверь слежение за домом",
        "Нафаня, проверь слежение за домом",
        "Проверь, пожалуйста, слежение за домом",
        "проверьте охрану",
    ],
)
def test_check_watch_home_status_intent(text: str) -> None:
    assert parse_watch_home_request(text) == "status"


def test_check_intent_does_not_override_disable_or_enable() -> None:
    assert parse_watch_home_request("перестань следить за домом") == "disable"
    assert parse_watch_home_request("следи за домом") == "enable"


def test_change_watch_home_infinitive_intent() -> None:
    assert parse_watch_home_request("Нафаня, выключить слежение за домом") == "disable"
    assert parse_watch_home_request("Нафаня, включить слежение") == "enable"


def test_watch_home_voice_advice_after_wake_word_is_not_action() -> None:
    assert parse_watch_home_request("Нафаня, можно выключить слежение") is None
    assert parse_watch_home_request("Нафаня, надо включить слежение") is None
