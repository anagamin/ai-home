# infra — конфигурация инфраструктуры (production, сервер)

Синхронизированные (очищенные от секретов) конфигурации compose-проекта `ai-house`,
который работает на домашнем сервере (мини-ПК Intel Core i3-7100U, 2 ядра/4 потока,
2.4 ГГц, 8 ГБ RAM (в системе 7,7 GiB, доступно ~5,3 GiB), диск 1,9 ТБ; уточнено
владельцем 28.12.2026; Debian 13.8, Docker Engine + Compose) в каталоге `/srv/ai-house/app`.
Общие правила — [AGENTS.md](AGENTS.md);
фактическое состояние сервера — [../docs/current-state.md](../docs/current-state.md);
процедура обновления — [../docs/deployment.md](../docs/deployment.md).

## Что здесь лежит

| Файл | Назначение |
|---|---|
| `compose.yaml` | Production-версия compose-проекта `ai-house`: 11 задеплоенных сервисов (mosquitto, frigate, postgres, webchat, telegram-bot, frigate-notifier, vision-scenarios, egg-tracker, voice-notifier, homeassistant и speech-worker; синхронизирована с серверной версией, `egg-tracker` задеплоен 01.01.2027) |
| `frigate/config/config.example.yml` | Пример конфига Frigate 0.18.4 с плейсхолдерами вместо учётных данных; включает изменения этапа: широкий `objects.track` (COCO-91), `objects.filters`, `review.alerts.labels`, `snapshots.quality: 90`, **`record.enabled: true`** (запись detect-потока для видео-уведомлений — роли `record`+`detect` на одном input); с 28.12.2026 синхронизирован с сервером: `living_room` — main-поток `subtype=0`, detect 1280×720 (апскейл 2560×1440 и per-camera motion/filters отменены), встроенный `go2rtc` (потоки `living_room_cat_source` и кроп-поток `living_room_cat` через VAAPI) и отдельная камера `living_room_cat` 1620×480 с зонами `cat_await`/`cat_plant` (per-camera `objects.track` `living_room` на сервере в пример не дублируется); с 01.01.2027 добавлена камера `coop` (курятник, IP 192.168.1.119, main-поток `subtype=0` 1920×1080, роли `record`+`detect`, detect 1280×720 @5fps, глобальные настройки) и зона `nest` у `coop` (`coordinates "0.41,0.21,0.80,0.21,0.82,0.90,0.42,0.93"`, `inertia: 3`, `objects: [bird]`; ADR-0016) |
| `mosquitto/config/mosquitto.conf` | Точная копия серверного конфига Mosquitto 2.0.23 |
| `mosquitto/config/acl` | ACL: пользователь `frigate`, `topic readwrite frigate/#` |
| `voice-agent/ai-house-voice-agent.service` | systemd --user юнит хост-агента (`python3 -m ai_house.voice_agent`, пользователь `house`, Unix-сокет) |
| `voice-agent/README.md` | Установка хост-агента: общий GID 10002, каталог сокета `2770`, `voice-agent.env`, проверка `curl --unix-socket` |
| `homeassistant/configuration.example.yaml` | Пример `configuration.yaml` для Home Assistant Container (только базовый UI, без секретов/интеграций/MQTT/устройств; ADR-0014); на сервере с 28.12.2026 развёрнут как `/srv/ai-house/app/homeassistant/configuration.yaml`, онбординг владельца не выполнен |
| `models/speech-models.json` | Манифест локальных ONNX-моделей голосового ввода (URL, ревизия, размер, SHA-256, целевые пути `/srv/ai-house/models/{wake,stt}`; весов в git нет; ADR-0014); модели скачаны на сервер 28.12.2026 (~255 МБ) и проверены SHA-256 |
| `../scripts/fetch_speech_models.sh` | Скачивание и SHA-256-проверка моделей из манифеста (fail-fast; `SPEECH_MODELS_TARGET`, `SPEECH_MODELS_INCLUDE_V3=1` для fallback GigaAM v3); использован на сервере 28.12.2026 |

## Соотношение с сервером

- **Задеплоено на сервер 28.12.2026 (ADR-0014; бэкапы `pre-ha-20261228T141614Z`, `pre-speech-20261228T144524Z`):** в `compose.yaml` добавлены
  `homeassistant` (`ghcr.io/home-assistant/home-assistant:2026.12.3`, digest
  `sha256:fa89e5dd48140095bf5294949a4c8fdf5fd1bcf25bd2ef5b94638a68a140bbae`, `network_mode: host` —
  8123 на всех интерфейсах хоста, ограничивать файрволом/NAT/сетью, без privileged,
  `mem_limit: 1024m`, `cpus: 1.0`, конфиг `/srv/ai-house/app/homeassistant:/config`,
  healthcheck `:8123/manifest.json`) и `speech-worker` (`Dockerfile.speech`, `python -m
  ai_house.speech_worker`, `mem_limit: 1024m`, `cpus: 1.0`, `tmpfs /tmp:64m`, тома
  `/srv/ai-house/models:/models:ro` и `/srv/ai-house/data/speech-worker:/run/speech-worker`,
  heartbeat-healthcheck; `SPEECH_ENABLED=false`, `SPEECH_BRAIN_MODE=deterministic`,
  `SPEECH_ENQUEUE_VOICE=false` — без LLM и без озвучки, переменных `SPEECH_*` в `.env` нет).
  Оба сервиса работают: HA running/healthy, restarts=0, RAM ~256–290 MiB, `/manifest.json` 200,
  UI 302 на `/onboarding.html`, **онбординг не выполнен** (владелец создаёт owner сам; LAN
  `http://192.168.1.89:8123`, VPN `http://10.77.0.2:8123`), интеграции/MQTT/устройства не
  настраивались; `speech-worker` healthy, restarts=0, idle ~31,7 MiB, CPU 0,1%, heartbeat
  `disabled`. Миграция `0013_voice_command_runs` применена (`schema_migrations` 0001–0013,
  повторно — «новых миграций нет»); модели в `/srv/ai-house/models/{wake,stt}` (~255 МБ)
  скачаны и проверены SHA-256; синтетический benchmark/негативы пройдены (тёплые 10/10 ok,
  e2e median ~619 мс, STT median ~504 мс, `ru_maxrss` ~528 MiB; `silence`/`no_wake`/`wake_only`
  → `no_wake`/`no_wake`/`no_speech`), записи в БД не создавались, `watch_home=false`,
  `alice_connected=true`, `voice_messages=0` не менялись. **Обязательно заранее создавать
  `/srv/ai-house/data/speech-worker` и `inbox` с владельцем `10001:10001`** — иначе Docker
  создаст каталог от root, и heartbeat получит `PermissionError` (инцидент 28.12.2026
  14:55–14:56:38 UTC, 76 warning; исправлено владельцем, heartbeat пишется). Не проверялись:
  `SPEECH_ENABLED=true`, реальный микрофон/PipeWire/wake word на живой речи/шуме, реальное
  воспроизведение ответа на колонке, онбординг HA; открытые minor-замечания —
  [../docs/current-state.md](../docs/current-state.md), раздел 7. Порядок деплоя, бэкапы,
  скачивание моделей и синтетический тест — [../docs/deployment.md](../docs/deployment.md),
  раздел 0.5.
