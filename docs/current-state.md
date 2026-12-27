# Текущее состояние проекта (handoff-документ)

> **Дата актуализации: 27 декабря 2026.** Это главный документ для новой сессии OpenCode: краткая сводка фактического состояния системы без чтения истории чата. Читать его **сразу после корневого `AGENTS.md`**, профильные `docs/` — по необходимости. Ничего сверх описанного здесь не считается существующим; спорное помечено как «не проверено/уточнить».

## 1. Где что лежит

| Место | Что |
|---|---|
| **Локальный репозиторий** `D:\work\AI_House` (Windows) | `docs/` (документация, ADR), `backend/` (пакет `ai_house` + тесты), `frontend/` (пуст), `infra/` (production-конфигурации: `compose.yaml`, `mosquitto/config/{mosquitto.conf,acl}`, `frigate/config/config.example.yml`, `README.md`). Git инициализирован; remote `origin` — `https://github.com/anagamin/ai-home.git`, ветка `main`; последний запушенный коммит `a73d1c5` (26.12.2026), `git status` чистый. |
| **Домашний сервер** `/srv/ai-house` (мини-ПК Intel N150) | Каталоги `app/ data/ media/ models/ logs/ backups/`. Compose-проект `ai-house` в `/srv/ai-house/app`: `compose.yaml` (**соответствует `infra/compose.yaml` репозитория**), `mosquitto/config/` (`mosquitto.conf`, `acl`, `passwd` — секрет, в репозиторий не входит), `frigate/config/config.yml` (в репозитории — очищенный пример `infra/frigate/config/config.example.yml` с плейсхолдерами), `.env` (секреты, только на сервере). |
| **VPS** (внешний доступ) | Ubuntu 24.04, публичный IP `185.92.74.135`: WireGuard-хаб `wg0` (`10.77.0.1/24`, порт 51820) + `tinyproxy` (`10.77.0.1:8888`). |

## 2. Оборудование и сеть

- **Домашний сервер**: Intel N150, Debian 13.8, hostname `aihouse`, пользователь `house` (sudo). Wi-Fi интерфейс `wlp1s0`, LAN IP `192.168.1.89` (закреплён на роутере). SSH по ключам. Часовой пояс Europe/Moscow. Docker Engine + Compose.
- **⚠️ Фактические RAM/диск (по `free -h`/`df -h`) расходятся с прежней документацией:** RAM — **7,7 GiB** (+ swap 7,9 GiB), диск — **1,9 ТБ** (раздел `/dev/sda2`, `/` и `/srv`). Ранее указывалось «16 ГБ / 512 ГБ». Причина **не выяснена** — зафиксирован факт, выяснить (см. `docs/hardware.md`). До выяснения считать доступными ~7,7 GiB RAM.
- **VPS**: Ubuntu 24.04, root, публичный IP `185.92.74.135` (интерфейс `ens3`). UFW неактивен, панелей firewall у провайдера нет. WireGuard `wg0` `10.77.0.1/24`, `ListenPort 51820`, `net.ipv4.ip_forward=1`, `PostUp/PostDown` iptables `wg0→wg0 ACCEPT`. Пиры: домашний сервер `10.77.0.2/32`, телефон `10.77.0.3/32`.
- **Домашний сервер в VPN**: `wg0` `10.77.0.2/24`, peer VPS, `AllowedIPs 10.77.0.0/24`, `PersistentKeepalive 25`.
- **Телефон в VPN**: `10.77.0.3/24`, `AllowedIPs 10.77.0.0/24` (split tunnel — через VPN идёт только `10.77.0.0/24`), `Endpoint 185.92.74.135:51820`.
- **tinyproxy на VPS**: порт 8888, `Listen 10.77.0.1`, `Allow 10.77.0.2`, `ConnectPort 443` — через него telegram-bot и frigate-notifier ходят в `api.telegram.org`.
- **Камеры** (модели неизвестны): `living_room` — зал, IP `192.168.1.111`, detect идёт по sub-потоку `rtsp://<user>:<pass>@192.168.1.111:554/ch=1&subtype=1` (fps 5; живой detect-поток ~640×368 — размер явно не задан, Frigate берёт размер потока); `outdoor` — улица, IP `192.168.1.46`, detect по `rtsp://192.168.1.46:554/user=<user>&password=<pass>&channel=1&stream=1.sdp` (fps 5, detect 640×720 — задан явно, вертикальная ориентация). Учётные данные — в конфиге Frigate на сервере (не в репозитории).

## 3. Что работает (фактически)

Compose-проект `ai-house` на сервере, все 6 сервисов запущены:

