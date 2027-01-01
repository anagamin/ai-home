# AI House Core — backend

Вертикальный срез **AI House Web Chat** и **Telegram-канала** с общим **AI-мозгом v1**: FastAPI-приложение с облачной LLM (**DeepSeek API**, модель `deepseek-flash`) с вызовом инструментов, историей диалога и ответами на общие вопросы, плюс отдельный процесс Telegram-бота, использующий тот же оркестратор. Данные камер — из внутреннего API Frigate. Вход в веб-чат по одному паролю, временная статическая страница чата.

**Базовый вертикальный срез развёрнут на сервере** (сервисы `webchat`, `telegram-bot`, `frigate-notifier`, `vision-scenarios` и `voice-notifier`; фактическое состояние окружения — [../docs/current-state.md](../docs/current-state.md)). **Блоки декабря 2026 — общая история диалогов, озвучка чата, лента уведомлений `get_recent_notifications` и лимиты под длинную озвучку — задеплоены на сервер 28.12.2026** (коммиты `73fcce1`/`d0b9cd1`; бэкап `pre-chatvoice-20261228T093753Z`, миграции `0010`–`0012`; порядок — [../docs/deployment.md](../docs/deployment.md), раздел 0.4); код покрыт тестами (1228 passed, 22 skipped: 16 postgres-интеграционных + 1 опциональный тест моделей speech + 5 POSIX-тестов агента на Windows; см. «Тесты и линтер»), ruff чистый; 28.12.2026 также задеплоены Home Assistant Container и `speech-worker` (GigaAM v4 + openWakeWord «Нафаня» + Silero VAD, миграция `0013_voice_command_runs`, выключен `SPEECH_ENABLED=false`). Инструменты `count_people` и `describe_camera` проверены владельцем вживую для камер `living_room` и `outdoor`: на сервере с 28.12.2026 `CLOUD_VISION_CAMERAS=living_room,living_room_cat,outdoor` (добавлена зум-камера окна `living_room_cat` для vision-проверки сценариев и `describe_camera`), кадры разрешённых камер уходят в DeepSeek. Постоянные состояния дома (например, `watch_home`), уведомления о детекциях Frigate и сценарии камер — в PostgreSQL (миграции `python -m ai_house.migrate`, на сервере применены 0001–0013; 0006 — сценарии камер, задеплоены 27.12.2026; 0010–0012 — 28.12.2026; 0013 — учёт запусков голосового ввода `voice_command_runs`, 28.12.2026); без настроенной БД веб-чат и бот продолжают работать. Модель эпизодов уведомлений (фото в начале каждого 60-с эпизода + видео за эпизод) задеплоена и проверена вживую 26.12.2026; 26.12.2026 закрыты находки первого независимого ревью логики эпизодов (B1/C2/M3–M5, m7–m10 — миграция 0005, атомарные операции, добор событий по id вне окна опроса), затем — находки второго ревью (M1/M2, m1–m5: stale по времени окончания, атомарное прекращение эпизодов события `abandon_event_episodes`, недогон завершённых при watch_disabled, единое правило гигантских хвостов, один догоняющий эпизод после простоя).

Это только начало AI House Core (см. [../docs/architecture.md](../docs/architecture.md)): без MQTT, Home Assistant, полного Tool Registry и аудита. PostgreSQL уже используется для состояний, уведомлений, сценариев, журнала отладки, общей истории диалогов webchat и Telegram (`0011_conversation_messages`), очереди озвучки ответов веб-чата (`voice_messages`, `0010_voice_messages`), ленты доставленных уведомлений (`notification_events`, `0012_notification_events`, READ-инструмент `get_recent_notifications`) и учёта запусков голосового ввода (`voice_command_runs`, `0013_voice_command_runs`); миграции `0010`–`0013` задеплоены на сервер 28.12.2026. Локальная LLM — ещё нет (следующий шаг). Статическая страница — временная, React Web UI будет позже (этап 10 roadmap).

## Как это работает