- **`compose.yaml`** — production-версия, синхронизированная с сервером: 11 сервисов
  (`mosquitto`, `frigate`, `postgres`, `webchat`, `telegram-bot`, `frigate-notifier`,
  `vision-scenarios` — сценарии камер, ADR-0010, `egg-tracker` — учёт яиц в курятнике,
  ADR-0016, `voice-notifier` — голосовые
  уведомления, ADR-0011, `homeassistant` и `speech-worker` — ADR-0014). **`vision-scenarios` задеплоен 27.12.2026** (бэкап
  `pre-scenarios-20261227T150758Z`, `docker compose config -q` — OK), **29.12.2026 vision-проверка
  сценариев переведена на полный кадр события** (коммиты `b411090`/`c002b1d`, бэкап
  `pre-visionfull-20261228T213725Z`, пересобран/пересоздан только `vision-scenarios`),
  **`voice-notifier`
  задеплоен 28.12.2026** (бэкап `pre-voice-20261228T000318Z`, миграции 0008/0009,
  все 8 сервисов up, `webchat` healthy, хост-агент `ai-house-voice-agent` active).
  **28.12.2026 задеплоен блок `LLM_SYSTEM_PROMPT_EXTRA` / общей истории `main` / озвучки чата /
  ленты уведомлений** (`get_recent_notifications`): `compose.yaml` не менялся, собраны 5 образов,
  пересозданы 5 сервисов, 8 сервисов up, `webchat` healthy, restarts=0, `frigate`/`postgres`/`mosquitto`
  не перезапускались; бэкап `pre-chatvoice-20261228T093753Z` (compose.yaml, `.env`, `voice-agent.env`,
  `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`); в серверном `.env` заданы
  `LLM_SYSTEM_PROMPT_EXTRA` (текст только на сервере, в репозиторий/доки не входит) и
  `VOICE_CHAT_MAX_TEXT_LENGTH=1000`, подняты лимиты длинной озвучки (180 с / 120 с / 16 МиБ);
  `voice-agent.env` без изменений (3 ключа), агент перезапущен на новых дефолтах,
  `/v1/status` 200 (`connected=true`, `sink_available=true`), без токена 401; проверены стиль «хозяин»,
  сохранение истории `main` после рестарта `webchat` (18 сообщений, 24 ч), озвучка чата
  `queued` → `sent` за 13 с (агент 4,65 с, запись `chat_voice`/`voice` в `notification_events`),
  отмена при `alice_connected=false` (`cancelled/voice_disabled` без события), `get_recent_notifications`
  (`ok, count=2, Europe/Moscow`), UI-чекбокс «Озвучивать ответ голосом», `pageErrors=0`;
  не проверялись слышимость двух тестовых фраз (12:50:17/12:51:33 MSK), живой обмен Telegram↔webchat
  и `error`-путь без озвучки вживую.
  27.12.2026 `living_room` переключён на main-поток `subtype=0`
  (1280×720; с 28.12.2026 detect 2560×1440, per-camera `motion` и `objects.filters`
  cat/dog — бэкап `pre-catdetect-20261227T230914Z`; в тот же день 28.12.2026
  detect возвращён на 1280×720 без per-camera motion/фильтров, добавлена
  зум-камера окна `living_room_cat` через встроенный `go2rtc` (кроп 810×240+330+180 → 1620×480 @5fps,
  VAAPI, track cat/dog, зоны `cat_await`/`cat_plant`, только detect), бэкап
  `pre-catzoom-20261228T125039Z`, перезапущен только `frigate`; сценарии переведены
  на `living_room_cat` через API, обновлён `CLOUD_VISION_CAMERAS` и пересобраны/пересозданы
  5 backend-сервисов; живое срабатывание с котом ещё не проверено — см.
  [../docs/current-state.md](../docs/current-state.md), разделы 3, 7);
  бэкап переключения — `pre-main-stream-20261227T160141Z`. 27.12.2026 RTSP-медиа
  камеры были нестабильны, 28.12.2026 после рестарта поток работает — см.
  [../docs/current-state.md](../docs/current-state.md), раздел 3.
  Особенности и ограничения сценариев — там же (разделы 3, 7).
  `build.context: ./backend` на сервере указывает на `/srv/ai-house/app/backend`
  (копия `backend/` из репозитория); поэтому запуск `docker compose` с этим файлом
  осмыслен только на сервере.