| Сервис | Образ/сборка | Порты/доступ | Состояние |
|---|---|---|---|
| `mosquitto` | `eclipse-mosquitto:2.0.23` | 1883 (публикуется на **всех интерфейсах хоста** — LAN и WireGuard; healthcheck нет) | Работает; MQTT-пользователь `frigate`, ACL `readwrite frigate/#`; данные в `/srv/ai-house/data/mosquitto` |
| `frigate` | `ghcr.io/blakeblackshear/frigate:0.18.4` | 8971 (HTTPS, самоподписанный сертификат; предупреждение браузера — нормально); healthcheck — встроенный в образ (healthy) | Работает: VAAPI (`preset-vaapi`) + OpenVINO GPU, device `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`; 2 камеры; `objects.track` — **19 лейблов** (COCO: person, транспорт, животные/птицы, багаж; **`truck` убран — модель OpenVINO `ssdlite_mobilenet_v2` его не поддерживала**, было WARNING); стартовые `objects.filters` (min_score/threshold/min_area — подбирать по реальным кадрам); `review.alerts.labels: [person, car, dog, cat, bird]`; `snapshots.quality: 90`, retain 7 дней; **запись включена** — `record.enabled: true`, у камер роли `[detect, record]`, пишутся detect-потоки (living_room 640×368, outdoor 640×720, HEVC, `-c copy`), сегменты только вокруг событий (continuous/motion days=0), retention alerts/detections 10 дней (mode motion); проверено 26.12.2026: `record.enabled: true` в `/api/config`, записи появились (~6,6 МБ за день движения). Порт 5000 (внутренний API, без auth) наружу **не публикуется**. Per-camera `objects.track` не задаётся (в Frigate 0.18 он заменяет глобальный) |
| `postgres` | `postgres:18.6-trixie` | 5432 **не публикуется** (только docker-сеть) | Работает; контейнер `ai-house-postgres`; том `/srv/ai-house/data/postgresql:/var/lib/postgresql`; healthcheck `pg_isready`; `mem_limit: 512m`; logging json-file 10m×3 |
| `webchat` | сборка `./backend` | 8080; healthcheck `/api/health` | Работает: FastAPI + временная статическая страница (меню «Чат» / «Состояния» / «Камеры»); вход по паролю + HMAC-cookie (7 дней, `WEBCHAT_COOKIE_SECURE=false`); API состояний; API камер (`/api/cameras`, кадры проксируются из Frigate); `depends_on`: postgres (healthy), frigate. LAN: `http://192.168.1.89:8080`; VPN: `http://10.77.0.2:8080` |
| `telegram-bot` | сборка `./backend`, `command: python -m ai_house.telegram_bot` | без портов | Работает (проверено владельцем): long polling Bot API через HTTP-прокси VPS; allowlist по числовым user id; только личные текстовые чаты — сообщения из групп/супергрупп/каналов игнорируются полностью (без ответа и LLM, проверка `chat.type == "private"`); тот же AI-мозг; история `tg_<chat_id>`; `depends_on`: postgres (healthy), frigate |
| `frigate-notifier` | сборка `./backend`, `command: python -m ai_house.frigate_notifier` | без портов | Работает (проверено владельцем): воркер уведомлений о детекциях Frigate → Telegram (REST polling, без MQTT); `mem_limit: 192m`; `depends_on`: frigate + postgres (healthy). **Реальная доставка проверена вживую 26.12.2026** (событие person, living_room → снимок → sendPhoto; статус `sent` с первой попытки, ~2 с; 1 получатель). Попутно найден и закрыт баг миграции 0002 (нет DEFAULT 'pending' у `deliveries.status`): хотфикс на сервере + миграция 0003 в репо. 26.12.2026 закрыт баг «нет уведомлений при длинном незакрытом треке»: активные (in_progress) события теперь обрабатываются независимо от курсора и возраста (дедуп по receipt), доставка по живому активному событию проверена. **Модель эпизодов задеплоена и проверена вживую 26.12.2026** (владелец ходил перед камерой): короткое событие person (~18 с) → фото sent + видео sent через ~35 с после конца; длинное событие (>2 мин) → 3 эпизода по 60 с: 3 фото sent, видео эпизодов 0 и 1 sent, эпизод 2 закрыт watch_disabled после выключения слежения; короткое dog (~1,3 с) → только фото (видео нет, короче `FRIGATE_NOTIFY_VIDEO_MIN_SECONDS`). Итого 5 photo sent, 3 video sent, 0 pending/failed; владелец подтвердил получение («все ок»). **26.12.2026 задеплоены исправления по первому независимому ревью логики эпизодов/видео (B1/C2/M3–M5, m7–m10, миграция 0005) и по второму ревью (M1/M2, m1–m5 — stale по времени окончания, атомарное `abandon_event_episodes`, недогон после watch_disabled, единое правило гигантских хвостов, один догоняющий эпизод после простоя)** — детали в разделе 4; живая доставка при `watch_home=false` не проверялась (владелец не включал) |

Текущее состояние дома: `watch_home=false` — владелец выключил сам 26.12.2026 (12:27:59 MSK) после живой проверки уведомлений; значение не менять без ведома владельца.

С телефона по VPN доступны `http://10.77.0.2:8080` (веб-чат) и `https://10.77.0.2:8971` (Frigate, самоподписанный сертификат).

