# infra — конфигурация инфраструктуры (production, сервер)

Очищенные от секретов конфигурации compose-проекта `ai-house`, работающего на домашнем сервере в `/srv/ai-house/app`. Общие правила — [AGENTS.md](AGENTS.md); фактическое состояние сервера — [../docs/current-state.md](../docs/current-state.md); процедура обновления — [../docs/deployment.md](../docs/deployment.md).

## Что здесь лежит

| Файл | Назначение |
|---|---|
| `compose.yaml` | Production-версия compose-проекта `ai-house`: состав сервисов, образы, порты, тома, лимиты и healthcheck'и — источник правды (в репозитории синхронизируется с серверной копией) |
| `frigate/config/config.example.yml` | Пример конфига Frigate 0.18.4: RTSP-учётные данные и MQTT-пароль заменены плейсхолдерами `<RTSP_USER>`/`<RTSP_PASSWORD>`/`<MQTT_PASSWORD>`; описание камер, потоков, зон и детекции — в файле и `docs/current-state.md` |
| `mosquitto/config/mosquitto.conf` | Копия серверного конфига Mosquitto |
| `mosquitto/config/acl` | ACL: пользователь `frigate`, `topic readwrite frigate/#` |
| `voice-agent/ai-house-voice-agent.service` | systemd --user юнит хост-агента (`python3 -m ai_house.voice_agent`, пользователь `house`, Unix-сокет) |
| `voice-agent/README.md` | Установка хост-агента: общий GID 10002, каталог сокета `2770`, `voice-agent.env`, проверка `curl --unix-socket` |
| `homeassistant/configuration.example.yaml` | Пример `configuration.yaml` для Home Assistant Container (базовый UI, без секретов/интеграций/MQTT/устройств) |
| `models/speech-models.json` | Манифест локальных ONNX-моделей голосового ввода (URL, ревизия, размер, SHA-256, целевые пути; весов в git нет) |
| `../scripts/fetch_speech_models.sh` | Скачивание и SHA-256-проверка моделей из манифеста (`SPEECH_MODELS_TARGET`, `SPEECH_MODELS_INCLUDE_V3=1` для fallback GigaAM v3) |

## Соотношение с сервером

В репозитории лежат очищенные `compose.yaml`, конфиги Mosquitto и пример конфига Frigate; `backend/` и `scripts/` синхронизируются на сервер при обновлении. Только на сервере живут секреты и фактические данные: `/srv/ai-house/app/.env`, `mosquitto/config/passwd`, `frigate/config/config.yml`, `backend/voice-agent.env`, каталоги данных и моделей. `build.context: ./backend` указывает на `/srv/ai-house/app/backend`, поэтому `docker compose` с этим файлом осмыслен только на сервере.

## Сервисы

Общие для backend-сервисов детали (образы, команды, зависимости, тома, лимиты) — в `compose.yaml`; фактические значения сервера — в `docs/current-state.md`.

