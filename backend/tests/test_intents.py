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


def test_watch_home_infinitive_commands() -> None:
    for text in (
        "выключить слежение за домом",
        "отключить слежение",
        "выключить охрану",
        "выключить сигнализацию",
        "Выключить, пожалуйста, слежение за домом!",
    ):
        assert parse_watch_home_request(text) == "disable", text
    for text in (
        "включить слежение",
        "включить слежение за домом",
        "включить охрану",
        "включить сигнализацию",
        "Включить слежение!",
    ):
        assert parse_watch_home_request(text) == "enable", text


def test_watch_home_negated_commands_are_not_actions() -> None:
    for text in (
        "не выключи слежение",
        "не выключай слежение",
        "не включи слежение",
        "не включай слежение",
        "не выключай слежение за домом",
    ):
        assert parse_watch_home_request(text) is None, text
    assert parse_watch_home_request("не следи за домом") == "disable"


def test_watch_home_advice_question_is_not_action() -> None:
    for text in (
        "стоит ли выключить слежение",
        "нужно ли включать слежение",
        "Стоит ли отключить слежение за домом?",
        "Нужно ли включить слежение?",
    ):
        assert parse_watch_home_request(text) is None, text


def test_watch_home_negated_with_inserted_words_are_not_actions() -> None:
    for text in (
        "не надо выключить слежение",
        "не нужно выключить слежение",
        "не стоит выключить слежение",
        "не надо выключать слежение",
        "не нужно выключать слежение",
        "не будем выключать слежение",
        "не смей выключать слежение",
    ):
        assert parse_watch_home_request(text) is None, text


def test_watch_home_question_and_advice_forms_are_not_actions() -> None:
    for text in (
        "можно выключить слежение?",
        "стоит выключить слежение?",
        "выключить ли слежение?",
        "включить ли слежение?",
        "можно выключить слежение",
        "стоит выключить слежение",
        "нужно включить слежение",
        "надо включить слежение",
        "следует выключить слежение",
    ):
        assert parse_watch_home_request(text) is None, text


def test_watch_home_negation_is_limited_to_clause() -> None:
    assert parse_watch_home_request("не выключай свет, проверь сигнализацию") == "status"


def test_watch_home_advice_after_address_is_not_action() -> None:
    for text in (
        "Нафаня, можно выключить слежение",
        "Нафаня, надо включить слежение",
    ):
        assert parse_watch_home_request(text) is None, text


def test_watch_home_negations_with_nelzya_are_not_actions() -> None:
    for text in (
        "нельзя выключить слежение",
        "нельзя включать слежение",
        "слежение нельзя выключить",
        "выключить слежение нельзя",
        "выключи слежение нельзя",
        "слежение выключать нельзя",
        "слежение выключить нельзя",
        "включать слежение нельзя",
        "включить слежение нельзя",
        "слежение включать нельзя",
        "выключать слежение не надо",
        "слежение не нужно выключать",
        "выключить слежение не нужно",
        "включать слежение не надо",
        "слежение не надо включать",
        "выключить слежение нельзя, это опасно",
    ):
        assert parse_watch_home_request(text) is None, text


def test_watch_home_negation_does_not_suppress_action_in_other_clause() -> None:
    assert parse_watch_home_request("не выключай слежение, включи охрану") == "enable"
    assert parse_watch_home_request("выключать слежение нельзя, выключи охрану") == "disable"


def test_watch_home_explicit_commands_still_work() -> None:
    assert parse_watch_home_request("выключи слежение") == "disable"
    assert parse_watch_home_request("включи слежение") == "enable"


def test_watch_home_how_question_is_not_action() -> None:
    for text in (
        "как выключить слежение",
        "как включить слежение",
    ):
        assert parse_watch_home_request(text) is None, text
    assert parse_watch_home_request("проверь слежение") == "status"


def test_watch_home_imperfective_commands() -> None:
    for text in (
        "выключай слежение",
        "выключайте охрану",
        "отключай сигнализацию",
        "выключать слежение",
        "отключать охрану",
    ):
        assert parse_watch_home_request(text) == "disable", text
    for text in (
        "включай слежение",
        "включайте охрану",
        "включать сигнализацию",
    ):
        assert parse_watch_home_request(text) == "enable", text
    assert parse_watch_home_request("слежение за домом выключить") == "disable"
    assert parse_watch_home_request("слежение за домом включить") == "enable"


def test_watch_home_mixed_clause_keeps_watch_action() -> None:
    assert parse_watch_home_request("выключи слежение и включи музыку") == "disable"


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