**Бэкапы для отката** (разовые): перед обновлением 26.12.2026 — `/srv/ai-house/backups/pre-20261226T005743Z` (compose.yaml, `.env`, frigate-config.yml, backend-backup.tar.gz); перед деплоем правок по ревью 26.12.2026 — `/srv/ai-house/backups/pre-review-fix/` (compose.yaml, `.env`, frigate/config/config.yml, backend tar); перед деплоем обработки активных событий 26.12.2026 — `/srv/ai-house/backups/pre-active-events/` (backend/, compose.yaml); перед деплоем модели эпизодов и включением записи 26.12.2026 — `/srv/ai-house/backups/pre-video-episodes/` (compose, `.env`, конфиг Frigate, backend tar); перед деплоем исправлений по независимому ревью эпизодов 26.12.2026 — `/srv/ai-house/backups/pre-episode-fixes/` (compose, `.env`, конфиг Frigate, backend tar); перед деплоем исправлений второго ревью эпизодов 26.12.2026 — `/srv/ai-house/backups/pre-episode-final/` (compose, `.env`, конфиг Frigate, backend tar); перед деплоем вкладки «Камеры» 27.12.2026 — `/srv/ai-house/backups/pre-cameras-20261227-163113/` (compose.yaml, `.env`, frigate-config.yml, backend.tar.gz). Регулярные бэкапы **не настроены**.

## 4. Фактическая архитектура среза

```
веб-чат (:8080, LAN/VPN)  ─┐
                             ├─ AI-мозг v1 (brain.py, история в памяти)
Telegram-бот (long polling  │      │
  через tinyproxy на VPS) ──┤      │ прямой DeepSeek API
                             │      ▼
Frigate-notifier ───────────┤  https://api.deepseek.com, deepseek-flash
(REST-опрос Frigate,        │      (tool calls + vision, non-thinking)
 фото+видео по эпизодам)   │      │ инструменты (tools.py)
                           │  ├─ count_people    → Frigate /api/events
                           │  ├─ describe_camera  → Frigate /api/<cam>/latest.webp + vision DeepSeek
                           │  ├─ get_home_states → PostgreSQL app_states
                           │  └─ set_watch_home  → PostgreSQL app_states (установка, не toggle)
                           │
             PostgreSQL 18.6 (app_states, frigate_event_receipts,
                frigate_event_episodes, frigate_media_deliveries,
                frigate_notification_cursor,
               schema_migrations)

Frigate → Mosquitto: топики frigate/<camera>/person (счётчики).
Frigate → frigate-notifier: REST GET /api/events (poll 2 c) → при watch_home=true
  эпизоды по 60 с: фото (снимок события / свежий кадр) в начале эпизода +
  видео за период эпизода (clip.mp4 записи detect-потока) в конце → Telegram
  (sendPhoto/sendVideo всем из TELEGRAM_ALLOWED_USER_IDS).
WireGuard-хаб на VPS: home 10.77.0.2 ↔ VPS 10.77.0.1 ↔ phone 10.77.0.3.
```

Ключевые факты по backend:

- Пакет `ai_house` (src-layout), Python **3.13.13-slim-trixie в Docker** (локальные тесты шли на Python 3.14). Модули: `config.py`, `security.py`, `db.py`, `states.py`, `migrate.py`, `migrations/` (0001 `app_states`, 0002 `frigate_notifications`, 0003 `delivery_status_default`, 0004 `notification_episodes` — эпизоды/медиа-доставки, удаляет `frigate_notification_deliveries`; 0005 `episode_safety` — нормализация `ended_at` закрытых эпизодов и `false_positive` в CHECK `end_reason`, исправления по независимому ревью 26.12.2026), `frigate.py`, `intents.py`, `service.py`, `api.py`, `main.py`, `llm.py`, `tools.py`, `conversations.py`, `brain.py`, `telegram.py`, `telegram_bot.py`, `notifications.py`, `frigate_notifier.py`, `static/index.html`.
- **492 теста pytest passed, 4 skipped** (`backend/tests/`, fake-провайдеры и `httpx.MockTransport`, без сети); postgres-интеграционные помечены marker `postgres` — запускаются только с `TEST_POSTGRES_DSN` и требуют имя БД с суффиксом `_test`; обычный прогон без БД. `ruff check .` и `ruff format --check .` чистые; typecheck не настроен.
- **Миграции БД**: `python -m ai_house.migrate` — таблица `schema_migrations`, advisory lock, sha256-checksum миграций, forward-only, каждая миграция в транзакции, повторный запуск идемпотентен; SQL-ошибки оборачиваются в `MigrationError` (короткое сообщение, exit code 1, без traceback). **Миграции 0001–0005 применены штатным мигратором** (0003 — DEFAULT 'pending' для статусов доставок, фикс бага 0002, найденного при живой проверке доставки; 0004 — эпизоды уведомлений: таблицы `frigate_event_episodes`/`frigate_media_deliveries`, применена при деплое модели эпизодов 26.12.2026; старые queued-receipts и таблица `frigate_notification_deliveries` из 0002 удалены; 0005 — нормализация `ended_at` закрытых эпизодов (`COALESCE(ended_at, started_at)`) и расширение CHECK `end_reason` значением `false_positive`, применена при деплое исправлений по ревью 26.12.2026). **Forward-only; откат кода зависит от целевого образа**: откат на образ после 0004, но до 0005, совместим со схемой 0005, но запускать `python -m ai_house.migrate` из такого кода нельзя (упадёт unknown_in_db — в `schema_migrations` есть запись 0005, которой нет в старом коде); откат на образ до 0004 требует восстановления БД из бэкапа (0004 удалила таблицу доставок, которую ждёт старый воркер). Запуск (владелец): `cd /srv/ai-house/app && docker compose build webchat && docker compose run --rm --no-deps webchat python -m ai_house.migrate`.
- **Состояния**: таблица `app_states (key PK, value_type CHECK IN ('boolean'), value jsonb, updated_at, CHECK jsonb_typeof(value)=value_type)`; реестр ключей в коде (`states.py`), произвольные ключи запрещены. Сейчас один ключ `watch_home` (boolean, default false, «Слежение за домом»). Хранилище: `PostgresStateStore` (прод), `InMemoryStateStore` (тесты).
- **API состояний** (оба требуют cookie-auth): `GET /api/states` → `{"states":[{key,value_type,value,title,description,updated_at}]}`; `PATCH /api/states/{key}` c телом `{"value": bool}` (StrictBool, extra forbid) → `{"state": {...}}`; ошибки: 401 без cookie, 404 неизвестный ключ, 422 невалидное тело, 503 «Хранилище состояний недоступно». `/api/health` не зависит от БД.
- **API камер (задеплоено на сервер 27.12.2026)** (cookie-auth, проксирует Frigate — браузер не имеет доступа к порту 5000): `GET /api/cameras` → `{"cameras":[{id,title,online}]}` (`title` из `CAMERA_TITLES` в `intents.py`, неизвестная камера — её id; `online` = `camera_fps > 0` по `/api/stats`); `GET /api/cameras/{camera}/frame` → JPEG/WebP-кадр (`Cache-Control: no-store`, камера проверяется шлюзом по `/api/stats`). Ошибки: 401 без cookie; 404 «Камера недоступна»; 503 «Frigate недоступен»; 502 «Frigate вернул некорректный ответ».
- **LLM-инструменты состояний**: `get_home_states` (без параметров) и `set_watch_home(enabled: bool)` — установка значения, не toggle; инструмент проверяет `llm_writable` ключа в реестре состояний (False → честное ok=false «Изменение этого состояния недоступно»; REST PATCH для человека не ограничивается). Промпт: «следи за домом» → включить, «перестань следить» → выключить, вопрос о слежении/«сигнализации»/«охране» → `get_home_states`; после записи явно сообщать фактическое состояние; при `ok=false` не заявлять об успехе. Детерминированный fallback (`intents.py`/`service.py`/`brain.py`, без LLM или при её сбое) выполняет те же действия; при недоступной БД — честное «состояние неизвестно». Работает в webchat и Telegram-боте.
- **Уведомления о детекциях (модель эпизодов — задеплоена и проверена вживую 26.12.2026; 26.12.2026 задеплоены исправления по первому независимому ревью B1/C2/M3–M5, m7–m10 и по второму ревью M1/M2, m1–m5)**: `frigate-notifier` каждый цикл опрашивает Frigate `GET /api/events` дважды: завершённые события после курсора (after/камеры/лейблы, sort=date_asc, перекрытие 2 с) и активные (`in_progress=1`, без after и без ограничения по возрасту — Frigate может держать один длинный незакрытый трек, чей start_time старше курсора). Выборки объединяются по id; **события с открытыми эпизодами, не попавшие в обе выборки (курсор ушёл вперёд), добираются прямым запросом `GET /api/events/{id}`** — иначе завершившийся длинный трек навсегда оставлял эпизод открытым; 404 (событие удалено/очищено) атомарно прекращает эпизоды события (`abandon_event_episodes`: закрыть `event_ended` с ended_at=now, отменить pending-доставки всех эпизодов, без видео — записи события могли удалиться вместе с ним), ошибка запроса повторяется в следующем цикле и не мешает обработке остальных событий. **stale — по времени ЗАВЕРШЕНИЯ (M1)**: завершённое событие пропускается, если его end_time старше max_event_age, ЛИБО оно давно началось и ни разу не отслеживалось (нет эпизодов); отслеживаемое событие, штатно завершившееся (пусть и дольше max_event_age), НЕ stale — эпизоды закрываются на фактический end_time, хвостовое видео планируется, receipt остаётся queued; активные (in_progress) события правилом stale не помечаются. Курсор активными событиями не откатывается и не блокируется (двигается только вперёд по обработанным start_time); при первом запуске курсор = текущее время (завершённая история не уведомляется, активные события обрабатываются как текущие). Длинное событие разбивается на **эпизоды** по `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` (60 с): в начале каждого эпизода — фото (эпизод 0: снимок события `snapshot.jpg?bbox=0&crop=0&quality=90`, при отсутствии/ошибке — свежий кадр камеры `latest.jpg` с fallback на `latest.webp`; следующие эпизоды — свежий кадр), в конце эпизода (событие завершилось ИЛИ эпизод достиг границы) — видео за его период: клип `GET /api/<cam>/start/<ts>/end/<ts>/clip.mp4` записи detect-потока (`record.enabled: true`, роли record+detect на одном input; сегменты 10 с сохраняются с задержкой — первая попытка клипа отложена на `FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS` = 12 с); эпизоды короче `FRIGATE_NOTIFY_VIDEO_MIN_SECONDS` (5 с) видео не получают. **Правила старта/закрытия эпизодов:** следующий эпизод активного события стартует от конца предыдущего, только если тот закрыт не `watch_disabled` и его конец не старше 60 с; опоздание воркера в пределах одного интервала — обычный сплит на границе; долгий простой (больше одного интервала, m4) — старый эпизод закрывается на границе (видео только пока граница не старше max_event_age) и создаётся ОДИН догоняющий эпизод от «сейчас» (одно фото, без лавины); завершённое событие — цепочкой до end_time, но гигантский хвост (> 10×event_max, m3) не разбивается и не закрывается одним эпизодом произвольной длины — обрабатывается только последнее окно 60 с (новый эпизод с обычным правилом видео), как для событий без эпизодов; эпизод после `watch_disabled`-закрытия не догоняется (m2: событие, завершившееся при выключенном слежении, после включения не уведомляется); `watch_disabled`-закрытие обязательно проставляет ended_at (миграция 0005 нормализовала старые строки). Подпись видео: объект, камера, локальный интервал HH:MM:SS–HH:MM:SS, длительность. **Создание/закрытие эпизода вместе с его доставками — атомарные операции БД** (`start_episode_with_photo`/`finish_episode_with_media`, одна транзакция): рестарт не оставляет эпизод без доставок и не дублирует видео. **Терминальные решения (M2) атомарно прекращают эпизоды события** (`abandon_event_episodes`, одна транзакция): false_positive/unsupported/stale и 404 при доборе закрывают открытые эпизоды (end_reason false_positive / event_ended) и отменяют pending-доставки ВСЕХ эпизодов события, включая уже закрытые (хвостовое видео неактуально); висящие открытые эпизоды после терминального решения дочищаются в следующем цикле — добор get_event по id не зацикливается (m1). Дедупликация/состояние — в БД: `frigate_event_receipts` (терминальные решения watch_disabled/stale/unsupported/false_positive блокируют повторную обработку; queued — отметка для аудита, не блокирует, но может быть обновлён до терминального — например, событие стало false_positive; watch_disabled записывается только событиям без receipt, чтобы отслеживаемые после включения watch_home продолжались), `frigate_event_episodes` (open/closed; причины закрытия event_ended/max_duration/watch_disabled/false_positive; `episode_id = "<event_id>:<index>"`), `frigate_media_deliveries` (pending/sent/failed/cancelled, attempts, next_attempt_at, last_error), `frigate_notification_cursor`. mark_sent/mark_failed/mark_retry действуют только на pending (терминальные статусы не перезаписываются), mark_failed фиксирует фактическое число попыток; ретраи с backoff 5·2^(n−1) до 300 с, до `FRIGATE_NOTIFY_MAX_ATTEMPTS`; при HTTP 429 учитывается `parameters.retry_after` (пауза = max(backoff, retry_after), кап 3600 с, попытки не расходуются); **next_attempt_at ретраев считается от актуального clock в момент планирования** (длинный батч не сдвигает паузы в прошлое). Сбои источника медиа (снимок/кадр/клип, в т.ч. «No recordings found» HTTP 400 и превышение лимита размера) — ретрай с attempts/next_attempt_at, после исчерпания — failed; **клип скачивается потоково с предохранителем `FRIGATE_NOTIFY_VIDEO_MAX_BYTES`** (50 МиБ: Content-Length проверяется до чтения, при превышении чтение прерывается — в памяти не оказывается клип целиком). **Доставка**: due-выборка сортируется «фото всегда раньше видео» (свежие фото не вытесняются старыми видео-ретраями), снимок/кадр/клип и их ошибки кэшируются на батч (недоступная камера не запрашивается на каждой доставке), клип-кэш — один последний ключ (максимум один клип в памяти), не более 5 разных видео-эпизодов скачивается за цикл (остальные due-видео уходят следующими циклами); `watch_home` перепроверяется внутри батча доставок (каждые 5); при выключении `watch_home` открытые эпизоды закрываются (watch_disabled, с ended_at), pending-доставки отменяются; очистка receipts/эпизодов (медиа-доставки — каскадно при удалении эпизодов) старше retention дней раз в час; неожиданные исключения цикла логируются и не роняют воркер (пауза poll_seconds, без crash-loop). Миграция 0004 удалила старые queued-receipts и таблицу `frigate_notification_deliveries` из 0002; миграция 0005 нормализовала ended_at и расширила CHECK end_reason.
- **Web UI** (`static/index.html`, временная страница до React): после входа шапка + меню «Чат» / «Состояния» / «Камеры»; чат сохраняет историю/ввод/идущий запрос при переключении вкладок; «Состояния» загружает `GET /api/states` при каждом открытии, строки с переключателем (checkbox role=switch), без оптимистичного UI (PATCH, ответ — фактическое значение; ошибка → откат и сообщение; 401 → экран входа; loading/error/retry/empty). Подсказки: «Следи за домом», «Ты следишь за домом?». **Вкладка «Камеры» (задеплоена на сервер 27.12.2026):** загружает `GET /api/cameras` при каждом открытии (loading/error с «Повторить»/empty «Нет камер», 401 → экран входа), показывает карточки с названием, статусом и кадром `GET /api/cameras/{id}/frame`; кадр обновляется через ~1 с после `onload` и через ~3 с после `onerror` («Нет кадра»), без наложения запросов; при ошибке кадра сессия проверяется через `/api/me` (401 → экран входа и остановка опроса); опрос ставится на паузу при скрытой вкладке (`visibilitychange`) и останавливается при уходе со страницы, logout и снятии `src` у `<img>`.
- Fallback: сбой/отсутствие LLM → детерминированный подсчёт/состояния или честное сообщение об ошибке. Выдуманных данных нет.
- **История проверок (нейтрально, без утверждения причины):** ранее наблюдался отказ `describe_camera(outdoor)`; после настройки/пересоздания контейнеров проверено владельцем вживую — `describe_camera` работает для **обеих** камер. Конкретная причина сбоя достоверно не установлена.
- Лимиты: `LLM_MAX_TOOL_ROUNDS=4`, `LLM_MAX_TOKENS=1024`, таймаут LLM 30 с.
- История диалога — в памяти (≈12 реплик, TTL ≈24 ч, ≤200 диалогов), теряется при рестарте (ADR-0007; персистентная история — в планах).
- INFO-логи `httpx`/`httpcore` в telegram-bot/frigate-notifier приглушены (токен в URL Bot API не должен попадать в логи).