- Миграции БД применены на сервере: `0001_app_states`, `0002_frigate_notifications`,
  `0003_delivery_status_default`, `0004_notification_episodes` и `0005_episode_safety` —
  все через штатный `python -m ai_house.migrate` (0003 добавляет DEFAULT 'pending' для
  статусов доставок — фикс бага 0002, найденного при живой проверке доставки; 0004 создаёт
  таблицы эпизодов `frigate_event_episodes`/`frigate_media_deliveries` и удаляет старые
  queued-receipts и таблицу `frigate_notification_deliveries` из 0002; 0005 — нормализация
  `ended_at` закрытых эпизодов и `false_positive` в CHECK `end_reason`, исправления по
  независимому ревью 26.12.2026). **Миграция `0006_camera_scenarios`** (таблицы
  `camera_scenarios`, `camera_scenario_incidents`, `camera_scenario_deliveries` для
  сценариев камер) применена на сервере 27.12.2026 (повторный `migrate` идемпотентен).
  **0007 `debug_logs`** (журнал отладки) — 27.12.2026; **0008 `voice_delivery_channels`**
  (каналы доставки сценариев, `camera_scenario_deliveries`: `id` PK, nullable `chat_id`,
  `UNIQUE NULLS NOT DISTINCT`, канал `voice`) и **0009 `alice_connection_state`**
  (ключ `alice_connected`) — 28.12.2026; **0010 `voice_messages`** (очередь озвучки ответов
  веб-чата), **0011 `conversation_messages`** (общая история диалога webchat/Telegram, ключ `main`),
  **0012 `notification_events`** (лента доставленных уведомлений), **0013 `voice_command_runs`**
  (учёт запусков голосового ввода, retention 30 дней) — 28.12.2026; **0014 `eggs`** (таблицы
  учёта яиц `coop_visits`/`coop_egg_counts`/`coop_egg_state`/`coop_lay_events`/`coop_collections`/`coop_daily_stats`,
  retention 30 дней, `coop_daily_stats` — бессрочно) — 01.01.2027; всего применены
  0001–0014, повторный `migrate` — «новых миграций нет». **Миграции forward-only; откат кода зависит от
  целевого образа**: (i) откат на образ, собранный после 0004, но до 0005,
  совместим со схемой 0005, но запускать `python -m ai_house.migrate` из такого
  кода нельзя — мигратор упадёт с ошибкой unknown_in_db (в `schema_migrations`
  есть запись 0005, которой нет в старом коде); (ii) откат на образ до 0004
  (со старой таблицей доставок) требует восстановления БД из бэкапа —
  старый воркер ожидает удалённую таблицу `frigate_notification_deliveries`;
  (iii) откат кода с 0010–0012 совместим со схемой (только новые таблицы), но старый `migrate`
  упадёт с `unknown_in_db`; откат схемы 0010–0012 — восстановлением БД из
  `pre-chatvoice-20261228T093753Z/postgres.sql`; (iv) откат кода с 0013 совместим со схемой
  (таблица `voice_command_runs` только новая), но старый `migrate` упадёт с `unknown_in_db`;
  откат схемы 0013 — восстановлением БД из `pre-speech-20261228T144524Z/postgres.sql`.
- **Доставка Telegram-уведомлений frigate-notifier проверена вживую 26.12.2026**,
  включая модель эпизодов: фото в начале каждого 60-с эпизода + видео за эпизод
  (sendPhoto/sendVideo; детали — `docs/current-state.md`, раздел 7).
- **`frigate/config/config.example.yml`** — пример, не готов к запуску: RTSP-учётные данные и
  MQTT-пароль заменены на плейсхолдеры `<RTSP_USER>` / `<RTSP_PASSWORD>` / `<MQTT_PASSWORD>`.
  Фактический `config.yml` с секретами живёт только на сервере. Пороги фильтров — стартовые,
  подбираются по реальным кадрам (см. комментарии в файле); motion masks не заданы.
  С 28.12.2026 пример синхронизирован с сервером: `living_room` использует main-поток
  (`subtype=0`, 1280×720), detect 1280×720 (апскейл 2560×1440 и per-camera `motion`/
  `objects.filters` cat/dog удалены тем же днём после неудачной дневной детекции кота),
  встроенный `go2rtc` (ffmpeg-шаблон `h264_vaapi_t`, потоки `living_room_cat_source` и
  `living_room_cat` с crop 810:240:330:180, fps=5, scale 1620×480 через VAAPI) и камера
  `living_room_cat` (input `rtsp://127.0.0.1:8554/living_room_cat`, detect 1620×480 @5fps,
  track cat/dog, фильтры cat/dog 0.35/0.4/0.0008, motion frame_height 100/threshold 25/
  contour_area 10/improve_contrast false, зоны `cat_await`/`cat_plant` в координатах кропа,
  snapshots включены, record выключен). Per-camera `objects.track` `living_room` (22 метки)
  и зоны `living_room` на сервере в пример не дублируются.
  Запись видео (`record.enabled: true`, роли `record`+`detect` на одном input) нужна
  видео-уведомлениям за эпизоды событий; включена на сервере 26.12.2026 (проверено:
  `record.enabled: true` в `/api/config`, записи в `/srv/ai-house/media/frigate/recordings`
  появились).
  С 01.01.2027 в примере и на сервере добавлена камера **`coop`** («Курятник», IP
  `192.168.1.119`, модель как у `living_room`): main-поток `subtype=0` (HEVC 1920×1080
  20 fps + pcm_alaw), роли `[record, detect]`, detect 1280×720 @5fps, без per-camera
  переопределений (глобальные `objects`/`filters`/`motion`/`review`/`record`/`snapshots`).
  В `FRIGATE_NOTIFY_CAMERAS` (`living_room,outdoor`) камера **не входит** — уведомления
  `frigate-notifier` при `watch_home=true` по курятнику не отправляются; в
  `CLOUD_VISION_CAMERAS` добавлена (`living_room,living_room_cat,outdoor,coop`) — доступна
  `describe_camera` (веб-чат, Telegram, speech-worker) и vision-проверке сценариев.
  Факт деплоя 01.01.2027: бэкап `pre-coop-20270101T153513Z`, `frigate` перезапущен
  (healthy), 6 backend-образов пересобраны/пересозданы, все 10 сервисов up,
  `webchat` healthy; замеры нагрузки — `docs/current-state.md`.
