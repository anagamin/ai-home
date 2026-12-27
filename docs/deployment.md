# Развёртывание

> **Статус: срез развёрнут и работает (7 сервисов, включая PostgreSQL и vision-scenarios); уведомления по модели эпизодов (фото + видео) задеплоены и проверены вживую; сценарии камер задеплоены 27.12.2026, дефект формата `data.box` исправлен и передеплоен 27.12.2026; 27.12.2026 `living_room` переключён на main-поток 1280×720 (RTSP камеры нестабилен — см. `docs/current-state.md`, раздел 7), в БД 2 сценария владельца, живое срабатывание ещё не проверялось; вкладка «Отладка» (журнал `debug_logs`, миграция 0007) задеплоена 27.12.2026, исправления её второго ревью (M1, m1–m5) передеплоены 27.12.2026 (бэкап `pre-debugfix-20261227T172454Z`).** На сервере работают Mosquitto, Frigate (с записью по событиям), PostgreSQL, webchat, telegram-bot, frigate-notifier и vision-scenarios; бэкапы (регулярные), HA, Z2M, локальная LLM и голосовой стек — ещё нет. Полная сводка фактов — `docs/current-state.md`; ниже — фактическое состояние и целевая схема.

## 0. Фактическое состояние (декабрь 2026)

- **Сервер**: мини-ПК Intel N150, Debian 13.8, hostname `aihouse`, LAN IP `192.168.1.89`, пользователь `house`; SSH по ключам; Docker Engine + Compose; часы Europe/Moscow; данные в `/srv/ai-house`. **Фактические RAM/диск: ~7,7 GiB RAM (+ swap) и 1,9 ТБ — расходятся с ранее заявленными 16 ГБ/512 ГБ (`docs/hardware.md`).**
- **Работает** (compose-проект `ai-house` в `/srv/ai-house/app`; **compose-файл синхронизирован в репозиторий — `infra/compose.yaml` соответствует серверному, 7 сервисов, включая `vision-scenarios`**; конфиги Mosquitto — `infra/mosquitto/config/{mosquitto.conf,acl}`; Frigate — очищенный пример `infra/frigate/config/config.example.yml` с плейсхолдерами; `passwd` и `.env` — только на сервере, в репозиторий не входят):
  - `mosquitto` — `eclipse-mosquitto:2.0.23`, порт 1883 (LAN), данные в `/srv/ai-house/data/mosquitto`; MQTT-пользователь `frigate`, ACL `readwrite frigate/#`.
  - `frigate` — `ghcr.io/blakeblackshear/frigate:0.18.4`, порт 8971 (HTTPS, самоподписанный сертификат), device `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`, VAAPI (`preset-vaapi`) + OpenVINO GPU; камеры `living_room` (зал, с 27.12.2026 **main-поток** `subtype=0` 1280×720 HEVC 20 fps, detect fps 5, detect 1280×720 явно) и `outdoor` (улица, detect fps 5 640×720); `objects.track` — 19 глобальных лейблов (без `truck` — модель `ssdlite_mobilenet_v2` его не поддерживает; у `living_room` на сервере дополнительно свой per-camera список из 22 меток), стартовые `objects.filters`, `review.alerts.labels: [person, car, dog, cat, bird]`; `record.enabled: true` (роли `[detect, record]` на одном input — пишутся detect-потоки living_room main 1280×720 и outdoor 640×720, HEVC, `-c copy`; сегменты только вокруг событий — continuous/motion days=0; retention alerts/detections 10 дней, mode motion; проверено 26.12.2026 через `/api/config`, записи появились; с 27.12.2026 main-поток `living_room` переключён — RTSP камеры нестабилен, см. `docs/current-state.md`, раздел 7), `snapshots.enabled: true`, `retain.default: 7`, `snapshots.quality: 90` (снимки `living_room` 1280×720 при доступности потока). Внутренний API `http://frigate:5000` (без auth) доступен только внутри docker-сети, порт не публикуется.
  - `postgres` — `postgres:18.6-trixie`, контейнер `ai-house-postgres`; порт 5432 **не публикуется** (только docker-сеть); том `/srv/ai-house/data/postgresql:/var/lib/postgresql` (в образах PostgreSQL 18+ `PGDATA` в `/var/lib/postgresql/<major>/docker`, поэтому монтируется `/var/lib/postgresql` целиком); healthcheck `pg_isready`, `mem_limit: 512m`, logging json-file 10m×3.
  - `webchat` — сборка `./backend`, порт 8080, `env_file: .env`, healthcheck `/api/health`; `depends_on`: postgres (`service_healthy`), frigate. Доступ: LAN `http://192.168.1.89:8080`, VPN `http://10.77.0.2:8080`.
  - `telegram-bot` — сборка `./backend`, `command: ["python", "-m", "ai_house.telegram_bot"]`, без портов, `env_file: .env`, `depends_on`: postgres (healthy), frigate; long polling через прокси VPS; работает (проверено владельцем).
  - `frigate-notifier` — сборка `./backend`, `command: ["python", "-m", "ai_house.frigate_notifier"]`, без портов, `env_file: .env`, `mem_limit: 192m`, `depends_on`: frigate + postgres (healthy); воркер уведомлений о детекциях Frigate → Telegram (REST polling, модель эпизодов: фото в начале каждого 60-с эпизода + видео за эпизод). **Доставка проверена вживую 26.12.2026** (фото и видео доставлены, владелец подтвердил).
  - `vision-scenarios` — сборка `./backend`, `command: ["python", "-m", "ai_house.vision_scenarios"]`, без портов, `env_file: .env`, `mem_limit: 192m`, `depends_on`: frigate + postgres (healthy); воркер сценариев камер (ADR-0010): dwell/cooldown по событиям Frigate, опциональная vision-проверка кропа, доставка фото в Telegram; независим от `watch_home` и `frigate-notifier`. **Задеплоен 27.12.2026**; парсер `data.box` исправлен и передеплоен 27.12.2026 (живая проверка 50/50 боксов); замер RAM 35,43 МиБ / 192 МиБ (27.12.2026 после передеплоя исправлений «Отладки»); в БД 2 сценария, созданных владельцем 27.12.2026 (`Впусти кота`, `Охрана растения`), инцидентов/доставок 0 (живое срабатывание ещё не проверялось — камера `living_room` не отдаёт поток; см. `docs/current-state.md`, раздел 7).
