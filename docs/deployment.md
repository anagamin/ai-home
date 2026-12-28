# Развёртывание

> **Статус: срез развёрнут и работает (8 сервисов, включая PostgreSQL, vision-scenarios и voice-notifier); уведомления по модели эпизодов (фото + видео) задеплоены и проверены вживую; сценарии камер задеплоены 27.12.2026, дефект формата `data.box` исправлен и передеплоен 27.12.2026; 27.12.2026 `living_room` переключён на main-поток 1280×720 (RTSP камеры был нестабилен — см. `docs/current-state.md`, раздел 7), 28.12.2026 detect `living_room` кратковременно поднимался до 2560×1440 с per-camera `motion`/`objects.filters` cat/dog (бэкап `pre-catdetect-20261227T230914Z`) и в тот же день возвращён на 1280×720; добавлена detect-only зум-камера окна `living_room_cat` через встроенный go2rtc (1620×480 @5fps, кроп 810×240+330+180, бэкап `pre-catzoom-20261228T125039Z`, сценарии владельца переведены на неё, `CLOUD_VISION_CAMERAS=living_room,living_room_cat,outdoor`; живое срабатывание с котом ещё не проверялось), в БД 2 сценария владельца; вкладка «Отладка» (журнал `debug_logs`, миграция 0007) задеплоена 27.12.2026, исправления её второго ревью (M1, m1–m5) передеплоены 27.12.2026 (бэкап `pre-debugfix-20261227T172454Z`); голосовой контур сценариев (`voice-notifier` + хост-агент `ai-house-voice-agent`, ADR-0011) задеплоен 28.12.2026 (бэкап `pre-voice-20261228T000318Z`, миграции 0008/0009 применены, живая проверка переключателя `alice_connected` и тестовой фразы — владелец подтвердил слышимость; 28.12.2026 также задеплоены правки `c96e437`: CSS формы сценария скрывается по умолчанию, `VOICE_AUDIO_SINK` удалён из `.env` и `voice-agent.env`, sink ищется по MAC — бэкап `pre-voicefix-20261228T075821Z`, сценарии владельца переведены на `actions=["telegram","voice"]`; реальный сценарий с голосом ещё не проверялся — раздел 0.3); блок `LLM_SYSTEM_PROMPT_EXTRA`, общей истории `main`, озвучки чата и ленты уведомлений (`get_recent_notifications`) задеплоен 28.12.2026 (бэкап `pre-chatvoice-20261228T093753Z`, миграции 0010–0012 применены, 5 образов пересобраны, 5 сервисов пересозданы, `infra/compose.yaml` не менялся; проверены история `main`, озвучка чата `speak=true`, лента `count=2`, UI-чекбокс; не проверялись слышимость тестовых фраз, живой обмен Telegram↔webchat и `error`-путь без озвучки — раздел 0.4).** На сервере работают Mosquitto, Frigate (с записью по событиям), PostgreSQL, webchat, telegram-bot, frigate-notifier, vision-scenarios и voice-notifier; бэкапы (регулярные), HA, Z2M, локальная LLM и полный голосовой стек (Whisper/STT, wake word, спутники) — ещё нет. В репозитории дополнительно подготовлены (НЕ задеплоены, ADR-0014) контейнеры `homeassistant` и `speech-worker`, миграция `0013_voice_command_runs`, манифест моделей и скрипт их скачивания — порядок деплоя в разделе 0.5. Полная сводка фактов — `docs/current-state.md`; ниже — фактическое состояние и целевая схема.

## 0. Фактическое состояние (декабрь 2026)

- **Сервер**: мини-ПК **Intel Core i3-7100U (2 ядра/4 потока, 2.4 ГГц)** (ранее ошибочно указывался N150 — уточнено владельцем 28.12.2026), Debian 13.8, hostname `aihouse`, LAN IP `192.168.1.89`, пользователь `house`; SSH по ключам; Docker Engine + Compose; часы Europe/Moscow; данные в `/srv/ai-house`. **Фактические ресурсы: 8 ГБ RAM (в системе 7,7 GiB, доступно ~5,3 GiB) и 1,9 ТБ диска** (`docs/hardware.md`).
- **Работает** (compose-проект `ai-house` в `/srv/ai-house/app`; **compose-файл синхронизирован в репозиторий — `infra/compose.yaml` соответствует серверному, 8 сервисов, включая `vision-scenarios` и `voice-notifier`**; конфиги Mosquitto — `infra/mosquitto/config/{mosquitto.conf,acl}`; Frigate — очищенный пример `infra/frigate/config/config.example.yml` с плейсхолдерами; `passwd` и `.env` — только на сервере, в репозиторий не входят):
  - `mosquitto` — `eclipse-mosquitto:2.0.23`, порт 1883 (LAN), данные в `/srv/ai-house/data/mosquitto`; MQTT-пользователь `frigate`, ACL `readwrite frigate/#`.
  - `frigate` — `ghcr.io/blakeblackshear/frigate:0.18.4`, порт 8971 (HTTPS, самоподписанный сертификат), device `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`, VAAPI (`preset-vaapi`) + OpenVINO GPU; 3 камеры: `living_room` (зал, с 27.12.2026 **main-поток** `subtype=0` 1280×720 HEVC 20 fps, detect fps 5 detect 1280×720; per-camera `motion`/`objects.filters` cat/dog кратковременно 28.12.2026 — отменены в тот же день, действуют глобальные фильтры), `living_room_cat` (с 28.12.2026 detect-only зум-камера окна: кроп main-потока `living_room` через встроенный go2rtc — crop 810:240:330:180, fps 5, scale 1620×480, h264_vaapi; detect 1620×480 @5fps, track cat/dog, фильтры cat/dog 0.35/0.4/0.0008, motion frame_height 100/threshold 25/contour_area 10/improve_contrast false, зоны `cat_await`/`cat_plant` в координатах кропа, роль `[detect]` — record выключен) и `outdoor` (улица, detect fps 5 640×720); `objects.track` — 19 глобальных лейблов (без `truck` — модель `ssdlite_mobilenet_v2` его не поддерживает; у `living_room` на сервере дополнительно свой per-camera список из 22 меток), стартовые глобальные `objects.filters`, `review.alerts.labels: [person, car, dog, cat, bird]`; `record.enabled: true` (роли `[detect, record]` у `living_room`/`outdoor` — пишутся detect-потоки living_room main 1280×720 и outdoor 640×720, HEVC, `-c copy`; сегменты только вокруг событий — continuous/motion days=0; retention alerts/detections 10 дней, mode motion; проверено 26.12.2026 через `/api/config`, записи появились; с 27.12.2026 main-поток `living_room` переключён; 27.12.2026 RTSP камеры был нестабилен, 28.12.2026 после рестарта потоки работают — см. `docs/current-state.md`, раздел 3), `snapshots.enabled: true`, `retain.default: 7`, `snapshots.quality: 90` (снимки `living_room` 1280×720, `living_room_cat` 1620×480, `outdoor` 640×720). Внутренний API `http://frigate:5000` (без auth) доступен только внутри docker-сети, порт не публикуется.
  - `postgres` — `postgres:18.6-trixie`, контейнер `ai-house-postgres`; порт 5432 **не публикуется** (только docker-сеть); том `/srv/ai-house/data/postgresql:/var/lib/postgresql` (в образах PostgreSQL 18+ `PGDATA` в `/var/lib/postgresql/<major>/docker`, поэтому монтируется `/var/lib/postgresql` целиком); healthcheck `pg_isready`, `mem_limit: 512m`, logging json-file 10m×3.
  - `webchat` — сборка `./backend`, порт 8080, `env_file: .env`, healthcheck `/api/health`; `depends_on`: postgres (`service_healthy`), frigate. Доступ: LAN `http://192.168.1.89:8080`, VPN `http://10.77.0.2:8080`.
  - `telegram-bot` — сборка `./backend`, `command: ["python", "-m", "ai_house.telegram_bot"]`, без портов, `env_file: .env`, `depends_on`: postgres (healthy), frigate; long polling через прокси VPS; работает (проверено владельцем).
  - `frigate-notifier` — сборка `./backend`, `command: ["python", "-m", "ai_house.frigate_notifier"]`, без портов, `env_file: .env`, `mem_limit: 192m`, `depends_on`: frigate + postgres (healthy); воркер уведомлений о детекциях Frigate → Telegram (REST polling, модель эпизодов: фото в начале каждого 60-с эпизода + видео за эпизод). **Доставка проверена вживую 26.12.2026** (фото и видео доставлены, владелец подтвердил).
  - `vision-scenarios` — сборка `./backend`, `command: ["python", "-m", "ai_house.vision_scenarios"]`, без портов, `env_file: .env`, `mem_limit: 192m`, `depends_on`: frigate + postgres (healthy); воркер сценариев камер (ADR-0010): dwell/cooldown по событиям Frigate, опциональная vision-проверка кропа, доставка фото в Telegram; независим от `watch_home` и `frigate-notifier`. **Задеплоен 27.12.2026**; парсер `data.box` исправлен и передеплоен 27.12.2026 (живая проверка 50/50 боксов); замер RAM 35,43 МиБ / 192 МиБ (27.12.2026 после передеплоя исправлений «Отладки»); в БД 2 сценария, созданных владельцем 27.12.2026 (`Впусти кота`, `Охрана растения`), с 28.12.2026 у обоих `actions=["telegram","voice"]` и оба переведены на камеру `living_room_cat`; инцидентов 3 (1 expired dog 27.12, 2 rejected cat 28.12 10:03/10:08 UTC до перевода), доставок 0 (живое срабатывание сценариев с котом на `living_room_cat` ещё не проверялось; все 3 камеры с 28.12.2026 отдают поток — 5 fps после рестарта Frigate; см. `docs/current-state.md`, раздел 7).
  - `voice-notifier` — сборка `./backend` (`Dockerfile.voice`), `command: ["python", "-m", "ai_house.voice_notifier"]`, без портов, `env_file: .env`, `mem_limit: 1536m`, `cpus: 1.0`, `tmpfs /tmp:128m`, `group_add: ["10002"]`, тома `/srv/ai-house/models:/models:ro` и `/srv/ai-house/data/voice-agent:/run/voice-agent`, `depends_on`: postgres (healthy); воркер голосовых уведомлений сценариев (ADR-0011): локальный Silero TTS v5 (`v5_6_ru`, `baya`, 48 кГц, 1 поток CPU) → WAV → хост-агент через Unix-сокет. **Задеплоен и проверен вживую 28.12.2026** (образ `ai-house-voice-notifier` 1,65 ГБ, сборка 6m40s; 33,28 MiB / 1,5 GiB, CPU ~0,2–0,5%, restarts=0, логи без ошибок/секретов; тестовая фраза синтезирована и воспроизведена, владелец подтвердил слышимость; реальный сценарий с голосом ещё не проверялся). Хост-агент `ai-house-voice-agent` — вне compose, `systemd --user` пользователя `house` (enabled/active), сокет `/srv/ai-house/data/voice-agent/agent.sock` (`0660`, каталог `2770 house:voice-agent`, GID `10002`), `voice-agent.env` (`600 house`), `/v1/status` — 200 с токеном / 401 без. `webchat` также монтирует сокет и имеет `group_add: ["10002"]` (PATCH `alice_connected`).