## 5. Env-переменные (сервер `/srv/ai-house/app/.env`)

Только имена и безопасные значения; **секреты не приводить нигде**. Полный список с комментариями — в [backend/.env.example](../backend/.env.example).

| Переменная | Фактическое значение (безопасная часть) |
|---|---|
| `WEBCHAT_PASSWORD` | секрет (≥ 12 симв.) |
| `WEBCHAT_SESSION_SECRET` | секрет (≥ 32 симв.) |
| `WEBCHAT_COOKIE_SECURE` | `false` (HTTP в LAN/VPN) |
| `WEBCHAT_SESSION_TTL_SECONDS` | `604800` |
| `FRIGATE_URL` | `http://frigate:5000` |
| `FRIGATE_TIMEOUT_SECONDS` | `3.0` |
| `LLM_API_KEY` | секрет (ключ DeepSeek) |
| `LLM_BASE_URL` | `https://api.deepseek.com` |
| `LLM_MODEL` | `deepseek-flash` |
| `LLM_TIMEOUT_SECONDS` | `30.0` |
| `LLM_MAX_TOOL_ROUNDS` | `4` |
| `LLM_MAX_TOKENS` | `1024` |
| `CLOUD_VISION_CAMERAS` | `living_room,outdoor` (владелец разрешил обе камеры; `describe_camera` проверен вживую для обеих) |
| `HOUSE_TIMEZONE` | `Europe/Moscow` |
| `TELEGRAM_BOT_TOKEN` | секрет |
| `TELEGRAM_ALLOWED_USER_IDS` | числовые id (секретоподобное — не публиковать); они же — получатели уведомлений frigate-notifier |
| `TELEGRAM_PROXY_URL` | `http://10.77.0.1:8888` |
| `TELEGRAM_API_BASE_URL` | `https://api.telegram.org` |
| `TELEGRAM_POLL_TIMEOUT_SECONDS` | `25` |
| `POSTGRES_HOST` | `postgres` |
| `POSTGRES_PORT` | `5432` |
| `POSTGRES_DB` | `ai_house` |
| `POSTGRES_USER` | `ai_house` |
| `POSTGRES_PASSWORD` | секрет (только в `/srv/ai-house/app/.env`) |
| `FRIGATE_NOTIFY_ENABLED` | `true` |
| `FRIGATE_NOTIFY_POLL_SECONDS` | `2.0` |
| `FRIGATE_NOTIFY_CAMERAS` | `living_room,outdoor` |
| `FRIGATE_NOTIFY_LABELS` | 19 лейблов (person, bicycle, car, motorcycle, bus, boat, bird, cat, dog, horse, sheep, cow, bear, elephant, giraffe, zebra, backpack, handbag, suitcase; без `truck`) |
| `FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS` | `180.0` |
| `FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS` | `10.0` (зарезервирована из прежней модели; воркером больше не используется — снимок берётся при доставке фото, при отсутствии — свежий кадр камеры) |
| `FRIGATE_NOTIFY_RETENTION_DAYS` | `30` |
| `FRIGATE_NOTIFY_MAX_ATTEMPTS` | `5` |
| `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` | `60` (длина эпизода уведомлений) |
| `FRIGATE_NOTIFY_VIDEO_MIN_SECONDS` | `5.0` (минимальная длительность эпизода для видео) |
| `FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS` | `12.0` (задержка перед скачиванием клипа) |
| `FRIGATE_NOTIFY_VIDEO_MAX_BYTES` | `52428800` (50 МиБ, предохранитель размера клипа) |