- **`mosquitto/config/passwd`** в репозиторий НЕ входит (секрет): файл с хэшами паролей
  генерируется/обновляется на сервере утилитой `mosquitto_passwd`. Конфиг и ACL — копии серверных.
- **`.env`** — только на сервере; в репозитории его заменяет [../backend/.env.example](../backend/.env.example).

## Сервис postgres (новый)

- Образ `postgres:18.6-trixie`; порт наружу **не публикуется** (только docker-сеть).
- Том данных: `/srv/ai-house/data/postgresql:/var/lib/postgresql`. В образах PostgreSQL 18+
  `PGDATA` переехал в `/var/lib/postgresql/<major>/docker`, поэтому монтируется
  `/var/lib/postgresql` целиком (а не `/var/lib/postgresql/data`, как в 17-).
- `POSTGRES_DB`/`POSTGRES_USER`/`POSTGRES_PASSWORD` берутся из `.env` при интерполяции
  compose; `env_file` для postgres намеренно не используется (не передавать лишние секреты).
  Отсутствие `POSTGRES_PASSWORD` — ошибка интерполяции, compose не стартует.
- `webchat`, `telegram-bot` и `frigate-notifier` ждут `postgres: condition: service_healthy`.

## Сервис frigate-notifier (новый)

Тот же backend-образ, `command: python -m ai_house.frigate_notifier`; опрашивает Frigate API,
пишет события в PostgreSQL. Зависимости: `frigate` (started) и `postgres` (healthy).

## Сервис vision-scenarios (задеплоен 27.12.2026; полный кадр для vision — 29.12.2026)

Тот же backend-образ (сборка `./backend`), `command: python -m ai_house.vision_scenarios`;
отдельный воркер сценариев камер (см. `docs/decisions/0010-camera-scenarios.md`): читает
сценарии из PostgreSQL, опрашивает активные события Frigate (`GET /api/events?in_progress=1`),
считает dwell/cooldown, при `vision_prompt` отправляет полный кадр события в облачную
vision-модель (только для камер из `CLOUD_VISION_CAMERAS`, с почасовым бюджетом) и доставляет
подтверждённые фото в Telegram по `TELEGRAM_ALLOWED_USER_IDS`. Независим от `watch_home`
и `frigate-notifier`. Без портов; `mem_limit: 192m` (замер на сервере 27.12.2026:
35,15 МиБ / 192 МиБ, ~18,3%); `logging` json-file 10m×3; `restart: unless-stopped`;
`depends_on`: `frigate` (started) и `postgres` (healthy). Healthcheck в compose пока нет.
Задеплоен 27.12.2026 (парсер `data.box` исправлен и передеплоен 27.12.2026, живая
проверка 50/50 боксов); 29.12.2026 задеплоена vision-проверка по полному кадру события
(коммиты `b411090`/`c002b1d`, бэкап `pre-visionfull-20261228T213725Z`, пересобран и пересоздан
только `vision-scenarios`, миграций нет, 10 сервисов up, restarts=0, RAM 35,85 МиБ / 192 МиБ,
логи и `debug_logs` без ошибок; живое срабатывание с полным кадром ещё не проверено);
27.12.2026 владелец создал в БД 2 сценария (`Впусти кота`
на `cat_await`, `Охрана растения` на `cat_plant`; инцидентов 11 (1 expired, 2 unknown,
8 rejected — по 28.12.2026, до деплоя полного кадра), доставок 0 — живое
срабатывание не проверено; на 27.12.2026 камера `living_room` не отдавала поток, с
28.12.2026 потоки работают (detect `living_room` 1280×720, `living_room_cat` 1620×480,
`outdoor` 640×720), проверка на коте предстоит). В
`infra/frigate/config/config.example.yml` зоны `cat_await`/`cat_plant` и per-camera
`objects.track` `living_room` (есть на сервере) на `living_room` не синхронизированы;
main-поток `living_room` (`subtype=0`, detect 1280×720), встроенный `go2rtc` и камера
`living_room_cat` (1620×480, зоны в координатах кропа) в примере синхронизированы
(см. `docs/current-state.md`, раздел 3). С 28.12.2026 оба сценария владельца переведены
через API на камеру `living_room_cat` (`config_version` 7 и 5 на 29.12.2026).

## Голосовой контур: хост-агент и voice-notifier (задеплоено 28.12.2026)