- **VPS (внешний доступ)**: Ubuntu 24.04, публичный IP `185.92.74.135`. WireGuard-хаб `wg0` `10.77.0.1/24` (ListenPort 51820, `ip_forward=1`, iptables `wg0→wg0 ACCEPT`); пиры: домашний сервер `10.77.0.2/32` (`AllowedIPs 10.77.0.0/24`, `PersistentKeepalive 25`), телефон `10.77.0.3/32` (split tunnel — только `10.77.0.0/24`). На VPS также `tinyproxy` (порт 8888, `Listen 10.77.0.1`, `Allow 10.77.0.2`, `ConnectPort 443`) — через него telegram-bot и frigate-notifier ходят в `api.telegram.org` (`TELEGRAM_PROXY_URL=http://10.77.0.1:8888`). С телефона по VPN доступны веб-чат (`http://10.77.0.2:8080`) и Frigate (`https://10.77.0.2:8971`).
- **Env на сервере** (`/srv/ai-house/app/.env`): имена и безопасные значения — в `docs/current-state.md` (раздел 5), полный аннотированный список — в [backend/.env.example](../backend/.env.example). Секреты — только на сервере.
- **Миграции БД**: инструмент `python -m ai_house.migrate` (таблица `schema_migrations`, advisory lock, sha256-checksum, forward-only, каждая миграция в транзакции, повторный запуск идемпотентен). Применены `0001_app_states.sql`, `0002_frigate_notifications.sql`, `0003_delivery_status_default.sql`, `0004_notification_episodes.sql` (эпизоды уведомлений: таблицы `frigate_event_episodes`/`frigate_media_deliveries`; старые queued-receipts и `frigate_notification_deliveries` удалены), `0005_episode_safety.sql` (исправления по независимому ревью: нормализация `ended_at` закрытых эпизодов, `false_positive` в CHECK `end_reason`) `0006_camera_scenarios.sql` (таблицы сценариев камер, применена 27.12.2026; повторный запуск идемпотентен) и `0007_debug_logs.sql` (таблица журнала отладки `debug_logs`, применена 27.12.2026; повторный запуск идемпотентен; всего применены 0001–0007). **Миграции forward-only; откат кода зависит от целевого образа**: (i) откат на образ, собранный после 0004, но до 0005, совместим со схемой 0005, но запускать `python -m ai_house.migrate` из такого кода нельзя — мигратор упадёт с ошибкой unknown_in_db (в `schema_migrations` есть запись 0005, которой нет в старом коде); (ii) откат на образ до 0004 (со старой таблицей доставок) требует восстановления БД из бэкапа — 0004 удалила таблицу `frigate_notification_deliveries`, которую ждёт старый воркер.
- **Бэкапы для отката** (разовые, перед каждым изменением 26.12.2026): `pre-20261226T005743Z` (compose.yaml, `.env`, frigate-config.yml, backend-backup.tar.gz), `pre-review-fix/`, `pre-active-events/`, `pre-video-episodes/`, `pre-episode-fixes/`, `pre-episode-final/` (исправления второго ревью эпизодов: M1/M2, m1–m5 — compose, `.env`, конфиг Frigate, backend tar), `pre-cameras-20261227-163113/` (деплой вкладки «Камеры» 27.12.2026 — compose.yaml, `.env`, frigate-config.yml, backend.tar.gz), `pre-scenarios-20261227T150758Z/` (деплой сценариев камер 27.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`, `backend.tar.gz`, дамп PostgreSQL `postgres.sql`), `pre-box-fix-20261227T151816Z/` (передеплой исправления `data.box` 27.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`, `backend.tar.gz`; схема БД не менялась), `pre-main-stream-20261227T160141Z/` (переключение `living_room` на main-поток 27.12.2026 — compose.yaml, `.env`, `frigate/config/config.yml`; права 600/664 сохранены), `pre-debuglogs-20261227T170852Z/` (деплой вкладки «Отладка» 27.12.2026 — compose.yaml, `.env`, frigate-config.yml, backend.tar.gz, `postgres.sql`), `pre-debugfix-20261227T172454Z/` (передеплой исправлений второго ревью вкладки «Отладка» M1/m1–m5 27.12.2026 — compose.yaml, `.env`, frigate-config.yml, backend.tar.gz, `postgres.sql`). Регулярные бэкапы **не настроены**.
- **Нет**: Home Assistant, Zigbee2MQTT, go2rtc, локальной LLM, голосового стека, регулярных бэкапов. Нагрузочные тесты не проводились. git инициализирован (GitHub `anagamin/ai-home`, ветка `main`).