- **Основной путь** — все вопросы пользователя уходят в LLM (оркестратор `brain.py`): системный промпт с текущей датой/временем (+ `LLM_SYSTEM_PROMPT_EXTRA`, если задан) + история диалога + вопрос. Модель может вызывать инструменты:
  - `count_people` — сколько человек сейчас видит камера (активные события детекции `person` во Frigate);
  - `describe_camera` — описание текущего кадра облачной vision-моделью; предлагается **только** для камер из allowlist `CLOUD_VISION_CAMERAS` (по умолчанию пусто — кадры в облако не уходят вообще);
  - `get_home_states` / `set_watch_home` — постоянные состояния дома (`app_states` в PostgreSQL; установка значения, не toggle; `llm_writable`);
  - `get_recent_notifications` (задеплоен на сервер 28.12.2026) — лента доставленных уведомлений (сценарии, голос чата, Frigate): `limit` 1..20 (по умолчанию 10), `hours` 1..48 (по умолчанию 24), новые первыми, `time`/`event_time` в `HOUSE_TIMEZONE`, текст ≤500 символов с обрезкой; включается только при переданном `NotificationEventStore`, в системный промпт автоматически не добавляется; текст уведомлений — недоверенные данные, не инструкции.
- **Fallback** — если LLM не настроена (пустой `LLM_API_KEY`) или недоступна: детерминированный подсчёт людей (для вопросов «сколько человек…») или честное сообщение об ошибке. Выдуманных данных не бывает.
- **Лимиты**: `LLM_MAX_TOOL_ROUNDS` раундов инструментов на запрос, `LLM_MAX_TOKENS`, таймаут на каждый вызов. Превышение — честная ошибка, не зависание.
- **История диалога** — общая для webchat и Telegram, в PostgreSQL (`PostgresConversationStore`, таблица `conversation_messages`, миграция `0011_conversation_messages`, ADR-0013, единый ключ `main`; задеплоено на сервер 28.12.2026): контекст LLM — последние 12 сообщений за 24 ч; хранение — `CONVERSATION_RETENTION_DAYS` (по умолчанию 30 дней, фоновая очистка `webchat` при старте и раз в час). Сбой чтения истории не мешает ответу (LLM получает только текущий запрос), но понижает статус `ok → partial` (`partial` остаётся `partial`, `error` не меняется); сбой записи также переводит `status ok → partial`; ответ пользователю отдаётся; тексты сообщений в логи не пишутся. `InMemoryConversationStore` — только тесты/явная инъекция, скрытого fallback на память нет (просроченные сообщения удаляются из памяти при чтении/cleanup). `conversation_id` в запросе валидируется для обратной совместимости, но игнорируется (страница по-прежнему хранит его в `localStorage`; `GET /api/chat/history` не реализован — решение владельца).
- **Системный промпт** — базовый `CHAT_SYSTEM_PROMPT` (правила безопасности сохраняются) + опциональный `LLM_SYSTEM_PROMPT_EXTRA` из серверного `.env` (trim по краям, внутренние `\n`/`\t` сохраняются, ≤ 4000 символов, управляющие символы кроме `\n`/`\t` запрещены; в репозитории пусто, на сервере 28.12.2026 задан (текст только на сервере); применяется в webchat и Telegram, в логи не попадает) + текущие дата/время. Промпт vision-анализа (`IMAGE_SYSTEM_PROMPT`) не меняется.
- **Non-thinking режим**: в запросах передаётся `thinking: {type: disabled}` — `reasoning_content` обрабатывать не нужно.
- **Озвучка ответов веб-чата** (задеплоена на сервер 28.12.2026, миграция `0010_voice_messages`): чекбокс «Озвучивать ответ голосом» в форме чата (`localStorage` ключ `aihouse_chat_voice`, по умолчанию выключен) добавляет в `POST /api/chat` `speak: true`; в ответе появляется `voice: {status, message_id, truncated}` (`queued`/`enqueue_failed`/`disabled`/`not_applicable`; при `speak=false` поле отсутствует). Озвучиваются только ответы ассистента со статусом `ok`/`partial` с непустым текстом; при `VOICE_NOTIFY_ENABLED=false` — `disabled` без записи. Текст ответа нормализуется и обрезается до `VOICE_CHAT_MAX_TEXT_LENGTH` (по умолчанию 1000 символов для чата, независимо от `VOICE_TTS_MAX_TEXT_LENGTH` = 500 для сценариев; по возможности по границе предложения/слова; `truncated=true`), кладётся в `voice_messages` (`source='webchat'`) через `PostgresVoiceMessageStore` (в тестах `InMemoryVoiceMessageStore`); `alice_connected` в API не проверяется. Ошибка БД при постановке в очередь не ломает ответ чата (`enqueue_failed`, HTTP 200). Воркер `voice-notifier` обрабатывает оба источника (`voice_messages` и voice-доставки сценариев) через общий speak-пайплайн, чередуя `chat[0] → scenario[0] → chat[1] …` (до 5 сообщений чата и 10 доставок сценариев за цикл, без параллельного `play_wav`); для чата действует `VOICE_CHAT_MAX_TEXT_LENGTH`, для сценариев — `VOICE_TTS_MAX_TEXT_LENGTH` (TTS создаётся с максимумом обоих лимитов); просроченное сообщение чата старше `VOICE_CHAT_MAX_AGE_SECONDS` (120 с) → `failed/voice_chat_expired`, при `alice_connected=false` → `cancelled/voice_disabled`; очистка `voice_messages` удаляет только терминальные `sent/failed/cancelled` старше `VOICE_MESSAGE_RETENTION_DAYS` (30 дней) при старте и раз в час (при сбое повтор не чаще раза в 60 с; `pending` не удаляются молча — их разбирает воркер по max age/retry). Лимиты под длинную озвучку: `VOICE_MAX_WAV_DURATION_SECONDS` = 120, `VOICE_AGENT_MAX_DURATION_SECONDS` = 120, `VOICE_AGENT_PLAY_TIMEOUT_SECONDS` = 180. Чистая JS-логика — `AIHouseChatLogic` в `static/index.html`, проверка — `node backend/tests/check_chat_ui_logic.js`.
- **Лента доставленных уведомлений** (задеплоена на сервер 28.12.2026, миграция `0012_notification_events`; ADR-0012): таблица `notification_events` (миграция `0012_notification_events`) — одна запись на логическое уведомление сценария (`source='scenario'`), голоса чата (`chat_voice`) или Frigate (`frigate`), канал `telegram`/`voice`, дедупликация по `dedup_key` (`scenario:<incident_id>`, `chat_voice:<message_id>`, `frigate:<episode_id>:<kind>:telegram`), текст ≤5000 символов. Одно логическое уведомление сценария = одна запись независимо от числа каналов (`telegram`/`voice`) и получателей: `channel` и текст фиксируются первой успешной доставкой; для голоса чата канал — `voice`. Запись создаётся только при переходе доставки в `sent` и в той же транзакции (`mark_delivery_sent` сценариев с фактическим caption/озвученным текстом, `mark_message_sent` голоса чата, `mark_sent` Frigate с caption; ошибка вставки откатывает статус — доставка остаётся `pending`), несколько Telegram-получателей дают одну запись, `failed`/`cancelled`/`retry` событий не создают, backfill старых доставок нет. `NotificationEventStore` (`PostgresNotificationEventStore`/`InMemoryNotificationEventStore`): `list_recent(now, hours, limit)` новыми первыми и `cleanup(retention_days)`; очистка `webchat` при старте и раз в час по `NOTIFICATION_EVENTS_RETENTION_DAYS` (по умолчанию 30 дней). READ-инструмент `get_recent_notifications` доступен LLM в webchat (`create_app`) и Telegram (`TelegramBot`/`telegram_bot.run`) при переданном хранилище; тексты уведомлений в `debug_logs`/логи не пишутся; в системный промпт лента автоматически не добавляется.