- **postgres** — `postgres:18.6-trixie`, порт наружу не публикуется. Монтируется `/srv/ai-house/data/postgresql:/var/lib/postgresql` целиком (в PostgreSQL 18+ `PGDATA` находится в `/var/lib/postgresql/<major>/docker`). `POSTGRES_DB`/`POSTGRES_USER`/`POSTGRES_PASSWORD` берутся из `.env` при интерполяции compose; `env_file` для postgres намеренно не используется. Отсутствие `POSTGRES_PASSWORD` — ошибка интерполяции.
- **frigate-notifier** — тот же backend-образ, `python -m ai_house.frigate_notifier`: опрашивает REST API Frigate, пишет события/эпизоды/доставки в PostgreSQL, при `watch_home=true` отправляет уведомления в Telegram. Зависит от `frigate` (started) и `postgres` (healthy).
- **vision-scenarios** — `python -m ai_house.vision_scenarios` (ADR-0010): читает сценарии камер из PostgreSQL, считает dwell/cooldown по активным событиям Frigate, при `vision_prompt` отправляет полный кадр события в облачную vision-модель только для камер из `CLOUD_VISION_CAMERAS` в пределах почасового бюджета, доставляет подтверждённые уведомления в Telegram и/или голосом (каналы по `delivery_channels`). Независим от `watch_home` и `frigate-notifier`. В `config.example.yml` зоны `living_room_cat` и per-camera переопределения `living_room` синхронизируются по `docs/current-state.md`.
- **voice-notifier** — сборка `./backend` с `Dockerfile.voice` (backend + torch CPU и зависимости Silero TTS), `python -m ai_house.voice_notifier` (ADR-0011): синтезирует локально Silero TTS v5 и воспроизводит через хост-агент; обрабатывает voice-доставки сценариев и очередь озвучки чата `voice_messages` (миграция 0010). Модель TTS и сокет агента монтируются томами; состав томов и лимиты — в `compose.yaml`.
- **Хост-агент `ai-house-voice-agent`** (вне compose, systemd --user пользователя `house`): `python3 -m ai_house.voice_agent` (stdlib-only), Unix-сокет `agent.sock` (`0660`, каталог `2770`, группа `voice-agent` GID `10002`). Управляет Bluetooth-колонкой через `bluetoothctl connect|disconnect|info` и `pw-play --target=<sink>`; sink — явно заданный `VOICE_AUDIO_SINK` или `bluez_output.<MAC>` с любым суффиксом, default sink не используется. Токен — `VOICE_AGENT_TOKEN` в `/srv/ai-house/app/backend/voice-agent.env` (владелец `house`, права `600`, не в git). Без TCP-порта, D-Bus, `/dev/snd`, Docker socket и `network_mode: host`. Установка и проверка — [voice-agent/README.md](voice-agent/README.md).
- **homeassistant** — Home Assistant Container без add-ons и privileged, `network_mode: host` (порт 8123 слушает все интерфейсы хоста — наружу не публиковать, ограничивать файрволом/NAT/сетью). Конфиг на сервере — `/srv/ai-house/app/homeassistant/configuration.yaml` из `homeassistant/configuration.example.yaml`. Онбординг и подключение интеграций/устройств — на владельце (фактическое состояние — `docs/current-state.md`).
- **speech-worker** — `python -m ai_house.speech_worker` (ADR-0014, ADR-0015): openWakeWord ONNX + Silero VAD + GigaAM v4 ONNX, источник `microphone` (PulseAudio/`parec`, USB-микрофон `ME6S`) или `inbox`; heartbeat-healthcheck. Каталоги `/srv/ai-house/data/speech-worker` и `inbox` **создать заранее с владельцем `10001:10001`**, иначе контейнер создаст их от root и heartbeat получит `PermissionError`. Модели скачиваются `scripts/fetch_speech_models.sh` по манифесту `models/speech-models.json` в `/srv/ai-house/models/{wake,stt}`. Переменные `SPEECH_*` — по `backend/.env.example`, фактические значения — `docs/current-state.md` §5; при выключенном `SPEECH_ENABLED` heartbeat `disabled`. Порядок включения — `docs/deployment.md`.
- **egg-tracker** — `python -m ai_house.egg_tracker` (ADR-0016): bird-события Frigate `coop`/зоны `nest` → визиты, снимки и vision-подсчёт яиц; API `/api/coop/*` отдаёт `webchat` (каталог `/srv/ai-house/data/eggs` монтируется в оба сервиса, очистка только в `egg-tracker`). Каталог eggs создать заранее с владельцем `10001:10001` и правами `750`. При `EGG_TRACKER_ENABLED=false` воркер завершается с кодом 0 — не оставлять его с `restart: unless-stopped` (иначе restart-loop); проверять одноразовым `docker compose run --rm --no-deps egg-tracker`. Переменные `EGG_*` — по `backend/.env.example` и `docs/current-state.md` §5.

## Конфиги Frigate и Mosquitto

- `frigate/config/config.example.yml` — пример, не готов к запуску: подставьте реальные учётные данные камер и MQTT-пароль. Фактический `config.yml` живёт только на сервере. Запись видео (`record.enabled: true`) нужна видео-уведомлениям за эпизоды событий; снапшоты нужны для событий Frigate. Пороги фильтров стартовые, motion masks не заданы; зона `nest` у `coop` и зоны `cat_await`/`cat_plant` — в примере (полные параметры и отличия сервера — `docs/current-state.md`).
- `mosquitto/config/passwd` в репозиторий не входит: хэши паролей генерируются/обновляются на сервере `mosquitto_passwd`. Конфиг и ACL — копии серверных.

