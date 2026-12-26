"""Конфигурация веб-чата: загрузка и валидация настроек из окружения."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ai_house.intents import LIVING_ROOM, OUTDOOR

_MIN_PASSWORD_LENGTH = 12
_MIN_SECRET_LENGTH = 32
_DEFAULT_TTL_SECONDS = 604_800
_DEFAULT_FRIGATE_URL = "http://frigate:5000"
_DEFAULT_FRIGATE_TIMEOUT = 3.0
_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off", ""})
_DEFAULT_LLM_BASE_URL = "https://api.deepseek.com"
_DEFAULT_LLM_MODEL = "deepseek-flash"
_DEFAULT_LLM_TIMEOUT_SECONDS = 30.0
_MIN_LLM_TOOL_ROUNDS = 1
_MAX_LLM_TOOL_ROUNDS = 10
_DEFAULT_LLM_MAX_TOOL_ROUNDS = 4
_MIN_LLM_MAX_TOKENS = 1
_MAX_LLM_MAX_TOKENS = 8192
_DEFAULT_LLM_MAX_TOKENS = 1024
_KNOWN_CAMERAS = frozenset({LIVING_ROOM, OUTDOOR})
_DEFAULT_HOUSE_TIMEZONE = "Europe/Moscow"
_DEFAULT_TELEGRAM_API_BASE_URL = "https://api.telegram.org"
_DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS = 25  # < 30, чтобы контейнер успевал останавливаться
_MIN_TELEGRAM_POLL_TIMEOUT_SECONDS = 1
_MAX_TELEGRAM_POLL_TIMEOUT_SECONDS = 60


class SettingsError(ValueError):
    """Невалидная или неполная конфигурация. Значения секретов в сообщение не попадают."""


@dataclass(frozen=True)
class Settings:
    """Типизированные настройки приложения (все секреты — только из окружения)."""

    webchat_password: str
    webchat_session_secret: str
    cookie_secure: bool = False
    session_ttl_seconds: int = _DEFAULT_TTL_SECONDS
    frigate_url: str = _DEFAULT_FRIGATE_URL
    frigate_timeout_seconds: float = _DEFAULT_FRIGATE_TIMEOUT
    llm_api_key: str = ""  # пусто — LLM выключена, чат работает в детерминированном режиме
    llm_base_url: str = _DEFAULT_LLM_BASE_URL
    llm_model: str = _DEFAULT_LLM_MODEL
    llm_timeout_seconds: float = _DEFAULT_LLM_TIMEOUT_SECONDS
    llm_max_tool_rounds: int = _DEFAULT_LLM_MAX_TOOL_ROUNDS
    llm_max_tokens: int = _DEFAULT_LLM_MAX_TOKENS
    cloud_vision_cameras: frozenset[str] = frozenset()  # пусто — кадры в облако не уходят
    house_timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo(_DEFAULT_HOUSE_TIMEZONE))
    telegram_bot_token: str = ""  # пусто — Telegram-бот выключен
    telegram_allowed_user_ids: frozenset[int] = frozenset()
    telegram_proxy_url: str = ""  # пусто — без прокси
    telegram_api_base_url: str = _DEFAULT_TELEGRAM_API_BASE_URL
    telegram_poll_timeout_seconds: int = _DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Собирает настройки из env (по умолчанию из os.environ).

        Бросает SettingsError с понятным сообщением; сами значения в сообщения не попадают.
        """
        source: Mapping[str, str] = os.environ if env is None else env

        password = source.get("WEBCHAT_PASSWORD", "")
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise SettingsError(
                f"WEBCHAT_PASSWORD обязателен, минимум {_MIN_PASSWORD_LENGTH} символов"
            )

        secret = source.get("WEBCHAT_SESSION_SECRET", "")
        if len(secret) < _MIN_SECRET_LENGTH:
            raise SettingsError(
                f"WEBCHAT_SESSION_SECRET обязателен, минимум {_MIN_SECRET_LENGTH} символов"
            )

        cookie_secure = _parse_bool(
            source.get("WEBCHAT_COOKIE_SECURE", ""), "WEBCHAT_COOKIE_SECURE"
        )
        session_ttl = _parse_int(
            source.get("WEBCHAT_SESSION_TTL_SECONDS", ""),
            _DEFAULT_TTL_SECONDS,
            "WEBCHAT_SESSION_TTL_SECONDS",
        )

        frigate_url = source.get("FRIGATE_URL", "").strip() or _DEFAULT_FRIGATE_URL
        if not frigate_url.startswith(("http://", "https://")):
            raise SettingsError("FRIGATE_URL должен начинаться с http:// или https://")

        frigate_timeout = _parse_float(
            source.get("FRIGATE_TIMEOUT_SECONDS", ""),
            _DEFAULT_FRIGATE_TIMEOUT,
            "FRIGATE_TIMEOUT_SECONDS",
        )

        llm_api_key = source.get("LLM_API_KEY", "").strip()
        if llm_api_key:
            _validate_ascii_secret(llm_api_key, "LLM_API_KEY")
        llm_base_url = source.get("LLM_BASE_URL", "").strip() or _DEFAULT_LLM_BASE_URL
        if not llm_base_url.startswith(("http://", "https://")):
            raise SettingsError("LLM_BASE_URL должен начинаться с http:// или https://")
        llm_model = source.get("LLM_MODEL", "").strip() or _DEFAULT_LLM_MODEL
        llm_timeout = _parse_float(
            source.get("LLM_TIMEOUT_SECONDS", ""),
            _DEFAULT_LLM_TIMEOUT_SECONDS,
            "LLM_TIMEOUT_SECONDS",
        )
        llm_max_tool_rounds = _parse_int_range(
            source.get("LLM_MAX_TOOL_ROUNDS", ""),
            _DEFAULT_LLM_MAX_TOOL_ROUNDS,
            "LLM_MAX_TOOL_ROUNDS",
            _MIN_LLM_TOOL_ROUNDS,
            _MAX_LLM_TOOL_ROUNDS,
        )
        llm_max_tokens = _parse_int_range(
            source.get("LLM_MAX_TOKENS", ""),
            _DEFAULT_LLM_MAX_TOKENS,
            "LLM_MAX_TOKENS",
            _MIN_LLM_MAX_TOKENS,
            _MAX_LLM_MAX_TOKENS,
        )
        cloud_vision_cameras = _parse_cameras(source.get("CLOUD_VISION_CAMERAS", ""))
        house_timezone = _parse_timezone(source.get("HOUSE_TIMEZONE", ""))

        telegram_bot_token = source.get("TELEGRAM_BOT_TOKEN", "").strip()
        if telegram_bot_token:
            _validate_ascii_secret(telegram_bot_token, "TELEGRAM_BOT_TOKEN")
        telegram_allowed_user_ids = _parse_user_ids(source.get("TELEGRAM_ALLOWED_USER_IDS", ""))
        if telegram_bot_token and not telegram_allowed_user_ids:
            raise SettingsError(
                "TELEGRAM_ALLOWED_USER_IDS: нужно указать хотя бы один id, "
                "если задан TELEGRAM_BOT_TOKEN"
            )
        telegram_proxy_url = source.get("TELEGRAM_PROXY_URL", "").strip()
        if telegram_proxy_url and not telegram_proxy_url.startswith(("http://", "https://")):
            raise SettingsError("TELEGRAM_PROXY_URL должен начинаться с http:// или https://")
        telegram_api_base_url = (
            source.get("TELEGRAM_API_BASE_URL", "").strip() or _DEFAULT_TELEGRAM_API_BASE_URL
        )
        if not telegram_api_base_url.startswith(("http://", "https://")):
            raise SettingsError("TELEGRAM_API_BASE_URL должен начинаться с http:// или https://")
        telegram_poll_timeout = _parse_int_range(
            source.get("TELEGRAM_POLL_TIMEOUT_SECONDS", ""),
            _DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS,
            "TELEGRAM_POLL_TIMEOUT_SECONDS",
            _MIN_TELEGRAM_POLL_TIMEOUT_SECONDS,
            _MAX_TELEGRAM_POLL_TIMEOUT_SECONDS,
        )

        return cls(
            webchat_password=password,
            webchat_session_secret=secret,
            cookie_secure=cookie_secure,
            session_ttl_seconds=session_ttl,
            frigate_url=frigate_url,
            frigate_timeout_seconds=frigate_timeout,
            llm_api_key=llm_api_key,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
            llm_timeout_seconds=llm_timeout,
            llm_max_tool_rounds=llm_max_tool_rounds,
            llm_max_tokens=llm_max_tokens,
            cloud_vision_cameras=cloud_vision_cameras,
            house_timezone=house_timezone,
            telegram_bot_token=telegram_bot_token,
            telegram_allowed_user_ids=telegram_allowed_user_ids,
            telegram_proxy_url=telegram_proxy_url,
            telegram_api_base_url=telegram_api_base_url,
            telegram_poll_timeout_seconds=telegram_poll_timeout,
        )


