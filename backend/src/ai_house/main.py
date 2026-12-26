"""Точка входа для uvicorn: создаёт приложение из настроек окружения.

Тесты импортируют create_app из ai_house.api, а не этот модуль, — чтобы не требовать env.
"""

from ai_house.api import create_app
from ai_house.config import Settings

app = create_app(Settings.from_env())