- **Хост-агент** `infra/voice-agent/ai-house-voice-agent.service` — systemd --user
  юнит пользователя `house`: `python3 -m ai_house.voice_agent` (stdlib-only) слушает
  Unix-сокет `/srv/ai-house/data/voice-agent/agent.sock` (`0660`, каталог `2770`,
  группа `voice-agent` GID `10002`), управляет Bluetooth-колонкой (`bluetoothctl
  connect/disconnect/info <MAC>`) и воспроизведением WAV
  (`pw-play --target=<sink> <tmpfile>` через PipeWire; sink — явно заданный
  `VOICE_AUDIO_SINK` или, если он не задан, `bluez_output` нужного MAC с любым
  суффиксом `.1`/`.2`; default sink не используется).
  Токен — `VOICE_AGENT_TOKEN` в `/srv/ai-house/app/backend/voice-agent.env`
  (владелец `house`, права `600`; не в git); TCP-порта, D-Bus, `/dev/snd`,
  `network_mode: host` и docker.sock нет.
  Установка и проверка — [voice-agent/README.md](voice-agent/README.md).
- **Сервис `voice-notifier`** (раздел в `compose.yaml`): сборка `./backend` с
  `Dockerfile.voice` (backend + `torch==2.16.0+cpu` с CPU-индекса PyTorch, без CUDA,
  `numpy==2.5.5`; модель Silero v5 пишет WAV через stdlib `wave`, дополнительные
  аудио-библиотеки не нужны), `command: python -m ai_house.voice_notifier`,
  `depends_on: postgres (healthy)`, `env_file: .env`, тома
  `/srv/ai-house/models:/models:ro` (модель Silero TTS в образ не входит) и
  `/srv/ai-house/data/voice-agent:/run/voice-agent` (сокет агента), `group_add: 10002`,
  `tmpfs: /tmp:128m`, `mem_limit: 1536m` (пик Silero/torch ~743 МиБ по замерам),
  `cpus: 1.0`, `restart: unless-stopped`, логи json-file 10m×3. `webchat` получил
  такое же монтирование сокета и `group_add: 10002` (API `alice_connected`).
  **Порядок включения:**
  1. Создать на хосте системную группу `voice-agent` (GID `10002`) и каталог сокета
     с владельцем и правами: `getent group voice-agent || sudo groupadd --system
     --gid 10002 voice-agent; sudo install -d -m 2770 -o house -g voice-agent
     /srv/ai-house/data/voice-agent`.
  2. Создать `/srv/ai-house/app/backend/voice-agent.env` с владельцем `house` и
     правами `600` (`sudo install -m 600 -o house -g house /dev/null ...`, затем
     `sudo -u house head -c 0 ...` — см. [voice-agent/README.md](voice-agent/README.md)).
  3. Установить и запустить user-юнит агента на хосте (`systemctl --user enable --now
     ai-house-voice-agent`), проверить `GET /v1/status` через Unix-сокет.
  4. Добавить `VOICE_*` в `.env` (см. `backend/.env.example`; `VOICE_NOTIFY_ENABLED`
     по умолчанию `false` и в коде, и в примере — включить осознанно после
     заполнения `VOICE_AGENT_TOKEN`/`VOICE_BLUETOOTH_MAC`) и положить модель
     `v5_6_ru.pt` в `/srv/ai-house/models/silero/` (права на чтение для контейнера).
  5. **Сначала собрать новый образ `webchat`**: `docker compose build webchat`.
     В текущем (старом) образе `webchat` нет миграций 0008/0009, поэтому запускать
     миграцию из старого образа нельзя — она выполняется только из свежесобранного.
  6. Применить миграции 0008/0009 из свежесобранного образа:
     `docker compose run --rm webchat python -m ai_house.migrate`.
  7. Собрать `voice-notifier` и пересоздать `webchat`:
     `docker compose up -d --build voice-notifier webchat` (остальные сервисы с
     общим backend-кодом — `telegram-bot`/`frigate-notifier`/`vision-scenarios` —
     пересобрать/пересоздать при необходимости, если менялся их код;
     образы у сервисов отдельные `ai-house-*`).
  **Задеплоено на сервер 28.12.2026:** бэкап `pre-voice-20261228T000318Z`, миграции 0008/0009
  применены, образ `ai-house-voice-notifier` 1,65 ГБ (сборка 6m40s), 8 сервисов up,
  `VOICE_NOTIFY_ENABLED=true`, тестовая фраза синтезирована и воспроизведена (владелец
  подтвердил слышимость), реальный сценарий с голосом ещё не проверялся. С 28.12.2026
  `voice-notifier` обрабатывает также очередь озвучки ответов веб-чата (`voice_messages`,
  миграция 0010, `VOICE_CHAT_MAX_TEXT_LENGTH=1000`, общий пайплайн `chat → scenario`),
  лимиты WAV подняты до 120 с / 16 МиБ, таймаут воспроизведения — 180 с. Локально в
  окружении разработки docker/torch нет — проверяйте `docker compose config -q` и сборку
  на сервере.

## Home Assistant и локальный голосовой ввод (задеплоено 28.12.2026)

- **`homeassistant`** (в `compose.yaml`): образ `ghcr.io/home-assistant/home-assistant:2026.12.3`,
  `network_mode: host` (8123 на всех интерфейсах хоста; наружу не публиковать, ограничивать
  файрволом/NAT/сетью), без privileged и Docker socket, `mem_limit: 1024m`, `cpus: 1.0`,
  `stop_grace_period: 60s`, `TZ=Europe/Moscow`, тома `/etc/localtime:ro` и
  `/srv/ai-house/app/homeassistant:/config`, healthcheck `GET :8123/manifest.json`.
  Конфиг на сервере — `/srv/ai-house/app/homeassistant/configuration.yaml` из
  `homeassistant/configuration.example.yaml` (без секретов). Running/healthy, restarts=0,
  RAM ~256–290 MiB; онбординг владельца не выполнен, интеграции/MQTT/устройства не подключены.
