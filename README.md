# AI House

Домашний ИИ-центр управления домом и подсобным хозяйством: Home Assistant как источник состояний физических устройств плюс собственный backend **AI House Core** для ИИ-оркестрации, сложных сценариев, видеоаналитики и уведомлений.

## Текущий статус

**Минимальный вертикальный срез развёрнут на сервере и работает** (актуально: 29.12.2026; полная сводка — [docs/current-state.md](docs/current-state.md)). На домашнем сервере (мини-ПК Intel Core i3-7100U, 8 ГБ RAM / 7,7 GiB, диск 1,9 ТБ, Debian 13.8, `192.168.1.89`, `/srv/ai-house/app`) в Docker работают 10 сервисов: Eclipse Mosquitto 2.0.23; Frigate 0.18.4 (3 камеры: `living_room` — зал, с 27.12.2026 main-поток 1280×720, detect/record `person`; `living_room_cat` — detect-only зум-камера окна 1620×480 @5fps, кроп 810×240+330+180 main-потока `living_room` через встроенный go2rtc, h264_vaapi, track cat/dog, зоны `cat_await`/`cat_plant` в координатах кропа; `outdoor` — улица 640×720; 28.12.2026 после рестарта потоки работают, 27.12.2026 RTSP был нестабилен — см. `docs/current-state.md`, раздел 3; запись включена — detect-потоки, сегменты только вокруг событий, retention 10 дней; снапшоты включены); PostgreSQL 18.6 (состояния дома, уведомления, сценарии камер, журнал отладки, общая история диалога `main`, очередь озвучки чата, лента уведомлений, учёт запусков голосового ввода `voice_command_runs`; миграции 0001–0013); **webchat** — веб-чат из [backend/](backend/) (порт 8080, вход по паролю, AI-мозг v1: облачная LLM DeepSeek `deepseek-flash` с инструментами `count_people`/`describe_camera`/`get_home_states`/`set_watch_home`/`get_recent_notifications`, `describe_camera` проверен вживую для `living_room` и `outdoor`, allowlist `CLOUD_VISION_CAMERAS=living_room,living_room_cat,outdoor`, общая история в PostgreSQL, `LLM_SYSTEM_PROMPT_EXTRA` задан в серверном `.env`, озвучка ответов чата чекбоксом «Озвучивать ответ голосом», fallback на детерминированный подсчёт); **telegram-bot** — тот же образ, long polling через HTTP-прокси на VPS, allowlist по user id, общая история `main`, работает; **frigate-notifier** — уведомления о детекциях Frigate в Telegram по модели эпизодов (фото в начале каждого 60-с эпизода + видео за эпизод; задеплоено и проверено вживую 26.12.2026); **vision-scenarios** — сценарии камер (задеплоен 27.12.2026, в БД 2 сценария владельца, с 28.12.2026 оба на `living_room_cat`; 29.12.2026 задеплоена vision-проверка по полному кадру события, коммиты `b411090`/`c002b1d`, бэкап `pre-visionfull-20261228T213725Z`; живое срабатывание с котом с полным кадром ещё не проверено); **voice-notifier** — Silero TTS v5 (`v5_6_ru`, голос `baya`) + хост-агент через Unix-сокет на Bluetooth-колонку (задеплоен 28.12.2026: голосовые уведомления сценариев и озвучка ответов веб-чата); **homeassistant** — Home Assistant Container 2026.12.3 (`network_mode: host`, порт 8123; задеплоен 28.12.2026, running/healthy, RAM ~256–290 MiB, онбординг владельца не выполнен, интеграции/MQTT/устройства не подключены; LAN `http://192.168.1.89:8123`, VPN `http://10.77.0.2:8123`); **speech-worker** — локальный голосовой ввод (openWakeWord ONNX «Нафаня» + Silero VAD + GigaAM v4 E2E CTC INT8 через `onnx-asr`, без torch/ffmpeg; задеплоен 28.12.2026 с `SPEECH_ENABLED=false`, heartbeat `disabled`, idle ~31,7 MiB; модели ~255 МБ скачаны и проверены SHA-256; миграция `0013_voice_command_runs` применена; синтетический benchmark/негативы пройдены: 10/10 ok, e2e median ~619 мс, `ru_maxrss` ~528 MiB; реальный микрофон/PipeWire/wake word на живой речи/шуме и реальное воспроизведение ответа не проверялись; каталоги `/srv/ai-house/data/speech-worker` и `inbox` должны принадлежать `10001:10001`). Внешний доступ — WireGuard-хаб на VPS (`10.77.0.1`) + tinyproxy для Telegram; доступ из VPN: `http://10.77.0.2:8080` и `https://10.77.0.2:8971`.

Репозиторий: https://github.com/anagamin/ai-home (ветка main, git инициализирован, изменения запушены). Открытые долги: регулярные бэкапы не настроены; смена MQTT-пароля пользователя `frigate` (при деплой-скрипте 26.12.2026 пароль попал в вывод агентской сессии — не в репозиторий/логи; менять согласованно в `passwd` Mosquitto и конфиге Frigate). Ещё нет: Zigbee2MQTT, локальной LLM, полного голосового стека (Whisper/Wyoming, голосовые спутники, реальный микрофон и живой wake word; Home Assistant Container задеплоен 28.12.2026 без онбординга, локальный `speech-worker` задеплоен 28.12.2026 выключенным `SPEECH_ENABLED=false` и проверен синтетикой — GigaAM v4 + openWakeWord «Нафаня»/Silero VAD; Silero TTS v5 + Bluetooth-колонка для уведомлений сценариев и озвучки чата — есть), React-фронтенда (страница веб-чата временная), полного Tool Registry и аудита. Статусы этапов — в [docs/roadmap.md](docs/roadmap.md).