## 6. Как выполняются проверки

Локально, из `backend/` (venv с `pip install -e ".[dev]"`; на момент актуализации venv в репозитории нет — создать при необходимости):

```bash
python -m pytest          # 492 passed, 4 skipped (postgres-интеграционные — только с TEST_POSTGRES_DSN, БД с суффиксом _test)
ruff check .              # линтер (чистый)
ruff format --check .     # форматирование (чисто)
```

Typecheck не настроен.

Серверные проверки (выполнены при обновлении 26.12.2026): healthcheck'и всех сервисов (webchat/frigate/postgres — healthy); миграции 0001–0004 и их идемпотентность; `GET/PATCH /api/states` (401/200/404/422); чат («Ты следишь за домом?» — корректный ответ); отсутствие секретов в логах; Frigate `/api/config` (лейблы, `snapshots.quality`, `record.enabled: true`); fps камер; порт 5432 не слушается снаружи; живая проверка доставки уведомлений по эпизодам (фото + видео, см. раздел 3 и 7). При деплое исправлений по первому ревью 26.12.2026: миграция 0005 применена и идемпотентна, `schema_migrations` 0001–0005, отсутствие строк `frigate_event_episodes` с `ended_at IS NULL`, CHECK `end_reason` включает `false_positive`, все 6 сервисов up, webchat healthy, `/api/health` 200, `watch_home=false`, логи notifier без ошибок. При деплое исправлений второго ревью 26.12.2026 (M1/M2, m1–m5): бэкап `pre-episode-final/`, новых миграций нет (0001–0005), образ пересобран, сервисы webchat/telegram-bot/frigate-notifier пересозданы и работают, webchat healthy, `/api/health` 200, `watch_home=false`, `frigate_event_episodes` без открытых строк (ended_at IS NULL), логи notifier без ошибок. При деплое вкладки «Камеры» 27.12.2026: бэкап `pre-cameras-20261227-163113/`, новых миграций нет (0001–0005), образы webchat/telegram-bot/frigate-notifier пересобраны, сервисы пересозданы, все 6 сервисов up, webchat healthy, `/api/health` 200, в HTML есть вкладка «Камеры», `/api/cameras` без cookie — 401, из контейнера webchat Frigate `/api/stats` — 200 (камеры `living_room`, `outdoor`), `watch_home` не менялся, логи без ошибок/трейсбеков. Дальнейшие серверские проверки — только владелец через SSH или по согласованной инструкции.