- **VPS (внешний доступ)**: Ubuntu 24.04, публичный IP `185.92.74.135`. WireGuard-хаб `wg0` `10.77.0.1/24` (ListenPort 51820, `ip_forward=1`, iptables `wg0→wg0 ACCEPT`); пиры: домашний сервер `10.77.0.2/32` (`AllowedIPs 10.77.0.0/24`, `PersistentKeepalive 25`), телефон `10.77.0.3/32` (split tunnel — только `10.77.0.0/24`). На VPS также `tinyproxy` (порт 8888, `Listen 10.77.0.1`, `Allow 10.77.0.2`, `ConnectPort 443`) — через него telegram-bot и frigate-notifier ходят в `api.telegram.org` (`TELEGRAM_PROXY_URL=http://10.77.0.1:8888`). С телефона по VPN доступны веб-чат (`http://10.77.0.2:8080`) и Frigate (`https://10.77.0.2:8971`).
- **Env на сервере** (`/srv/ai-house/app/.env`): имена и безопасные значения — в `docs/current-state.md` (раздел 5), полный аннотированный список — в [backend/.env.example](../backend/.env.example). Секреты — только на сервере.
- **Миграции БД**: инструмент `python -m ai_house.migrate` (таблица `schema_migrations`, advisory lock, sha256-checksum, forward-only, каждая миграция в транзакции, повторный запуск идемпотентен). Применены `0001_app_states.sql`, `0002_frigate_notifications.sql`, `0003_delivery_status_default.sql`, `0004_notification_episodes.sql` (эпизоды уведомлений: таблицы `frigate_event_episodes`/`frigate_media_deliveries`; старые queued-receipts и `frigate_notification_deliveries` удалены), `0005_episode_safety.sql` (исправления по независимому ревью: нормализация `ended_at` закрытых эпизодов, `false_positive` в CHECK `end_reason`) `0006_camera_scenarios.sql` (таблицы сценариев камер, применена 27.12.2026; повторный запуск идемпотентен) и `0007_debug_logs.sql` (таблица журнала отладки `debug_logs`, применена 27.12.2026; повторный запуск идемпотентен), `0008_voice_delivery_channels.sql` (каналы доставки сценариев `camera_scenarios.delivery_channels`, `camera_scenario_deliveries`: `id uuid` PK, nullable `chat_id`, `UNIQUE NULLS NOT DISTINCT (incident_id, channel, chat_id)`, канал `voice`) и `0009_alice_connection_state.sql` (ключ `alice_connected` в `app_states`), применены 28.12.2026; всего применены 0001–0009. **28.12.2026 применены миграции `0010_voice_messages` (очередь озвучки ответов веб-чата), `0011_conversation_messages` (общая история диалогов webchat/Telegram, ключ `main`) и `0012_notification_events` (лента доставленных уведомлений)**; всего применены 0001–0012, повторный `migrate` — «новых миграций нет» (см. раздел 0.4). **Миграции forward-only; откат кода зависит от целевого образа**: (i) откат на образ, собранный после 0004, но до 0005, совместим со схемой 0005, но запускать `python -m ai_house.migrate` из такого кода нельзя — мигратор упадёт с ошибкой unknown_in_db (в `schema_migrations` есть запись 0005, которой нет в старом коде); (ii) откат на образ до 0004 (со старой таблицей доставок) требует восстановления БД из бэкапа — 0004 удалила таблицу `frigate_notification_deliveries`, которую ждёт старый воркер; (iii) откат на образ без голосового контура требует до отката отменить/удалить voice-строки в `camera_scenario_deliveries` (`channel='voice'`), т.к. старый код не знает nullable `chat_id`/voice-канала; откат схемы 0008/0009 — только восстановлением БД из `pre-voice-20261228T000318Z/postgres.sql`.
- **Бэкапы для отката** (разовые, перед каждым изменением 26.12.2026): `pre-20261226T005743Z` (compose.yaml, `.env`, frigate-config.yml, backend-backup.tar.gz), `pre-review-fix/`, `pre-active-events/`, `pre-video-episodes/`, `pre-episode-fixes/`, `pre-episode-final/` (исправления второго ревью эпизодов: M1/M2, m1–m5 — compose, `.env`, конфиг Frigate, backend tar), `pre-cameras-20261227-163113/` (деплой вкладки «Камеры» 27.12.2026 — compose.yaml, `.env`, frigate-config.yml, backend.tar.gz), `pre-scenarios-20261227T150758Z/` (деплой сценариев камер 27.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`, `backend.tar.gz`, дамп PostgreSQL `postgres.sql`), `pre-box-fix-20261227T151816Z/` (передеплой исправления `data.box` 27.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`, `backend.tar.gz`; схема БД не менялась), `pre-main-stream-20261227T160141Z/` (переключение `living_room` на main-поток 27.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`; права 600/664 сохранены), `pre-debuglogs-20261227T170852Z/` (деплой вкладки «Отладка» 27.12.2026 — compose.yaml, `.env`, frigate-config.yml, backend.tar.gz, `postgres.sql`), `pre-debugfix-20261227T172454Z/` (передеплой исправлений второго ревью вкладки «Отладка» M1/m1–m5 27.12.2026 — compose.yaml, `.env`, frigate-config.yml, backend.tar.gz, `postgres.sql`), `pre-catdetect-20261227T230914Z/` (исправление детекции кота в окне `living_room` 28.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`; права 600 сохранены), `pre-voice-20261228T000318Z/` (деплой голосовых уведомлений 28.12.2026 — compose.yaml, `.env`, `backend.tar.gz`, `postgres.sql`; ~380K), `pre-voicefix-20261228T075821Z/` (деплой правок CSS формы сценария и поиска sink по MAC 28.12.2026 — compose.yaml, `.env`, `voice-agent.env`, `backend.tar.gz`; ~340K; схема БД не менялась), `pre-chatvoice-20261228T093753Z/` (деплой `LLM_SYSTEM_PROMPT_EXTRA`, общей истории `main`, озвучки чата и ленты уведомлений 28.12.2026 — compose.yaml, `.env`, `voice-agent.env`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`), `pre-catzoom-20261228T125039Z/` (зум-камера окна `living_room_cat` через встроенный go2rtc и возврат `living_room` на detect 1280×720 28.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`). Регулярные бэкапы **не настроены**.
- **Нет**: Home Assistant, Zigbee2MQTT, отдельного go2rtc (используется встроенный в Frigate), локальной LLM, полного голосового стека (Whisper/STT, wake word, голосовые спутники/Wyoming; Silero TTS v5 + Bluetooth-колонка для голосовых уведомлений сценариев задеплоены — см. раздел 0.3), регулярных бэкапов. Нагрузочные тесты не проводились. git инициализирован (GitHub `anagamin/ai-home`, ветка `main`).