## Стек (целевой)

- **Оборудование**: мини-ПК Intel Core i3-7100U (8 ГБ RAM / 7,7 GiB, диск 1,9 ТБ по факту; ранее ошибочно указывались N150/16 ГБ/512 ГБ), встроенная Intel Graphics; Debian 13.8 + Docker Engine + Docker Compose.
- **Умный дом**: Home Assistant Container (без add-ons), Zigbee2MQTT, Eclipse Mosquitto.
- **Backend AI House Core**: Python, FastAPI, asyncio, PostgreSQL; REST + WebSocket + MQTT.
- **ИИ**: детерминированные интенты → локальная LLM (llama.cpp, компактная квантованная модель) → облачная LLM (DeepSeek V4.1 Flash); fallback при сбоях.
- **Голос**: wake word → VAD → STT → AI House Core → TTS (фактически для уведомлений сценариев и озвучки веб-чата задеплоен Silero TTS v5; локальный `speech-worker` с openWakeWord ONNX «Нафаня» + Silero VAD + GigaAM v4 ONNX задеплоен 28.12.2026, но выключен `SPEECH_ENABLED=false` и проверен только синтетикой; Whisper/Wyoming, реальный микрофон, спутники и своя wake-word модель — в перспективе).
- **Видео**: ONVIF/RTSP → go2rtc → Frigate (Intel VAAPI/Quick Sync) + собственные CV-пайплайны.
- **Frontend**: TypeScript + React (адаптивный Web UI).

## Документация

| Файл | Содержание |
|---|---|
| [AGENTS.md](AGENTS.md) | Правила для AI-агентов — начать отсюда |
| [docs/current-state.md](docs/current-state.md) | **Фактическое состояние системы** — читать вторым |
| [docs/architecture.md](docs/architecture.md) | Подробная архитектура системы |
| [docs/roadmap.md](docs/roadmap.md) | Этапы реализации 0–14 и статусы |
| [docs/hardware.md](docs/hardware.md) | Оборудование, ограничения, открытые вопросы |
| [docs/security.md](docs/security.md) | Уровни риска, приватность, сеть, секреты |
| [docs/deployment.md](docs/deployment.md) | Развёртывание, каталоги, бэкапы |
| [docs/development.md](docs/development.md) | Структура репозитория, тесты, workflow |
| [docs/data-retention.md](docs/data-retention.md) | Политика хранения и ротации данных |
| [docs/mqtt-topics.md](docs/mqtt-topics.md) | Соглашение об MQTT-топиках (черновик) |
| [docs/decisions/](docs/decisions/) | Архитектурные решения (ADR) |

Правила для вложенных каталогов: [backend/AGENTS.md](backend/AGENTS.md), [frontend/AGENTS.md](frontend/AGENTS.md), [infra/AGENTS.md](infra/AGENTS.md).

## Быстрый старт для новой сессии (разработчик / AI-агент)

1. Прочитайте [AGENTS.md](AGENTS.md) — основные правила и ограничения.
2. Прочитайте [docs/current-state.md](docs/current-state.md) — фактическое состояние: что где лежит, что работает, открытые пункты, очередь шагов. Готовый шаблон стартового промпта — там же (раздел 11).
3. Профильные docs — по задаче (архитектура, деплой, безопасность и т.д.).
4. Команды сборки/тестов backend — в [backend/README.md](backend/README.md) (`python -m pytest` — 1222 passed, 22 skipped, `ruff check .`).

## Открытые вопросы

- Модели физических камер неизвестны (`living_room_cat` — виртуальный кроп main-потока `living_room` через встроенный go2rtc); `living_room` main-поток подтверждён ffprobe (HEVC 1280×720 20 fps + pcm_alaw), RTSP камеры был нестабилен 27.12.2026 (см. `docs/current-state.md`, раздел 7), 28.12.2026 после рестарта потоки работают (5 fps); какому потоку соответствует HEVC 2304×2592 12 fps — не уточнено; detect-размеры: `living_room` 1280×720 (main-поток; кратковременный апскейл 2560×1440 28.12.2026 отменён), `living_room_cat` 1620×480 (кроп 810×240+330+180 через go2rtc), `outdoor` 640×720.
- Zigbee-координатор и устройства ещё не куплены; голосовых спутников/микрофонов нет (Silero TTS v5 + Bluetooth-колонка для озвучки есть).
- Расстояния до курятника/свинарника; наличие Ethernet/Wi-Fi на объектах.
- Нужна ли постоянная видеозапись или достаточно записи по событиям.
- Возможность дополнительного накопителя для бэкапов/медиа.

Полный список и контекст: [docs/hardware.md](docs/hardware.md), [docs/current-state.md](docs/current-state.md).