### 0.1. Порядок обновления backend на сервере (выполняет владелец)

0. Перед изменениями сделать бэкап для отката в `/srv/ai-house/backups/<имя>/`: `compose.yaml`, `.env`, `frigate/config/config.yml`, архив `backend/` и дамп PostgreSQL (`docker compose exec -T postgres pg_dump -U ai_house ai_house > postgres.sql`).
1. Скопировать изменённые файлы `backend/` на сервер (например, `scp` в `/srv/ai-house/app/backend/`), не удаляя серверные особенности; при изменении `compose.yaml` — синхронизировать его и проверить `docker compose config -q`.
2. При необходимости обновить `/srv/ai-house/app/.env` (новые переменные — сначала добавить в `backend/.env.example` в репозитории).
3. Пересобрать образ и применить миграции (при изменениях схемы БД):

   ```bash
   cd /srv/ai-house/app
   docker compose build webchat telegram-bot frigate-notifier vision-scenarios
   docker compose run --rm --no-deps webchat python -m ai_house.migrate
   ```

   У сервисов отдельные образы `ai-house-*` — при изменении backend пересобираются все четыре, не только `webchat`. Повторный запуск `migrate` должен сообщать «Схема актуальна: новых миграций нет».

4. Пересоздать зависящие сервисы (по одному, с проверкой healthcheck после каждого):

   ```bash
   docker compose up -d --force-recreate webchat telegram-bot frigate-notifier vision-scenarios
   ```