### 0.1. Порядок обновления backend на сервере (выполняет владелец)

0. Перед изменениями сделать бэкап для отката в `/srv/ai-house/backups/<имя>/`: `compose.yaml`, `.env`, `frigate/config/config.yml`, архив `backend/` и дамп PostgreSQL (`docker compose exec -T postgres pg_dump -U ai_house ai_house > postgres.sql`).
1. Скопировать изменённые файлы `backend/` на сервер (например, `scp` в `/srv/ai-house/app/backend/`), не удаляя серверные особенности; при изменении `compose.yaml` — синхронизировать его и проверить `docker compose config -q`.
2. При необходимости обновить `/srv/ai-house/app/.env` (новые переменные — сначала добавить в `backend/.env.example` в репозитории).
3. Пересобрать образ и применить миграции (при изменениях схемы БД):

   ```bash
   cd /srv/ai-house/app
   docker compose build webchat telegram-bot frigate-notifier vision-scenarios voice-notifier
   docker compose run --rm --no-deps webchat python -m ai_house.migrate
   ```

   У сервисов отдельные образы `ai-house-*` — при изменении backend пересобираются все пять, не только `webchat` (включая `voice-notifier`, если он используется). Повторный запуск `migrate` должен сообщать «Схема актуальна: новых миграций нет».

4. Пересоздать зависящие сервисы (по одному, с проверкой healthcheck после каждого):

   ```bash
   docker compose up -d --force-recreate webchat telegram-bot frigate-notifier vision-scenarios voice-notifier
   ```

5. Проверить: `GET /api/health` у webchat; логи `docker compose logs -f telegram-bot frigate-notifier` (секретов в логах быть не должно); при наличии новых миграций — их идемпотентность (повторный `migrate` ничего не меняет).
   Если менялся `voice_agent.py` (хост-агент вне compose) — после копирования backend перезапустить агент от `house` (`systemctl --user restart ai-house-voice-agent`) и проверить `/v1/status` с токеном; `VOICE_AUDIO_SINK` опционален и на сервере не задан (sink ищется по MAC), при изменении `voice_agent.py` также пересобираются образы сервисов, использующие backend.

Изменения серверных конфигов (compose, mosquitto, frigate) — только владелец; после изменения синхронизировать очищенные копии в репозиторий (`infra/`).

### 0.2. Применение конфигурации Frigate

Фактический `config.yml` с учётными данными живёт на сервере (`/srv/ai-house/app/frigate/config/config.yml`); в репозитории — очищенный пример `infra/frigate/config/config.example.yml` (плейсхолдеры `<RTSP_USER>`/`<RTSP_PASSWORD>`/`<MQTT_PASSWORD>` вместо секретов). Порядок изменения (владелец):

1. Отредактировать `config.yml` на сервере по образцу примера (подставив реальные учётные данные).
2. `docker compose restart frigate`.
3. Проверить в UI Frigate (`https://10.77.0.2:8971`) детекцию новых лейблов и подстроить пороги `objects.filters` по реальным кадрам; после изменения синхронизировать пример в `infra/`.

Per-camera `objects.track` в Frigate 0.18 не задаётся (он заменяет глобальный список) — состав лейблов управляется глобальным `objects.track`.

### 0.3. Голосовой контур сценариев (задеплоен на сервер 28.12.2026)

ADR-0011: голосовые уведомления сценариев через Silero TTS v5 и Bluetooth-колонку. Состав: контейнер `voice-notifier` (`Dockerfile.voice`) и хост-агент `ai_house.voice_agent` (systemd --user на хосте, вне compose). **Факт деплоя 28.12.2026:** бэкап `/srv/ai-house/backups/pre-voice-20261228T000318Z/` (`compose.yaml`, `.env`, `backend.tar.gz`, `postgres.sql`; ~380K); миграции `0008_voice_delivery_channels` и `0009_alice_connection_state` применены штатным `migrate`, повторно — «новых миграций нет» (`schema_migrations` 0001–0009); образ `ai-house-voice-notifier` 1,65 ГБ собран за 6m40s (torch CPU), остальные ~259 МБ; серверный compose приведён к репозиторному (`webchat` volume/`group_add`, `voice-notifier`), пересозданы `webchat`/`telegram-bot`/`frigate-notifier`/`vision-scenarios`/`voice-notifier`, 8 сервисов up, `webchat` healthy; `frigate`/`postgres`/`mosquitto` не перезапускались. Хост-агент: группа `voice-agent` GID `10002`, каталог `/srv/ai-house/data/voice-agent` `2770 house:voice-agent`, `/srv/ai-house/app/backend/voice-agent.env` `600 house`, user-юнит `ai-house-voice-agent.service` enabled/active, сокет `0660`; `/v1/status` — 200 с токеном, 401 без. Модель `/srv/ai-house/models/silero/v5_6_ru.pt` (141 МиБ, SHA-256 `04cc9b1d08ce38bcaa9d02c488d80d3e6806d17f7eaa7c95982f36a3cbf50b2e`). `.env`: 18 `VOICE_*`, `VOICE_NOTIFY_ENABLED=true`, модель `/models/silero/v5_6_ru.pt`, голос `baya`, 48 кГц, 1 поток, `VOICE_AUDIO_SINK=bluez_output.6E_48_8D_B9_D6_1A.1`, `VOICE_BLUETOOTH_MAC=6E:48:8D:B9:D6:1A` (токен — секрет, не приводить). Живая проверка: `PATCH /api/states/alice_connected` true/false→200, при остановленном агенте true→503 и БД не менялась; `SileroSynthesizer` синтезировал фразу (WAV 199 244 Б, 2,075 с), `VoiceAgentClient.play_wav` → `played=true, duplicate=false`, владелец подтвердил слышимость; `voice-notifier` 33,28 MiB / 1,5 GiB, CPU ~0,2–0,5%, restarts=0, логи без ошибок/секретов; в БД 2 сценария владельца с `delivery_channels={telegram,voice}` (с 28.12.2026; PUT через API сохранил остальные поля), `alice_connected=true`, `watch_home=false`, инцидентов 1 (до деплоя), доставок 0, voice-строк 0. Тесты: 965 passed, 12 skipped (7 postgres + 5 POSIX-агента на Windows), ruff чистый, node-скрипты `check_debug_ui_logic.js`/`check_scenarios_ui_logic.js` OK. Визуальная проверка UI в браузере 28.12.2026: «Состояния» и «Сценарии» (карточки, форма, чекбоксы «Telegram»/«Голосом») отображаются, JS-ошибок нет; выявлен ранее существовавший CSS-дефект (`.scenario-form-card{display:flex}` перекрывал `.hidden` — форма видна всегда; исправлено в репозитории 28.12.2026 правилом `.scenario-form-card.hidden { display: none; }` + тест). Реальный сценарий с голосом ещё не проверялся.