- **`speech-worker`** (в `compose.yaml`): сборка `./backend` с `Dockerfile.speech`,
  `command: python -m ai_house.speech_worker`, без портов; Python 3.13, `onnxruntime==1.32.0`,
  `onnx-asr==0.13.0`, `numpy==2.5.5`, `soxr==1.2.0`, без torch/ffmpeg; `mem_limit: 1024m`,
  `cpus: 1.0`, `tmpfs /tmp:64m`, тома `/srv/ai-house/models:/models:ro` и
  `/srv/ai-house/data/speech-worker:/run/speech-worker`, heartbeat-healthcheck (start_period 120s).
  Задеплоен выключенным: `SPEECH_ENABLED=false` (heartbeat `disabled`), `SPEECH_BRAIN_MODE=deterministic`,
  `SPEECH_ENQUEUE_VOICE=false`; переменных `SPEECH_*` в серверном `.env` нет (дефолты кода/примера).
  Код возвращает `healthcheck`; модели — `wake/nafanya.onnx`, `wake/melspectrogram.onnx`,
  `wake/embedding_model.onnx`, `wake/silero_vad.onnx`, `stt/gigaam-v4-e2e-ctc-int8/{config.json,v4_ctc.int8.onnx,v4_ctc_e2e_vocab.txt}`
  (~255 МБ, SHA-256 проверены `scripts/fetch_speech_models.sh`).
  **Каталоги `/srv/ai-house/data/speech-worker` и `/srv/ai-house/data/speech-worker/inbox`
  обязательно создать заранее с владельцем `10001:10001`** — иначе Docker создаст точку
  монтирования от root, и heartbeat получит `PermissionError` (было 28.12.2026). После
  исправления прав heartbeat пишется, контейнер healthy. Модели и globals — по
  `infra/models/speech-models.json`; порядок включения и синтетический тест — `docs/deployment.md`,
  раздел 0.5, замеры — `docs/hardware.md`.
- **Захват с USB-микрофона (ADR-0015; задеплоено 01.01.2027, бэкап `pre-mic-20270101T114644Z`):**
  `speech-worker` (`Dockerfile.speech` + `pulseaudio-utils`, `parec`) читает явный Pulse-источник
  `ME6S` (`SPEECH_AUDIO_SOURCE=microphone` и `SPEECH_MICROPHONE_SOURCE` в `.env`; остальные
  `SPEECH_MICROPHONE_*` — дефолты: 30 с очередь, backoff 1→30 с, gain 0.0), кадры 80 мс PCM16
  16 кГц mono → `StreamingSpeechSegmenter` (wake/VAD с сохранением состояния, пороги как у batch)
  → `voice_command_runs` (`source='microphone'`, стабильный uuid события при retry; `no_wake` на
  тишину не пишется); аудио только в RAM. В `infra/compose.yaml` (= серверный `compose.yaml`)
  добавлены read-only монтирования `/run/user/1000/pulse/native` → `/run/pulse/native` и
  `/home/house/.config/pulse/cookie` → `/run/pulse/cookie`, `PULSE_SERVER=unix:/run/pulse/native`,
  `PULSE_COOKIE=/run/pulse/cookie`; без host-network/privileged/root, UID 10001 сохранён.
  На сервере сокет `0666`, cookie `0600 house` не читается UID 10001 (warning libpulse в stderr,
  stderr `parec` → `/dev/null`), но PipeWire-Pulse 1.4.2 принимает локальное подключение из
  контейнера (проверено `pactl info`/`parec`). Деплой 01.01.2027: пересобран/пересоздан только
  `speech-worker` (`running/healthy`, restarts=0, heartbeat `ready`, RAM 453,3 MiB / 1 GiB,
  `pactl list source-outputs` — `ai-house-speech-worker` на `ME6S`, smoke-RMS −72,45 dBFS / пик
  −62,01 dBFS, БД/состояния не менялись). Исправления ревью передеплоены 01.01.2027 (бэкап
  `pre-micfix-20270101T121036Z`): `speech-worker` healthy, heartbeats `ready`/`degraded` (healthcheck
  учитывает статус), `audio_duration_seconds`/`wake_ms`/`total_ms` без фона тишины, таймаут чтения
  `parec` 10 с, backoff сбрасывается после стабильного окна ≥30 с, в логе `returncode`; тесты
  1277 passed / 22 skipped. Откат: `SPEECH_AUDIO_SOURCE=inbox` + пересоздание
  `speech-worker` (порядок — `docs/deployment.md`, раздел 0.6). Живой wake word/фраза и
  воспроизведение ответа не проверялись.

## Сервис egg-tracker (задеплоен 01.01.2027)

`egg-tracker` (ADR-0016; задеплоен 01.01.2027, бэкап `pre-eggs-20270101T191432Z`,
миграция `0014_eggs` применена, `schema_migrations` 0001–0014): тот же backend-образ,
`command: python -m ai_house.egg_tracker`, `container_name: ai-house-egg-tracker`, без портов,
`mem_limit: 192m`, `logging` json-file 10m×3, `depends_on` `frigate` (started) и `postgres`
(healthy), том `/srv/ai-house/data/eggs:/srv/ai-house/data/eggs:rw`. В `webchat` добавлен тот же
каталог `/srv/ai-house/data/eggs:/srv/ai-house/data/eggs:ro` (API отдаёт фото только на чтение;
очистка — только в `egg-tracker`). Каталог `/srv/ai-house/data/eggs` создан заранее с владельцем
`10001:10001` и правами `750`. В `.env` на сервере задан только `EGG_TRACKER_ENABLED=true`
(остальные `EGG_*` — дефолты из `backend/.env.example`/`config.py`); при `EGG_TRACKER_ENABLED=false`
воркер завершается с кодом 0 — не оставлять его запущенным с `restart: unless-stopped` (иначе
restart-loop), проверять одноразовым `docker compose run --rm --no-deps egg-tracker`. На сервере
running, restarts=0, OOM=false, ~39 MiB / 192 MiB; `webchat` healthy; 11 сервисов up; bootstrap-подсчёты 19:20 и 19:25 UTC вернули `occluded=true` (`eggs=0`, `confidence=0.55` и `0.71`,
`status=ignored`, `outcome=unknown`) — `initialized=false`, повтор через `EGG_RETRY_SECONDS`
(`next_count_at=19:30:08 UTC`); живой подсчёт яиц и событие bird в зоне `nest` ещё не проверялись. В `frigate/config/config.example.yml`
у камеры `coop` зона `nest` (`coordinates "0.41,0.21,0.80,0.21,0.82,0.90,0.42,0.93"`,
`inertia: 3`, `objects: [bird]`) синхронизирована с сервером и проверена по кадру 1280×720
(покрывает гнездовой блок 2×2).

