"""Миграции схемы PostgreSQL: `python -m ai_house.migrate`.

Схема применяемых миграций: SQL-файлы `migrations/*.sql` внутри пакета,
версия — имя файла без расширения, применяются в лексикографическом порядке.
Каждая миграция — в отдельной транзакции вместе с записью в schema_migrations
(sha256-сumma SQL-текста). На время применения берётся advisory lock, чтобы два
параллельных запуска не конфликтовали. Уже применённая миграция с совпадающей
checksum пропускается; несовпадение checksum или версии в БД, которой нет
в коде, — ошибка. Вывод — в stdout без секретов; ошибки — ненулевой exit code.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import asyncpg

from ai_house.config import Settings, SettingsError
from ai_house.db import Database, DatabaseError

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

# 'ai_house' + 01: ключ advisory lock миграций (bigint, фиксированная константа).
ADVISORY_LOCK_KEY = 0x6169686F75736501

_CREATE_SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""
_SELECT_APPLIED_SQL = "SELECT version, checksum FROM schema_migrations"
_INSERT_APPLIED_SQL = "INSERT INTO schema_migrations (version, checksum) VALUES ($1, $2)"


class MigrationError(Exception):
    """Ошибка планирования/применения миграций (без секретов)."""


@dataclass(frozen=True)
class PlannedMigration:
    """Миграция к применению: версия, SQL-текст и его sha256-checksum."""

    version: str
    sql: str
    checksum: str


def migration_checksum(sql: str) -> str:
    """sha256 SQL-текста (hex) — идентичность файла между запусками."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def plan_migrations(
    available: Mapping[str, str], applied: Mapping[str, str]
) -> list[PlannedMigration]:
    """Чистая функция планирования: какие миграции применить, в каком порядке.

    `available` — версия → SQL-текст (из кода); `applied` — версия → checksum
    (из БД). Бросает MigrationError, если в БД есть версии, которых нет в коде,
    или checksum применённой миграции не совпадает с текущей в коде.
    """
    unknown_in_db = sorted(set(applied) - set(available))
    if unknown_in_db:
        raise MigrationError(
            "в БД есть миграции, отсутствующие в коде: " + ", ".join(unknown_in_db)
        )
    for version in sorted(applied):
        if migration_checksum(available[version]) != applied[version]:
            raise MigrationError(f"checksum миграции {version} не совпадает с применённой")
    return [
        PlannedMigration(
            version=version,
            sql=available[version],
            checksum=migration_checksum(available[version]),
        )
        for version in sorted(available)
        if version not in applied
    ]


def load_migrations(directory: Path | None = None) -> dict[str, str]:
    """Читает миграции из каталога пакета: версия (имя файла) → SQL-текст."""
    migrations: dict[str, str] = {}
    for path in sorted((directory or MIGRATIONS_DIR).glob("*.sql")):
        sql = path.read_text(encoding="utf-8")
        if not sql.strip():
            raise MigrationError(f"пустая миграция: {path.stem}")
        migrations[path.stem] = sql
    return migrations


async def apply_migrations(database: Database) -> list[str]:
    """Применяет миграции из пакета; возвращает версии, применённые при этом запуске.

    Advisory lock держится на время чтения и применения, поэтому параллельные
    запуски не конфликтуют. Ошибки планирования и БД пробрасываются наружу.
    """
    available = load_migrations()
    pool = await database.get_pool()
    plan: list[PlannedMigration] = []
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute(_CREATE_SCHEMA_MIGRATIONS_SQL)
        await connection.execute("SELECT pg_advisory_lock($1)", ADVISORY_LOCK_KEY)
        try:
            applied: dict[str, str] = {
                row["version"]: row["checksum"]
                for row in await connection.fetch(_SELECT_APPLIED_SQL)
            }
            plan = plan_migrations(available, applied)
            for migration in plan:
                async with connection.transaction():
                    try:
                        await connection.execute(migration.sql)
                    except asyncpg.PostgresError as exc:
                        # Сообщение PostgreSQL не содержит параметров подключения
                        # и пароля; оборачиваем в MigrationError, чтобы main()
                        # завершился с кодом 1 и коротким сообщением без traceback.
                        raise MigrationError(
                            f"миграция {migration.version} не применена: {exc}"
                        ) from exc
                    await connection.execute(
                        _INSERT_APPLIED_SQL, migration.version, migration.checksum
                    )
                print(f"Применена миграция: {migration.version}")
        finally:
            await connection.execute("SELECT pg_advisory_unlock($1)", ADVISORY_LOCK_KEY)
    if not plan:
        print("Схема актуальна: новых миграций нет")
    return [migration.version for migration in plan]


async def _run_migrations() -> None:
    """Собирает настройки, применяет миграции и аккуратно закрывает пул."""
    settings = Settings.from_env()
    if not settings.postgres_password:
        raise MigrationError("БД не настроена: POSTGRES_PASSWORD пуст")
    database = Database(settings)
    try:
        await apply_migrations(database)
    finally:
        await database.close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(_run_migrations())
    except (SettingsError, DatabaseError, MigrationError) as exc:
        # Сообщения этих ошибок не содержат пароля и параметров подключения.
        print(f"Миграции не выполнены: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
