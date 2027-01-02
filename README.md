# AI House

Домашний ИИ-центр управления домом и подсобным хозяйством: Home Assistant как источник состояний физических устройств плюс собственный backend **AI House Core** для ИИ-оркестрации, сценариев, видеоаналитики и уведомлений.

## Текущий статус

Минимальный вертикальный срез развёрнут на домашнем сервере (мини-ПК Intel Core i3-7100U, 8 ГБ RAM / 7,7 GiB, диск 1,9 ТБ, Debian 13.8, `/srv/ai-house/app`): 11 Docker-сервисов — Mosquitto, Frigate (4 камеры), PostgreSQL, webchat, telegram-bot, frigate-notifier, vision-scenarios, egg-tracker, voice-notifier, Home Assistant Container и speech-worker. Работают облачный AI-мозг DeepSeek с пятью инструментами, Telegram-уведомления, сценарии камер, голосовые уведомления и озвучка чата (Silero TTS), локальный голосовой ввод с USB-микрофона и учёт яиц в курятнике. Не реализованы Zigbee2MQTT, локальная LLM, React Web UI, Workflow Engine и полный Tool Registry; онбординг Home Assistant не выполнен.

Актуальная сводка — [docs/current-state.md](docs/current-state.md), история изменений и деплоев — [docs/deploy-log.md](docs/deploy-log.md).

## Стек (целевой)

- **Оборудование**: мини-ПК Intel Core i3-7100U (2 ядра/4 потока, 2.4 ГГц, встроенная Intel Graphics), 8 ГБ RAM, диск 1,9 ТБ; Debian 13.8 + Docker Engine + Compose.
- **Умный дом**: Home Assistant Container (без add-ons), Zigbee2MQTT, Eclipse Mosquitto.
- **Backend AI House Core**: Python, FastAPI, asyncio, PostgreSQL; REST + WebSocket + MQTT.
- **ИИ**: детерминированные интенты → локальная LLM (llama.cpp, компактная квантованная модель) → облачная LLM (DeepSeek V4.1 Flash); fallback при сбоях.
- **Голос**: wake word → VAD → STT → AI House Core → TTS (локальные openWakeWord + Silero VAD + GigaAM v4; Silero TTS v5; Whisper/Wyoming и спутники — в перспективе).
- **Видео**: ONVIF/RTSP → go2rtc → Frigate (Intel VAAPI/Quick Sync) + собственные CV-пайплайны.
- **Frontend**: TypeScript + React (адаптивный Web UI).

## Документация

| Файл | Содержание |
|---|---|
| [AGENTS.md](AGENTS.md) | Правила для AI-агентов — начать отсюда |
| [docs/current-state.md](docs/current-state.md) | **Фактическое состояние системы** — читать вторым |
| [docs/deploy-log.md](docs/deploy-log.md) | Журнал деплоев, бэкапов, проверок, замеров и инцидентов (append-only) |
| [docs/architecture.md](docs/architecture.md) | Архитектура системы |
| [docs/roadmap.md](docs/roadmap.md) | Этапы реализации 0–14 и статусы |
| [docs/hardware.md](docs/hardware.md) | Оборудование, ограничения, бюджет RAM, открытые вопросы |
| [docs/security.md](docs/security.md) | Уровни риска, приватность, сеть, секреты, открытые риски |
| [docs/deployment.md](docs/deployment.md) | Эксплуатация, развёртывание, каталоги, бэкапы, откаты |
| [docs/development.md](docs/development.md) | Структура репозитория, тесты, workflow |
| [docs/data-retention.md](docs/data-retention.md) | Политика хранения, ротации и пороги диска |
| [docs/mqtt-topics.md](docs/mqtt-topics.md) | Соглашение об MQTT-топиках и событиях |
| [docs/decisions/](docs/decisions/) | Архитектурные решения (ADR) |
| [.claude/skills/deploy-backend/SKILL.md](.claude/skills/deploy-backend/SKILL.md) | Процедура обновления backend на сервере |

Правила для вложенных каталогов: [backend/AGENTS.md](backend/AGENTS.md), [frontend/AGENTS.md](frontend/AGENTS.md), [infra/AGENTS.md](infra/AGENTS.md).

## Быстрый старт для новой сессии (разработчик / AI-агент)

1. Прочитайте [AGENTS.md](AGENTS.md) — правила, ограничения и что читать перед задачей.
2. Прочитайте [docs/current-state.md](docs/current-state.md) — фактическое состояние, открытые пункты, очередь шагов и шаблон стартового промпта.
3. Профильные docs — по задаче (архитектура, деплой, безопасность и т.д.); историю правок не дублировать — она в [docs/deploy-log.md](docs/deploy-log.md).
4. Команды сборки и проверок backend — в [backend/README.md](backend/README.md) (`python -m pytest`, `ruff check .`).

## Открытые вопросы

- Модели физических камер неизвестны; не уточнено соответствие потоков и какому потоку соответствует ранее наблюдавшийся HEVC 2304×2592 12 fps.
- Zigbee-координатор и устройства не куплены; голосовые спутники не куплены (есть Bluetooth-колонка и USB-микрофон для локального голосового ввода).
- Расстояния до курятника/свинарника и наличие Ethernet/Wi-Fi на объектах.
- Нужна ли постоянная видеозапись или достаточно записи по событиям.
- Возможность дополнительного накопителя для бэкапов/медиа; регулярные бэкапы не настроены.
- Не подтверждена смена MQTT-пароля `frigate` и учётных данных камеры `outdoor`; своя wake-word модель не обучена.

Полный список и контекст: [docs/hardware.md](docs/hardware.md), [docs/current-state.md](docs/current-state.md).
