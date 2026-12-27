# AI House Core — backend

Вертикальный срез **AI House Web Chat** и **Telegram-канала** с общим **AI-мозгом v1**: FastAPI-приложение с облачной LLM (**DeepSeek API**, модель `deepseek-flash`) с вызовом инструментов, историей диалога и ответами на общие вопросы, плюс отдельный процесс Telegram-бота, использующий тот же оркестратор. Данные камер — из внутреннего API Frigate. Вход в веб-чат по одному паролю, временная статическая страница чата.

Код написан, покрыт тестами (683 passed, 5 skipped; ruff чистый) и **развёрнут на сервере** (сервисы `webchat`, `telegram-bot`, `frigate-notifier` и `vision-scenarios`; фактическое состояние окружения — [../docs/current-state.md](../docs/current-state.md)). Инструменты `count_people` и `describe_camera` проверены владельцем вживую для обеих камер (`living_room`, `outdoor`): на сервере `CLOUD_VISION_CAMERAS=living_room,outdoor`, кадры обеих камер уходят в DeepSeek. Постоянные состояния дома (например, `watch_home`), уведомления о детекциях Frigate и сценарии камер — в PostgreSQL (миграции `python -m ai_house.migrate`, на сервере применены 0001–0006; 0006 — сценарии камер, задеплоены 27.12.2026); без настроенной БД веб-чат и бот продолжают работать. Модель эпизодов уведомлений (фото в начале каждого 60-с эпизода + видео за эпизод) задеплоена и проверена вживую 26.12.2026; 26.12.2026 закрыты находки первого независимого ревью логики эпизодов (B1/C2/M3–M5, m7–m10 — миграция 0005, атомарные операции, добор событий по id вне окна опроса), затем — находки второго ревью (M1/M2, m1–m5: stale по времени окончания, атомарное прекращение эпизодов события `abandon_event_episodes`, недогон завершённых при watch_disabled, единое правило гигантских хвостов, один догоняющий эпизод после простоя).

Это только начало AI House Core (см. [../docs/architecture.md](../docs/architecture.md)): без MQTT, Home Assistant, полного Tool Registry и аудита. PostgreSQL уже используется для состояний и уведомлений (пока без персистентной истории диалогов). Локальная LLM — ещё нет (следующий шаг). Статическая страница — временная, React Web UI будет позже (этап 10 roadmap).

## Как это работает

- **Основной путь** — все вопросы пользователя уходят в LLM (оркестратор `brain.py`): системный промпт с текущей датой/временем + история диалога + вопрос. Модель может вызывать инструменты:
  - `count_people` — сколько человек сейчас видит камера (активные события детекции `person` во Frigate);
  - `describe_camera` — описание текущего кадра облачной vision-моделью; предлагается **только** для камер из allowlist `CLOUD_VISION_CAMERAS` (по умолчанию пусто — кадры в облако не уходят вообще).
- **Fallback** — если LLM не настроена (пустой `LLM_API_KEY`) или недоступна: детерминированный подсчёт людей (для вопросов «сколько человек…») или честное сообщение об ошибке. Выдуманных данных не бывает.
- **Лимиты**: `LLM_MAX_TOOL_ROUNDS` раундов инструментов на запрос, `LLM_MAX_TOKENS`, таймаут на каждый вызов. Превышение — честная ошибка, не зависание.
- **История диалога** — в памяти (`ConversationStore`): последние ~12 сообщений на диалог, TTL ~24 ч, до ~200 диалогов (вытеснение давних). `conversation_id` генерирует страница и хранит в `localStorage`.
- **Non-thinking режим**: в запросах передаётся `thinking: {type: disabled}` — `reasoning_content` обрабатывать не нужно.

### Провайдер

