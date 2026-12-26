"""Тесты разбора интентов: чистые функции без HTTP."""

from ai_house.intents import LIVING_ROOM, OUTDOOR, normalize_text, parse_count_request


def test_zal_question() -> None:
    assert parse_count_request("Сколько человек в зале?") is not None
    assert parse_count_request("Сколько человек в зале?").cameras == (LIVING_ROOM,)


def test_ludei_v_zale_sejchas() -> None:
    assert parse_count_request("сколько людей в зале сейчас").cameras == (LIVING_ROOM,)


def test_ulica_question() -> None:
    assert parse_count_request("Сколько человек на улице?").cameras == (OUTDOOR,)


def test_narodu_vo_dvore() -> None:
    assert parse_count_request("Сколько народу во дворе?").cameras == (OUTDOOR,)


def test_gostinaya_maps_to_living_room() -> None:
    assert parse_count_request("Сколько человек в гостиной?").cameras == (LIVING_ROOM,)
    assert parse_count_request("сколько людей в гостиную?").cameras == (LIVING_ROOM,)


def test_snaruzhi_maps_to_outdoor() -> None:
    assert parse_count_request("Сколько человек снаружи?").cameras == (OUTDOOR,)


def test_no_camera_means_both() -> None:
    assert parse_count_request("сколько человек?").cameras == (LIVING_ROOM, OUTDOOR)


def test_both_cameras() -> None:
    assert parse_count_request("Сколько человек в зале и на улице?").cameras == (
        LIVING_ROOM,
        OUTDOOR,
    )


def test_case_punctuation_and_yo() -> None:
    assert parse_count_request("Сколько Ёлочных шаров?") is None  # ё→е: "елочных"
    assert parse_count_request("СКОЛЬКО чел, в ЗАЛЕ?!").cameras == (LIVING_ROOM,)


def test_not_a_people_question() -> None:
    assert parse_count_request("включи свет в зале") is None
    assert parse_count_request("какая температура в зале") is None
    assert parse_count_request("который час?") is None
    assert parse_count_request("") is None


def test_normalize_text() -> None:
    assert normalize_text("  Сколько,   человек?!  В зале… ") == "сколько человек в зале"
    assert normalize_text("Ёлка и ёлка") == "елка и елка"