## Новые переменные окружения (в `.env` на сервере)

PostgreSQL (см. [../backend/.env.example](../backend/.env.example), там же значения по умолчанию):

- `POSTGRES_HOST` (= `postgres`), `POSTGRES_PORT` (= `5432`), `POSTGRES_DB`, `POSTGRES_USER`,
  `POSTGRES_PASSWORD` (секрет), `POSTGRES_COMMAND_TIMEOUT_SECONDS`.

Frigate-notifier (имена по постановке этапа; актуальные значения по умолчанию и описания —
в [../backend/.env.example](../backend/.env.example), который дополняется вместе с модулем):

- `FRIGATE_NOTIFY_ENABLED`
- `FRIGATE_NOTIFY_POLL_SECONDS`
- `FRIGATE_NOTIFY_CAMERAS`
- `FRIGATE_NOTIFY_LABELS`
- `FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS`
- `FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS`
- `FRIGATE_NOTIFY_RETENTION_DAYS`
- `FRIGATE_NOTIFY_MAX_ATTEMPTS`
- `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` (длина эпизода уведомлений, 60 с)
- `FRIGATE_NOTIFY_VIDEO_MIN_SECONDS` (минимальная длительность эпизода для видео)
- `FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS` (задержка перед скачиванием клипа)
- `FRIGATE_NOTIFY_VIDEO_MAX_BYTES` (предохранитель размера клипа, 50 МиБ)

Сценарии камер (`vision-scenarios`; актуальные значения по умолчанию и описания —
в [../backend/.env.example](../backend/.env.example)):

- `VISION_SCENARIOS_ENABLED` (по умолчанию `true`)
- `VISION_SCENARIOS_POLL_SECONDS` (по умолчанию `2.0`, 0.5..60)
- `VISION_SCENARIOS_MAX_VISION_CALLS_PER_HOUR` (по умолчанию `20`, 1..1000)
- `VISION_SCENARIOS_MIN_CONFIDENCE` (дефолт кода `0.8`; на сервере с 29.12.2026 явно задано `0.7`, 0.0..1.0)
- `VISION_SCENARIOS_RETENTION_DAYS` (по умолчанию `30`, 1..365)
- `VISION_SCENARIOS_MAX_ATTEMPTS` (по умолчанию `5`, 1..20)
- `VISION_SCENARIOS_DWELL_GAP_SECONDS` (по умолчанию `10.0`, 1..3600)
- `VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS` (по умолчанию `300.0`, 0..3600 — таймаут ожидания снимка события для vision после dwell)

Учёт яиц (`egg-tracker`, ADR-0016; задеплоен 01.01.2027; на сервере задан только
`EGG_TRACKER_ENABLED=true`, остальные `EGG_*` — дефолты кода/примера):

- `EGG_TRACKER_ENABLED` (`false`), `EGG_CAMERA` (`coop`, при включении обязана быть в `CLOUD_VISION_CAMERAS`), `EGG_ZONE` (`nest`)
- `EGG_POLL_SECONDS` (`5.0`, 0.5..60), `EGG_QUIET_SECONDS` (`120`, ≥0), `EGG_RETRY_SECONDS` (`300`, >0)
- `EGG_MIN_CONFIDENCE` (`0.7`, 0..1), `EGG_MAX_VISION_CALLS_PER_HOUR` (`20`, 1..1000)
- `EGG_IDLE_COUNT_HOURS` (`6`, >0), `EGG_NIGHT_RECOUNT_HOUR` (`23`, 0..23)
- `EGG_RETENTION_DAYS` (`30`, 1..365), `EGG_PHOTO_MAX_ATTEMPTS` (`10`, 1..1000), `EGG_PHOTO_DIR` (`/srv/ai-house/data/eggs`), `EGG_VISION_PROMPT` (пусто — встроенный промпт, ≤4000 символов)
- `EGG_VISION_CROP` (`0.41,0.21,0.82,0.93` — bbox зоны nest, доли 0..1; пусто — полный кадр), `EGG_VISION_MAX_SIDE` (`1024`, 128..4096 — большая сторона vision-кадра, без увеличения)

Для vision-проверки дополнительно используются `CLOUD_VISION_CAMERAS` (allowlist камер)
и `LLM_API_KEY`/`LLM_*`; для доставки — `TELEGRAM_BOT_TOKEN` и `TELEGRAM_ALLOWED_USER_IDS`.
Telegram теперь не обязателен для запуска `vision-scenarios`: без токена/allowlist
воркер продолжает работать, voice-only сценарии доставляются, а telegram-доставки
помечаются `failed/telegram_not_configured` (или пропускаются с записью в debug_log,
если получателей нет).

Голосовые уведомления (`voice-notifier` и хост-агент; актуальные значения по умолчанию
и описания — в [../backend/.env.example](../backend/.env.example)):

