"""Тесты конфигурации: новые env LLM/vision/timezone, дефолты и валидация."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import TEST_PASSWORD, TEST_SECRET

from ai_house.config import Settings, SettingsError

BASE_ENV: Mapping[str, str] = {
    "WEBCHAT_PASSWORD": TEST_PASSWORD,
    "WEBCHAT_SESSION_SECRET": TEST_SECRET,
}


def settings_from(extra: Mapping[str, str]) -> Settings:
    merged = dict(BASE_ENV)
    merged.update(extra)
    return Settings.from_env(merged)


def test_llm_defaults() -> None:
    settings = settings_from({})
    assert settings.llm_api_key == ""  # пустой ключ = LLM выключена
    assert settings.llm_base_url == "https://api.deepseek.com"
    assert settings.llm_model == "deepseek-flash"
    assert settings.llm_timeout_seconds == 30.0
    assert settings.llm_max_tool_rounds == 4
    assert settings.llm_max_tokens == 1024
    assert settings.cloud_vision_cameras == frozenset()
    assert settings.house_timezone == ZoneInfo("Europe/Moscow")


def test_llm_key_custom() -> None:
    settings = settings_from({"LLM_API_KEY": "sk-not-a-real-key"})
    assert settings.llm_api_key == "sk-not-a-real-key"


def test_llm_base_url_must_be_http() -> None:
    for url in ("ftp://api.deepseek.com", "api.deepseek.com", "file:///etc"):
        with pytest.raises(SettingsError, match="LLM_BASE_URL"):
            settings_from({"LLM_BASE_URL": url})


def test_llm_base_url_custom() -> None:
    settings = settings_from({"LLM_BASE_URL": "http://localhost:8080/v1"})
    assert settings.llm_base_url == "http://localhost:8080/v1"


def test_llm_model_custom() -> None:
    settings = settings_from({"LLM_MODEL": "deepseek-chat"})
    assert settings.llm_model == "deepseek-chat"


def test_llm_timeout_validation() -> None:
    for raw in ("abc", "0", "-1"):
        with pytest.raises(SettingsError, match="LLM_TIMEOUT_SECONDS"):
            settings_from({"LLM_TIMEOUT_SECONDS": raw})
    assert settings_from({"LLM_TIMEOUT_SECONDS": "12.5"}).llm_timeout_seconds == 12.5


def test_llm_max_tool_rounds_validation() -> None:
    for raw in ("0", "11", "abc"):
        with pytest.raises(SettingsError, match="LLM_MAX_TOOL_ROUNDS"):
            settings_from({"LLM_MAX_TOOL_ROUNDS": raw})
    for raw in ("1", "10"):
        assert settings_from({"LLM_MAX_TOOL_ROUNDS": raw}).llm_max_tool_rounds == int(raw)


def test_llm_max_tokens_validation() -> None:
    for raw in ("0", "8193"):
        with pytest.raises(SettingsError, match="LLM_MAX_TOKENS"):
            settings_from({"LLM_MAX_TOKENS": raw})
    for raw in ("1", "8192"):
        assert settings_from({"LLM_MAX_TOKENS": raw}).llm_max_tokens == int(raw)


def test_llm_system_prompt_extra_defaults_empty() -> None:
    assert settings_from({}).llm_system_prompt_extra == ""
    assert settings_from({"LLM_SYSTEM_PROMPT_EXTRA": ""}).llm_system_prompt_extra == ""
    assert settings_from({"LLM_SYSTEM_PROMPT_EXTRA": "  \n\t  "}).llm_system_prompt_extra == ""


def test_llm_system_prompt_extra_trims_edges_keeps_inner_whitespace() -> None:
    settings = settings_from({"LLM_SYSTEM_PROMPT_EXTRA": "  Первая строка\n\tВторая строка  \n"})
    assert settings.llm_system_prompt_extra == "Первая строка\n\tВторая строка"


def test_llm_system_prompt_extra_length_limit() -> None:
    value = "а" * 4000
    assert settings_from({"LLM_SYSTEM_PROMPT_EXTRA": f" {value} "}).llm_system_prompt_extra == value
    too_long = "б" * 4001
    with pytest.raises(SettingsError, match="LLM_SYSTEM_PROMPT_EXTRA") as exc_info:
        settings_from({"LLM_SYSTEM_PROMPT_EXTRA": too_long})
    assert too_long not in str(exc_info.value)
    assert "б" * 20 not in str(exc_info.value)


def test_llm_system_prompt_extra_forbids_control_chars_without_leak() -> None:
    for raw in (
        "секретный\x00-текст",
        "секретный\r-текст",
        "секретный\x0b-текст",
        "секретный\x1b-текст",
        "секретный\x7f-текст",
        "секретный-текст\r",
    ):
        with pytest.raises(SettingsError, match="LLM_SYSTEM_PROMPT_EXTRA") as exc_info:
            settings_from({"LLM_SYSTEM_PROMPT_EXTRA": raw})
        assert "секретный-текст" not in str(exc_info.value)


def test_llm_system_prompt_extra_crlf_error_is_clear_without_leak() -> None:
    raw = "секретная строка\r\nвторая"
    with pytest.raises(SettingsError, match="управляющие символы") as exc_info:
        settings_from({"LLM_SYSTEM_PROMPT_EXTRA": raw})
    assert "секретная строка" not in str(exc_info.value)
    assert "вторая" not in str(exc_info.value)


def test_cloud_vision_cameras_parse() -> None:
    settings = settings_from({"CLOUD_VISION_CAMERAS": "living_room,outdoor"})
    assert settings.cloud_vision_cameras == frozenset({"living_room", "outdoor"})
    with_spaces = settings_from({"CLOUD_VISION_CAMERAS": " living_room , outdoor "})
    assert with_spaces.cloud_vision_cameras == frozenset({"living_room", "outdoor"})
    with_cat = settings_from({"CLOUD_VISION_CAMERAS": "living_room,living_room_cat,outdoor"})
    assert with_cat.cloud_vision_cameras == frozenset({"living_room", "living_room_cat", "outdoor"})
    with_coop = settings_from({"CLOUD_VISION_CAMERAS": "living_room,living_room_cat,outdoor,coop"})
    assert with_coop.cloud_vision_cameras == frozenset(
        {"living_room", "living_room_cat", "outdoor", "coop"}
    )


def test_cloud_vision_cameras_empty_by_default() -> None:
    assert settings_from({}).cloud_vision_cameras == frozenset()
    assert settings_from({"CLOUD_VISION_CAMERAS": ""}).cloud_vision_cameras == frozenset()


def test_cloud_vision_cameras_unknown_camera() -> None:
    with pytest.raises(SettingsError, match="CLOUD_VISION_CAMERAS"):
        settings_from({"CLOUD_VISION_CAMERAS": "kitchen"})


def test_cloud_vision_cameras_deduplicate() -> None:
    settings = settings_from({"CLOUD_VISION_CAMERAS": "outdoor,outdoor"})
    assert settings.cloud_vision_cameras == frozenset({"outdoor"})


def test_house_timezone_invalid() -> None:
    with pytest.raises(SettingsError, match="HOUSE_TIMEZONE"):
        settings_from({"HOUSE_TIMEZONE": "Mars/Olympus"})


def test_house_timezone_custom() -> None:
    settings = settings_from({"HOUSE_TIMEZONE": "Asia/Omsk"})
    assert settings.house_timezone == ZoneInfo("Asia/Omsk")


def test_settings_error_message_has_no_secrets() -> None:
    try:
        settings_from({"LLM_API_KEY": "sk-secret-value", "HOUSE_TIMEZONE": "Bad/Zone"})
    except SettingsError as exc:
        assert "sk-secret-value" not in str(exc)
    else:
        raise AssertionError("ожидался SettingsError")


def test_llm_api_key_ascii_validation() -> None:
    for key in ("sk key", "sk\tkey", "sk\nkey", "sk-key\x7f", "sk-ключ"):
        with pytest.raises(SettingsError, match="LLM_API_KEY") as exc_info:
            settings_from({"LLM_API_KEY": key})
        assert key not in str(exc_info.value)  # значение ключа не попадает в сообщение


def test_telegram_defaults() -> None:
    settings = settings_from({})
    assert settings.telegram_bot_token == ""  # пустой токен = Telegram выключен
    assert settings.telegram_allowed_user_ids == frozenset()
    assert settings.telegram_proxy_url == ""
    assert settings.telegram_api_base_url == "https://api.telegram.org"
    assert settings.telegram_poll_timeout_seconds == 25


def test_telegram_token_and_ids_valid() -> None:
    settings = settings_from(
        {"TELEGRAM_BOT_TOKEN": "123456:ABC-DEF", "TELEGRAM_ALLOWED_USER_IDS": "111, 222"}
    )
    assert settings.telegram_bot_token == "123456:ABC-DEF"
    assert settings.telegram_allowed_user_ids == frozenset({111, 222})


def test_telegram_token_with_space_invalid() -> None:
    with pytest.raises(SettingsError, match="TELEGRAM_BOT_TOKEN"):
        settings_from({"TELEGRAM_BOT_TOKEN": "123 456", "TELEGRAM_ALLOWED_USER_IDS": "111"})


def test_telegram_token_non_ascii_invalid() -> None:
    with pytest.raises(SettingsError, match="TELEGRAM_BOT_TOKEN"):
        settings_from({"TELEGRAM_BOT_TOKEN": "токен-бота", "TELEGRAM_ALLOWED_USER_IDS": "111"})


def test_telegram_token_control_char_invalid() -> None:
    with pytest.raises(SettingsError, match="TELEGRAM_BOT_TOKEN"):
        settings_from({"TELEGRAM_BOT_TOKEN": "123\n456", "TELEGRAM_ALLOWED_USER_IDS": "111"})


def test_telegram_token_error_message_has_no_token() -> None:
    try:
        settings_from({"TELEGRAM_BOT_TOKEN": "123 456", "TELEGRAM_ALLOWED_USER_IDS": "111"})
    except SettingsError as exc:
        assert "123 456" not in str(exc)
    else:
        raise AssertionError("ожидался SettingsError")


def test_telegram_token_without_ids_invalid() -> None:
    with pytest.raises(SettingsError, match="TELEGRAM_ALLOWED_USER_IDS"):
        settings_from({"TELEGRAM_BOT_TOKEN": "123456:ABC-DEF"})


def test_telegram_ids_invalid() -> None:
    for raw in ("abc", "-1", "+1", "1.5", "1_0", "0"):
        with pytest.raises(SettingsError, match="TELEGRAM_ALLOWED_USER_IDS"):
            settings_from(
                {"TELEGRAM_BOT_TOKEN": "123456:ABC-DEF", "TELEGRAM_ALLOWED_USER_IDS": raw}
            )


def test_telegram_ids_empty_elements_ignored() -> None:
    settings = settings_from(
        {"TELEGRAM_BOT_TOKEN": "123456:ABC-DEF", "TELEGRAM_ALLOWED_USER_IDS": ", 111 ,,"}
    )
    assert settings.telegram_allowed_user_ids == frozenset({111})


def test_telegram_ids_validated_even_without_token() -> None:
    with pytest.raises(SettingsError, match="TELEGRAM_ALLOWED_USER_IDS"):
        settings_from({"TELEGRAM_ALLOWED_USER_IDS": "abc"})


def test_telegram_proxy_url_invalid() -> None:
    for url in ("socks5://10.77.0.1:1080", "10.77.0.1:8888", "ftp://x"):
        with pytest.raises(SettingsError, match="TELEGRAM_PROXY_URL"):
            settings_from({"TELEGRAM_PROXY_URL": url})


def test_telegram_proxy_url_valid() -> None:
    settings = settings_from({"TELEGRAM_PROXY_URL": "http://10.77.0.1:8888"})
    assert settings.telegram_proxy_url == "http://10.77.0.1:8888"


def test_telegram_api_base_url_validation() -> None:
    assert (
        settings_from({"TELEGRAM_API_BASE_URL": "http://localhost:8081"}).telegram_api_base_url
        == "http://localhost:8081"
    )
    with pytest.raises(SettingsError, match="TELEGRAM_API_BASE_URL"):
        settings_from({"TELEGRAM_API_BASE_URL": "ftp://api.telegram.org"})


def test_telegram_poll_timeout_validation() -> None:
    for raw in ("abc", "0", "-1", "61"):
        with pytest.raises(SettingsError, match="TELEGRAM_POLL_TIMEOUT_SECONDS"):
            settings_from({"TELEGRAM_POLL_TIMEOUT_SECONDS": raw})
    for raw in ("1", "60"):
        settings = settings_from({"TELEGRAM_POLL_TIMEOUT_SECONDS": raw})
        assert settings.telegram_poll_timeout_seconds == int(raw)


# --- PostgreSQL ---


def test_postgres_defaults() -> None:
    settings = settings_from({})
    assert settings.postgres_host == "postgres"
    assert settings.postgres_port == 5432
    assert settings.postgres_db == "ai_house"
    assert settings.postgres_user == "ai_house"
    assert settings.postgres_password == ""  # пусто — БД не настроена
    assert settings.postgres_command_timeout_seconds == 3.0


def test_postgres_custom_values() -> None:
    settings = settings_from(
        {
            "POSTGRES_HOST": "db.local",
            "POSTGRES_PORT": "5433",
            "POSTGRES_DB": "house",
            "POSTGRES_USER": "house",
            "POSTGRES_PASSWORD": "secret-password",
            "POSTGRES_COMMAND_TIMEOUT_SECONDS": "5.5",
        }
    )
    assert settings.postgres_host == "db.local"
    assert settings.postgres_port == 5433
    assert settings.postgres_db == "house"
    assert settings.postgres_user == "house"
    assert settings.postgres_password == "secret-password"
    assert settings.postgres_command_timeout_seconds == 5.5


def test_postgres_empty_values_fall_back_to_defaults() -> None:
    settings = settings_from({"POSTGRES_HOST": "  ", "POSTGRES_DB": "", "POSTGRES_USER": ""})
    assert settings.postgres_host == "postgres"
    assert settings.postgres_db == "ai_house"
    assert settings.postgres_user == "ai_house"


def test_postgres_port_validation() -> None:
    for raw in ("0", "-1", "65536", "abc"):
        with pytest.raises(SettingsError, match="POSTGRES_PORT"):
            settings_from({"POSTGRES_PORT": raw})
    for raw in ("1", "5432", "65535"):
        assert settings_from({"POSTGRES_PORT": raw}).postgres_port == int(raw)


def test_postgres_command_timeout_validation() -> None:
    for raw in ("abc", "0", "-1"):
        with pytest.raises(SettingsError, match="POSTGRES_COMMAND_TIMEOUT_SECONDS"):
            settings_from({"POSTGRES_COMMAND_TIMEOUT_SECONDS": raw})
    assert (
        settings_from({"POSTGRES_COMMAND_TIMEOUT_SECONDS": "2"}).postgres_command_timeout_seconds
        == 2.0
    )


def test_postgres_empty_password_is_valid() -> None:
    # Пустой пароль — это «БД не настроена», а не ошибка конфигурации.
    assert settings_from({"POSTGRES_PASSWORD": ""}).postgres_password == ""


def test_postgres_error_messages_have_no_password() -> None:
    try:
        settings_from({"POSTGRES_PORT": "abc", "POSTGRES_PASSWORD": "secret-password"})
    except SettingsError as exc:
        assert "secret-password" not in str(exc)
    else:
        raise AssertionError("ожидался SettingsError")


# --- Уведомления Frigate (воркер frigate_notifier) ---


def test_frigate_notify_defaults() -> None:
    settings = settings_from({})
    assert settings.frigate_notify_enabled is True
    assert settings.frigate_notify_poll_seconds == 2.0
    assert settings.frigate_notify_cameras == ("living_room", "outdoor")
    assert settings.frigate_notify_labels[:5] == ("person", "bicycle", "car", "motorcycle", "bus")
    assert "suitcase" in settings.frigate_notify_labels
    assert len(settings.frigate_notify_labels) == 19
    assert "truck" not in settings.frigate_notify_labels
    assert settings.frigate_notify_max_event_age_seconds == 180.0
    assert settings.frigate_notify_snapshot_wait_seconds == 10.0
    assert settings.frigate_notify_retention_days == 30
    assert settings.frigate_notify_max_attempts == 5
    assert settings.frigate_notify_event_max_seconds == 60
    assert settings.frigate_notify_video_min_seconds == 5.0
    assert settings.frigate_notify_video_delay_seconds == 12.0
    assert settings.frigate_notify_video_max_bytes == 52_428_800


def test_frigate_notify_episode_settings_custom_values() -> None:
    settings = settings_from(
        {
            "FRIGATE_NOTIFY_EVENT_MAX_SECONDS": "120",
            "FRIGATE_NOTIFY_VIDEO_MIN_SECONDS": "3.5",
            "FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS": "20",
            "FRIGATE_NOTIFY_VIDEO_MAX_BYTES": "104857600",
        }
    )
    assert settings.frigate_notify_event_max_seconds == 120
    assert settings.frigate_notify_video_min_seconds == 3.5
    assert settings.frigate_notify_video_delay_seconds == 20.0
    assert settings.frigate_notify_video_max_bytes == 104_857_600


def test_frigate_notify_event_max_seconds_validation() -> None:
    for raw in ("abc", "9", "3601", "0", "-1", "1.5"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_EVENT_MAX_SECONDS"):
            settings_from({"FRIGATE_NOTIFY_EVENT_MAX_SECONDS": raw})
    assert (
        settings_from({"FRIGATE_NOTIFY_EVENT_MAX_SECONDS": "10"}).frigate_notify_event_max_seconds
        == 10
    )
    assert (
        settings_from({"FRIGATE_NOTIFY_EVENT_MAX_SECONDS": "3600"}).frigate_notify_event_max_seconds
        == 3600
    )


def test_frigate_notify_video_min_seconds_validation_allows_zero() -> None:
    assert (
        settings_from({"FRIGATE_NOTIFY_VIDEO_MIN_SECONDS": "0"}).frigate_notify_video_min_seconds
        == 0.0
    )
    for raw in ("abc", "-1", "600.1", "601"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_VIDEO_MIN_SECONDS"):
            settings_from({"FRIGATE_NOTIFY_VIDEO_MIN_SECONDS": raw})


def test_frigate_notify_video_delay_seconds_validation_allows_zero() -> None:
    assert (
        settings_from(
            {"FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS": "0"}
        ).frigate_notify_video_delay_seconds
        == 0.0
    )
    for raw in ("abc", "-0.5", "120.1", "121"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS"):
            settings_from({"FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS": raw})


def test_frigate_notify_video_max_bytes_validation() -> None:
    for raw in ("abc", "1048575", "524288001", "0", "-1", "1.5"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_VIDEO_MAX_BYTES"):
            settings_from({"FRIGATE_NOTIFY_VIDEO_MAX_BYTES": raw})
    assert (
        settings_from({"FRIGATE_NOTIFY_VIDEO_MAX_BYTES": "1048576"}).frigate_notify_video_max_bytes
        == 1_048_576
    )


def test_frigate_notify_enabled_bool_parse() -> None:
    assert settings_from({"FRIGATE_NOTIFY_ENABLED": "false"}).frigate_notify_enabled is False
    assert settings_from({"FRIGATE_NOTIFY_ENABLED": "0"}).frigate_notify_enabled is False
    assert settings_from({"FRIGATE_NOTIFY_ENABLED": "true"}).frigate_notify_enabled is True
    assert settings_from({"FRIGATE_NOTIFY_ENABLED": ""}).frigate_notify_enabled is True
    with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_ENABLED"):
        settings_from({"FRIGATE_NOTIFY_ENABLED": "maybe"})


def test_frigate_notify_poll_seconds_validation() -> None:
    for raw in ("abc", "0.4", "60.1", "0", "-1"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_POLL_SECONDS"):
            settings_from({"FRIGATE_NOTIFY_POLL_SECONDS": raw})
    for raw in ("0.5", "2", "60"):
        assert settings_from(
            {"FRIGATE_NOTIFY_POLL_SECONDS": raw}
        ).frigate_notify_poll_seconds == float(raw)


def test_frigate_notify_cameras_parse() -> None:
    settings = settings_from({"FRIGATE_NOTIFY_CAMERAS": "Living_Room , OUTDOOR"})
    assert settings.frigate_notify_cameras == ("living_room", "outdoor")
    # дубликаты схлопываются, порядок сохраняется
    assert settings_from(
        {"FRIGATE_NOTIFY_CAMERAS": "outdoor,outdoor,living_room"}
    ).frigate_notify_cameras == (
        "outdoor",
        "living_room",
    )


def test_frigate_notify_cameras_empty_is_error() -> None:
    for raw in ("", "  ", ","):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_CAMERAS"):
            settings_from({"FRIGATE_NOTIFY_CAMERAS": raw})


def test_frigate_notify_labels_parse_and_empty_error() -> None:
    settings = settings_from({"FRIGATE_NOTIFY_LABELS": "Person, CAT ,dog"})
    assert settings.frigate_notify_labels == ("person", "cat", "dog")
    with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_LABELS"):
        settings_from({"FRIGATE_NOTIFY_LABELS": ""})


def test_frigate_notify_max_event_age_validation() -> None:
    for raw in ("abc", "9", "3601"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS"):
            settings_from({"FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS": raw})
    for raw in ("10", "180.5", "3600"):
        assert settings_from(
            {"FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS": raw}
        ).frigate_notify_max_event_age_seconds == float(raw)


def test_frigate_notify_snapshot_wait_validation_allows_zero() -> None:
    assert (
        settings_from(
            {"FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS": "0"}
        ).frigate_notify_snapshot_wait_seconds
        == 0.0
    )
    for raw in ("abc", "-1", "121"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS"):
            settings_from({"FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS": raw})
    assert (
        settings_from(
            {"FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS": "120"}
        ).frigate_notify_snapshot_wait_seconds
        == 120.0
    )


def test_frigate_notify_retention_days_validation() -> None:
    for raw in ("abc", "0", "366"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_RETENTION_DAYS"):
            settings_from({"FRIGATE_NOTIFY_RETENTION_DAYS": raw})
    assert settings_from({"FRIGATE_NOTIFY_RETENTION_DAYS": "7"}).frigate_notify_retention_days == 7


def test_frigate_notify_max_attempts_validation() -> None:
    for raw in ("abc", "0", "21"):
        with pytest.raises(SettingsError, match="FRIGATE_NOTIFY_MAX_ATTEMPTS"):
            settings_from({"FRIGATE_NOTIFY_MAX_ATTEMPTS": raw})
    assert settings_from({"FRIGATE_NOTIFY_MAX_ATTEMPTS": "1"}).frigate_notify_max_attempts == 1


# --- Сценарии камер (vision_scenarios) ---


def test_vision_scenarios_defaults() -> None:
    settings = settings_from({})
    assert settings.vision_scenarios_enabled is True
    assert settings.vision_scenarios_poll_seconds == 2.0
    assert settings.vision_scenarios_max_vision_calls_per_hour == 20
    assert settings.vision_scenarios_min_confidence == 0.8
    assert settings.vision_scenarios_retention_days == 30
    assert settings.vision_scenarios_max_attempts == 5
    assert settings.vision_scenarios_dwell_gap_seconds == 10.0
    assert settings.vision_scenarios_snapshot_wait_seconds == 300.0


def test_vision_scenarios_custom_values() -> None:
    settings = settings_from(
        {
            "VISION_SCENARIOS_ENABLED": "false",
            "VISION_SCENARIOS_POLL_SECONDS": "5",
            "VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR": "7",
            "VISION_SCENARIOS_MIN_CONFIDENCE": "0.65",
            "VISION_SCENARIOS_RETENTION_DAYS": "14",
            "VISION_SCENARIOS_MAX_ATTEMPTS": "3",
            "VISION_SCENARIOS_DWELL_GAP_SECONDS": "15.5",
            "VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS": "45",
        }
    )
    assert settings.vision_scenarios_enabled is False
    assert settings.vision_scenarios_poll_seconds == 5.0
    assert settings.vision_scenarios_max_vision_calls_per_hour == 7
    assert settings.vision_scenarios_min_confidence == 0.65
    assert settings.vision_scenarios_retention_days == 14
    assert settings.vision_scenarios_max_attempts == 3
    assert settings.vision_scenarios_dwell_gap_seconds == 15.5
    assert settings.vision_scenarios_snapshot_wait_seconds == 45.0


def test_vision_scenarios_validation() -> None:
    with pytest.raises(SettingsError, match="VISION_SCENARIOS_ENABLED"):
        settings_from({"VISION_SCENARIOS_ENABLED": "maybe"})
    for raw in ("abc", "0.4", "60.1", "0", "-1"):
        with pytest.raises(SettingsError, match="VISION_SCENARIOS_POLL_SECONDS"):
            settings_from({"VISION_SCENARIOS_POLL_SECONDS": raw})
    for raw in ("abc", "0", "1001", "1.5"):
        with pytest.raises(SettingsError, match="VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR"):
            settings_from({"VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR": raw})
    for raw in ("abc", "-0.1", "1.1", "nan"):
        with pytest.raises(SettingsError, match="VISION_SCENARIOS_MIN_CONFIDENCE"):
            settings_from({"VISION_SCENARIOS_MIN_CONFIDENCE": raw})
    assert (
        settings_from({"VISION_SCENARIOS_MIN_CONFIDENCE": "0"}).vision_scenarios_min_confidence
        == 0.0
    )
    for raw in ("abc", "0", "366"):
        with pytest.raises(SettingsError, match="VISION_SCENARIOS_RETENTION_DAYS"):
            settings_from({"VISION_SCENARIOS_RETENTION_DAYS": raw})
    for raw in ("abc", "0", "21"):
        with pytest.raises(SettingsError, match="VISION_SCENARIOS_MAX_ATTEMPTS"):
            settings_from({"VISION_SCENARIOS_MAX_ATTEMPTS": raw})
    for raw in ("abc", "0", "3601"):
        with pytest.raises(SettingsError, match="VISION_SCENARIOS_DWELL_GAP_SECONDS"):
            settings_from({"VISION_SCENARIOS_DWELL_GAP_SECONDS": raw})
    for raw in ("abc", "-1", "3601"):
        with pytest.raises(SettingsError, match="VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS"):
            settings_from({"VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS": raw})
    assert (
        settings_from(
            {"VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS": "0"}
        ).vision_scenarios_snapshot_wait_seconds
        == 0.0
    )


def test_debug_log_retention_defaults() -> None:
    settings = settings_from({})
    assert settings.debug_log_retention_days == 30


def test_debug_log_retention_validation() -> None:
    assert settings_from({"DEBUG_LOG_RETENTION_DAYS": "1"}).debug_log_retention_days == 1
    assert settings_from({"DEBUG_LOG_RETENTION_DAYS": "365"}).debug_log_retention_days == 365
    for raw in ("abc", "0", "-1", "366", "1.5"):
        with pytest.raises(SettingsError, match="DEBUG_LOG_RETENTION_DAYS"):
            settings_from({"DEBUG_LOG_RETENTION_DAYS": raw})


def test_conversation_retention_defaults_and_validation() -> None:
    assert settings_from({}).conversation_retention_days == 30
    assert settings_from({"CONVERSATION_RETENTION_DAYS": "1"}).conversation_retention_days == 1
    assert settings_from({"CONVERSATION_RETENTION_DAYS": "365"}).conversation_retention_days == 365
    for raw in ("abc", "0", "-1", "366", "1.5"):
        with pytest.raises(SettingsError, match="CONVERSATION_RETENTION_DAYS"):
            settings_from({"CONVERSATION_RETENTION_DAYS": raw})


def test_notification_events_retention_defaults_and_validation() -> None:
    assert settings_from({}).notification_events_retention_days == 30
    assert (
        settings_from(
            {"NOTIFICATION_EVENTS_RETENTION_DAYS": "1"}
        ).notification_events_retention_days
        == 1
    )
    assert (
        settings_from(
            {"NOTIFICATION_EVENTS_RETENTION_DAYS": "365"}
        ).notification_events_retention_days
        == 365
    )
    for raw in ("abc", "0", "-1", "366", "1.5"):
        with pytest.raises(SettingsError, match="NOTIFICATION_EVENTS_RETENTION_DAYS"):
            settings_from({"NOTIFICATION_EVENTS_RETENTION_DAYS": raw})


# --- Голосовой хост-агент (voice_client) ---


def test_voice_agent_defaults() -> None:
    settings = settings_from({})
    assert settings.voice_agent_socket == "/run/voice-agent/agent.sock"
    assert settings.voice_agent_token == ""
    assert settings.voice_agent_timeout_seconds == 45.0
    assert settings.voice_agent_play_timeout_seconds == 180.0


def test_voice_agent_custom_values() -> None:
    settings = settings_from(
        {
            "VOICE_AGENT_SOCKET": "/run/custom/voice.sock",
            "VOICE_AGENT_TOKEN": "voice-token-123",
            "VOICE_AGENT_TIMEOUT_SECONDS": "2.5",
            "VOICE_AGENT_PLAY_TIMEOUT_SECONDS": "45",
        }
    )
    assert settings.voice_agent_socket == "/run/custom/voice.sock"
    assert settings.voice_agent_token == "voice-token-123"
    assert settings.voice_agent_timeout_seconds == 2.5
    assert settings.voice_agent_play_timeout_seconds == 45.0


def test_voice_agent_socket_validation() -> None:
    for raw in ("relative.sock", "/tmp/voice agent.sock", "/tmp/voice\n.sock"):
        with pytest.raises(SettingsError, match="VOICE_AGENT_SOCKET"):
            settings_from({"VOICE_AGENT_SOCKET": raw})
    assert (
        settings_from({"VOICE_AGENT_SOCKET": "  "}).voice_agent_socket
        == "/run/voice-agent/agent.sock"
    )


def test_voice_agent_token_validation_and_no_secret_leak() -> None:
    for token in ("токен", "bad token", "line\nbreak"):
        with pytest.raises(SettingsError, match="VOICE_AGENT_TOKEN") as exc_info:
            settings_from({"VOICE_AGENT_TOKEN": token})
        assert token not in str(exc_info.value)


def test_voice_agent_timeouts_validation() -> None:
    for raw in ("abc", "0", "-1", "0.05", "300.1", "nan"):
        with pytest.raises(SettingsError, match="VOICE_AGENT_TIMEOUT_SECONDS"):
            settings_from({"VOICE_AGENT_TIMEOUT_SECONDS": raw})
    for raw in ("abc", "0", "-1", "0.05", "600.1", "inf"):
        with pytest.raises(SettingsError, match="VOICE_AGENT_PLAY_TIMEOUT_SECONDS"):
            settings_from({"VOICE_AGENT_PLAY_TIMEOUT_SECONDS": raw})
    assert (
        settings_from(
            {
                "VOICE_AGENT_TIMEOUT_SECONDS": "0.1",
                "VOICE_AGENT_PLAY_TIMEOUT_SECONDS": "600",
            }
        ).voice_agent_play_timeout_seconds
        == 600.0
    )


# --- Голосовые уведомления (TTS, доставки, агент) ---

VOICE_ENABLED_ENV: Mapping[str, str] = {
    "VOICE_NOTIFY_ENABLED": "true",
    "VOICE_AGENT_TOKEN": "voice-token-123",
    "VOICE_BLUETOOTH_MAC": "aa:bb:cc:dd:ee:ff",
}


def test_voice_notify_defaults() -> None:
    settings = settings_from({})
    assert settings.voice_notify_enabled is False
    assert settings.voice_notify_poll_seconds == 2.0
    assert settings.voice_bluetooth_mac == ""
    assert settings.voice_audio_sink == ""
    assert settings.voice_tts_model_id == "v5_6_ru"
    assert settings.voice_tts_model_path == "/models/silero/v5_6_ru.pt"
    assert settings.voice_tts_speaker == "baya"
    assert settings.voice_tts_sample_rate == 48000
    assert settings.voice_tts_threads == 1
    assert settings.voice_tts_max_text_length == 500
    assert settings.voice_chat_max_text_length == 1000
    assert settings.voice_delivery_max_attempts == 5
    assert settings.voice_delivery_max_age_seconds == 300.0
    assert settings.voice_chat_max_age_seconds == 120.0
    assert settings.voice_message_retention_days == 30
    assert settings.voice_max_wav_bytes == 16 * 1024 * 1024
    assert settings.voice_max_wav_duration_seconds == 120.0


def test_voice_notify_custom_values_and_mac_normalized() -> None:
    settings = settings_from(
        {
            **VOICE_ENABLED_ENV,
            "VOICE_NOTIFY_POLL_SECONDS": "5.5",
            "VOICE_BLUETOOTH_MAC": "aa:bb:cc:dd:ee:01",
            "VOICE_AUDIO_SINK": "bluez_output.AA_BB_CC_DD_EE_01.1",
            "VOICE_TTS_MODEL_ID": "v5_6_ru",
            "VOICE_TTS_MODEL_PATH": "/models/custom/model.pt",
            "VOICE_TTS_SPEAKER": "aidar",
            "VOICE_TTS_SAMPLE_RATE": "24000",
            "VOICE_TTS_THREADS": "4",
            "VOICE_TTS_MAX_TEXT_LENGTH": "200",
            "VOICE_CHAT_MAX_TEXT_LENGTH": "750",
            "VOICE_DELIVERY_MAX_ATTEMPTS": "3",
            "VOICE_DELIVERY_MAX_AGE_SECONDS": "60",
            "VOICE_CHAT_MAX_AGE_SECONDS": "90",
            "VOICE_MESSAGE_RETENTION_DAYS": "14",
            "VOICE_MAX_WAV_BYTES": "2048",
            "VOICE_MAX_WAV_DURATION_SECONDS": "5.5",
        }
    )
    assert settings.voice_notify_enabled is True
    assert settings.voice_notify_poll_seconds == 5.5
    assert settings.voice_bluetooth_mac == "AA:BB:CC:DD:EE:01"
    assert settings.voice_audio_sink == "bluez_output.AA_BB_CC_DD_EE_01.1"
    assert settings.voice_tts_model_path == "/models/custom/model.pt"
    assert settings.voice_tts_speaker == "aidar"
    assert settings.voice_tts_sample_rate == 24000
    assert settings.voice_tts_threads == 4
    assert settings.voice_tts_max_text_length == 200
    assert settings.voice_chat_max_text_length == 750
    assert settings.voice_delivery_max_attempts == 3
    assert settings.voice_delivery_max_age_seconds == 60.0
    assert settings.voice_chat_max_age_seconds == 90.0
    assert settings.voice_message_retention_days == 14
    assert settings.voice_max_wav_bytes == 2048
    assert settings.voice_max_wav_duration_seconds == 5.5


def test_voice_notify_requires_token_and_mac_when_enabled() -> None:
    with pytest.raises(SettingsError, match="VOICE_AGENT_TOKEN"):
        settings_from({**VOICE_ENABLED_ENV, "VOICE_AGENT_TOKEN": ""})
    with pytest.raises(SettingsError, match="VOICE_BLUETOOTH_MAC"):
        settings_from({**VOICE_ENABLED_ENV, "VOICE_BLUETOOTH_MAC": ""})
    # Без включения токен/MAC не обязательны; допустимый минимум проходит.
    assert settings_from({}).voice_notify_enabled is False
    assert settings_from(VOICE_ENABLED_ENV).voice_notify_enabled is True


def test_voice_notify_enabled_without_audio_sink_is_allowed() -> None:
    for extra in ({}, {"VOICE_AUDIO_SINK": ""}):
        settings = settings_from({**VOICE_ENABLED_ENV, **extra})
        assert settings.voice_notify_enabled is True
        assert settings.voice_audio_sink == ""


def test_voice_notify_validation_ranges_and_formats() -> None:
    for raw in ("maybe", "2"):
        with pytest.raises(SettingsError, match="VOICE_NOTIFY_ENABLED"):
            settings_from({"VOICE_NOTIFY_ENABLED": raw})
    for raw in ("abc", "0.4", "60.1", "0", "-1"):
        with pytest.raises(SettingsError, match="VOICE_NOTIFY_POLL_SECONDS"):
            settings_from({"VOICE_NOTIFY_POLL_SECONDS": raw})
    for raw in ("AA:BB:CC:DD:EE", "AA-BB-CC-DD-EE-FF", "zz:bb:cc:dd:ee:ff", "AA:BB:CC:DD:EE:FF:00"):
        with pytest.raises(SettingsError, match="VOICE_BLUETOOTH_MAC"):
            settings_from({"VOICE_BLUETOOTH_MAC": raw})
    for raw in ("bad sink", "sink;rm", "имя"):
        with pytest.raises(SettingsError, match="VOICE_AUDIO_SINK"):
            settings_from({"VOICE_AUDIO_SINK": raw})
    for raw in ("../model", "v5 model", "a/b"):
        with pytest.raises(SettingsError, match="VOICE_TTS_MODEL_ID"):
            settings_from({"VOICE_TTS_MODEL_ID": raw})
    for raw in ("relative/model.pt", "/models/bad path.pt", "/models/bad\npath.pt"):
        with pytest.raises(SettingsError, match="VOICE_TTS_MODEL_PATH"):
            settings_from({"VOICE_TTS_MODEL_PATH": raw})
    for raw in ("Baya", "baya!", "очень_длинный_голос_больше_тридцати_двух_символов"):
        with pytest.raises(SettingsError, match="VOICE_TTS_SPEAKER"):
            settings_from({"VOICE_TTS_SPEAKER": raw})
    for raw in ("44100", "16000", "0", "abc"):
        with pytest.raises(SettingsError, match="VOICE_TTS_SAMPLE_RATE"):
            settings_from({"VOICE_TTS_SAMPLE_RATE": raw})
    for raw in ("8000", "24000", "48000"):
        assert settings_from({"VOICE_TTS_SAMPLE_RATE": raw}).voice_tts_sample_rate == int(raw)
    for raw in ("0", "-1", "17", "1.5"):
        with pytest.raises(SettingsError, match="VOICE_TTS_THREADS"):
            settings_from({"VOICE_TTS_THREADS": raw})
    for raw in ("0", "5001", "abc"):
        with pytest.raises(SettingsError, match="VOICE_TTS_MAX_TEXT_LENGTH"):
            settings_from({"VOICE_TTS_MAX_TEXT_LENGTH": raw})
    for raw in ("0", "5001", "abc"):
        with pytest.raises(SettingsError, match="VOICE_CHAT_MAX_TEXT_LENGTH"):
            settings_from({"VOICE_CHAT_MAX_TEXT_LENGTH": raw})
    for raw in ("1", "5000"):
        assert settings_from({"VOICE_CHAT_MAX_TEXT_LENGTH": raw}).voice_chat_max_text_length == int(
            raw
        )
    # Серверный .env с VOICE_TTS_MAX_TEXT_LENGTH=500 валиден: лимит чата отдельный
    # и не требует voice_tts_max_text_length >= voice_chat_max_text_length.
    server_like = settings_from({"VOICE_TTS_MAX_TEXT_LENGTH": "500"})
    assert server_like.voice_tts_max_text_length == 500
    assert server_like.voice_chat_max_text_length == 1000
    for raw in ("0", "21", "abc"):
        with pytest.raises(SettingsError, match="VOICE_DELIVERY_MAX_ATTEMPTS"):
            settings_from({"VOICE_DELIVERY_MAX_ATTEMPTS": raw})
    for raw in ("9", "86401", "abc", "nan"):
        with pytest.raises(SettingsError, match="VOICE_DELIVERY_MAX_AGE_SECONDS"):
            settings_from({"VOICE_DELIVERY_MAX_AGE_SECONDS": raw})
    for raw in ("9", "601", "abc", "nan"):
        with pytest.raises(SettingsError, match="VOICE_CHAT_MAX_AGE_SECONDS"):
            settings_from({"VOICE_CHAT_MAX_AGE_SECONDS": raw})
    for raw in ("0", "366", "abc"):
        with pytest.raises(SettingsError, match="VOICE_MESSAGE_RETENTION_DAYS"):
            settings_from({"VOICE_MESSAGE_RETENTION_DAYS": raw})
    for raw in ("10", "600"):
        assert settings_from(
            {"VOICE_CHAT_MAX_AGE_SECONDS": raw}
        ).voice_chat_max_age_seconds == float(raw)
    for raw in ("1", "365"):
        assert settings_from(
            {"VOICE_MESSAGE_RETENTION_DAYS": raw}
        ).voice_message_retention_days == int(raw)
    for raw in ("1023", "104857601", "0", "abc"):
        with pytest.raises(SettingsError, match="VOICE_MAX_WAV_BYTES"):
            settings_from({"VOICE_MAX_WAV_BYTES": raw})
    for raw in ("1024", "16777216", "104857600"):
        assert settings_from({"VOICE_MAX_WAV_BYTES": raw}).voice_max_wav_bytes == int(raw)
    for raw in ("0.4", "600.1", "0", "abc", "nan"):
        with pytest.raises(SettingsError, match="VOICE_MAX_WAV_DURATION_SECONDS"):
            settings_from({"VOICE_MAX_WAV_DURATION_SECONDS": raw})


def test_voice_disabled_does_not_require_token_or_mac() -> None:
    settings = settings_from(
        {
            "VOICE_NOTIFY_ENABLED": "false",
            "VOICE_AGENT_TOKEN": "",
            "VOICE_BLUETOOTH_MAC": "",
        }
    )
    assert settings.voice_notify_enabled is False


def test_egg_tracker_defaults() -> None:
    settings = settings_from({})
    assert settings.egg_tracker_enabled is False
    assert settings.egg_camera == "coop"
    assert settings.egg_zone == "nest"
    assert settings.egg_poll_seconds == 5.0
    assert settings.egg_quiet_seconds == 120.0
    assert settings.egg_retry_seconds == 300.0
    assert settings.egg_min_confidence == 0.7
    assert settings.egg_max_vision_calls_per_hour == 20
    assert settings.egg_idle_count_hours == 6.0
    assert settings.egg_night_recount_hour == 23
    assert settings.egg_retention_days == 30
    assert settings.egg_photo_max_attempts == 10
    assert settings.egg_photo_dir == "/srv/ai-house/data/eggs"
    assert settings.egg_vision_prompt == ""
    assert settings.egg_vision_crop == (0.41, 0.21, 0.82, 0.93)
    assert settings.egg_vision_max_side == 1024


def test_egg_vision_crop_empty_disables_crop() -> None:
    assert settings_from({"EGG_VISION_CROP": ""}).egg_vision_crop is None
    assert settings_from({"EGG_VISION_CROP": "   "}).egg_vision_crop is None
    assert settings_from({"EGG_VISION_MAX_SIDE": " "}).egg_vision_max_side == 1024
    assert settings_from({"EGG_VISION_CROP": "0.1,0.2,0.6,0.8"}).egg_vision_crop == (
        0.1,
        0.2,
        0.6,
        0.8,
    )
    assert settings_from({"EGG_VISION_MAX_SIDE": "128"}).egg_vision_max_side == 128
    assert settings_from({"EGG_VISION_MAX_SIDE": "4096"}).egg_vision_max_side == 4096


def test_egg_tracker_custom_values() -> None:
    settings = settings_from(
        {
            "EGG_TRACKER_ENABLED": "true",
            "CLOUD_VISION_CAMERAS": "coop",
            "EGG_CAMERA": "coop",
            "EGG_ZONE": "nest_2",
            "EGG_POLL_SECONDS": "1.5",
            "EGG_QUIET_SECONDS": "0",
            "EGG_RETRY_SECONDS": "60",
            "EGG_MIN_CONFIDENCE": "0.65",
            "EGG_MAX_VISION_CALLS_PER_HOUR": "7",
            "EGG_IDLE_COUNT_HOURS": "12.5",
            "EGG_NIGHT_RECOUNT_HOUR": "0",
            "EGG_RETENTION_DAYS": "14",
            "EGG_PHOTO_MAX_ATTEMPTS": "4",
            "EGG_PHOTO_DIR": "/tmp/eggs",
            "EGG_VISION_PROMPT": "  Первая строка\nВторая\tстрока  ",
            "EGG_VISION_CROP": " 0.1, 0.2, 0.6, 0.8 ",
            "EGG_VISION_MAX_SIDE": "512",
        }
    )
    assert settings.egg_tracker_enabled is True
    assert settings.egg_zone == "nest_2"
    assert settings.egg_poll_seconds == 1.5
    assert settings.egg_quiet_seconds == 0.0
    assert settings.egg_retry_seconds == 60.0
    assert settings.egg_min_confidence == 0.65
    assert settings.egg_max_vision_calls_per_hour == 7
    assert settings.egg_idle_count_hours == 12.5
    assert settings.egg_night_recount_hour == 0
    assert settings.egg_retention_days == 14
    assert settings.egg_photo_max_attempts == 4
    assert settings.egg_photo_dir == "/tmp/eggs"
    assert settings.egg_vision_prompt == "Первая строка\nВторая\tстрока"
    assert settings.egg_vision_crop == (0.1, 0.2, 0.6, 0.8)
    assert settings.egg_vision_max_side == 512
    assert settings_from({"EGG_NIGHT_RECOUNT_HOUR": "23"}).egg_night_recount_hour == 23


def test_egg_tracker_validation() -> None:
    with pytest.raises(SettingsError, match="EGG_TRACKER_ENABLED"):
        settings_from({"EGG_TRACKER_ENABLED": "maybe"})
    with pytest.raises(SettingsError, match="EGG_CAMERA"):
        settings_from({"EGG_CAMERA": "unknown_cam"})
    for raw in ("", "a b", "../nest", "x" * 65):
        if not raw:
            continue
        with pytest.raises(SettingsError, match="EGG_ZONE"):
            settings_from({"EGG_ZONE": raw})
    for name, raw in (
        ("EGG_POLL_SECONDS", "0.4"),
        ("EGG_POLL_SECONDS", "60.1"),
        ("EGG_QUIET_SECONDS", "-1"),
        ("EGG_RETRY_SECONDS", "0"),
        ("EGG_MIN_CONFIDENCE", "1.1"),
        ("EGG_MIN_CONFIDENCE", "nan"),
        ("EGG_MAX_VISION_CALLS_PER_HOUR", "0"),
        ("EGG_MAX_VISION_CALLS_PER_HOUR", "1001"),
        ("EGG_IDLE_COUNT_HOURS", "0"),
        ("EGG_NIGHT_RECOUNT_HOUR", "-1"),
        ("EGG_NIGHT_RECOUNT_HOUR", "24"),
        ("EGG_RETENTION_DAYS", "0"),
        ("EGG_RETENTION_DAYS", "366"),
        ("EGG_PHOTO_MAX_ATTEMPTS", "0"),
        ("EGG_PHOTO_MAX_ATTEMPTS", "1001"),
        ("EGG_PHOTO_MAX_ATTEMPTS", "abc"),
        ("EGG_PHOTO_DIR", "relative/path"),
        ("EGG_PHOTO_DIR", "/path with space"),
        ("EGG_VISION_CROP", "0.1,0.2,0.6"),
        ("EGG_VISION_CROP", "0.1,0.2,0.6,0.8,0.9"),
        ("EGG_VISION_CROP", "a,0.2,0.6,0.8"),
        ("EGG_VISION_CROP", "0.1,0.2,nan,0.8"),
        ("EGG_VISION_CROP", "0.1,0.2,inf,0.8"),
        ("EGG_VISION_CROP", "-0.1,0.2,0.6,0.8"),
        ("EGG_VISION_CROP", "0.1,0.2,1.1,0.8"),
        ("EGG_VISION_CROP", "0.6,0.2,0.5,0.8"),
        ("EGG_VISION_CROP", "0.1,0.8,0.6,0.8"),
        ("EGG_VISION_CROP", "0.1,0.2,0.12,0.8"),
        ("EGG_VISION_CROP", "0.1,0.2,0.6,0.23"),
        ("EGG_VISION_MAX_SIDE", "127"),
        ("EGG_VISION_MAX_SIDE", "4097"),
        ("EGG_VISION_MAX_SIDE", "abc"),
        ("EGG_VISION_MAX_SIDE", "0"),
    ):
        with pytest.raises(SettingsError, match=name):
            settings_from({name: raw})
    with pytest.raises(SettingsError, match="EGG_VISION_PROMPT"):
        settings_from({"EGG_VISION_PROMPT": "bad\r"})
    with pytest.raises(SettingsError, match="EGG_VISION_PROMPT"):
        settings_from({"EGG_VISION_PROMPT": "x" * 4001})
    # Включённый воркер требует камеру из CLOUD_VISION_CAMERAS.
    with pytest.raises(SettingsError, match="EGG_CAMERA"):
        settings_from({"EGG_TRACKER_ENABLED": "true"})
    with pytest.raises(SettingsError, match="EGG_CAMERA"):
        settings_from({"EGG_TRACKER_ENABLED": "true", "CLOUD_VISION_CAMERAS": "living_room"})
    assert (
        settings_from(
            {"EGG_TRACKER_ENABLED": "true", "CLOUD_VISION_CAMERAS": "coop"}
        ).egg_tracker_enabled
        is True
    )


def test_env_example_is_valid_for_webchat_vision_and_migrate() -> None:
    example = Path(__file__).resolve().parents[1] / ".env.example"
    env: dict[str, str] = {}
    for line in example.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        env[key.strip()] = value.strip()
    assert env["VOICE_NOTIFY_ENABLED"] == "false"
    assert env["LLM_SYSTEM_PROMPT_EXTRA"] == ""
    assert env["VOICE_TTS_MAX_TEXT_LENGTH"] == "500"
    assert env["VOICE_CHAT_MAX_TEXT_LENGTH"] == "1000"
    assert env["EGG_TRACKER_ENABLED"] == "false"
    assert env["EGG_PHOTO_MAX_ATTEMPTS"] == "10"
    assert env["EGG_VISION_CROP"] == "0.41,0.21,0.82,0.93"
    assert env["EGG_VISION_MAX_SIDE"] == "1024"
    settings = Settings.from_env(env)
    assert settings.egg_tracker_enabled is False
    assert settings.egg_camera == "coop"
    assert settings.egg_zone == "nest"
    assert settings.egg_photo_max_attempts == 10
    assert settings.egg_photo_dir == "/srv/ai-house/data/eggs"
    assert settings.egg_vision_prompt == ""
    assert settings.egg_vision_crop == (0.41, 0.21, 0.82, 0.93)
    assert settings.egg_vision_max_side == 1024
    assert settings.voice_notify_enabled is False
    assert settings.voice_agent_token == ""
    assert settings.voice_bluetooth_mac == ""
    # Общие настройки (webchat/vision/migrate) загружаются без ошибок.
    assert settings.house_timezone == ZoneInfo("Europe/Moscow")
    assert settings.postgres_password == ""
    assert settings.llm_system_prompt_extra == ""
    assert settings.conversation_retention_days == 30
    assert settings.voice_tts_max_text_length == 500
    assert settings.voice_chat_max_text_length == 1000
    assert settings.voice_chat_max_age_seconds == 120.0
    assert settings.voice_message_retention_days == 30


def test_voice_enabled_missing_token_error_does_not_leak_value() -> None:
    token = "secret-token-value"
    with pytest.raises(SettingsError, match="VOICE_AGENT_TOKEN") as exc_info:
        settings_from({**VOICE_ENABLED_ENV, "VOICE_AGENT_TOKEN": ""})
    assert token not in str(exc_info.value)
