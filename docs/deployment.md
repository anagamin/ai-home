# Развёртывание

Эксплуатационные процедуры AI House. Актуальный снимок — [current-state.md](current-state.md), история деплоев/бэкапов/инцидентов — [deploy-log.md](deploy-log.md), полный чек-лист обновления backend — [.claude/skills/deploy-backend/SKILL.md](../.claude/skills/deploy-backend/SKILL.md).

## 0. Эксплуатация: обзор

- Сервер: Intel Core i3-7100U, Debian 13.8, LAN `192.168.1.89`, пользователь `house` (SSH по ключам), `Europe/Moscow`, Docker Engine + Compose; 8 ГБ RAM (7,7 GiB), диск 1,9 ТБ; данные — `/srv/ai-house` ([hardware.md](hardware.md), [current-state.md](current-state.md) §2).
- Compose-проект `ai-house` в `/srv/ai-house/app`, 11 сервисов ([infra/compose.yaml](../infra/compose.yaml)): `mosquitto`, `frigate`, `postgres`, `webchat`, `telegram-bot`, `frigate-notifier`, `vision-scenarios`, `egg-tracker`, `voice-notifier`, `homeassistant`, `speech-worker`; конфиги — `infra/mosquitto/config/`, примеры Frigate/HA, `infra/voice-agent/`. `passwd`, `.env`, фактический `frigate/config/config.yml`, `voice-agent.env` — только на сервере.
- Env: `/srv/ai-house/app/.env` (`600`; несекретные — [current-state.md](current-state.md) §5; дефолты — [backend/.env.example](../backend/.env.example)).
- Миграции: `python -m ai_house.migrate` (`schema_migrations`, advisory lock, sha256-checksum, forward-only, транзакции, идемпотентен, `MigrationError` exit 1); применены 0001–0014. Только из свежего образа `webchat`; старый мигратор → `unknown_in_db`; откат схемы — только из дампа с подтверждения владельца.
- Бэкапы: регулярные не настроены; перед изменениями — разовый snapshot `/srv/ai-house/backups/<имя>/` (`700`, `.env` `600`: `compose.yaml`, `.env`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`; при необходимости `homeassistant/configuration.yaml`, `voice-agent.env`); шаблон имени — в skill. Конкретные — [deploy-log.md](deploy-log.md); порядок — §0.1 и skill.
- Чего нет — [current-state.md](current-state.md) §8.

### 0.1. Порядок обновления backend на сервере (выполняет владелец)

Только по **явному подтверждению владельца**; production-миграция и восстановление БД — отдельно. Серверные конфиги правит владелец; очищенные копии — в `infra/` без секретов. Последовательность: **preflight** (чистый git, `pytest`/`ruff`, затронутые сервисы, фиксация image ID/`StartedAt`) → **бэкап** → **синхронизация** (`backend/` из `HEAD` без удаления `voice-agent.env`, `docker compose config -q`, новые env сначала в `.env.example`, `Settings.from_env()` в свежем образе) → **сборка/миграции** (`docker compose build <сервисы>`; `docker compose run --rm --no-deps webchat python -m ai_house.migrate`, повторно до «новых миграций нет») → **пересоздание** (`docker compose up -d --force-recreate` по одному; при изменении `voice_agent.py` — рестарт user-сервиса и `/v1/status`) → **проверки** (healthcheck, `RestartCount=0`/`OOMKilled=false`, `/api/health` 200, логи без `ERROR`/traceback/секретов, `watch_home`/`alice_connected` не изменились, профильные проверки, записать непроверенное) → при необходимости **откат** → запись в [deploy-log.md](deploy-log.md) и [current-state.md](current-state.md).

### 0.2. Применение конфигурации Frigate

Фактический `config.yml` — `/srv/ai-house/app/frigate/config/config.yml`; в репозитории — очищенный `infra/frigate/config/config.example.yml` (плейсхолдеры `<RTSP_USER>`/`<RTSP_PASSWORD>`/`<MQTT_PASSWORD>`). Порядок (владелец): править `config.yml` на сервере; синхронизировать очищенный блок в пример; проверить YAML (PyYAML) и `docker compose config -q`; `docker compose restart frigate` → `healthy`; проверить `/api/config`, `/api/stats` (~5 fps, skipped/reconnects), `/api/<cam>/latest.jpg`, логи; подстроить `objects.filters`/motion masks по кадрам. Per-camera `objects.track` заменяет глобальный список (у `living_room` свой список на сервере, в пример не дублируется). Камера/зона — §0.7.

### 0.3. Голосовой контур сценариев (ADR-0011)

Состав: `voice-notifier` (`Dockerfile.voice`: backend + `torch==2.16.0+cpu`, без CUDA) и хост-агент `ai_house.voice_agent` (`systemd --user`, вне compose). Модель `/srv/ai-house/models/silero/v5_6_ru.pt` (141 МиБ, SHA-256 `04cc9b1d08ce38bcaa9d02c488d80d3e6806d17f7eaa7c95982f36a3cbf50b2e`, CC BY-NC 4.0), чтение uid 10001.

Установка агента (владелец; [infra/voice-agent/README.md](../infra/voice-agent/README.md), [infra/README.md](../infra/README.md)):

1. `sudo groupadd --system --gid 10002 voice-agent` (если нет); `sudo install -d -m 2770 -o house -g voice-agent /srv/ai-house/data/voice-agent` (сокет `0660`).
2. `/srv/ai-house/app/backend/voice-agent.env` (`600 house`, не в git): `VOICE_AGENT_SOCKET=/srv/ai-house/data/voice-agent/agent.sock`, `VOICE_AGENT_TOKEN` (секрет), `VOICE_BLUETOOTH_MAC` (колонка «audio bluetooth adapter»; «Алиса Мини 2»/«Станция» в BT дают рывки); `VOICE_AUDIO_SINK` опционален (поиск `bluez_output` по MAC); лимиты WAV — дефолты кода.
3. `mkdir -p ~/.config/systemd/user && cp /srv/ai-house/app/infra/voice-agent/ai-house-voice-agent.service ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now ai-house-voice-agent.service` (нужен `loginctl enable-linger house`).

Состав/`VOICE_*` — [infra/compose.yaml](../infra/compose.yaml), [backend/.env.example](../backend/.env.example), [current-state.md](current-state.md) §5. Обновление: бэкап (§0.1) → `docker compose build webchat voice-notifier` (и затронутые) → миграции из свежего `webchat` → `up -d --force-recreate webchat voice-notifier ...`; при изменении `voice_agent.py` — `systemctl --user restart ai-house-voice-agent`. Проверка от `house` (токен не печатать):

```bash
curl --unix-socket /srv/ai-house/data/voice-agent/agent.sock \
  -H "Authorization: Bearer $VOICE_AGENT_TOKEN" http://localhost/v1/status
```

Без/неверный токен — 401; из контейнеров — `/run/voice-agent/agent.sock` (GID 10002); `GET /api/states` содержит `alice_connected`, `PATCH` ходит к агенту (503/502/409).

Откат: `VOICE_NOTIFY_ENABLED=false` + перезапуск `voice-notifier`; агент — `systemctl --user stop ai-house-voice-agent`; перед откатом кода без голоса удалить/отменить voice-строки `camera_scenario_deliveries` (`channel='voice'`); откат схемы — только из дампа. Обновление только TTS (`voice_tts.py`/`voice_numbers.py`): пересобрать/пересоздать `voice-notifier` (схема не меняется; откат — файлы из `backend.tar.gz`).

### 0.4. Лента уведомлений, история, озвучка чата и лимиты

Состав: миграции `0010_voice_messages`, `0011_conversation_messages` (`main`), `0012_notification_events` (лента, `dedup_key`, запись атомарно с `sent`, без backfill); `get_recent_notifications` (`limit` 1..20, `hours` 1..48, `HOUSE_TIMEZONE`, текст ≤500; в `webchat`/`telegram-bot`); очистка `notification_events` по `NOTIFICATION_EVENTS_RETENTION_DAYS` (30); лимит чата `VOICE_CHAT_MAX_TEXT_LENGTH` (1000) отдельно от сценарного `VOICE_TTS_MAX_TEXT_LENGTH` (500); лимиты WAV/агента 120/120/180 с и 16777216 байт; `voice_messages` чистит только терминальные `sent/failed/cancelled`. `compose.yaml` не меняется.

Перед деплоем (после копирования `backend/` и сборки свежего `webchat`) править `.env`/`voice-agent.env`: `VOICE_CHAT_MAX_TEXT_LENGTH=1000`; поднять старые лимиты до `120.0`/`180.0`/`16777216`; при необходимости `LLM_SYSTEM_PROMPT_EXTRA` (только сервер) и retention-переменные.

`LLM_SYSTEM_PROMPT_EXTRA` (dotenv, не shell): двойные кавычки раскрывают `\n`/`\t`/`\\`, одинарные — буквально, допускают многострочный текст и не интерполируют `$` (при `$` — одинарные). `.env` — LF; `\r`, управляющие символы кроме `\n`/`\t`, длина >4000 — ошибка `Settings.from_env()` всех сервисов. Проверить **в свежем образе** (текст не печатать):

```bash
cd /srv/ai-house/app
docker compose config -q
docker compose run --rm --no-deps webchat python -c "from ai_house.config import Settings; Settings.from_env(); print('ok')"
```

Должно вывести `ok` (`config -q` не валидирует приложение; старый образ даст ложный `ok`). Порядок — skill/§0.1: бэкап с дампом → синхронизация → `build webchat` → `.env` → `Settings.from_env()` → миграции → сборка/пересоздание затронутых сервисов → рестарт агента при изменении `voice_agent.py` → проверки. Откат: 0010–0012 только добавляют таблицы (старый код совместим); старый `migrate` не запускать (`unknown_in_db`); откат схемы — только из дампа. ADR-0012, ADR-0013.

### 0.5. Home Assistant и локальный голосовой ввод (ADR-0014)

**Home Assistant** (`homeassistant`): `ghcr.io/home-assistant/home-assistant:2026.12.3`, `network_mode: host` (8123 на всех интерфейсах: LAN `http://192.168.1.89:8123`, VPN `http://10.77.0.2:8123`; наружу не публиковать), без privileged/Docker socket; ресурсы/тома/healthcheck — [infra/compose.yaml](../infra/compose.yaml). Конфиг — `/srv/ai-house/app/homeassistant/configuration.yaml` из `infra/homeassistant/configuration.example.yaml` (секреты только на сервере, `600`); онбординг/интеграции — владелец в UI.

**`speech-worker`** (`Dockerfile.speech`, `python -m ai_house.speech_worker`): тома `/srv/ai-house/models:/models:ro`, `/srv/ai-house/data/speech-worker:/run/speech-worker`, read-only Pulse-сокет/cookie (§0.6), healthcheck по heartbeat (`ready`/`busy`/`disabled`). По умолчанию `SPEECH_ENABLED=false` (heartbeat `disabled`, без restart-loop), `SPEECH_BRAIN_MODE=deterministic`, `SPEECH_ENQUEUE_VOICE=false`; env — [current-state.md](current-state.md) §5.

Каталоги/модели:
1. **Заранее** `sudo install -d -m 0755 -o 10001 -g 10001 /srv/ai-house/data/speech-worker /srv/ai-house/data/speech-worker/inbox` (иначе Docker создаст каталог от root → `PermissionError` heartbeat); `sudo install -d -m 0755 /srv/ai-house/models/wake /srv/ai-house/models/stt` (`silero` не трогать).
2. `bash scripts/fetch_speech_models.sh` — скачивает и проверяет SHA-256 по `infra/models/speech-models.json` в `/srv/ai-house/models/{wake,stt}` (~255 МБ; fail-fast); fallback GigaAM v3: `SPEECH_MODELS_INCLUDE_V3=1` (+ `SPEECH_STT_MODEL_NAME/PATH` из `.env.example`). Веса в git не класть.
3. В `.env` — блок `SPEECH_*` из `backend/.env.example` (`SPEECH_ENABLED=true` — после проверки модели/БД; `SPEECH_BRAIN_MODE=normal` — LLM; `SPEECH_ENQUEUE_VOICE=true/false`).

Деплой/обновление: бэкап (§0.1, с `homeassistant/configuration.yaml` и дампом БД) → скопировать `backend/`, `compose.yaml`, `configuration.example.yaml` → `configuration.yaml`, `fetch_speech_models.sh`; `docker compose config -q` → модели/каталоги → `docker compose build <затронутые>` (`voice-notifier` нужен для `speech_benchmark synth`), `docker compose pull homeassistant` → миграции из свежего `webchat` (`0013_voice_command_runs`; повторно — «новых миграций нет»; старый мигратор нельзя) → `docker compose up -d homeassistant` (онбординг вручную) и `speech-worker` (при необходимости `SPEECH_ENABLED=false`); включение `SPEECH_ENABLED=true` — только с подтверждения владельца, пересоздать `speech-worker`, проверить heartbeat `ready` и логи → пересоздать остальные backend-сервисы, `/api/health`.

Синтетический тест:
```bash
cd /srv/ai-house/app
docker compose run --rm --no-deps -v /srv/ai-house/data/speech-worker:/run/speech-worker voice-notifier \
  python -m ai_house.speech_benchmark synth \
  --text "Нафаня, проверь слежение за домом" --out /run/speech-worker/phrase.wav
docker compose run --rm --no-deps -v /srv/ai-house/data/speech-worker:/run/speech-worker speech-worker \
  python -m ai_house.speech_benchmark run --wav /run/speech-worker/phrase.wav --runs 3
```
Команды: синтез фразы Silero TTS (48 кГц; ресемплинг в `speech-worker`) и изолированный бенчмарк (`deterministic`, без `voice_messages`, отчёт JSON). Opt-in: `--llm`/`--brain-mode normal`, `--record-db`, `--enqueue-voice` (озвучка — с подтверждения владельца); негативы `--negative silence=... --negative no_wake=... --negative wake_only=...` (`no_wake`/`no_speech`; `error` — exit != 0). Worker-режим: WAV в inbox атомарно → `voice_command_runs` (`source='file'`), файл → `.done`/`.failed`; retry с backoff; старые `.done`/`.failed` удаляются; SIGTERM/SIGINT — graceful shutdown.

Откат: `docker compose stop speech-worker homeassistant`, `SPEECH_ENABLED=false`; `0013` только создаёт `voice_command_runs` — старый код совместим (старый `migrate` упадёт `unknown_in_db`); откат схемы — только из дампа; конфиг HA — из бэкапа.

### 0.6. Захват с USB-микрофона (ADR-0015)

`parec` (`pulseaudio-utils`), явный источник `ME6S` (не default), кадры 80 мс PCM16 16 кГц mono, очередь ≤30 с, reconnect с backoff 1→30 с (сброс после стабильного окна ≥30 с), таймаут чтения 10 с, heartbeat `degraded` при отсутствии кадров ≥15 с; `StreamingSpeechSegmenter` хранит wake/VAD между кадрами. Env: `SPEECH_AUDIO_SOURCE=inbox|microphone` (дефолт `inbox`), `SPEECH_MICROPHONE_SOURCE`, `SPEECH_MICROPHONE_BUFFER_SECONDS=30`, `..._RECONNECT_BACKOFF_SECONDS=1.0`, `..._RECONNECT_MAX_BACKOFF_SECONDS=30.0`, `SPEECH_MICROPHONE_GAIN_DB=0.0` (AEC/cooldown нет). Запуски — `voice_command_runs` (`source='microphone'`, идемпотентный uuid; `no_wake` на тишину не пишется); аудио в RAM; при `SPEECH_ENQUEUE_VOICE=true` ответ — в `voice_messages`.

Монтирования (`infra/compose.yaml`): `/run/user/1000/pulse/native:/run/pulse/native:ro`, `/home/house/.config/pulse/cookie:/run/pulse/cookie:ro`, `PULSE_SERVER=unix:/run/pulse/native`, `PULSE_COOKIE=/run/pulse/cookie`; без host-network/privileged/root, UID 10001. Сокет `0666`, cookie `0600 house` не читается UID 10001 (warning в stderr, stderr `parec` → `/dev/null`), но PipeWire-Pulse 1.4.2 принимает локальное подключение; строгая cookie-аутентификация — `chmod 0640 cookie` + `group_add: ["1000"]` (не делалось).

Включение/обновление: в `.env` `SPEECH_AUDIO_SOURCE=microphone`, `SPEECH_MICROPHONE_SOURCE=alsa_input.usb-ME6S_MS_N-B_R-UN__3db_ME6S-00.mono-fallback` (остальные — дефолты), `docker compose config -q`, `docker compose build speech-worker && docker compose up -d --force-recreate speech-worker`; проверить heartbeat `ready`, логи, `pactl list source-outputs`. `ME6S` — источник PipeWire по умолчанию, уровень 800% (`pactl set-source-volume ... 800%`); `SPEECH_MICROPHONE_GAIN_DB=0`.

Откат без БД/кода: `SPEECH_AUDIO_SOURCE=inbox` (или удалить ключ) + `docker compose up -d --force-recreate speech-worker`; проверить heartbeat, логи, `inbox`. Миграций нет; полный откат — из `backend.tar.gz`/`compose.yaml`; Pulse-монтирования можно оставить. Проверки: `pytest` (`test_speech_*`), `ruff check .`, `ruff format --check .`.

### 0.7. Добавление камеры (чек-лист; применяется вручную)

1. `id` — латиница/подчёркивания (`coop`), подпись Web UI («Курятник»).
2. Сеть/поток без секретов: `ping <IP>`, `ffprobe` RTSP main/sub (креды из серверного `config.yml`, URL с паролем не печатать); обычно main `subtype=0` для `[record, detect]`, detect 1280×720 @5fps.
3. Бэкап `/srv/ai-house/backups/<имя>/` (`700`: `compose.yaml`, `.env` `600`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`).
4. Frigate: блок камеры в серверный `config.yml` (`ffmpeg.inputs` + `[record, detect]`, `detect`; per-camera objects/filters/motion/zones/review/record/snapshots не задавать) и в `config.example.yml` с плейсхолдерами; YAML (PyYAML), `docker compose config -q`, `docker compose restart frigate` → `healthy`; `/api/stats` (~5 fps, skipped/reconnects), `/api/<id>/latest.jpg`, логи, `docker stats`, `free -h`.
5. Backend при необходимости ассистента/vision: `intents.py` (`ID`, `CAMERA_TITLES[ID]`; `DEFAULT_CAMERAS`/`parse_count_request` не менять), `config.py` (`_KNOWN_CAMERAS`), `tools.py` (`DESCRIBE_CAMERAS`, `_CAMERA_HINTS`; `count_people` — `[living_room, outdoor]`), `.env.example`, тесты; `pytest`, `ruff`.
6. Env: `FRIGATE_NOTIFY_CAMERAS` — только если нужны уведомления при `watch_home=true`; `CLOUD_VISION_CAMERAS` — для `describe_camera`/vision сценариев.
7. Сборка до смены `.env`: `Settings.from_env()` вызывают семь backend-сервисов (`webchat`, `telegram-bot`, `frigate-notifier`, `vision-scenarios`, `egg-tracker`, `voice-notifier`, `speech-worker`) + `migrate`; неизвестная камера в `CLOUD_VISION_CAMERAS` → `SettingsError`. Перед деплоем `git status` чистый (или только осознанно деплоимые правки); копировать только относящиеся файлы `backend/` и пример Frigate; `docker compose build webchat telegram-bot frigate-notifier vision-scenarios egg-tracker voice-notifier speech-worker`.
8. `.env`: изменить только `CLOUD_VISION_CAMERAS` (`600`); preflight: `docker compose run --rm --no-deps webchat python -c "from ai_house.config import Settings; s=Settings.from_env(); print('ok', sorted(s.cloud_vision_cameras))"`.
9. `docker compose up -d --force-recreate webchat telegram-bot frigate-notifier vision-scenarios egg-tracker voice-notifier speech-worker`; `postgres`/`mosquitto`/`frigate`/`homeassistant` не перезапускать.
10. Проверки: 11 сервисов up, `webchat` healthy, `/api/health` 200, restarts=0; логи семи сервисов без ошибок/секретов; `/api/cameras` с `{id, title}`, `/api/cameras/<id>/frame` JPEG, `/api/scenarios/options` видит камеру; `FRIGATE_NOTIFY_CAMERAS` без новой камеры, `watch_home` не трогать; `describe_camera` содержит камеру; `/api/stats`, `docker stats`, `free -h`.
11. Документация и git: обновить `docs/current-state.md`, `docs/hardware.md`, `infra/AGENTS.md`, `infra/README.md`, `backend/AGENTS.md`, `AGENTS.md`, запись в `docs/deploy-log.md`; diff без секретов; `git commit`, `git push origin main`.
12. При сбое: не откатывать БД импровизацией; откат — `config.yml`, `.env`, `backend/` из snapshot, пересборка/пересоздание затронутых сервисов; описать состояние.

### 0.8. Учёт яиц в курятнике (ADR-0016)

1. Бэкап `/srv/ai-house/backups/<имя>/` (`700`: `compose.yaml`, `.env` `600`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`).
2. Каталог фото `/srv/ai-house/data/eggs` — заранее `10001:10001`, `750` (не от root-контейнера).
3. Frigate: зона `nest` у `coop` (`coordinates: "0.41,0.21,0.80,0.21,0.82,0.90,0.42,0.93"`, `inertia: 3`, `objects: [bird]`) в серверный `config.yml` и `config.example.yml`; сверить по кадру 1280×720; `docker compose restart frigate`, healthy, `/api/config`.
4. Синхронизировать `compose.yaml` и `backend/` (не удаляя `voice-agent.env`), `docker compose config -q`.
5. `docker compose build webchat egg-tracker`; миграция из свежего `webchat` (`0014_eggs`; повторно — «новых миграций нет»).
6. В `.env` `EGG_TRACKER_ENABLED=false` (если нет), пересоздать `webchat`; при `false` `egg-tracker` выходит с кодом 0 — не оставлять с `restart: unless-stopped`, проверить `docker compose run --rm --no-deps egg-tracker` («Учёт яиц выключен»).
7. Включить: `EGG_TRACKER_ENABLED=true` (остальные `EGG_*` — дефолты из `config.py`/`backend/.env.example`, в т.ч. `EGG_VISION_CROP=0.41,0.21,0.82,0.93`, `EGG_VISION_MAX_SIDE=1024`; `coop` в `CLOUD_VISION_CAMERAS`), `docker compose up -d --no-deps egg-tracker`; проверить 11 сервисов, `webchat` healthy, `egg-tracker` running/restarts=0, `debug_logs`, `/api/coop/overview`; ошибка конфигурации → `SettingsError`.
8. Откат: `EGG_TRACKER_ENABLED=false` + остановить `egg-tracker` (или файлы из бэкапа); `0014` только добавляет таблицы `coop_*` (старый код совместим; старый `migrate` → `unknown_in_db`; откат схемы — только из дампа).

## 1. Целевая платформа

- **ОС**: Debian 13.8 на Intel Core i3-7100U; 8 ГБ RAM (7,7 GiB), диск 1,9 ТБ — §0 и [hardware.md](hardware.md).
- **Контейнеры**: Docker Engine + Docker Compose; SSH по ключам, удалённый доступ — VPN; обновления — плановые, с проверкой бэкапов.

## 2. Home Assistant Container

- HA Container — **без add-ons**; все сервисы (Mosquitto, Zigbee2MQTT, Frigate, go2rtc, TTS, Whisper и т.д.) — отдельными контейнерами через Compose.
- Конфигурация — `/srv/ai-house/app/homeassistant` (том `/config`); в репозитории — очищенный пример `infra/homeassistant/configuration.example.yaml` (без `secrets.yaml`/токенов/.storage).
- Параметры, онбординг и деплой — §0.5 и [infra/compose.yaml](../infra/compose.yaml); факты — [current-state.md](current-state.md) §3.

## 3. Каталоги на сервере

```
/srv/ai-house/
├── app/        # конфигурации приложений (HA и др.)
├── data/       # данные приложений и БД (тома PostgreSQL и т.п.)
├── media/      # снимки, видеофрагменты (файловое хранилище; в БД — только метаданные)
├── models/     # локальные модели (LLM, детекторы, TTS/STT)
├── logs/       # логи вне Docker-логов (если нужны)
└── backups/    # локальные копии (основной бэкап — на другом носителе)
```

## 4. dev / prod

- **dev и prod разделяются**: разные compose-проекты (имена/каталоги/переменные), dev — отдельная машина/виртуалка (эмуляторы HA/MQTT, Mock Provider).
- **Обычные тесты не управляют prod** (сервисы, prod-БД, реальные уведомления).
- Секреты — через env/секрет-файлы; в репозитории только `.env.example`.

## 5. Сервисы и правила Compose

- Фиксированные теги образов; **без `latest` в production**; `logging: json-file` с `max-size`/`max-file`; healthchecks + restart-политики (`unless-stopped`).
- Ограничения CPU/RAM для тяжёлых сервисов (Frigate, LLM, Whisper) — в бюджете RAM ([hardware.md](hardware.md)).
- Порядок запуска: PostgreSQL/Mosquitto → HA/Z2M → AI House Core → Frigate/go2rtc → голосовой стек; `depends_on` с healthcheck.
- **Админ-порты не публиковать наружу** (LAN/VPN); Docker socket не монтировать без обоснования.

### 5.1. Пример сервиса telegram-bot

Telegram-бот использует тот же образ, что веб-чат; полный compose — [infra/compose.yaml](../infra/compose.yaml) (= `/srv/ai-house/app/compose.yaml`). Фрагмент:

```yaml
services:
  telegram-bot:
    build: ./backend
    command: ["python", "-m", "ai_house.telegram_bot"]
    env_file: .env
    depends_on: [frigate]
    restart: unless-stopped
    logging: {driver: json-file, options: {max-size: "10m", max-file: "3"}}
```

Общий `.env` с webchat: переменные Frigate/LLM плюс `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS`, при необходимости `TELEGRAM_PROXY_URL`; пустой токен — выход с кодом 0. На VPS (`10.77.0.1`) — `tinyproxy` (`Listen 10.77.0.1`, порт 8888, `Allow 10.77.0.2`, `ConnectPort 443`) для `api.telegram.org`; в `.env` — `TELEGRAM_PROXY_URL=http://10.77.0.1:8888`; прокси принимает только VPN.

## 6. Порядок первоначального запуска (план, этап 1–3)

1. Debian Minimal, SSH по ключам, часы/NTP, статический адрес/hostname.
2. Docker Engine и Compose plugin.
3. Каталоги `/srv/ai-house/...` и права.
4. PostgreSQL, Mosquitto и проверка healthcheck'ов.
5. Home Assistant Container, первый вход, токены в секрет-хранилище.
6. Zigbee2MQTT + координатор; сопряжение устройств.
7. AI House Core (после этапа 3).
8. Остальные сервисы — по roadmap.

Конкретные команды — при реализации.

## 7. Обновления

- Перед обновлением: проверить бэкап, зафиксировать версии образов; обновлять по одному сервису с проверкой healthcheck и функциональности; откат — к зафиксированной версии.
- HA и Frigate — с чтением breaking changes их документации; backend — §0.1 и [skill](../.claude/skills/deploy-backend/SKILL.md).

## 8. Бэкапы

**Регулярные бэкапы не настроены:** только разовые snapshot'ы `/srv/ai-house/backups/<имя>/` (перечень — [deploy-log.md](deploy-log.md)); регулярные бэкапы — приоритет.

Копировать: HA; Zigbee2MQTT + coordinator backup; дампы PostgreSQL; конфигурации/сценарии/политики AI House; `.env`-секреты — через защищённое хранилище. Хранить **на другом физическом носителе** (внешний диск/NAS), **проверять восстановление** (непроверенный бэкап = отсутствующий); скрипты — в `scripts/` при реализации.