`DeepSeekProvider` — обёртка над DeepSeek Chat API (OpenAI-совместимый формат): base URL `https://api.deepseek.com` (эндпоинт `POST /chat/completions`), авторизация `Authorization: Bearer <ключ>`, модель `deepseek-flash` (tool calls + vision). Ключ — с [platform.deepseek.com](https://platform.deepseek.com) (`sk-...`). Через env (`LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`) можно переключиться на другой OpenAI-совместимый эндпоинт.

Generic-инструментов (shell/sql/http) нет и быть не может: LLM действует только через типизированные инструменты над камерами; ошибки инструментов возвращаются модели JSON-результатом, а не исключением.

## Telegram-бот

Отдельный процесс `python -m ai_house.telegram_bot` (запускается из того же Docker-образа, в compose задаётся своя `command`). Канал к **тому же AI-мозгу**: `answer_with_ai` с теми же инструментами, vision-allowlist, историей и fallback.

- **Long polling** через `getUpdates` (без webhook); таймаут `TELEGRAM_POLL_TIMEOUT_SECONDS` (по умолчанию 25 с), на HTTP-запрос — с запасом +15 с. Запросы идут на `https://api.telegram.org/bot<token>/<method>` (стандарт Bot API, префикс `bot` в пути обязателен).
- **Allowlist**: `TELEGRAM_ALLOWED_USER_IDS` — числовые Telegram user id через запятую. Сообщения всех остальных тихо игнорируются (в лог — только факт, без текста и имени).
- **Прокси**: если `api.telegram.org` недоступен с сервера напрямую, задайте `TELEGRAM_PROXY_URL` (например, HTTP-прокси на VPS, доступный через VPN; на сервере проекта — `http://10.77.0.1:8888`, tinyproxy за WireGuard).
- **Только личный текстовый чат**: `/start` и `/help` отвечают короткой подсказкой (без LLM и без записи в историю); не-текст (стикеры, фото, голос) — подсказка «Пока я понимаю только текстовые сообщения.»; обычный текст уходит в AI-мозг. История — в памяти, ключ `tg_<chat_id>` (у каждого чата своя).
- **Длинные ответы** режутся на части ≤ 4000 символов (лимит Telegram 4096) — по границе строки/пробела, без пустых кусков.
- **Устойчивость**: при недоступности Telegram — backoff 1→2→…→30 с (сброс после успеха); при ошибке API (например, 409 от второго поллинга) — пауза 5 с; сбой обработки одного обновления не роняет цикл. `offset` сдвигается сразу после получения обновления — сбой обработчика не приводит к вечному повтору.
- Пустой `TELEGRAM_BOT_TOKEN` — бот выключен (процесс завершается с кодом 0). При старте проверяет токен через `getMe`; ошибка — лог и код 1 (контейнер перезапустится). Токен не логируется и не попадает в тексты исключений; INFO-логи `httpx`/`httpcore` в точке входа приглушены до WARNING именно потому, что httpx логирует URL запроса, а в URL Bot API входит токен.

Ограничения: голос, фото/вложения, группы/каналы и webhook — позже (этап 6 roadmap); история диалога — в памяти процесса (перезапуск очищает).

## Уведомления о детекциях Frigate

Отдельный процесс `python -m ai_house.frigate_notifier` (тот же Docker-образ, своя `command` в compose). Опрашивает REST `/api/events` Frigate (без MQTT) раз в `FRIGATE_NOTIFY_POLL_SECONDS`: завершённые события после курсора и активные (`in_progress=1`, независимо от возраста — Frigate может держать один длинный незакрытый трек, чей start_time старше курсора). При включённом состоянии `watch_home` длинное событие разбивается на **эпизоды** по `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` (по умолчанию 60 с): **фото уходит сразу в начале каждого эпизода**, а **видео за период эпизода — после его закрытия** (событие завершилось либо эпизод достиг границы).

- **Получатели** — все chat id из `TELEGRAM_ALLOWED_USER_IDS` (тот же allowlist, что у бота; отдельного списка нет).
- **Что отслеживается** — метки из `FRIGATE_NOTIFY_LABELS` (по умолчанию люди, животные, птицы, машины, рюкзак/сумка/чемодан) на камерах из `FRIGATE_NOTIFY_CAMERAS` (`living_room,outdoor`).
- **Фото эпизода** — снимок события (`GET /api/events/{id}/snapshot.jpg?bbox=0&crop=0&quality=90`) для эпизода 0; для следующих эпизодов и при недоступности снимка — свежий кадр камеры (`GET /api/<cam>/latest.jpg`, при 404 — `latest.webp`). Снимок/кадр кэшируются на батч доставки — одна загрузка на всех получателей.
- **Видео эпизода** — клип записи за диапазон `GET /api/<cam>/start/<ts>/end/<ts>/clip.mp4` (запись detect-потока Frigate, `record.enabled: true`, роли `record`+`detect` на одном input). Сегменты записи 10-секундные и сохраняются с задержкой — первая попытка скачивания отложена на `FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS` (12 с); «No recordings found» (HTTP 400) и ошибка/превышение лимита размера клипа — ретраи с backoff, `failed` только после `FRIGATE_NOTIFY_MAX_ATTEMPTS`. Эпизоды короче `FRIGATE_NOTIFY_VIDEO_MIN_SECONDS` (5 с) видео не получают — только фото. Клип больше `FRIGATE_NOTIFY_VIDEO_MAX_BYTES` (50 МиБ) не отправляется: Content-Length проверяется до чтения, при превышении чтение потокового тела прерывается.
- **Дедупликация, эпизоды и курсор** — в PostgreSQL (миграции `0002`/`0004`/`0005`): терминальные receipts (`watch_disabled`/`stale`/`unsupported`/`false_positive`) блокируют повторную обработку события, `queued` — только отметка для аудита; эпизоды уникальны по (`event_id`, `episode_index`), доставки — по (`episode_id`, `kind`, `chat_id`); повторные опросы и рестарт воркера не создают повторных уведомлений. При первом запуске курсор инициализируется текущим временем — исторические события не уведомляются, но активные обрабатываются как текущие. Терминальное решение (false_positive/unsupported/stale, 404 при доборе, остатки после терминального receipt) атомарно прекращает эпизоды события: открытые эпизоды закрываются, pending-доставки **всех** эпизодов (включая закрытые) отменяются.
- **watch_home** — состояние из `app_states` (меняется через чат/бота: «следи за домом» / «перестань следить»). Выключение: открытые эпизоды закрываются (`watch_disabled`), новые события помечаются `watch_disabled`, неотправленные доставки отменяются; событие, завершившееся при выключенном слежении, после включения не догоняется.
- **Доставка с retry** — до `FRIGATE_NOTIFY_MAX_ATTEMPTS` попыток на получателя с экспоненциальной паузой 5→300 с; постоянные ошибки (4xx) — сразу `failed`; HTTP 429 с `retry_after` не расходует попытки. Сбой одного chat_id/эпизода не блокирует остальные. Очистка: receipts и эпизоды старше `FRIGATE_NOTIFY_RETENTION_DAYS` удаляются раз в час (медиа-доставки — каскадно при удалении эпизодов).
- **Честность**: завершённое событие считается устаревшим (`stale`) по времени ЗАВЕРШЕНИЯ: если `end_time` старше `FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS` — уведомлять поздно; неотслеживаемое (без эпизодов) давно начавшееся событие тоже не догоняется. Отслеживаемое событие, которое штатно завершилось (пусть и длилось дольше порога), не помечается `stale` — эпизоды закрываются на фактический `end_time` с хвостовым видео. Активные (in_progress) события правилом stale не помечаются — незакрытый трек актуален, пока идёт (реальный баг 26.12.2026: длинный трек не попадал в выборку `after` — уведомлений не было). Битые элементы ответа Frigate не превращаются в уведомления, недоступность Frigate/БД не двигает курсор и не роняет процесс. Секреты в логи не попадают.
- `FRIGATE_NOTIFY_ENABLED=false`, пустой `TELEGRAM_BOT_TOKEN`/`TELEGRAM_ALLOWED_USER_IDS` — процесс завершается с кодом 0; без настроенного PostgreSQL — код 1 (воркеру нужны watch_home и дедупликация).

## Структура

```
backend/
├── pyproject.toml           # setuptools, src-layout, зависимости, pytest/ruff
├── Dockerfile
├── .dockerignore
├── .env.example
├── src/ai_house/
│   ├── config.py            # Settings: загрузка и валидация env
│   ├── security.py          # сессионные cookie с HMAC-подписью (stdlib)
│   ├── db.py                # ленивый пул asyncpg, DatabaseError, db_operation
│   ├── states.py            # состояния дома (watch_home): реестр + Postgres/InMemory
│   ├── migrate.py           # миграции PostgreSQL (python -m ai_house.migrate)
│   ├── migrations/          # SQL-миграции: 0001 app_states, 0002 frigate_notifications, 0003 delivery_status_default, 0004 notification_episodes, 0005 episode_safety
│   ├── frigate.py           # FrigateClient: события детекций, подсчёт людей, кадры/снимки, клипы записей
│   ├── llm.py               # AIProvider (Protocol) + DeepSeekProvider
│   ├── tools.py             # инструменты LLM: count_people, describe_camera (allowlist)
│   ├── conversations.py     # ConversationStore: история диалогов в памяти
│   ├── brain.py             # оркестратор: LLM + инструменты + fallback
│   ├── intents.py           # детерминированный разбор вопросов (чистые функции)
│   ├── service.py           # answer_chat: детерминированные ответы (fallback)
│   ├── telegram.py          # Telegram-канал: клиент Bot API (sendMessage/sendPhoto/sendVideo), long polling
│   ├── telegram_bot.py      # точка входа Telegram-бота (python -m ai_house.telegram_bot)
│   ├── notifications.py     # хранилище уведомлений Frigate: receipts/эпизоды/медиа-доставки/cursor
│   ├── frigate_notifier.py  # воркер уведомлений (python -m ai_house.frigate_notifier)
│   ├── api.py               # create_app(): маршруты FastAPI
│   ├── main.py              # точка входа uvicorn (app = create_app(Settings.from_env()))
│   └── static/index.html    # временная статическая страница чата (inline CSS/JS)
└── tests/                   # pytest: без сети, реального Frigate и реальной LLM
```

## Env-переменные

| Переменная | Обязательна | По умолчанию | Описание |
|---|---|---|---|
| `WEBCHAT_PASSWORD` | да (≥ 12 симв.) | — | пароль входа в веб-чат |
| `WEBCHAT_SESSION_SECRET` | да (≥ 32 симв.) | — | секрет HMAC-SHA256 для подписи сессионных cookie |
| `WEBCHAT_COOKIE_SECURE` | нет | `false` | `Secure`-флаг cookie; `true` — при HTTPS (туннель/прокси) |
| `WEBCHAT_SESSION_TTL_SECONDS` | нет | `604800` | время жизни сессии (7 дней) |
| `FRIGATE_URL` | нет | `http://frigate:5000` | внутренний API Frigate (порт наружу не публикуется) |
| `FRIGATE_TIMEOUT_SECONDS` | нет | `3.0` | таймаут запросов к Frigate |
| `LLM_API_KEY` | нет | пусто | API-ключ DeepSeek (`sk-...`); **пусто — LLM выключена**, только детерминированный подсчёт |
| `LLM_BASE_URL` | нет | `https://api.deepseek.com` | OpenAI-совместимый эндпоинт (можно переопределить) |
| `LLM_MODEL` | нет | `deepseek-flash` | модель (tools + vision) |
| `LLM_TIMEOUT_SECONDS` | нет | `30.0` | таймаут запросов к LLM |
| `LLM_MAX_TOOL_ROUNDS` | нет | `4` | максимум раундов инструментов на запрос (1..10) |
| `LLM_MAX_TOKENS` | нет | `1024` | лимит `max_tokens` ответа (1..8192) |
| `CLOUD_VISION_CAMERAS` | нет | пусто | камеры, которым разрешено отправлять кадры в облако (пример: `living_room,outdoor`); **пусто — кадры в облако не уходят** |
| `TELEGRAM_BOT_TOKEN` | нет | пусто | токен бота от @BotFather; **пусто — Telegram-бот выключен** |
| `TELEGRAM_ALLOWED_USER_IDS` | с токеном | пусто | числовые Telegram user id через запятую (сообщения остальных игнорируются); пример: `123456789` |
| `TELEGRAM_PROXY_URL` | нет | пусто | HTTP-прокси для доступа к `api.telegram.org` (пример: `http://10.77.0.1:8888` через VPS); пусто — без прокси |
| `TELEGRAM_API_BASE_URL` | нет | `https://api.telegram.org` | base URL Bot API |
| `TELEGRAM_POLL_TIMEOUT_SECONDS` | нет | `25` | таймаут long polling (1..60) |
| `HOUSE_TIMEZONE` | нет | `Europe/Moscow` | часовой пояс дома (IANA) |
| `POSTGRES_HOST` | нет | `postgres` | хост PostgreSQL (состояния, уведомления) |
| `POSTGRES_PORT` | нет | `5432` | порт PostgreSQL |
| `POSTGRES_DB` | нет | `ai_house` | база PostgreSQL |
| `POSTGRES_USER` | нет | `ai_house` | пользователь PostgreSQL |
| `POSTGRES_PASSWORD` | нет | пусто | пароль PostgreSQL; **пусто — БД не настроена** (веб-чат/бот работают, состояния недоступны, воркер уведомлений не стартует). После настройки применить `python -m ai_house.migrate` |
| `POSTGRES_COMMAND_TIMEOUT_SECONDS` | нет | `3.0` | таймаут команд БД |
| `FRIGATE_NOTIFY_ENABLED` | нет | `true` | воркер уведомлений Frigate; `false` — процесс завершается с кодом 0 |
| `FRIGATE_NOTIFY_POLL_SECONDS` | нет | `2.0` | интервал опроса `/api/events` (0.5..60) |
| `FRIGATE_NOTIFY_CAMERAS` | нет | `living_room,outdoor` | камеры, события которых уведомляются |
| `FRIGATE_NOTIFY_LABELS` | нет | 19 меток (см. [.env.example](.env.example)) | метки объектов для уведомлений; пусто — ошибка конфигурации |
| `FRIGATE_NOTIFY_MAX_EVENT_AGE_SECONDS` | нет | `180` | события старше не уведомляются (10..3600) |
| `FRIGATE_NOTIFY_SNAPSHOT_WAIT_SECONDS` | нет | `10` | зарезервирована из прежей модели; в модели эпизодов не используется (снимок берётся при доставке фото, при отсутствии — свежий кадр камеры) |
| `FRIGATE_NOTIFY_RETENTION_DAYS` | нет | `30` | срок хранения записей дедупликации (1..365) |
| `FRIGATE_NOTIFY_MAX_ATTEMPTS` | нет | `5` | максимум попыток доставки одному получателю (1..20) |
| `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` | нет | `60` | длина эпизода уведомлений в секундах (10..3600): длинное событие разбивается на эпизоды — фото в начале каждого, видео за период в конце |
| `FRIGATE_NOTIFY_VIDEO_MIN_SECONDS` | нет | `5.0` | минимальная длительность эпизода (с) для отправки видео (0..600); короче — только фото |
| `FRIGATE_NOTIFY_VIDEO_DELAY_SECONDS` | нет | `12.0` | задержка (с) перед первой попыткой скачать клип записи (сегменты сохраняются с задержкой; 0..120) |
| `FRIGATE_NOTIFY_VIDEO_MAX_BYTES` | нет | `52428800` | предохранитель размера клипа в байтах (1048576..524288000, по умолчанию 50 МиБ) |

При невалидных/отсутствующих обязательных значениях приложение не стартует (понятная ошибка без вывода секретов). Пример значений — в [.env.example](.env.example).

## Локальный запуск

```bash
cd backend
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

export WEBCHAT_PASSWORD="your-password"        # минимум 12 символов
export WEBCHAT_SESSION_SECRET="random-secret"  # минимум 32 символов
export LLM_API_KEY="sk-..."                    # опционально: включает AI-мозг
uvicorn ai_house.main:app --port 8080
```

Без Frigate рядом вопросы о людях вернут честный `error` («камера недоступна или Frigate не отвечает»), а не выдуманный 0. Без `LLM_API_KEY` чат отвечает только на детерминированные вопросы о количестве людей.

## Тесты и линтер

```bash
python -m pytest          # 683 passed + 5 skipped (postgres-интеграционные), без сети/реального Frigate/реальной LLM (fake-провайдеры, httpx.MockTransport)
ruff check .              # линтер
ruff format --check .     # форматирование
```

Тесты не требуют env `WEBCHAT_PASSWORD`/`WEBCHAT_SESSION_SECRET`/`LLM_API_KEY`: настройки и зависимости подставляются явно через `create_app(settings, frigate, ai, conversations)` из [api.py](src/ai_house/api.py). LLM-провайдер в тестах — fake и `httpx.MockTransport`; платных облачных вызовов нет. Интеграционные тесты PostgreSQL (маркер `postgres`) запускаются только при заданном `TEST_POSTGRES_DSN` с базой, имя которой заканчивается на `_test`.

## API

| Метод и путь | Авторизация | Описание |
|---|---|---|
| `GET /` | нет | статическая страница чата |
| `GET /api/health` | нет | `{"status": "ok"}` — для healthcheck |
| `GET /api/me` | cookie | `200 {"authenticated": true}` или `401` |
| `POST /api/login` | нет | `{"password": "..."}` → cookie `aihouse_session` (HttpOnly, SameSite=Lax, HMAC-подпись) или `401` |
| `POST /api/logout` | нет | очищает cookie |
| `POST /api/chat` | cookie | `{"text": "...", "conversation_id": "..."?}` → `{"reply": "...", "status": "ok\|partial\|error"}` |

`conversation_id` — опциональная строка (`[A-Za-z0-9_-]`, до 64 симв.) для истории диалога; страница генерирует её и хранит в `localStorage`.

Сессия — cookie `aihouse_session` со значением `<expires_unix>.<hmac_sha256_hex(secret, expires_unix)>`; HMAC и сравнение — stdlib (`hmac`, `hashlib`, `secrets`).

## Поддерживаемые вопросы

- **С LLM** (`LLM_API_KEY` задан): любые вопросы. Вопросы о доме — модель вызывает `count_people` («сколько человек в зале/на улице») и, при разрешённом allowlist, `describe_camera` («что сейчас в зале / на улице»). На сервере allowlist разрешает обе камеры — `describe_camera` проверен вживую для `living_room` и `outdoor`. Общие вопросы — как обычный ассистент, с учётом истории диалога.
- **Без LLM / при её сбое**: «Сколько человек в зале / на улице / везде?» — детерминированный подсчёт (зал/гостиная → `living_room`; улица/двор/снаружи → `outdoor`); прочее — честная подсказка об ограничении (`status="error"`).
- Ответы: «Сейчас в зале: 1 человек. На улице: 0 человек.»; при частичном сбое — «Данные по улице сейчас недоступны» со статусом `partial`; при полном — `error`. Недоступная камера — это `unknown`, не `0`.

## Docker

`Dockerfile` (образ `python:3.13.13-slim-trixie`, непривилегированный пользователь, порт 8080):

```bash
docker build -t ai-house-webchat .
docker run --rm -p 8080:8080 \
  -e WEBCHAT_PASSWORD=... -e WEBCHAT_SESSION_SECRET=... \
  -e LLM_API_KEY=sk-... \
  ai-house-webchat
```

Для работы с Frigate контейнер должен быть в общей docker-сети (`FRIGATE_URL=http://frigate:5000`).

### Сервис telegram-bot (тот же образ)

Docker-файл менять не нужно: Telegram-бот — тот же пакет backend, запускается другой командой. Пример сервиса для compose-проекта на сервере:

```yaml
services:
  telegram-bot:
    build: ./backend                    # тот же образ, что у webchat
    command: ["python", "-m", "ai_house.telegram_bot"]
    env_file: .env
    depends_on:
      - frigate
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    # порты не публикуются — бот ходит в Telegram сам (long polling)
```

`env_file: .env` общий с webchat: боту нужны те же переменные Frigate/LLM плюс `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS` и (если прямого доступа к `api.telegram.org` нет) `TELEGRAM_PROXY_URL`. Если `TELEGRAM_BOT_TOKEN` пуст — процесс завершится с кодом 0, сервис можно держать в compose постоянно.

### Сервис frigate-notifier (тот же образ)

Аналогично: та же сборка, другая команда; требует настроенного PostgreSQL (`POSTGRES_PASSWORD` + применённые миграции).

```yaml
services:
  frigate-notifier:
    build: ./backend
    command: ["python", "-m", "ai_house.frigate_notifier"]
    env_file: .env
    depends_on:
      - frigate
      - postgres
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

`FRIGATE_NOTIFY_ENABLED=false` — процесс завершится с кодом 0 (сервис можно держать в compose постоянно).