**Правки 28.12.2026 (коммит `c96e437`): CSS формы сценария + поиск audio sink по MAC.** Бэкап `/srv/ai-house/backups/pre-voicefix-20261228T075821Z/` (`compose.yaml`, `.env`, `voice-agent.env`, `backend.tar.gz`; 340K). `backend` синхронизирован из коммита (без `.venv`/кэшей), `infra` в коммите не менялся, `docker compose config -q` OK. `VOICE_AUDIO_SINK` удалён из `.env` (осталось 17 `VOICE_*`) и `voice-agent.env` (права `600 house`; остались `VOICE_AGENT_SOCKET`, `VOICE_AGENT_TOKEN`, `VOICE_BLUETOOTH_MAC`); агент перезапущен (`systemctl --user restart ai-house-voice-agent`), `/v1/status`: `connected=true`, `sink_available=true`, без токена 401 — sink `bluez_output.6E_48_8D_B9_D6_1A.1` найден по MAC без явного имени. Пересобран/пересоздан `webchat` (в HTML контейнера есть `.scenario-form-card.hidden`), пересоздан `voice-notifier` (новый `.env` без `VOICE_AUDIO_SINK`), `Settings.from_env()` в обоих образах OK; 8 сервисов up, `webchat` healthy, restarts=0, `/api/health` 200, логи без ошибок; `frigate`/`postgres`/`mosquitto` не перезапускались. Оба сценария владельца через `PUT /api/scenarios/{id}` переведены на `actions=["telegram","voice"]` (200; остальные поля и `last_triggered_at` не изменились; `config_version` 4→5 и 3→4). UI перепроверен в headless Chrome: форма сценария скрыта по умолчанию (`display: none`, высота 0), открывается по «Добавить сценарий»/«Изменить» и скрывается по «Отмена»; карточки показывают «Уведомления: Telegram, голосом»; в форме редактирования обоих сценариев отмечены «Telegram» и «Голосом»; JS-ошибок нет; скриншоты — `C:\Users\Honor\AppData\Local\Temp\opencode\voice-ui-fix\`. Уборка: удалён `/srv/ai-house/spike-voice/`, `sudo apt-get remove -y build-essential python3-dev` снял только эти 2 пакета (171 kB; `autoremove` не запускался, `python3` 3.13.5/`venv`/`pip`/`gcc`/`g++`/`make` остались), в конце удалён `/etc/sudoers.d/house-tmp` — `sudo -n` без пароля больше не работает.

- **Сервис `voice-notifier`** (в `infra/compose.yaml`): сборка `backend/Dockerfile.voice` (backend + `torch==2.16.0+cpu`, `numpy==2.5.5`, без CUDA), `command: ["python", "-m", "ai_house.voice_notifier"]`, `depends_on: postgres (healthy)`, `env_file: .env`, тома `/srv/ai-house/models:/models:ro` (модель Silero `/models/silero/v5_6_ru.pt` в образ не входит) и `/srv/ai-house/data/voice-agent:/run/voice-agent` (каталог сокета агента), `group_add: ["10002"]`, `tmpfs: /tmp:128m`, `mem_limit: 1536m` (замеренный пик ~743 МиБ), `cpus: 1.0`, `restart: unless-stopped`, логи json-file 10m×3. Сервис `webchat` также получил монтирование сокета и `group_add: ["10002"]` (API для `alice_connected`). Без портов.
- **Хост-агент** (устанавливает владелец по [infra/voice-agent/README.md](../infra/voice-agent/README.md) и разделу «Голосовой контур» в [infra/README.md](../infra/README.md)):
  1. Системная группа `voice-agent` GID `10002` и каталог сокета: `sudo groupadd --system --gid 10002 voice-agent` (если ещё нет); `sudo install -d -m 2770 -o house -g voice-agent /srv/ai-house/data/voice-agent` (setgid `2770`, сокет `0660`).
  2. `/srv/ai-house/app/backend/voice-agent.env` — владелец `house:house`, права `600` (не в git): `VOICE_AGENT_SOCKET=/srv/ai-house/data/voice-agent/agent.sock`, `VOICE_AGENT_TOKEN` (совпадает с `.env` контейнеров), `VOICE_BLUETOOTH_MAC` (MAC рабочей BT-колонки «audio bluetooth adapter»/BT-5.1CH; «Алиса Мини 2»/«Станция» в BT-режиме даёт рывки), опционально `VOICE_AUDIO_SINK` (пусто — поиск `bluez_output` по MAC с любым суффиксом `.1`/`.2`; точное имя предпочтительнее, при нескольких — первое по списку; default sink не используется), таймауты/лимиты WAV агента.
  3. User-юнит: `mkdir -p ~/.config/systemd/user && cp /srv/ai-house/app/infra/voice-agent/ai-house-voice-agent.service ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now ai-house-voice-agent.service` (нужен `loginctl enable-linger house`, PipeWire/WirePlumber уже настроены).
  4. Модель: положить `v5_6_ru.pt` (141 МиБ, SHA-256 `04cc9b1d08ce38bcaa9d02c488d80d3e6806d17f7eaa7c95982f36a3cbf50b2e`, лицензия Silero CC BY-NC 4.0 — домашнее некоммерческое использование) в `/srv/ai-house/models/silero/` с правами на чтение для контейнера (uid 10001).
- **Переменные `VOICE_*`** (полный аннотированный список — [backend/.env.example](../backend/.env.example), в `.env` на сервере 18 `VOICE_*`; 28.12.2026 добавлены `VOICE_*`, затем удалён `VOICE_AUDIO_SINK` (опционален, не задан) и добавлен `VOICE_CHAT_MAX_TEXT_LENGTH=1000`; значения на 28.12.2026 после деплоя блока 0.4): `VOICE_AGENT_SOCKET=/run/voice-agent/agent.sock`, `VOICE_AGENT_TOKEN` (секрет), `VOICE_AGENT_TIMEOUT_SECONDS=45.0`, `VOICE_AGENT_PLAY_TIMEOUT_SECONDS=180.0`, `VOICE_NOTIFY_ENABLED=true` на сервере (безопасный дефолт в примере — `false`), `VOICE_NOTIFY_POLL_SECONDS=2.0`, `VOICE_BLUETOOTH_MAC=6E:48:8D:B9:D6:1A`, `VOICE_TTS_MODEL_ID=v5_6_ru`, `VOICE_TTS_MODEL_PATH=/models/silero/v5_6_ru.pt`, `VOICE_TTS_SPEAKER=baya`, `VOICE_TTS_SAMPLE_RATE=48000`, `VOICE_TTS_THREADS=1`, `VOICE_TTS_MAX_TEXT_LENGTH=500`, `VOICE_CHAT_MAX_TEXT_LENGTH=1000`, `VOICE_DELIVERY_MAX_ATTEMPTS=5`, `VOICE_DELIVERY_MAX_AGE_SECONDS=300`, `VOICE_MAX_WAV_BYTES=16777216`, `VOICE_MAX_WAV_DURATION_SECONDS=120.0`; также в `.env` задан `LLM_SYSTEM_PROMPT_EXTRA` (текст только на сервере, в репозиторий/доки не входит). `voice-agent.env` на хосте без изменений (3 ключа), агент на дефолтах 180/120/16 МиБ.
- **Порядок миграций (важно, для повторного деплоя/обновления):** старый образ `webchat` до 28.12.2026 **не содержит миграций 0008/0009**, поэтому миграция должна выполняться уже из свежесобранного образа (на сервере 28.12.2026 применено именно так):
  ```bash
  cd /srv/ai-house/app
  docker compose build webchat
  docker compose run --rm webchat python -m ai_house.migrate
  docker compose up -d --build voice-notifier webchat
  ```
  Если менялся общий backend-код, пересобрать/пересоздать также остальные затронутые сервисы (`telegram-bot`, `frigate-notifier`, `vision-scenarios` — у них отдельные образы `ai-house-*`). Повторный `migrate` должен сообщать «Схема актуальна: новых миграций нет»; актуально на 28.12.2026 — `schema_migrations` 0001–0012.
- **Проверка хост-агента** (от `house`, токен из `voice-agent.env`):
  ```bash
  curl --unix-socket /srv/ai-house/data/voice-agent/agent.sock \
    -H "Authorization: Bearer $VOICE_AGENT_TOKEN" http://localhost/v1/status
  curl --unix-socket /srv/ai-house/data/voice-agent/agent.sock \
    -H "Authorization: Bearer $VOICE_AGENT_TOKEN" -H "Content-Type: application/json" \
    -d '{"connected":true}' http://localhost/v1/connection
  ```
  Без/с неверным токеном — 401. Проверка из контейнера `webchat`/`voice-notifier` — аналогичный запрос к `/run/voice-agent/agent.sock` (доступ по GID 10002). В `webchat`: `GET /api/states` содержит `alice_connected`; `PATCH /api/states/alice_connected` ходит к агенту (503 — агент/БД недоступны, 502 — некорректный ответ, 409 — отказ/несовпадение состояния).
- **Откат:** штатно — `VOICE_NOTIFY_ENABLED=false` в `.env` и перезапуск `voice-notifier` (или остановка сервиса); хост-агент — `systemctl --user stop ai-house-voice-agent`. **Перед откатом кода** удалить/отменить voice-строки в `camera_scenario_deliveries` (`channel='voice'`), т.к. старый код не знает nullable `chat_id`/voice-канала. Миграции forward-only: `0008` меняет PK/ограничения доставок, `0009` добавляет `alice_connected`; откат схемы — только восстановлением БД из бэкапа перед деплоем (`pre-voice-20261228T000318Z/postgres.sql`; бэкап делать по разделу 0.1, п. 0).
- **Проверено/не проверено:** Docker-сборка `voice-notifier` и живая работа с Bluetooth-колонкой/хост-агентом проверены на сервере 28.12.2026 (см. выше); локально в окружении разработки docker/torch нет. На Windows POSIX-тесты агента (Unix-сокет/SIGTERM) пропускаются (5), postgres-тесты — без `TEST_POSTGRES_DSN` (14 postgres-интеграционных, вкл. контракты новых хранилищ). Реальный сценарий с голосовым действием и смена sink после реконнекта не проверялись; на сервере 28.12.2026 `VOICE_AUDIO_SINK` удалён из `.env` и `voice-agent.env` — агент нашёл sink по MAC (`/v1/status`: `connected=true`, `sink_available=true`), поиск по MAC с любым суффиксом покрыт тестами; живая смена суффикса `.1`/`.2` после реконнекта колонки не проверялась.

### 0.4. Лента уведомлений, история, озвучка чата и лимиты (задеплоено на сервер 28.12.2026)

**Факт деплоя 28.12.2026 (коммиты `73fcce1`/`d0b9cd1`):** бэкап `/srv/ai-house/backups/pre-chatvoice-20261228T093753Z/` (`compose.yaml`, `.env`, `voice-agent.env`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`); `infra/compose.yaml` не менялся; собраны 5 образов (`webchat`, `telegram-bot`, `frigate-notifier`, `vision-scenarios`, `voice-notifier`), пересозданы 5 сервисов, 8 сервисов up, `webchat` healthy, restarts=0, `frigate`/`postgres`/`mosquitto` не перезапускались (StartedAt 2026-12-27); в серверном `.env` добавлены `LLM_SYSTEM_PROMPT_EXTRA` (текст только на сервере) и `VOICE_CHAT_MAX_TEXT_LENGTH=1000`, подняты `VOICE_AGENT_PLAY_TIMEOUT_SECONDS=180`, `VOICE_MAX_WAV_DURATION_SECONDS=120`, `VOICE_MAX_WAV_BYTES=16777216`, `VOICE_TTS_MAX_TEXT_LENGTH=500` оставлен; `voice-agent.env` без изменений, агент перезапущен (`/v1/status` 200: `connected=true`, `sink_available=true`; без токена 401), `Settings.from_env()` в новом `webchat` OK; миграции `0010`–`0012` применены, повторно — «новых миграций нет» (`schema_migrations` 0001–0012); 2 сценария `{telegram,voice}`, доставок сценариев 0, инцидентов 1, `watch_home=false`, `alice_connected=true` — без изменений. Живые проверки: стиль «хозяин» (`status ok`), без `speak` поля `voice` нет; история `main` («Запомни: тестовый код 47-АБВ» → «47-АБВ, хозяин») сохраняется после рестарта `webchat` (18 сообщений, окно 24 ч); Telegram использует тот же `main` (живой обмен на подтверждении владельца); озвучка чата `speak=true` → `queued` → `sent` за 13 с (агент 4,65 с, `notification_events` `source=chat_voice`/`channel=voice`); при `alice_connected=false` → `cancelled/voice_disabled` за 2 с без события (потом `true` восстановлено); `get_recent_notifications` → `ok, count=2, Europe/Moscow`, чат назвал оба уведомления (12:50/12:51); UI: чекбокс «Озвучивать ответ голосом», `localStorage.aihouse_chat_voice`, статус «Озвучка поставлена в очередь», `pageErrors=0`; RAM: `voice-notifier` 601,3 MiB / 1,5 GiB (39% после загрузки Silero), `webchat` 43,5/256, `telegram-bot` 33,8/256, `frigate-notifier` 34,3/192, `vision-scenarios` 36,3/192, `frigate` 2,096 GiB/3 GiB, `postgres` 83,7/512; логи без traceback/ERROR/секретов; тестовые записи (история 47-АБВ/18 сообщений, лента 2 `chat_voice`) оставлены намеренно. **Не проверялось:** слышимость двух тестовых фраз (12:50:17 и 12:51:33 MSK) и живой обмен Telegram↔webchat — на подтверждении владельца; путь `error`-ответа без озвучки вживую; postgres-тесты локально/в CI skipped — схема проверена реальной миграцией на сервере.

