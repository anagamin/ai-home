"""Тесты конфигурации: новые env LLM/vision/timezone, дефолты и валидация."""

from __future__ import annotations

from collections.abc import Mapping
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


def test_cloud_vision_cameras_parse() -> None:
    settings = settings_from({"CLOUD_VISION_CAMERAS": "living_room,outdoor"})
    assert settings.cloud_vision_cameras == frozenset({"living_room", "outdoor"})
    with_spaces = settings_from({"CLOUD_VISION_CAMERAS": " living_room , outdoor "})
    assert with_spaces.cloud_vision_cameras == frozenset({"living_room", "outdoor"})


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