- `VOICE_NOTIFY_ENABLED` (`false` по умолчанию и в коде, и в `.env.example`),
  `VOICE_NOTIFY_POLL_SECONDS` (`2.0`, 0.5..60)
- `VOICE_AGENT_SOCKET` (`/run/voice-agent/agent.sock` в контейнере),
  `VOICE_AGENT_TOKEN` (секрет, обязателен при `VOICE_NOTIFY_ENABLED=true`),
  `VOICE_AGENT_TIMEOUT_SECONDS` (`45.0` — больше суммы connect 15 с + ожидания
  sink 15 с агента), `VOICE_AGENT_PLAY_TIMEOUT_SECONDS` (`180.0` в коде/примере;
  на сервере с 28.12.2026 — `180.0`, было 120.0)
- `VOICE_BLUETOOTH_MAC` (обязателен при включении), `VOICE_AUDIO_SINK` (опционально;
  пусто — поиск `bluez_output.<MAC>` с любым суффиксом `.1`/`.2` по MAC, default
  sink не используется)
- `VOICE_TTS_MODEL_ID` (`v5_6_ru`), `VOICE_TTS_MODEL_PATH`
  (`/models/silero/v5_6_ru.pt`), `VOICE_TTS_SPEAKER` (`baya`),
  `VOICE_TTS_SAMPLE_RATE` (`48000`), `VOICE_TTS_THREADS` (`1`),
  `VOICE_TTS_MAX_TEXT_LENGTH` (`500` — лимит текста сценариев),
  `VOICE_CHAT_MAX_TEXT_LENGTH` (`1000` — отдельный лимит озвучки чата;
  на сервере задан `1000` 28.12.2026)
- `VOICE_DELIVERY_MAX_ATTEMPTS` (`5`), `VOICE_DELIVERY_MAX_AGE_SECONDS` (`300`)
- `VOICE_MAX_WAV_BYTES` (`16777216`, 16 МиБ — PCM16 mono 48 кГц × 120 с ≈ 11,5 МБ >
  10 МиБ; на сервере с 28.12.2026 — `16777216`, было 10485760),
  `VOICE_MAX_WAV_DURATION_SECONDS` (`120.0`; на сервере с 28.12.2026 — `120.0`,
  было 60.0) — лимиты WAV воркера
- `LLM_SYSTEM_PROMPT_EXTRA` (задан на сервере 28.12.2026; персонализация системного промпта,
  текст только на сервере, в репозиторий/доки не входит, ≤4000 символов; многострочный формат —
  `docs/deployment.md`, раздел 0.4); `CONVERSATION_RETENTION_DAYS` и `NOTIFICATION_EVENTS_RETENTION_DAYS` —
  дефолты `30` (очистка `webchat` при старте и раз в час)
- на хосте в `voice-agent.env` дополнительно: `VOICE_AGENT_SOCKET=/srv/ai-house/data/voice-agent/agent.sock`,
  те же `VOICE_AGENT_TOKEN`/`VOICE_BLUETOOTH_MAC` и опциональный `VOICE_AUDIO_SINK`, опциональные
  таймауты/лимиты агента (`VOICE_AGENT_CONNECT_TIMEOUT_SECONDS` — 15 с на
  `bluetoothctl connect/disconnect` и до 15 с на ожидание sink; его сумма должна
  быть меньше клиентского `VOICE_AGENT_TIMEOUT_SECONDS`; `VOICE_AGENT_MAX_WAV_BYTES`/
  `VOICE_AGENT_MAX_DURATION_SECONDS` (дефолты `16777216`/`120.0`) должны быть >= лимитов
  воркера; см. [voice-agent/README.md](voice-agent/README.md)).

## Порядок внедрения этапа на сервере (выполнен 26.12.2026; оставлен как справка для подобных изменений)

Ниже — фактически выполненная последовательность; для будущих изменений — та же схема по шагам (всё выполняет владелец). Перед обновлением 26.12.2026 создан snapshot для отката: `/srv/ai-house/backups/pre-20261226T005743Z` (compose.yaml, `.env`, frigate-config.yml, backend-backup.tar.gz).

1. Обновить `/srv/ai-house/app/compose.yaml` до этой версии (добавятся postgres, frigate-notifier,
   обновлённые `depends_on`).
2. Добавить в `/srv/ai-house/app/.env` переменные `POSTGRES_*` и `FRIGATE_NOTIFY_*`
   (сверяясь с `backend/.env.example`).
3. Запустить postgres и дождаться healthcheck: `docker compose up -d postgres`.
4. Применить миграции БД (создают схему; инструмент миграций backend):
   `docker compose run --rm webchat python -m ai_house.migrate`
   (или `docker compose exec webchat python -m ai_house.migrate` после старта webchat).
5. Обновить `frigate/config/config.yml` на сервере по примеру
   `frigate/config/config.example.yml` (подставив реальные учётные данные) и перезапустить
   frigate; проверить в UI Frigate, что новые лейблы детектируются, и подстроить пороги фильтров
   по реальным кадрам.
6. `docker compose up -d --build webchat telegram-bot frigate-notifier` и проверить:
   healthcheck webchat (`GET /api/health`), логи всех сервисов, отсутствие секретов в логах.

## Проверка конфигурации

- Синтаксис YAML всех файлов проверен (Python + PyYAML 6.0.3).
- `docker compose -f infra/compose.yaml config` на машине репозитория не запускался:
  docker недоступен в окружении разработки, а `build.context: ./backend` относительно
  `infra/` указывает на несуществующий `infra/backend` (пути верны только на сервере,
  где compose лежит в `/srv/ai-house/app`). На сервере `docker compose config -q` в
  `/srv/ai-house/app` проверен 27.12.2026 — OK.