Состав блока (изменения):

- миграции `0010_voice_messages` (очередь озвучки чата), `0011_conversation_messages` (общая история webchat/Telegram) и `0012_notification_events` (лента доставленных уведомлений: сценарии, голос чата, Frigate; дедуп по `dedup_key`, запись атомарно с `sent`, без backfill);
- LLM-инструмент `get_recent_notifications` (READ, `limit` 1..20, `hours` 1..48, время в `HOUSE_TIMEZONE`, текст ≤500 символов; подключается в `webchat` и `telegram-bot` при наличии `PostgresNotificationEventStore`);
- фоновая очистка `notification_events` в `webchat` при старте и раз в час по `NOTIFICATION_EVENTS_RETENTION_DAYS` (по умолчанию 30, 1..365);
- отдельный лимит озвучки чата `VOICE_CHAT_MAX_TEXT_LENGTH` (дефолт **1000**, 1..5000; `POST /api/chat` и воркер для чата) — не зависит от `VOICE_TTS_MAX_TEXT_LENGTH` (дефолт **500**, лимит сценариев; TTS создаётся с максимумом обоих лимитов); длинная озвучка 1000 символов ≈ 70–90 с;
- лимиты под длинную озвучку: `VOICE_MAX_WAV_DURATION_SECONDS` 60→**120** (воркер), `VOICE_AGENT_MAX_DURATION_SECONDS` 60→**120** (хост-агент), `VOICE_AGENT_PLAY_TIMEOUT_SECONDS` 120→**180** (клиент/агент), `VOICE_MAX_WAV_BYTES`/`VOICE_AGENT_MAX_WAV_BYTES` 10→**16 МиБ** (16777216; PCM16 mono 48 кГц × 120 с ≈ 11,5 МБ > 10 МиБ); таймаут 180 с покрывает connect/sink (до 30 с) + WAV 120 с;
- очистка `voice_messages` удаляет только терминальные `sent/failed/cancelled` старше retention (pending разбирает воркер по max age/retry; при сбое очистки повтор не чаще раза в 60 с); `compose.yaml` **не менялся**.

