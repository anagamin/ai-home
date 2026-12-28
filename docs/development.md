# Разработка

> **Статус: правил зафиксированы; backend-срез реализован, протестирован (1228 passed, 22 skipped) и развёрнут на сервере.** Команды проверок — в разделе 5а; для остального (frontend, integration-окружения) команды будут добавлены при появлении каркасов. Фактическое состояние системы — `docs/current-state.md`.

## 1. Структура репозитория

```
AI_House/
├── AGENTS.md              # правила для AI-агентов (начинать отсюда)
├── README.md
├── docs/                  # документация, ADR; current-state.md — фактическое состояние
├── infra/                 # Docker Compose, конфигурации инфраструктуры (синхронизированы с сервером)
├── backend/               # AI House Core (Python, FastAPI) — реализованный срез
├── frontend/              # Web UI (TypeScript, React) — пока только AGENTS.md
├── config/                # конфигурации AI House (capability-файлы, политики) — по мере этапов
├── simulator/             # эмуляторы устройств/HA — по мере этапов
└── scripts/               # вспомогательные скрипты — по мере этапов
```

Фактически заполнены `docs/`, `backend/` и `infra/`; в `frontend/` — только AGENTS.md. **Git инициализирован**: remote `origin` `https://github.com/anagamin/ai-home.git`, ветка `main` (изменения коммитятся и пушатся в origin); **серверные конфиги синхронизированы в `infra/` без секретов** (compose.yaml, Mosquitto, пример Frigate); `passwd`, `.env` и фактический `config.yml` Frigate — только на сервере в `/srv/ai-house/app` (см. `docs/current-state.md`).

Состав `backend/`: пакет `ai_house` (src-layout; модули `config.py`, `security.py`, `db.py`, `states.py`, `migrate.py`, `migrations/` (SQL 0001–0013), `frigate.py`, `intents.py`, `service.py`, `api.py`, `main.py`, `llm.py`, `tools.py`, `conversations.py`, `conversation_service.py`, `voice_command_runs.py`, `audio_io.py`, `wake_word.py`, `vad.py`, `stt.py`, `speech_pipeline.py`, `speech_worker.py`, `speech_benchmark.py`, `brain.py`, `telegram.py`, `telegram_bot.py`, `notifications.py`, `frigate_notifier.py`, временная статическая страница `static/index.html`), `tests/` (включая conftest.py; fake-провайдеры и `httpx.MockTransport`, без сети), `Dockerfile` (python:3.13.13-slim-trixie), `Dockerfile.speech`, `.env.example`. Подробности — в [backend/README.md](../backend/README.md).

## 2. Разделение dev/prod

- dev — локально (Windows, `D:\work\AI_House`) / на отдельной машине: эмуляторы HA/MQTT, Mock Provider ИИ; PostgreSQL не заменяется SQLite — используется локальный PostgreSQL в контейнере; никаких обращений к prod.
- prod — сервер i3-7100U (`/srv/ai-house/app`, compose-проект `ai-house`); доступ ограничен (SSH по ключам, VPN), изменение — только через согласованные процедуры (см. `docs/deployment.md`, раздел 0.1).
- **Обычные тесты не управляют prod-окружением** и не выполняют платных API-вызовов. Деплой на сервер выполняет владелец.

## 3. Тестовая стратегия

| Уровень | Что | Инструменты/среда |
|---|---|---|
| **unit** | Чистая логика: оркестратор, лимиты, фильтры, агрегаты | Локально, быстро, без внешних зависимостей |
| **integration** | Адаптеры с эмуляторами HA (WebSocket/REST), Mosquitto, Mock Provider | Docker Compose dev-окружения |
| **scenario** | Сквозные пользовательские сценарии: голос/Telegram/Web → действие → проверка | Симулятор + эмуляторы; без реальных устройств и уведомлений |

Обязательные негативные сценарии:

- нет интернета; провайдер ИИ недоступен/ошибка/некорректный ответ;
- HA недоступен; MQTT недоступен; камера недоступна;
- устаревшие данные; дубликаты сообщений; повторный запуск (идемпотентность);
- перезапуск сервера/сервисов; мало места на диске; таймауты; отсутствие прав.

ИИ-провайдеры в тестах — **только Mock Provider**. Реальные устройства, платные API, prod-БД, реальные Telegram-уведомления — запрещены в тестах.

## 4. Workflow разработки (OpenCode + SSH)

- Основной режим: **разработка на основном ПК** с OpenCode, синхронизация через Git (GitHub `anagamin/ai-home`, ветка `main`; рабочий цикл — изменения → тесты → `git commit`/`git push origin main`).
- **Новая сессия OpenCode** начинает с `AGENTS.md` и `docs/current-state.md` (там же — готовый шаблон стартового промпта), затем профильные docs по задаче.
- Альтернатива: SSH-сессия OpenCode на сервере для задач эксплуатации (тогда особенно важно: без подтверждения владельца не перезапускать prod, не делать миграции/деплой).
- Доступ к production ограничен: изменения через код/конфигурацию в репозитории (remote `origin` — GitHub `anagamin/ai-home`), не ручные правки на сервере; порядок обновления backend — `docs/deployment.md`, раздел 0.1.
- Большие задачи: исследование → план → подтверждение владельца → реализация (см. корневой `AGENTS.md`).

## 5. Проверки после изменений

После каждого изменения:

1. Релевантные тесты (в `backend/`: pytest — 1228 passed + 22 skipped (16 postgres-интеграционных, запускаются только с `TEST_POSTGRES_DSN`; 1 опциональный тест реальных моделей speech `TEST_SPEECH_MODELS_DIR`; + 5 POSIX-тестов агента на Windows); integration/scenario-уровни появятся с эмуляторами).
2. Линтер и форматирование (в `backend/`: ruff); typecheck не настроен — честно указывать в отчёте.
3. Обновить документацию, если изменились поведение/архитектура/интерфейсы: при изменениях, влияющих на состояние системы, — обязательно `docs/current-state.md`.

## 5а. Backend (веб-чат + Telegram-бот)

Команды запускаются из `backend/` в venv с установленным `pip install -e ".[dev]"` (локальный venv в репозитории не хранится; локальные тесты шли на Python 3.14, в Docker — Python 3.13.13-slim-trixie):

```bash
python -m pytest          # 1228 passed, 22 skipped (16 postgres-интеграционных — только с TEST_POSTGRES_DSN, 1 опциональный тест моделей speech — TEST_SPEECH_MODELS_DIR, 5 POSIX-тестов агента на Windows), без сети, без реального Frigate/LLM (fake-провайдеры, httpx.MockTransport)
ruff check .              # линтер (чистый)
ruff format --check .     # форматирование
```

- Тесты не требуют env `WEBCHAT_PASSWORD`/`WEBCHAT_SESSION_SECRET`/`LLM_API_KEY`: приложение собирается фабрикой `create_app(settings, frigate, ai, conversations)` из `ai_house.api` с явно подставленными настройками и fake-провайдером.
- Полное описание (env, API, запуск, Docker) — в [backend/README.md](../backend/README.md); здесь оно не дублируется.

## 6. Правило «не выдумывать команды»

Если команды запуска/тестов ещё не существует — так и пишем («будут добавлены при появлении каркаса»), а не изобретаем правдоподобные. Это касается README, docs и отчётов агентов.