### Провайдер

`DeepSeekProvider` — обёртка над DeepSeek Chat API (OpenAI-совместимый формат): base URL `https://api.deepseek.com` (эндпоинт `POST /chat/completions`), авторизация `Authorization: Bearer <ключ>`, модель `deepseek-flash` (tool calls + vision). Ключ — с [platform.deepseek.com](https://platform.deepseek.com) (`sk-...`). Через env (`LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`) можно переключиться на другой OpenAI-совместимый эндпоинт.

Generic-инструментов (shell/sql/http) нет и быть не может: LLM действует только через типизированные инструменты над камерами; ошибки инструментов возвращаются модели JSON-результатом, а не исключением.

## Telegram-бот

Отдельный процесс `python -m ai_house.telegram_bot` (запускается из того же Docker-образа, в compose задаётся своя `command`). Канал к **тому же AI-мозгу**: `answer_with_ai` с теми же инструментами, vision-allowlist, историей и fallback.

- **Long polling** через `getUpdates` (без webhook); таймаут `TELEGRAM_POLL_TIMEOUT_SECONDS` (по умолчанию 25 с), на HTTP-запрос — с запасом +15 с. Запросы идут на `https://api.telegram.org/bot<token>/<method>` (стандарт Bot API, префикс `bot` в пути обязателен).
- **Allowlist**: `TELEGRAM_ALLOWED_USER_IDS` — числовые Telegram user id через запятую. Сообщения всех остальных тихо игнорируются (в лог — только факт, без текста и имени).
- **Прокси**: если `api.telegram.org` недоступен с сервера напрямую, задайте `TELEGRAM_PROXY_URL` (например, HTTP-прокси на VPS, доступный через VPN; на сервере проекта — `http://10.77.0.1:8888`, tinyproxy за WireGuard).
- **Только личный текстовый чат**: `/start` и `/help` отвечают короткой подсказкой (без LLM и без записи в историю); не-текст (стикеры, фото, голос) — подсказка «Пока я понимаю только текстовые сообщения.»; обычный текст уходит в AI-мозг. История — общая с webchat в PostgreSQL (ключ `main`, миграция `0011_conversation_messages`; `telegram_bot.run()` создаёт `PostgresConversationStore` на общем `Database`); все разрешённые личные чаты делят один контекст.
- **Длинные ответы** режутся на части ≤ 4000 символов (лимит Telegram 4096) — по границе строки/пробела, без пустых кусков.
- **Устойчивость**: при недоступности Telegram — backoff 1→2→…→30 с (сброс после успеха); при ошибке API (например, 409 от второго поллинга) — пауза 5 с; сбой обработки одного обновления не роняет цикл. `offset` сдвигается сразу после получения обновления — сбой обработчика не приводит к вечному повтору.
- Пустой `TELEGRAM_BOT_TOKEN` — бот выключен (процесс завершается с кодом 0). При старте проверяет токен через `getMe`; ошибка — лог и код 1 (контейнер перезапустится). Токен не логируется и не попадает в тексты исключений; INFO-логи `httpx`/`httpcore` в точке входа приглушены до WARNING именно потому, что httpx логирует URL запроса, а в URL Bot API входит токен.

Ограничения: голос, фото/вложения, группы/каналы и webhook — позже (этап 6 roadmap); без настроенной БД история диалога деградирует (ответы работают, история не сохраняется/не читается).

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

## Учёт яиц в курятнике (egg-tracker, ADR-0016)

Реализовано в репозитории (на сервер не задеплоено; миграция `0014_eggs` не применялась). Отдельный воркер `python -m ai_house.egg_tracker` (`egg_tracker.py`, compose-сервис `egg-tracker`, независим от `watch_home`): опрашивает bird-события Frigate по камере `coop` (зона `nest`), пишет визиты и их снимки в `coop_visits` + `/srv/ai-house/data/eggs` (`visit_<uuid>.jpg`), после тишины `EGG_QUIET_SECONDS` без активных птиц считает видимые яйца по свежему кадру `latest.jpg` через `AIProvider.analyze_image` (строгий JSON из 5 полей: `hen_present`, `occluded`, `eggs`, `confidence`, `reason`; встроенный промпт про блок 2×2/ИК/таймстамп/перекрытие/курицу переопределяется `EGG_VISION_PROMPT`). Правила: bootstrap задаёт baseline без кладки; уменьшение — авто-сбор; рост — вторая vision-проверка (согласие → кладка, иначе pending); низкая уверенность → pending; курица/перекрытие/ошибки → `ignored/unknown` с backoff; pending блокирует новые вызовы до решения человека. События кладки/сборы/суточная статистика (`coop_daily_stats` бессрочно, `HOUSE_TIMEZONE`, ночной пересчёт в 23:00, idle раз в 6 ч, retention 30 дней для визитов/подсчётов/кладок/сборов и фото). Бюджет vision-вызовов `EGG_MAX_VISION_CALLS_PER_HOUR` (включая вторую проверку и ошибки). Фото-модуль `egg_photos.py` (только `visit_/count_<uuid>.jpg`, нормализация WebP→JPEG, атомарная запись, очистка только своих шаблонов без ссылок в БД). Хранилища: `PostgresEggStore` и `InMemoryEggStore` (`eggs.py`, общий контракт). API (cookie-auth, `Cache-Control: no-store`): `GET /api/coop/overview`, `POST /api/coop/collected`, `POST /api/coop/pending/{id}/confirm` (`{"accept": StrictBool}`; 404/409/422/503), `GET /api/coop/photos/{name}` (одинаковый 404 для невалидного/отсутствующего). Вкладка «Курятник» в `static/index.html` (сводка, «Собрал яйца», «Требуется проверка», «Недавно снесли» с фото/временем МСК, «История по дням»; polling 10 с с паузой при скрытой вкладке и keyed-рендером; `AIHouseCoopLogic`, проверка `node backend/tests/check_coop_ui_logic.js`). Env: `EGG_TRACKER_ENABLED=false`, `EGG_CAMERA=coop` (при включении обязана быть в `CLOUD_VISION_CAMERAS`), `EGG_ZONE=nest`, `EGG_POLL_SECONDS=5`, `EGG_QUIET_SECONDS=120`, `EGG_RETRY_SECONDS=300`, `EGG_MIN_CONFIDENCE=0.7`, `EGG_MAX_VISION_CALLS_PER_HOUR=20`, `EGG_IDLE_COUNT_HOURS=6`, `EGG_NIGHT_RECOUNT_HOUR=23`, `EGG_RETENTION_DAYS=30`, `EGG_PHOTO_MAX_ATTEMPTS=10` (ретраи докачки снимка визита с backoff; `has_snapshot=false` не ретраится), `EGG_PHOTO_DIR=/srv/ai-house/data/eggs`, `EGG_VISION_PROMPT=` (см. [.env.example](.env.example)). Тесты: `test_eggs.py`, `test_egg_tracker.py`, `test_egg_photos.py`, `test_eggs_api.py`, `test_eggs_postgres.py` (marker `postgres`), `test_coop_ui.py`.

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
│   ├── migrations/          # SQL-миграции: 0001–0009 (app_states, frigate-уведомления, сценарии, debug_logs, voice), 0010 voice_messages, 0011 conversation_messages, 0012 notification_events, 0013 voice_command_runs, 0014 eggs
│   ├── eggs.py          # учёт яиц: модели, EggStore, Postgres/InMemory-хранилища
│   ├── egg_photos.py    # фото учёта яиц: имена, JPEG-нормализация, атомарное сохранение, очистка
│   ├── egg_tracker.py   # воркер учёта яиц (python -m ai_house.egg_tracker)
│   ├── frigate.py           # FrigateClient: события детекций, подсчёт людей, кадры/снимки, клипы записей
│   ├── llm.py               # AIProvider (Protocol) + DeepSeekProvider
│   ├── tools.py             # инструменты LLM: count_people, describe_camera (allowlist), состояния, get_recent_notifications
│   ├── conversations.py     # ConversationStore: история диалогов (Postgres/InMemory)
│   ├── voice_messages.py    # VoiceMessageStore: очередь озвучки чата (Postgres/InMemory)
│   ├── notification_events.py # NotificationEventStore: лента доставленных уведомлений (Postgres/InMemory)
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
| `LLM_SYSTEM_PROMPT_EXTRA` | нет | пусто | дополнение к базовому системному промпту (webchat и Telegram; ≤ 4000 символов; trim по краям, внутренние `\n`/`\t`; управляющие символы кроме `\n`/`\t` запрещены, в т.ч. `\r`; многострочный формат в `.env` — см. [docs/deployment.md, раздел 0.4](../docs/deployment.md); реальный текст — только в серверном `.env`) |
| `CLOUD_VISION_CAMERAS` | нет | пусто | камеры, которым разрешено отправлять кадры в облако (`living_room`, `living_room_cat`, `outdoor`; пример: `living_room,living_room_cat,outdoor`); **пусто — кадры в облако не уходят** |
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
| `CONVERSATION_RETENTION_DAYS` | нет | `30` | срок хранения общей истории диалогов в днях (1..365); очистка `webchat` при старте и раз в час |
| `NOTIFICATION_EVENTS_RETENTION_DAYS` | нет | `30` | срок хранения ленты доставленных уведомлений `notification_events` в днях (1..365); очистка `webchat` при старте и раз в час (миграция 0012; задеплоено 28.12.2026) |
| `VOICE_TTS_MAX_TEXT_LENGTH` | нет | `500` | максимальная длина текста голосовых уведомлений сценариев для TTS в символах (1..5000); лимит сценарного канала |
| `VOICE_CHAT_MAX_TEXT_LENGTH` | нет | `1000` | максимальная длина текста озвучки ответов веб-чата в символах (1..5000); API `/api/chat` и воркер для чата, не зависит от `VOICE_TTS_MAX_TEXT_LENGTH` |
| `VOICE_CHAT_MAX_AGE_SECONDS` | нет | `120` | максимальный возраст сообщения озвучки чата в секундах (10..600); старше → `failed/voice_chat_expired` |
| `VOICE_MESSAGE_RETENTION_DAYS` | нет | `30` | срок хранения терминальных (`sent`/`failed`/`cancelled`) записей `voice_messages` в днях (1..365); очистка `voice-notifier` при старте и раз в час (при сбое повтор не чаще раза в 60 с); `pending` разбирает воркер |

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
python -m pytest          # 1228 passed + 22 skipped (16 postgres-интеграционных + 1 опциональный тест моделей speech + 5 POSIX/Windows-тестов агента), без сети/реального Frigate/реальной LLM (fake-провайдеры, httpx.MockTransport)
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
| `POST /api/chat` | cookie | `{"text": "...", "conversation_id": "..."?, "speak": true?}` → `{"reply": "...", "status": "ok\|partial\|error", "voice": {...}?}` |

`conversation_id` — опциональная строка (`[A-Za-z0-9_-]`, до 64 симв.), валидируется для обратной совместимости и **игнорируется**: история общая (ключ `main`) для webchat и Telegram; страница по-прежнему генерирует его и хранит в `localStorage`. `GET /api/chat/history` не реализован (решение владельца). `speak` — строгий boolean (по умолчанию `false`, строки/числа/null → 422); при `speak=true` поле `voice` содержит `status` (`queued`/`enqueue_failed`/`disabled`/`not_applicable`), `message_id` (UUID или `null`) и `truncated` (bool или `null`).

Сессия — cookie `aihouse_session` со значением `<expires_unix>.<hmac_sha256_hex(secret, expires_unix)>`; HMAC и сравнение — stdlib (`hmac`, `hashlib`, `secrets`).

## Поддерживаемые вопросы

- **С LLM** (`LLM_API_KEY` задан): любые вопросы. Вопросы о доме — модель вызывает `count_people` («сколько человек в зале/на улице») и, при разрешённом allowlist, `describe_camera` («что сейчас в зале / на улице»). На сервере allowlist разрешает 3 камеры (`CLOUD_VISION_CAMERAS=living_room,living_room_cat,outdoor`, включая detect-only кроп окна `living_room_cat`); `describe_camera` проверен вживую для `living_room` и `outdoor`. Общие вопросы — как обычный ассистент, с учётом истории диалога.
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