5. Проверить: `GET /api/health` у webchat; логи `docker compose logs -f telegram-bot frigate-notifier` (секретов в логах быть не должно); при наличии новых миграций — их идемпотентность (повторный `migrate` ничего не меняет).

Изменения серверных конфигов (compose, mosquitto, frigate) — только владелец; после изменения синхронизировать очищенные копии в репозиторий (`infra/`).

### 0.2. Применение конфигурации Frigate

Фактический `config.yml` с учётными данными живёт на сервере (`/srv/ai-house/app/frigate/config/config.yml`); в репозитории — очищенный пример `infra/frigate/config/config.example.yml` (плейсхолдеры `<RTSP_USER>`/`<RTSP_PASSWORD>`/`<MQTT_PASSWORD>` вместо секретов). Порядок изменения (владелец):

1. Отредактировать `config.yml` на сервере по образцу примера (подставив реальные учётные данные).
2. `docker compose restart frigate`.
3. Проверить в UI Frigate (`https://10.77.0.2:8971`) детекцию новых лейблов и подстроить пороги `objects.filters` по реальным кадрам; после изменения синхронизировать пример в `infra/`.

Per-camera `objects.track` в Frigate 0.18 не задаётся (он заменяет глобальный список) — состав лейблов управляется глобальным `objects.track`.

## 1. Целевая платформа

- **ОС**: Debian Minimal на мини-ПК Intel N150 — фактически установлена Debian 13.8; фактические RAM/диск (~7,7 GiB / 1,9 ТБ) — см. раздел 0 и `docs/hardware.md`.
- **Контейнеры**: Docker Engine + Docker Compose.
- **Доступ**: SSH по ключам (парольный вход отключён); удалённый доступ — через VPN.
- Обновления ОС и образов — плановые, с проверкой бэкапов перед обновлением.

## 2. Home Assistant Container

- HA Container — **без add-ons**. Все сервисы (Mosquitto, Zigbee2MQTT, Frigate, go2rtc, faster-whisper, Piper и т.д.) — **отдельными контейнерами**, скоординированными через Docker Compose.
- Конфигурация HA — в `/srv/ai-house/app/homeassistant` (том контейнера).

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

**Текущее состояние: регулярные бэкапы не настроены.** Есть только разовые snapshot'ы для отката на самом сервере (серия от 26.12.2026: `/srv/ai-house/backups/pre-20261226T005743Z`, `pre-review-fix/`, `pre-active-events/`, `pre-video-episodes/`, `pre-episode-fixes/`, `pre-episode-final/`, `pre-cameras-20261227-163113/`, `pre-scenarios-20261227T150758Z/`, `pre-box-fix-20261227T151816Z/`, `pre-debuglogs-20261227T170852Z/`, `pre-debugfix-20261227T172454Z/` — compose, `.env`, конфиги Frigate, backend tar; последние с дампом PostgreSQL — `pre-debugfix-20261227T172454Z/` и `pre-debuglogs-20261227T170852Z/` с `postgres.sql`) — они не являются регулярным бэкапом и живут на том же носителе. Настройка регулярных бэкапов, включая PostgreSQL, — приоритетный следующий шаг (`docs/current-state.md`, раздел 9).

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
