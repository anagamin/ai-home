"""Тесты разбора интентов: чистые функции без HTTP."""

from ai_house.intents import (
    LIVING_ROOM,
    OUTDOOR,
    normalize_text,
    parse_count_request,
    parse_watch_home_request,
)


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


# --- Слежение за домом (вкл/выкл/вопрос) ---


def test_watch_home_enable_phrases() -> None:
    for text in (
        "следи за домом",
        "Следи за домом, пожалуйста",
        "включи слежение",
        "включите слежение за домом",
        "включи охрану",
        "поставь на охрану",
        "поставьте дом на охрану",
        "включи сигнализацию",
        "начни следить за домом",
    ):
        assert parse_watch_home_request(text) == "enable", text


def test_watch_home_disable_phrases() -> None:
    for text in (
        "перестань следить",
        "перестань следить за домом",
        "перестаньте следить",
        "выключи слежение",
        "выключите слежение",
        "отключи слежение",
        "сними с охраны",
        "снять с охраны",
        "выключи сигнализацию",
        "выключи охрану",
        "не следи за домом",
        "хватит следить",
    ):
        assert parse_watch_home_request(text) == "disable", text


def test_watch_home_status_phrases() -> None:
    for text in (
        "ты следишь за домом",
        "следишь ли ты за домом",
        "вы следите за домом",
        "система следит за домом",
        "слежение включено",
        "охрана включена",
        "сигнализация включена",
        "включена ли сигнализация",
        "выключена ли охрана",
    ):
        assert parse_watch_home_request(text) == "status", text


def test_watch_home_not_matched() -> None:
    for text in (
        "включи свет в зале",
        "сколько человек в зале",
        "расскажи про охрану труда",
        "следи за новостями",
        "включи музыку",
        "",
    ):
        assert parse_watch_home_request(text) is None, text


def test_watch_home_normalize_applies() -> None:
    # Регистр, «ё», пунктуация не мешают распознаванию.
    assert parse_watch_home_request("СлеДи за дОмом!!!") == "enable"
    assert parse_watch_home_request("Включена ли сигнализация?") == "status"
    assert parse_watch_home_request("Перестань, пожалуйста, следить за домом") == "disable"
