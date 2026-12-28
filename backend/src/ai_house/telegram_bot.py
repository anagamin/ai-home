"""Точка входа Telegram-бота: `python -m ai_house.telegram_bot` (long polling).

Отдельный процесс поверх того же AI-мозга, что и веб-чат: общий Docker-образ
backend, своя команда в compose. Токен бота в логи не попадает.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ai_house.config import Settings, SettingsError
from ai_house.conversations import PostgresConversationStore
from ai_house.db import Database
from ai_house.debug_log import DebugLogger, PostgresDebugLogStore
from ai_house.frigate import FrigateClient
from ai_house.llm import DeepSeekProvider
from ai_house.notification_events import PostgresNotificationEventStore
from ai_house.states import PostgresStateStore
from ai_house.telegram import (
    TelegramAPI,
    TelegramBot,
    TelegramError,
    TelegramPollStatus,
    poll_forever,
)

logger = logging.getLogger("ai_house.telegram_bot")


def poll_status_logger(
    debug_log: DebugLogger,
) -> Callable[[TelegramPollStatus], Awaitable[None]]:
    """Хук диагностики long polling: ошибки/восстановление в debug_logs.

    Пишет только тип/код ошибки, без `str(exc)` и секретов; повторы одной
    ошибки подавляет сам `poll_forever` (события — первая ошибка, смена
    типа/кода и восстановление).
    """

    async def on_status(status: TelegramPollStatus) -> None:
        if status.state == "error":
            error_type = status.error_type or "UnknownError"
            details: dict[str, object] = {"stage": "polling", "error_type": error_type}
            if status.error_code is not None:
                details["error_code"] = status.error_code
            await debug_log.warning(
                "Ошибка long polling Telegram",
                details,
                dedup_key=f"polling:{error_type}:{status.error_code}",
            )
        else:
            await debug_log.info("Long polling Telegram восстановлен", {"stage": "polling"})

    return on_status


async def run() -> int:
    """Запускает бота; возвращает код выхода (0 — нормальная остановка/выключен)."""
    settings = Settings.from_env()
    if not settings.telegram_bot_token:
        logger.info("Telegram-бот выключен: TELEGRAM_BOT_TOKEN не задан")
        return 0

    frigate = FrigateClient(settings.frigate_url, settings.frigate_timeout_seconds)
    ai = (
        DeepSeekProvider(
            settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            timeout_seconds=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_tokens,
        )
        if settings.llm_api_key
        else None  # без LLM — детерминированный fallback
    )
    # История, состояния и журнал отладки — в PostgreSQL; подключение ленивое:
    # без POSTGRES_PASSWORD бот получает деградацию истории (без падения) и
    # честные ok=false от инструментов / fallback-ответы.
    database = Database(settings)
    debug_log = DebugLogger(PostgresDebugLogStore(database), "telegram-bot")
    conversations = PostgresConversationStore(database)
    states = PostgresStateStore(database)
    notification_events = PostgresNotificationEventStore(database)
    api = TelegramAPI(
        settings.telegram_bot_token,
        base_url=settings.telegram_api_base_url,
        proxy_url=settings.telegram_proxy_url or None,
    )
    try:
        try:
            me = await api.get_me()
        except TelegramError as exc:
            logger.error(
                "Telegram: не удалось проверить токен (getMe) — проверьте TELEGRAM_BOT_TOKEN "
                "и TELEGRAM_PROXY_URL; контейнер будет перезапущен"
            )
            await debug_log.error(
                "Не удалось проверить токен Telegram (getMe)",
                {"stage": "telegram_get_me", "error_type": type(exc).__name__},
            )
            return 1
        username = me.get("username")
        if isinstance(username, str):
            logger.info("Telegram-бот запущен (@%s)", username)
        else:
            logger.info("Telegram-бот запущен")
        await debug_log.info("Telegram-бот запущен", {"status": "started"})

        bot = TelegramBot(
            api,
            settings,
            frigate,
            ai,
            conversations,
            states,
            notification_events=notification_events,
        )
        try:
            await poll_forever(
                api,
                bot.handle_update,
                settings.telegram_poll_timeout_seconds,
                on_status=poll_status_logger(debug_log),
            )
        except Exception as exc:
            await debug_log.error(
                "Фатальная ошибка long polling Telegram-бота",
                {"stage": "polling", "error_type": type(exc).__name__},
            )
            raise
    except asyncio.CancelledError:
        # Остановка (Ctrl+C/SIGTERM): asyncio.run отменяет задачу — аккуратно выходим.
        logger.info("Telegram-бот останавливается")
        await debug_log.info("Telegram-бот остановлен", {"status": "stopped"})
    finally:
        await api.aclose()
        await frigate.aclose()
        await database.close()
        if ai is not None:
            await ai.aclose()
    return 0


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx на INFO логирует полный URL запроса — а в URL Bot API входит токен.
    # Приглушаем до WARNING, чтобы токен не попадал в логи.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        code = asyncio.run(run())
    except KeyboardInterrupt:
        code = 0
    except SettingsError as exc:
        # Сообщения SettingsError не содержат значений секретов.
        logger.error("Ошибка конфигурации: %s", exc)
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