def _parse_bool(raw: str, name: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise SettingsError(f"{name} должен быть bool-значением (true/false)")


def _parse_int(raw: str, default: int, name: str) -> int:
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = int(stripped)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть целым числом") from exc
    if value <= 0:
        raise SettingsError(f"{name} должен быть положительным")
    return value


def _parse_int_range(raw: str, default: int, name: str, minimum: int, maximum: int) -> int:
    value = _parse_int(raw, default, name)
    if not minimum <= value <= maximum:
        raise SettingsError(f"{name} должен быть в диапазоне от {minimum} до {maximum}")
    return value


def _parse_cameras(raw: str) -> frozenset[str]:
    """Камеры через запятую; пусто — пустое множество (кадры в облако не отправляются)."""
    cameras: frozenset[str] = frozenset()
    for item in raw.split(","):
        name = item.strip()
        if not name:
            continue
        if name not in _KNOWN_CAMERAS:
            known = ", ".join(sorted(_KNOWN_CAMERAS))
            raise SettingsError(
                f"CLOUD_VISION_CAMERAS: неизвестная камера {name!r} (допустимо: {known})"
            )
        cameras = cameras | {name}
    return cameras


def _parse_timezone(raw: str) -> ZoneInfo:
    name = raw.strip() or _DEFAULT_HOUSE_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SettingsError(f"HOUSE_TIMEZONE: неизвестный часовой пояс {name!r}") from exc


def _validate_ascii_secret(value: str, name: str) -> None:
    """Секрет-токен: только печатаемые ASCII, без пробелов и управляющих символов.

    Значение в сообщение об ошибке не попадает.
    """
    if not value.isascii():
        raise SettingsError(f"{name} должен содержать только ASCII-символы")
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        raise SettingsError(f"{name} не должен содержать пробелов и управляющих символов")


def _parse_user_ids(raw: str) -> frozenset[int]:
    """Числовые Telegram user id через запятую; пустые элементы игнорируются."""
    ids: set[int] = set()
    for item in raw.split(","):
        stripped = item.strip()
        if not stripped:
            continue
        if not (stripped.isascii() and stripped.isdigit()):
            raise SettingsError(
                "TELEGRAM_ALLOWED_USER_IDS должен быть списком положительных целых чисел "
                "через запятую"
            )
        value = int(stripped)
        if value <= 0:
            raise SettingsError("TELEGRAM_ALLOWED_USER_IDS: id должен быть положительным")
        ids.add(value)
    return frozenset(ids)


def _parse_float(raw: str, default: float, name: str) -> float:
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = float(stripped)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть числом") from exc
    if value <= 0:
        raise SettingsError(f"{name} должен быть положительным")
    return value
