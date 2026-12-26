"""Аутентификация веб-чата: сессионные cookie с HMAC-подписью (stdlib)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

COOKIE_NAME = "aihouse_session"

_HEX_SHA256_LENGTH = 64


def create_session_token(secret: str, expires_at: int) -> str:
    """Токен вида `<expires_unix>.<hmac_sha256_hex(secret, expires_unix)>`."""
    expires_raw = str(expires_at)
    digest = hmac.new(
        secret.encode("utf-8"), expires_raw.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{expires_raw}.{digest}"


def verify_session_token(token: str, secret: str, *, now: float | None = None) -> bool:
    """Проверяет подпись и срок действия токена. Неверный/просроченный — False, без исключений."""
    expires_raw, separator, digest = token.partition(".")
    if not separator:
        return False
    if not expires_raw.isdigit() or len(digest) != _HEX_SHA256_LENGTH:
        return False
    expected = hmac.new(
        secret.encode("utf-8"), expires_raw.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not secrets.compare_digest(digest, expected):
        return False
    current = time.time() if now is None else now
    return current < int(expires_raw)