## Переменные окружения

Дефолты и полный аннотированный список — в [../backend/.env.example](../backend/.env.example); фактические несекретные значения сервера — в `docs/current-state.md` §5. Секреты хранятся только в `/srv/ai-house/app/.env` и `backend/voice-agent.env` на сервере.

- **PostgreSQL**: `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_COMMAND_TIMEOUT_SECONDS`.
- **Frigate-notifier**: `FRIGATE_NOTIFY_*` (включение, опрос, камеры, метки, возраст событий, retention, попытки, длина эпизода, параметры видео).
- **Сценарии камер**: `VISION_SCENARIOS_*` (включение, опрос, почасовой бюджет vision, порог уверенности, retention, попытки, dwell gap, ожидание снимка) и `CLOUD_VISION_CAMERAS`; Telegram-доставка не обязательна для запуска воркера.
- **Учёт яиц**: `EGG_*` (включение, камера/зона, опрос, тишина, повторы, уверенность, бюджет vision, idle/ночной пересчёт, retention, фото, промпт, кроп `EGG_VISION_CROP`, ресайз `EGG_VISION_MAX_SIDE`).
- **Голосовые уведомления**: `VOICE_NOTIFY_*`, `VOICE_AGENT_*`, `VOICE_BLUETOOTH_MAC`, `VOICE_AUDIO_SINK` (опционально), `VOICE_TTS_*`, `VOICE_CHAT_*`, `VOICE_DELIVERY_*`, `VOICE_MESSAGE_RETENTION_DAYS`, `VOICE_MAX_WAV_*`; `LLM_SYSTEM_PROMPT_EXTRA` — персонализация системного промпта (текст только на сервере, ≤4000 символов); `CONVERSATION_RETENTION_DAYS`, `NOTIFICATION_EVENTS_RETENTION_DAYS`. На хосте в `voice-agent.env` — сокет, токен, MAC и опционально лимиты агента (см. [voice-agent/README.md](voice-agent/README.md)).
- **Голосовой ввод**: `SPEECH_*` (включение, режим мозга, озвучка, источник аудио и микрофона, пороги, лимиты); модели — по манифесту.

## Порядок внедрения изменений на сервере

Все шаги выполняет владелец; без явного подтверждения деплой и production-миграции запрещены. Перед обновлением — snapshot/бэкап (`compose.yaml`, `.env`, затронутые конфиги, при необходимости дамп PostgreSQL).

1. Обновить `compose.yaml` на сервере (и при необходимости `frigate/config/config.yml` по примеру, подставив реальные данные).
2. Дополнить `.env` новыми переменными по `backend/.env.example` (сначала — в `.env.example` в репозитории).
3. Поднять базовые зависимости (`docker compose up -d postgres` и др.) и дождаться healthcheck.
4. Собрать обновлённые образы `webchat` и затронутых backend-сервисов.
5. Применить миграции из свежего образа: `docker compose run --rm --no-deps webchat python -m ai_house.migrate` (повторно — до «новых миграций нет»). Миграции forward-only; старый `migrate` против новой схемы падает с `unknown_in_db`, откат схемы — только восстановлением БД из дампа.
6. Пересоздать затронутые сервисы и проверить healthcheck, `/api/health`, логи без секретов и ошибок, неизменность `watch_home`/`alice_connected`.
7. Зафиксировать результат в `docs/current-state.md` и `docs/deploy-log.md`.

Для сервисов с новыми томами заранее создать каталоги с нужным владельцем/правами (см. разделы сервисов выше).

## Проверка конфигурации

- Синтаксис YAML всех файлов проверяется Python + PyYAML.
- `docker compose -f infra/compose.yaml config` на машине репозитория не запускается: docker недоступен в окружении разработки, а `build.context: ./backend` относительно `infra/` указывает на несуществующий `infra/backend`. На сервере в `/srv/ai-house/app` выполняется `docker compose config -q`.
- Не выдумывайте результаты проверок; в отчёте указывайте, что именно не проверено и почему.