**Перед деплоем владельцу обязательно поправить `.env` на сервере** (и при необходимости `voice-agent.env`) — это шаг 4 порядка деплоя ниже (после копирования `backend/` и сборки свежего образа `webchat`; на сервере 28.12.2026 выполнено: см. факт деплоя выше):

1. Добавить `VOICE_CHAT_MAX_TEXT_LENGTH=1000` (или нужное значение 1..5000).
2. Если в `.env` остались старые значения — поднять: `VOICE_MAX_WAV_DURATION_SECONDS=120.0` (было 60.0), `VOICE_AGENT_PLAY_TIMEOUT_SECONDS=180.0` (было 120.0), `VOICE_MAX_WAV_BYTES=16777216` (было 10485760 = 10 МиБ; при 120 с PCM16 mono 48 кГц ≈ 11,5 МБ); `VOICE_TTS_MAX_TEXT_LENGTH=500` можно оставить — это согласованный лимит сценариев (чат теперь ограничивается `VOICE_CHAT_MAX_TEXT_LENGTH`; валидация не требует `VOICE_TTS_MAX_TEXT_LENGTH >= VOICE_CHAT_MAX_TEXT_LENGTH`). В `/srv/ai-house/app/backend/voice-agent.env` на хосте поднять старые `VOICE_AGENT_MAX_DURATION_SECONDS` 60→120, `VOICE_AGENT_PLAY_TIMEOUT_SECONDS` 120→180 и `VOICE_AGENT_MAX_WAV_BYTES` 10485760→16777216, если они там заданы (перезапуск агента — после копирования `backend/`, см. порядок деплоя ниже).
3. При необходимости задать `LLM_SYSTEM_PROMPT_EXTRA` (реальный текст — только в серверном `.env`) и/или `CONVERSATION_RETENTION_DAYS`/`NOTIFICATION_EVENTS_RETENTION_DAYS` (дефолт 30).

**`LLM_SYSTEM_PROMPT_EXTRA` в `.env` (многострочное значение):** `env_file` compose читает dotenv-формат, а не shell. Двойные кавычки раскрывают `\n`/`\t`/`\\` (одной строкой: `LLM_SYSTEM_PROMPT_EXTRA="Первая строка\nВторая строка"`), одинарные — значение буквально, допускают многострочный текст между кавычками (`LLM_SYSTEM_PROMPT_EXTRA='Первая строка` … `Вторая строка'`) и не делают `$`-интерполяцию (в двойных/неэкранированных кавычках `$` интерполируется compose — при наличии `$` использовать одинарные кавычки). Файл `.env` должен быть с LF (без CRLF): `\r` в значении — управляющий символ и ошибка валидации; также ошибкой являются управляющие символы кроме `\n`/`\t` и длина >4000. Ошибка валидации валит `Settings.from_env()` **у всех сервисов**, использующих `.env` (`webchat`, `telegram-bot`, `frigate-notifier`, `vision-scenarios`, `voice-notifier`). После правки `.env` и сборки свежего образа `webchat` (см. порядок деплоя ниже) проверить **в свежесобранном образе** (текст промпта не печатать):
```bash
cd /srv/ai-house/app
docker compose config -q
docker compose run --rm --no-deps webchat python -c "from ai_house.config import Settings; Settings.from_env(); print('ok')"
```
Должно вывести `ok` (сообщение об ошибке `SettingsError` не содержит значения промпта; `docker compose config -q` проверяет только compose/интерполяцию, не валидацию приложения). **Проверка до копирования `backend/` и сборки `webchat` выполнится в старом образе**, который не знает новых переменных: даст ложный `ok`, а новые сервисы потом упадут на валидации.

Порядок деплоя (выполняет владелец, после согласования):
1. Бэкап по разделу 0.1, п. 0 (обязательно дамп PostgreSQL — `0010`–`0012` forward-only).
2. Скопировать изменённый `backend/` на сервер (`/srv/ai-house/app/backend/`), не удаляя серверные особенности (`voice-agent.env`).
3. Собрать свежий образ `webchat`: `docker compose build webchat`.
4. Поправить `.env` и при необходимости `voice-agent.env` по шагам выше; проверить `docker compose config -q` и `Settings.from_env()` **в свежесобранном образе** (`docker compose run --rm --no-deps webchat python -c "from ai_house.config import Settings; Settings.from_env(); print('ok')"` — должно вывести `ok`).
5. Применить миграции из свежего `webchat`: `docker compose run --rm --no-deps webchat python -m ai_house.migrate` (должны примениться `0010`–`0012`, повторно — «новых миграций нет»).
6. Пересобрать остальные образы (`docker compose build telegram-bot frigate-notifier vision-scenarios voice-notifier`) и пересоздать **5 сервисов**: `docker compose up -d --force-recreate webchat telegram-bot frigate-notifier vision-scenarios voice-notifier` (у всех общий backend-код; `voice-notifier` собирается с `Dockerfile.voice`).
7. Если менялся `voice_agent.py` или лимиты в `voice-agent.env` — **после копирования `backend/`** перезапустить хост-агент от `house` (`systemctl --user restart ai-house-voice-agent`) и проверить `/v1/status` с токеном.

Проверки: `webchat` healthy, `/api/health` 200, `/api/debug/logs` 401/200 без изменений, в `schema_migrations` записи 0001–0012, логи пяти сервисов без ошибок/секретов (включая ошибки asyncpg), `GET /api/states` без изменений; живой сценарий/уведомление — по возможности после деплоя. **Откат:** миграции `0010`–`0012` только добавляют новые таблицы, поэтому старый код с новой схемой работает штатно (новые таблицы остаются неиспользуемыми); **не запускать `python -m ai_house.migrate` из старого кода** — он упадёт с `unknown_in_db` (в `schema_migrations` есть записи `0010`–`0012`, которых нет в старом коде); откат схемы/данных — только восстановление из дампа перед деплоем (`pre-chatvoice-20261228T093753Z/postgres.sql`). См. ADR-0012, ADR-0013, `docs/current-state.md`.

### 0.5. Home Assistant и локальный голосовой ввод (подготовлено в репозитории, НЕ задеплоено)

ADR-0014. **На сервере ничего из этого раздела ещё не развёрнуто**; счётчик `schema_migrations` на сервере — 0001–0012, сервисов 8, модели голосового ввода не скачаны.

