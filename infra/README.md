# infra — конфигурация инфраструктуры (production, сервер)

Синхронизированные (очищенные от секретов) конфигурации compose-проекта `ai-house`,
который работает на домашнем сервере (мини-ПК Intel N150, Debian 13.8, Docker Engine +
Compose) в каталоге `/srv/ai-house/app`. Общие правила — [AGENTS.md](AGENTS.md);
фактическое состояние сервера — [../docs/current-state.md](../docs/current-state.md);
процедура обновления — [../docs/deployment.md](../docs/deployment.md).

## Что здесь лежит

| Файл | Назначение |
|---|---|
| `compose.yaml` | Production-версия compose-проекта `ai-house`: 7 сервисов (mosquitto, frigate, postgres, webchat, telegram-bot, frigate-notifier и vision-scenarios); синхронизирована с серверной версией, задеплоена 27.12.2026 |
| `frigate/config/config.example.yml` | Пример конфига Frigate 0.18.4 с плейсхолдерами вместо учётных данных; включает изменения этапа: широкий `objects.track` (COCO-91), `objects.filters`, `review.alerts.labels`, `snapshots.quality: 90`, **`record.enabled: true`** (запись detect-потока для видео-уведомлений — роли `record`+`detect` на одном input); с 27.12.2026 синхронизирован с сервером: `living_room` — main-поток `subtype=0` и явный detect 1280×720 (зоны/переопределение `objects.track` на сервере в пример не дублируются) |
| `mosquitto/config/mosquitto.conf` | Точная копия серверного конфига Mosquitto 2.0.23 |
| `mosquitto/config/acl` | ACL: пользователь `frigate`, `topic readwrite frigate/#` |

## Соотношение с сервером

- **`compose.yaml`** — production-версия, синхронизированная с сервером: 7 сервисов
  (`mosquitto`, `frigate`, `postgres`, `webchat`, `telegram-bot`, `frigate-notifier` и
  `vision-scenarios` — сценарии камер, ADR-0010). **`vision-scenarios` задеплоен
  27.12.2026** (бэкап `pre-scenarios-20261227T150758Z`, `docker compose config -q` — OK,
  все 7 сервисов up). 27.12.2026 `living_room` переключён на main-поток `subtype=0`
  (1280×720, detect 1280×720; бэкап `pre-main-stream-20261227T160141Z`); RTSP-медиа
  камеры нестабильны — см. [../docs/current-state.md](../docs/current-state.md),
  раздел 7. Особенности и ограничения сценариев — там же (разделы 3, 7).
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
  **Миграции forward-only; откат кода зависит от
  целевого образа**: (i) откат на образ, собранный после 0004, но до 0005,
  совместим со схемой 0005, но запускать `python -m ai_house.migrate` из такого
  кода нельзя — мигратор упадёт с ошибкой unknown_in_db (в `schema_migrations`
  есть запись 0005, которой нет в старом коде); (ii) откат на образ до 0004
  (со старой таблицей доставок) требует восстановления БД из бэкапа —
  старый воркер ожидает удалённую таблицу `frigate_notification_deliveries`.
- **Доставка Telegram-уведомлений frigate-notifier проверена вживую 26.12.2026**,
  включая модель эпизодов: фото в начале каждого 60-с эпизода + видео за эпизод
  (sendPhoto/sendVideo; детали — `docs/current-state.md`, раздел 7).
- **`frigate/config/config.example.yml`** — пример, не готов к запуску: RTSP-учётные данные и
  MQTT-пароль заменены на плейсхолдеры `<RTSP_USER>` / `<RTSP_PASSWORD>` / `<MQTT_PASSWORD>`.
  Фактический `config.yml` с секретами живёт только на сервере. Пороги фильтров — стартовые,
  подбираются по реальным кадрам (см. комментарии в файле); motion masks не заданы.
  С 27.12.2026 пример синхронизирован с сервером: `living_room` использует main-поток
  (`subtype=0`, 1280×720) с явным detect 1280×720; серверные зоны `cat_await`/`cat_plant`
  и per-camera `objects.track` `living_room` (22 метки) в пример не дублируются.
  Запись видео (`record.enabled: true`, роли `record`+`detect` на одном input) нужна
  видео-уведомлениям за эпизоды событий; включена на сервере 26.12.2026 (проверено:
  `record.enabled: true` в `/api/config`, записи в `/srv/ai-house/media/frigate/recordings`
  появились).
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

## Сервис vision-scenarios (задеплоен 27.12.2026)

Тот же backend-образ (сборка `./backend`), `command: python -m ai_house.vision_scenarios`;
отдельный воркер сценариев камер (см. `docs/decisions/0010-camera-scenarios.md`): читает
сценарии из PostgreSQL, опрашивает активные события Frigate (`GET /api/events?in_progress=1`),
считает dwell/cooldown, при `vision_prompt` отправляет кроп события в облачную
vision-модель (только для камер из `CLOUD_VISION_CAMERAS`, с почасовым бюджетом) и доставляет
подтверждённые фото в Telegram по `TELEGRAM_ALLOWED_USER_IDS`. Независим от `watch_home`
и `frigate-notifier`. Без портов; `mem_limit: 192m` (замер на сервере 27.12.2026:
35,15 МиБ / 192 МиБ, ~18,3%); `logging` json-file 10m×3; `restart: unless-stopped`;
`depends_on`: `frigate` (started) и `postgres` (healthy). Healthcheck в compose пока нет.
Задеплоен 27.12.2026 (парсер `data.box` исправлен и передеплоен 27.12.2026, живая
проверка 50/50 боксов); 27.12.2026 владелец создал в БД 2 сценария (`Впусти кота`
на `cat_await`, `Охрана растения` на `cat_plant`; инцидентов/доставок 0 — живое
срабатывание не проверено, камера `living_room` не отдаёт поток). В
`infra/frigate/config/config.example.yml` зоны `cat_await`/`cat_plant` и per-camera
`objects.track` `living_room` (есть на сервере) не синхронизированы; main-поток
`living_room` (`subtype=0`, detect 1280×720) в примере синхронизирован (см.
`docs/current-state.md`, раздел 7).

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
- `VISION_SCENARIOS_MIN_CONFIDENCE` (по умолчанию `0.8`, 0.0..1.0)
- `VISION_SCENARIOS_RETENTION_DAYS` (по умолчанию `30`, 1..365)
- `VISION_SCENARIOS_MAX_ATTEMPTS` (по умолчанию `5`, 1..20)
- `VISION_SCENARIOS_DWELL_GAP_SECONDS` (по умолчанию `10.0`, 1..3600)
- `VISION_SCENARIOS_SNAPSHOT_WAIT_SECONDS` (по умолчанию `300.0`, 0..3600 — таймаут ожидания снимка события для vision после dwell)

Для vision-проверки дополнительно используются `CLOUD_VISION_CAMERAS` (allowlist камер)
и `LLM_API_KEY`/`LLM_*`; для доставки — `TELEGRAM_BOT_TOKEN` и `TELEGRAM_ALLOWED_USER_IDS`.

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