## 7. Известные проблемы и непроверенное

- **RAM/диск сервера расходятся с прежней документацией**: фактически 7,7 GiB RAM (+ swap 7,9 GiB) и 1,9 ТБ диска против заявленных 16 ГБ/512 ГБ. Причина не выяснена — см. раздел 2 и `docs/hardware.md`.
- **Исправления по независимым ревью эпизодов/видео (26.12.2026, два раунда: B1/C2/M3–M5, m7–m10 и M1/M2, m1–m5) задеплоены, живая доставка при них не проверялась**: владелец не включал `watch_home` после деплоев (значение `false` — не менять). Проверены миграции (0005, идемпотентность), схема, здоровье сервисов и логи; поведение доставки (stale по end_time, атомарное прекращение эпизодов, добор событий по id, приоритет фото, лимит видео, догоняющие эпизоды) покрыто 492 юнит-тестами с фейками, но не живыми событиями. `get_event`/формат ответа `GET /api/events/{id}` сверен с исходниками Frigate 0.18 (DeepWiki) и живым API на сервере.
- **Доставка Telegram-уведомлений проверена вживую 26.12.2026** (реальное событие person → снимок → sendPhoto; delivery `sent` с первой попытки, ~2 с, 1 получатель). При проверке найден баг миграции 0002: у `frigate_notification_deliveries.status` не было DEFAULT 'pending', а воркер вставляет доставки как `(event_id, chat_id)` — первый receipt `queued` падал (NotNullViolation). Закрыто хотфиксом на сервере + миграцией 0003 в репо; после деплоя 26.12.2026 0003 применена штатным мигратором и зафиксирована в `schema_migrations`.
- **Активные (in_progress) события — реальная проверка вживую 26.12.2026**: до правки длинный незакрытый трек `1798248272.128912-14kdfh` (living_room, person, шёл с 01:24:32 UTC) не уведомлялся — его start_time был старше курсора, выборка `after` его не видела, а завершённых событий Frigate не создавал. После деплоя (~02:06 UTC) воркер взял событие из выборки `in_progress=1` в первом же цикле: receipt `queued`, delivery `sent` с первой попытки (~1 с), курсор не откатился, дублей в последующих циклах нет.
- **Доставка в Telegram — at-least-once**: при потере ответа Bot API возможна повторная отправка (дубликат уведомления) — осознанный компромисс.
- **Снимки событий — из detect-потока** (низкое разрешение sub-потоков камер): качество уведомлений ограничено; `snapshots.quality: 90` не делает кадр детальнее. Живой detect-поток living_room — ~640×368 (размер в конфиге явно не задан).
- **Motion masks/zones не настроены** (небо, дорога и т.п.) — требуют реальных кадров; возможны ложные срабатывания фильтров, пороги `objects.filters` стартовые.
- **`truck` убран из лейблов** — модель OpenVINO `ssdlite_mobilenet_v2` его не поддерживает (было WARNING во Frigate).
- **Модель эпизодов уведомлений задеплоена и проверена вживую 26.12.2026** (владелец ходил перед камерой при `watch_home=true`): короткое событие person (~18 с) → фото sent + видео sent через ~35 с после конца события; длинное событие (>2 мин) → 3 эпизода по 60 с: 3 фото sent, видео эпизодов 0 и 1 sent, эпизод 2 закрыт watch_disabled (владелец выключил слежение после проверки); короткое dog (~1,3 с) → только фото. Итого 5 photo sent, 3 video sent, 0 pending/failed. Владелец подтвердил получение уведомлений. После проверки владелец выключил `watch_home` (12:27:59 MSK). Запись видео: сегменты вокруг событий, retention 10 дней; объём незначителен (~6,6 МБ за день движения) — следить за порогами диска (`docs/data-retention.md`).
- **Воспроизведение HEVC-видео в клиентах Telegram отдельно не проверялось** — владелец сообщил, что «все ок»; при жалобах на воспроизведение — вопрос кодека/клиентов, не доставки.
- **Уведомления отправляются сразу при появлении события** (фото — в начале каждого эпизода, не ждут завершения трека) — возможны промежуточные кадры/повторные события по одному объекту.
- **ffprobe-потоки**: наблюдались HEVC 2304×2592 12 fps и HEVC 640×368 20 fps. 640×368 соответствует живому detect-потоку living_room (sub-поток); какому потоку соответствует 2304×2592 (вероятно, основной поток одной из камер) — **не уточнено**; при необходимости ограничить `detect.width/height`.
- **MQTT-пароль пользователя `frigate` требует смены**: при деплой-скрипте 26.12.2026 пароль попал в вывод агентской сессии (не в репозиторий и не в логи). Смена не проводена. Задача: сменить пароль согласованно в `/srv/ai-house/app/mosquitto/config/passwd` (ACL не меняется) и в `mqtt.password` конфига Frigate `/srv/ai-house/app/frigate/config/config.yml` (значение пароля в документацию не включать).
- **Приватные ключи WireGuard home/phone на VPS**: удаление после настройки рекомендовано, факт очистки **не подтверждён**.
- Модели камер неизвестны; Zigbee-координатор и устройства не куплены/не подключены; голосовых устройств нет.
- Нагрузочные тесты (RAM при Frigate + LLM и т.п.) не проводились.
- **Регулярные бэкапы не настроены** (есть только разовые snapshot'ы для отката, раздел 3).

## 8. Чего нет (не предполагать существующим)

Home Assistant, Zigbee2MQTT, локальная LLM, голосовой стек (Whisper/Piper/Wyoming), React-фронтенд, полный Tool Registry (риски/права/аудит в БД), Workflow Engine, go2rtc, персистентная история диалогов, регулярные бэкапы.

(PostgreSQL и уведомления по событиям Frigate — **есть**, см. разделы 3–4.)

## 9. Очередь следующих шагов (предлагаемая)

1. **Регулярные бэкапы** — включая дампы PostgreSQL (`app_states`, таблицы уведомлений, впоследствии история/аудит) и проверку восстановления (непроверенный бэкап = отсутствующий). Сейчас есть только разовые snapshot'ы для отката.
2. **Сменить MQTT-пароль пользователя `frigate`** (утёк в вывод агентской сессии при деплой-скрипте 26.12.2026; детали — раздел 7) — согласованно в `passwd` Mosquitto и `mqtt.password` конфига Frigate.
3. Выяснить расхождение RAM/диска с заявленной конфигурацией (7,7 GiB / 1,9 ТБ против 16 ГБ / 512 ГБ).
4. Подстроить `objects.filters` по реальным кадрам; настроить motion masks/zones (небо, дорога) для снижения ложных срабатываний.
5. ~~Инициализация git~~ — **выполнена 26.12.2026**: репозиторий на GitHub `anagamin/ai-home` (ветка `main`, remote `origin`), изменения коммитятся и пушатся.
6. Локальная LLM fallback (llama.cpp, компактная модель) — с учётом фактических ~7,7 GiB RAM обязательны тесты.
7. Home Assistant + Zigbee2MQTT + координатор и инструменты HA.
8. Персистентная история диалогов, голос (Whisper/Piper), React Web UI, Workflow Engine.

## 10. Правила для новой сессии

1. Сначала прочитать корневой `AGENTS.md`, затем этот документ, затем профильные `docs/`.
2. **Серверные изменения — только владелец**, по инструкции от агента или через SSH руками владельца. Агент не деплоит, не перезапускает prod-сервисы, не правит серверные конфиги без явного подтверждения.
3. Секреты — только в `/srv/ai-house/app/.env` на сервере. Не коммитить, не логировать, не вставлять в документацию и ответы.
4. Не выдумывать факты о состоянии системы; сверять с этим документом и кодом; спорное помечать «не проверено/уточнить».
5. После любых изменений, влияющих на состояние системы, — обновить `docs/current-state.md` и релевантные docs (это обязанность сессии, сделавшей изменение).
6. Код менять в `backend/` (тесты `pytest` + `ruff` обязательны); серверные конфиги — через процедуру из `docs/deployment.md`.

## 11. Шаблон стартового промпта для новой сессии OpenCode

```text
Работаем в D:\work\AI_House (репозиторий проекта AI House, GitHub `anagamin/ai-home`,
ветка `main`). Сначала прочитай: AGENTS.md, docs/current-state.md (главный
handoff-документ, дата актуализации указана в нём), затем профильные docs/
по задаче.

Задача: <что нужно сделать>.

Правила: сервер (192.168.1.89, /srv/ai-house/app) и VPS (185.92.74.135) — только
через меня и только по явному подтверждению; секреты не коммитить и не логировать;
факты сверять с docs/current-state.md, не выдумывать; после изменений обновить
docs/current-state.md; в backend/ после изменений запускать pytest и ruff;
готовые изменения коммитить и пушить в origin main.
```