- **Home Assistant Container** (`infra/compose.yaml`, `homeassistant`): `ghcr.io/home-assistant/home-assistant:2026.12.3`, `network_mode: host`, **без privileged**, `mem_limit: 1024m`, `cpus: 1.0`, `stop_grace_period: 60s`, `TZ=Europe/Moscow`, тома `/etc/localtime:/etc/localtime:ro` и `/srv/ai-house/app/homeassistant:/config`, healthcheck `GET http://127.0.0.1:8123/manifest.json` (start_period 60s). Без интеграций/MQTT/устройств. В репозитории только пример `infra/homeassistant/configuration.example.yaml` (без секретов); на сервере положить его как `/srv/ai-house/app/homeassistant/configuration.yaml` (при необходимости добавить `secrets.yaml` только на сервере, права `600`); каталог создать заранее. Порт 8123 не публикуется наружу (доступ только LAN/VPN).
- **`speech-worker`** (`infra/compose.yaml`, `backend/Dockerfile.speech`): `python:3.13.13-slim-trixie`, `onnxruntime==1.32.0`, `onnx-asr==0.13.0`, `numpy==2.5.5`, `soxr==1.2.0` (без torch/transformers/ffmpeg), `python -m ai_house.speech_worker`; `mem_limit: 1024m`, `cpus: 1.0`, `tmpfs /tmp:64m`, `HF_HUB_OFFLINE=1`, `depends_on: postgres (healthy)`, тома `/srv/ai-house/models:/models:ro` и `/srv/ai-house/data/speech-worker:/run/speech-worker`, healthcheck по heartbeat `/run/speech-worker/heartbeat` (start_period 120s). По умолчанию `SPEECH_ENABLED=false` — модели не загружаются, heartbeat `disabled`, контейнер не входит в restart-loop.
- **Каталоги и модели (готовит владелец):**
  1. `sudo install -d -m 0755 /srv/ai-house/models/wake /srv/ai-house/models/stt` и `sudo install -d -m 0755 -o 10001 -g 10001 /srv/ai-house/data/speech-worker /srv/ai-house/data/speech-worker/inbox` (UID/GID 10001 = пользователь `webchat` в образе; модели скрипт кладёт `0644`, каталог inbox должен быть записываем для UID 10001; существующие `/srv/ai-house/models/silero` не трогать).
  2. `bash scripts/fetch_speech_models.sh` — скачивает и проверяет по SHA-256 модели из `infra/models/speech-models.json` в `/srv/ai-house/models` (`wake/nafanya.onnx`, `wake/melspectrogram.onnx`, `wake/embedding_model.onnx`, `wake/silero_vad.onnx`, `stt/gigaam-v4-e2e-ctc-int8/{config.json,v4_ctc.int8.onnx,v4_ctc_e2e_vocab.txt}`; ~255 МБ). Скрипт fail-fast: при несовпадении размера/SHA-256 или существующем файле с другим SHA-256 завершается с кодом 1 и не перезаписывает файл. Fallback GigaAM v3: `SPEECH_MODELS_INCLUDE_V3=1 bash scripts/fetch_speech_models.sh` (плюс `SPEECH_STT_MODEL_NAME=gigaam-v3-e2e-ctc`, `SPEECH_STT_MODEL_PATH=/models/stt/gigaam-v3-e2e-ctc-int8`, ревизия из манифеста). Веса в git не класть.
  3. В `/srv/ai-house/app/.env` добавить блок `SPEECH_*` из `backend/.env.example` (секретов там нет; `SPEECH_ENABLED=true` — после проверки модели/БД; `SPEECH_BRAIN_MODE=deterministic|normal`; модели — локальные пути `/models/...`).
- **Порядок деплоя (после отдельного подтверждения владельца):**
  1. Бэкап `pre-ha` (если деплоится HA): `/srv/ai-house/backups/pre-ha-<UTC>/` — `compose.yaml`, `.env`, `backend.tar.gz`, дамп PostgreSQL (`pre-speech` для speech-деплоя: дополнительно `infra/models/speech-models.json`, список SHA моделей; дамп БД обязателен — миграция `0013` forward-only).
  2. Скопировать `backend/` (включая `Dockerfile.speech`), `infra/compose.yaml` (на сервере `/srv/ai-house/app/compose.yaml`), `infra/homeassistant/configuration.example.yaml` → `/srv/ai-house/app/homeassistant/configuration.yaml`, `scripts/fetch_speech_models.sh`; `docker compose config -q`.
  3. Скачать/проверить модели (п. «Каталоги и модели»), проверить наличие `voice_messages` (миграция 0010 уже применена).
  4. Собрать образы: `docker compose build webchat telegram-bot frigate-notifier vision-scenarios voice-notifier speech-worker` (`voice-notifier` нужен для `speech_benchmark synth` — там torch и Silero; `Dockerfile.speech` — для speech-worker) и `docker compose pull homeassistant`; применить миграции из свежего `webchat`: `docker compose run --rm --no-deps webchat python -m ai_house.migrate` (должна примениться `0013_voice_command_runs`, повторно — «новых миграций нет»; старый код мигратор не запускать — упадёт `unknown_in_db`).
  5. Сначала поднять HA (`docker compose up -d homeassistant`, healthcheck, первый вход/владелец — вручную) и/или speech-worker при `SPEECH_ENABLED=false`: `docker compose up -d speech-worker`, проверить heartbeat/healthy и логи; затем включить `SPEECH_ENABLED=true`, пересоздать `speech-worker` и проверить, что модели загрузились (`docker compose logs speech-worker` без ошибок, heartbeat `ready`).
  6. Пересоздать остальные сервисы с общим backend-кодом (`docker compose up -d --force-recreate webchat telegram-bot frigate-notifier vision-scenarios voice-notifier`, см. 0.1), проверить `/api/health`, логи без ошибок/секретов.
- **Синтетический тест (после деплоя, на сервере):**
  1. Синтез фразы существующим Silero TTS в voice-образе (там torch и `/models/silero/v5_6_ru.pt`):
     ```bash
     cd /srv/ai-house/app
     docker compose run --rm --no-deps -v /srv/ai-house/data/speech-worker:/run/speech-worker voice-notifier \
       python -m ai_house.speech_benchmark synth \
       --text "Нафаня, проверь слежение за домом" \
       --out /run/speech-worker/phrase.wav
     ```
     (или `cp` готового WAV в `data/speech-worker/inbox/`). Аудио в git не класть; файл — PCM16 mono 16 кГц с ведущей/хвостовой тишиной ~1 с.
  2. Бенчмарк в `speech-worker` (локальные модели, `--brain-mode deterministic` для READ-команды, затем `normal` для LLM-пути; ответ ставится в `voice_messages`, без воспроизведения на колонке):
     ```bash
     docker compose run --rm --no-deps -v /srv/ai-house/data/speech-worker:/run/speech-worker speech-worker \
       python -m ai_house.speech_benchmark run --wav /run/speech-worker/phrase.wav --runs 3 --brain-mode deterministic
     ```
     Отчёт — JSON в stdout: latency по этапам (`wake_ms`/`vad_ms`/`stt_ms`/`brain_ms`/`total_ms`), user/system CPU, `ru_maxrss_kib` (Linux), статусы. Для негативов: `--negative silence=... --negative no_wake=... --negative wake_only=...` (тишина/без wake word/только wake word должны дать не `ok`).
  3. Worker-режим: положить WAV в `/srv/ai-house/data/speech-worker/inbox/`, дождаться цикла; проверить `voice_command_runs` (запись `source='file'`, `status`, `latency_ms`, `voice_message_id`), `voice_messages` (`source='speech'`, `pending`), файл в inbox переименован в `.done` (или `.failed`), heartbeat обновлён.
- **Откат:** остановить `speech-worker`/`homeassistant` (`docker compose stop ...`), `SPEECH_ENABLED=false`; миграция `0013` только создаёт таблицу `voice_command_runs`, старый код её не использует — откат кода безопасен; откат схемы — только из дампа `pre-speech/postgres.sql`. Бэкап HA-конфигурации — до изменения `/srv/ai-house/app/homeassistant`.
- **Проверено/не проверено:** локально на Windows без docker проверены pytest/ruff и синтаксис YAML/JSON; `docker compose config -q`, сборка `Dockerfile.speech`, скачивание моделей, реальный прогон и замеры на i3-7100U — **не проверялись** (сделать на сервере после подтверждения).

## 1. Целевая платформа

- **ОС**: Debian Minimal на мини-ПК Intel Core i3-7100U — фактически установлена Debian 13.8; фактические ресурсы (8 ГБ RAM / в системе 7,7 GiB, доступно ~5,3 GiB; диск 1,9 ТБ) — см. раздел 0 и `docs/hardware.md`.
- **Контейнеры**: Docker Engine + Docker Compose.
- **Доступ**: SSH по ключам (парольный вход отключён); удалённый доступ — через VPN.
- Обновления ОС и образов — плановые, с проверкой бэкапов перед обновлением.

## 2. Home Assistant Container

- HA Container — **без add-ons**. Все сервисы (Mosquitto, Zigbee2MQTT, Frigate, go2rtc, faster-whisper, TTS (Silero v5 / Piper) и т.д.) — **отдельными контейнерами**, скоординированными через Docker Compose.
- Конфигурация HA — в `/srv/ai-house/app/homeassistant` (том контейнера `/config`).
- **Подготовлено (ADR-0014, не задеплоено):** образ `ghcr.io/home-assistant/home-assistant:2026.12.3`, `network_mode: host` (доступ только LAN/VPN, без публикации порта наружу), **без privileged** и без доступа к Docker socket, `mem_limit: 1024m`, `cpus: 1.0`, `stop_grace_period: 60s`, `TZ=Europe/Moscow`, тома `/etc/localtime:ro` и `/srv/ai-house/app/homeassistant:/config`, healthcheck `GET :8123/manifest.json`. В репозитории — только очищенный пример `infra/homeassistant/configuration.example.yaml` (без `secrets.yaml`/токенов/.storage); интеграции, MQTT и устройства на этом этапе не подключаются. Порядок деплоя и бэкап `pre-ha` — раздел 0.5.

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

- **dev и prod разделяются**: разные compose-проекты (имена/каталоги/переменные), dev — на отдельной машине/вирталке (эмуляторы HA/MQTT, Mock Provider).
- **Обычные тесты никогда не управляют prod** (не перезапускают сервисы, не пишут в prod-БД, не шлют реальные уведомления).
- Секреты — через env/секрет-файлы; в репозитории только `.env.example`.

## 5. Сервисы и правила Compose

- Фиксированные теги образов; **без `latest` в production**.
- Ограничения CPU/RAM для тяжёлых сервисов (Frigate, LLM, Whisper) — в рамках бюджета RAM (`docs/hardware.md`).
- `logging: driver: json-file` с `max-size`/`max-file` для каждого сервиса.
- Healthchecks + restart-политики (`unless-stopped`).
- Порядок запуска: базовые зависимости (PostgreSQL, Mosquitto) → HA/Z2M → AI House Core → Frigate/go2rtc → голосовой стек. `depends_on` с условиями healthcheck.
- **Админ-порты не публиковать наружу** (только локальная сеть/VPN).
- **Не монтировать Docker socket** без явной необходимости и обоснования.

### 5.1. Пример сервиса telegram-bot

Telegram-бот использует тот же Docker-образ, что и веб-чат, — меняется только команда. Актуальный полный compose-файл синхронизирован в репозиторий: [`infra/compose.yaml`](../infra/compose.yaml) (совпадает с серверным `/srv/ai-house/app/compose.yaml`). Фрагмент сервиса:

```yaml
services:
  telegram-bot:
    build: ./backend                    # тот же образ, что у webchat
    command: ["python", "-m", "ai_house.telegram_bot"]
    env_file: .env
    depends_on:
      - frigate
      postgres:
        condition: service_healthy
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    # без портов: бот сам ходит в Telegram (long polling)
```

Общий `env_file: .env` с webchat: боту нужны те же переменные Frigate/LLM плюс `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS` и при необходимости `TELEGRAM_PROXY_URL`. Пустой токен — процесс завершается с кодом 0, так что сервис можно не отключать.

**Внешний шаг (выполнен на VPS)**: `api.telegram.org` недоступен с домашнего сервера напрямую, поэтому на VPS (`10.77.0.1` в WireGuard-сети) поднят HTTP-прокси `tinyproxy` (`Listen 10.77.0.1`, порт 8888, `Allow 10.77.0.2`, `ConnectPort 443`), и в `.env` задано `TELEGRAM_PROXY_URL=http://10.77.0.1:8888`. Прокси принимает подключения только из VPN-сети.

## 6. Порядок первоначального запуска (план, этап 1–3)

1. Установка Debian Minimal, настройка SSH по ключам, часы/NTP, статический адрес/hostname.
2. Установка Docker Engine и Compose plugin.
3. Создание каталогов `/srv/ai-house/...` и прав.
4. Запуск базовых сервисов (PostgreSQL, Mosquitto) и проверка healthcheck'ов.
5. Home Assistant Container, первый вход, резервирование токенов в секрет-хранилище.
6. Zigbee2MQTT + координатор; сопряжение устройств.
7. AI House Core (после реализации этапа 3).
8. Остальные сервисы — по roadmap.

Конкретные команды будут добавлены при реализации; сейчас их нет — не выдумывать.

## 7. Обновления

- Перед обновлением: проверить бэкап, зафиксировать текущие версии образов.
- Обновлять по одному сервису; после каждого — проверка healthcheck и базовой функциональности.
- Откат — к зафиксированной версии образа/конфигурации.
- Обновления HA и Frigate — с чтением breaking changes их официальной документации.

## 8. Бэкапы

**Текущее состояние: регулярные бэкапы не настроены.** Есть только разовые snapshot'ы для отката на самом сервере (серия от 26.12.2026: `/srv/ai-house/backups/pre-20261226T005743Z`, `pre-review-fix/`, `pre-active-events/`, `pre-video-episodes/`, `pre-episode-fixes/`, `pre-episode-final/`, `pre-cameras-20261227-163113/`, `pre-scenarios-20261227T150758Z/`, `pre-box-fix-20261227T151816Z/`, `pre-debuglogs-20261227T170852Z/`, `pre-debugfix-20261227T172454Z/`, `pre-catdetect-20261227T230914Z/`, `pre-voicefix-20261228T075821Z/` (compose.yaml, `.env`, `voice-agent.env`, `backend.tar.gz`; схема БД не менялась) — compose, `.env`, конфиги Frigate, backend tar; последние с дампом PostgreSQL — `pre-voice-20261228T000318Z/`, `pre-debugfix-20261227T172454Z/` и `pre-debuglogs-20261227T170852Z/` с `postgres.sql`; `pre-catdetect-20261227T230914Z/` — compose.yaml, `.env`, `frigate/config/config.yml` без дампа БД, схема не менялась) — они не являются регулярным бэкапом и живут на том же носителе. Настройка регулярных бэкапов, включая PostgreSQL, — приоритетный следующий шаг (`docs/current-state.md`, раздел 9).

Что копируется (регулярно, по расписанию):

- Home Assistant (конфигурация).
- Конфигурация Zigbee2MQTT + **coordinator backup**.
- PostgreSQL (дампы: measurements/агрегаты, реестры, сценарии, политики).
- Конфигурации AI House, сценарии (Workflow), политики.
- `.env`-секреты — через защищённое хранилище, не в открытом виде рядом с бэкапами.

Правила:

- Хранение — **на другом физическом носителе** (внешний диск/NAS; этап 2 roadmap).
- **Проверка восстановления** — периодическая и после изменения схемы бэкапа; непроверенный бэкап = отсутствующий.
- Скрипты бэкапа/восстановления будут добавлены при реализации (каталог `scripts/`).
