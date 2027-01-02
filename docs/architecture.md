# Архитектура AI House

> **Статус: целевая архитектура; реализован минимальный вертикальный срез.** Этот документ описывает целевую архитектуру. Фактическое состояние — в `docs/current-state.md`. Ниже — раздел «Текущее состояние реализации» с осознанными отклонениями среза от цели.

## 0. Текущее состояние реализации

Фактические детали (адреса, порты, env, очередь шагов) — [`docs/current-state.md`](current-state.md). Кратко: развёрнуты Mosquitto, Frigate (4 камеры: `living_room`, `living_room_cat`, `outdoor`, `coop`), **PostgreSQL 18.6** (состояния дома + уведомления + сценарии камер + диагностический журнал `debug_logs` + учёт яиц `coop_*`), webchat (FastAPI), telegram-bot, **frigate-notifier** (уведомления о детекциях в Telegram), **vision-scenarios** (сценарии камер: API `/api/scenarios*`, вкладка «Сценарии», ADR-0010; задеплоены на сервер 27.12.2026, дефект формата `data.box` исправлен и передеплоен 27.12.2026, с 28.12.2026 оба сценария владельца переведены на `living_room_cat`, живое срабатывание с котом ещё не проверялось — см. `docs/current-state.md`), **voice-notifier** (голосовые уведомления сценариев и озвучка чата, ADR-0011; задеплоен 28.12.2026), **homeassistant** (Home Assistant Container 2026.12.3, ADR-0014; задеплоен 28.12.2026, онбординг не выполнен), **speech-worker** (локальный голосовой ввод GigaAM v4 + openWakeWord + Silero VAD, ADR-0014; задеплоен 28.12.2026) и **egg-tracker** (учёт яиц в курятнике, ADR-0016; задеплоен 01.01.2027, `EGG_TRACKER_ENABLED=true`, вкладка «Курятник»); 27.12.2026 добавлена **вкладка «Отладка»** (журнал значимых событий/ошибок сервисов `debug_logs`, API `GET /api/debug/logs`, retention 30 дней, миграция 0007). **Голосовой контур сценариев** (ADR-0011) задеплоен на сервер 28.12.2026 (миграции 0008/0009): контейнер `voice-notifier` (Silero TTS v5 `v5_6_ru`, голос `baya`, 48 кГц, 1 поток CPU, модель вне образа), хост-агент `voice_agent` на `house` (systemd --user, Unix-socket HTTP, `bluetoothctl`/`pw-play --target=<sink>`, connect/disconnect, идемпотентность), каналы доставки `camera_scenarios.delivery_channels`/API `actions`, состояние `alice_connected` и развязка `vision-scenarios` от обязательного Telegram; живая проверка переключателя и тестовой фразы выполнена (владелец подтвердил слышимость), реальный сценарий с голосом ещё не проверялся; 28.12.2026 также задеплоены Home Assistant Container (running/healthy, `network_mode: host`, онбординг не выполнен, интеграции/MQTT/устройства не подключены) и `speech-worker` (модели GigaAM v4 + openWakeWord «Нафаня» + Silero VAD скачаны и проверены SHA-256, миграция 0013 применена, синтетический benchmark/негативы пройдены; выключен `SPEECH_ENABLED=false`, реальный микрофон/PipeWire/живой wake word/воспроизведение не проверялись); Zigbee2MQTT, локальная LLM, Whisper/Wyoming, голосовые спутники, React, Workflow Engine — не реализовано.

Осознанные отклонения среза от целевой архитектуры:

1. **Облачная LLM DeepSeek (прямой API) — основной мозг v1**, детерминированный разбор — fallback. В целевой схеме порядок обратный (детерминированные интенты → локальная LLM → облако); локальная LLM отложена (ADR-0003). Fallback работает: сбой LLM → детерминированные ответы (подсчёт, состояния) или честная ошибка.
2. **Telegram-канал ходит в Bot API через HTTP-прокси на VPS** (tinyproxy за WireGuard), т.к. `api.telegram.org` недоступен с домашнего сервера напрямую; внешний доступ к чату/Frigate — через **WireGuard-хаб на VPS** (ADR-0002, ADR-0004).
3. **Статическая страница вместо React Web UI** — временно, живёт в backend (ADR-0005); вкладки «Чат» (с 28.12.2026 чекбокс «Озвучивать ответ голосом» — `voice_messages`, миграция 0010), «Состояния» (переключатели состояний из `app_states`, без оптимистичного UI), «Камеры», «Сценарии» (CRUD-форма сценариев камер, ADR-0010) и «Отладка» (журнал `debug_logs`); задеплоены 27.12.2026.
4. **История диалога — общая для webchat и Telegram, в PostgreSQL** (таблица `conversation_messages`, миграция `0011_conversation_messages`, единый ключ `main`): последние 12 сообщений за 24 часа, хранение `CONVERSATION_RETENTION_DAYS` (по умолчанию 30 дней, очистка фоновой задачей `webchat` при старте и раз в час). Реализовано и задеплоено на сервер 28.12.2026 (ADR-0013, миграция `0011_conversation_messages` применена; 5 сервисов пересобраны; бэкап `pre-chatvoice-20261228T093753Z`), заменяет in-memory историю ADR-0007; `InMemoryConversationStore` — только тесты/явная инъекция, скрытого fallback на память нет. **Деградация:** сбой чтения истории → ответ формируется без истории, статус `ok → partial` (`partial` остаётся `partial`, `error` не меняется); сбой записи → `ok → partial`; ответ пользователю отдаётся, тексты в логи не пишутся. Живая проверка 28.12.2026: «Запомни: тестовый код 47-АБВ» сохраняется после рестарта `webchat` (18 сообщений, окно 24 ч); Telegram использует тот же ключ `main` (живой обмен на подтверждении владельца).
5. **Frigate: снапшоты включены (retention 7 дней, `quality: 90`), запись включена** (`record.enabled: true`, роли `[detect, record]` у `living_room`/`outdoor`, у `living_room_cat` только `[detect]`; пишутся detect-потоки, сегменты только вокруг событий, retention alerts/detections 10 дней; запись нужна видео-уведомлениям за эпизоды, ADR-0009) — снапшоты нужны, чтобы события попадали в БД и внутренний API (без них `/api/events` пуст); внутренний API на порту 5000 наружу не публикуется (ADR-0006). Камеры — 3: `living_room`, `living_room_cat`, `outdoor`. `objects.track` — 19 глобальных лейблов (без `truck` — не поддерживается моделью `ssdlite_mobilenet_v2`); у `living_room` на сервере дополнительно задан per-camera `objects.track` (22 метки, включая `potted plant`, `cell phone`, `mouse`; в Frigate 0.18 заменяет глобальный); стартовые глобальные `objects.filters` (пороги подбираются по реальным кадрам); кратковременные (28.12.2026, отменены в тот же день) per-camera `motion`/`objects.filters` cat/dog на `living_room` заменены отдельной detect-only зум-камерой окна `living_room_cat`: кроп main-потока `living_room` через встроенный go2rtc (crop 810:240:330:180, fps 5, scale 1620×480, h264_vaapi), detect 1620×480 @5fps, track cat/dog, фильтры cat/dog 0.35/0.4/0.0008, motion frame_height 100/threshold 25/contour_area 10/improve_contrast false, зоны `cat_await`/`cat_plant` в координатах кропа, record выключен; motion masks не настроены. На сервере на `living_room` также созданы зоны `cat_await`/`cat_plant` (сценарии с 28.12.2026 на `living_room_cat`); в репозиторном `infra/frigate/config/config.example.yml` синхронизированы main-поток, go2rtc и `living_room_cat` с её зонами в координатах кропа, а зоны и per-camera `objects.track` `living_room` не дублируются (координаты не выдумываются). С 27.12.2026 `living_room` detect/record идёт по main-потоку `subtype=0` (1280×720 HEVC 20 fps; detect 1280×720, было sub ~640×368; кратковременный апскейл до 2560×1440 28.12.2026 отменён), `living_room_cat` — detect 1620×480, `outdoor` — 640×720.
6. **Облачный vision (`describe_camera`) — только для камер из `CLOUD_VISION_CAMERAS`**; по умолчанию пусто (кадры в облако не уходят вообще), владелец разрешил 3 камеры: `CLOUD_VISION_CAMERAS=living_room,living_room_cat,outdoor`; `describe_camera` проверен вживую для `living_room` и `outdoor` (ADR-0008); для vision-проверки сценариев в облако (DeepSeek) уходит полный кадр события (без кропа; с 29.12.2026 задеплоено на сервер, коммиты `b411090`/`c002b1d`), доставка фото в Telegram — кроп по bbox с запасом 25% (fallback — полный снимок).
7. **Tool Registry в полном виде (риски/права/аудит в БД) нет** — есть пять типизированных инструментов: `count_people`, `describe_camera` (READ, над камерами Frigate), `get_home_states` (READ), `set_watch_home` (LOW; **установка значения, не toggle**) — над `app_states` в PostgreSQL — и добавленный и задеплоенный 28.12.2026 `get_recent_notifications` (READ) — лента доставленных уведомлений (`limit` 1..20, `hours` 1..48, новые первыми, текст ≤500 символов с обрезкой, время в `HOUSE_TIMEZONE`, предупреждение о недоверенном тексте; включается только при переданном хранилище, в системный промпт автоматически не добавляется); повторная проверка allowlist при выполнении; generic-доступа нет. Полный Tool Registry с аудитом — запланирован.
8. Backend пока **не использует MQTT** (счётчики Frigate в Mosquitto публикует сам Frigate; webchat/telegram-bot читают REST API Frigate). **Уведомления о детекциях — тоже через REST**: отдельный процесс `frigate-notifier` опрашивает `GET /api/events` Frigate (poll 2 с, без MQTT), при `watch_home=true` отправляет уведомления в Telegram всем user id из `TELEGRAM_ALLOWED_USER_IDS`. Длинное событие разбивается на **эпизоды** по 60 с (`FRIGATE_NOTIFY_EVENT_MAX_SECONDS`): фото — сразу в начале каждого эпизода (снимок события для первого, свежий кадр камеры — для остальных), видео за период эпизода — после его закрытия (клип записи `GET /api/{cam}/start/.../end/.../clip.mp4`, эпизоды ≥ 5 с; запись detect-потока, `record.enabled: true`). Дедупликация, эпизоды и retries — в PostgreSQL (`frigate_event_receipts`, `frigate_event_episodes`, `frigate_media_deliveries`, `frigate_notification_cursor`); доставка at-least-once (ADR-0009). Модель эпизодов задеплоена и проверена вживую 26.12.2026 (фото + видео доставлены, владелец подтвердил).
9. **Fallback и промпт для состояний**: детерминированный разбор «следи за домом»/«перестань следить»/вопроса о слежении работает без LLM и при её сбое; при недоступной БД — честное «состояние неизвестно» (не выдумывается); после записи LLM обязана сообщать фактическое состояние.
10. **Сценарии камер (задеплоены на сервер 27.12.2026, миграция 0006 применена; реальный сценарий/уведомление ещё не проверялись; формат `data.box` исправлен и передеплоен 27.12.2026 — Frigate 0.18.4 отдаёт относительный `[x,y,w,h]`, парсер переводит его в `(x1,y1,x2,y2)`)**: правила/сценарии хранятся в PostgreSQL (`camera_scenarios`, `camera_scenario_incidents`, `camera_scenario_deliveries`), CRUD — `GET/POST /api/scenarios`, `PUT/DELETE /api/scenarios/{id}`, `GET /api/scenarios/options`; зоны берутся из конфигурации Frigate (координаты в приложении не хранятся; зоны `cat_await`/`cat_plant` созданы владельцем на сервере: для `living_room` — не дублируются в `config.example.yml`, для `living_room_cat` (координаты кропа) — синхронизированы в примере; с 28.12.2026 оба сценария владельца переведены на `living_room_cat`); dwell считается по накопленным зонам активного события Frigate и продвигается только по свежим успешным опросам (выход из зоны внутри события не виден — строгое присутствие позже через MQTT); cooldown проверяется атомарно при подтверждении; vision — опциональный шаг после dwell в фоновой задаче (с 29.12.2026 задеплоено на сервер, коммиты `b411090`/`c002b1d`: в DeepSeek уходит полный кадр события без кропа, bbox не обязателен; только камеры из `CLOUD_VISION_CAMERAS`, общий почасовой бюджет, порог уверенности, строгий JSON-ответ, таймаут снимка); кроп по bbox Frigate 0.18.4 `[x,y,w,h]` → внутренний нормализованный `(x1,y1,x2,y2)` → пиксели по размерам JPEG, запас 25% готовится для доставки фото (fallback — полный снимок/свежий кадр); отдельный воркер `vision-scenarios` (`python -m ai_house.vision_scenarios`), независимый от `watch_home` и `frigate-notifier`. Каналы доставки — `telegram` (по умолчанию) и `voice` (ADR-0011; `camera_scenarios.delivery_channels`, API `actions`; старые сценарии после миграции 0008 — `{telegram}`); `vision-scenarios` развязан от обязательного Telegram (без токена/allowlist работает доставка voice-only сценариев, telegram-доставки — `failed/telegram_not_configured` или пропуск с записью в debug_log) (ADR-0010, ADR-0011).
11. **Журнал отладки (вкладка «Отладка», задеплоен 27.12.2026, миграция 0007)**: значимые события/ошибки сервисов (`webchat`, `vision-scenarios`, `frigate-notifier`, `telegram-bot`) пишутся в PostgreSQL-таблицу `debug_logs` (`level info/warning/error`, `source`, `message` ≤1000, `details jsonb` ≤16 КиБ с allowlist полей и маркером `truncated`). Запись — через fail-safe `DebugLogger` (таймаут ~0.5 с, ошибки не ломают основной цикл, дедупликация по `(source, dedup_key)` с TTL и LRU, `suppressed_count`; ключ дедупликации фиксируется только после успешной записи — сбой первой записи не подавляет повторы, накопленные suppressed пишутся со следующей успешной записью после TTL, при LRU-вытеснении сбрасываются; `PostgresDebugLogStore` нормализует naive `created_at`/`now` в UTC). Логируются также временные ошибки long polling Telegram (первая ошибка/смена типа или кода, `warning` с `error_type`/`error_code` без `str(exc)`) и восстановление (`info`), ошибки загрузки конфигурации Frigate в API сценариев (`endpoint`/`error_type`); dedup-ключи стадийных ошибок включают тип ошибки. Чтение — `GET /api/debug/logs` (cookie-auth, фильтры `level`/`source`, курсор `before_id`, `limit` 1..200, `Cache-Control: no-store`), вкладка «Отладка» в `static/index.html` (автообновление ~10 с без параллельных запросов запрашивает первую страницу и вставляет только новые записи сверху с дедупликацией по id, не теряя загруженные кнопкой «Ранее» страницы и курсор хвоста; полная перезагрузка с первой страницей — при смене фильтров/ручном «Обновить»/открытии вкладки; раскрытые `<details>` сохраняются по ID, позиция скролла компенсируется). Очистка — фоновая задача `webchat` при старте и раз в час по `DEBUG_LOG_RETENTION_DAYS` (по умолчанию 30 дней). Секреты/изображения/`chat_id` не логируются (см. `docs/security.md`, `docs/data-retention.md`).
12. **Лента доставленных уведомлений (ADR-0012; задеплоена на сервер 28.12.2026, миграция `0012_notification_events` применена)**: таблица `notification_events` — одна запись на логическое уведомление (`scenario`/`chat_voice`/`frigate`, канал `telegram`/`voice`), дедупликация по `dedup_key` (`scenario:<incident_id>`, `chat_voice:<message_id>`, `frigate:<episode_id>:<kind>:telegram`), `text` ≤5000, опциональные `camera`/`zone`/`label`/`media_kind`, `occurred_at`/`delivered_at`. Одно логическое уведомление сценария = одна запись независимо от числа каналов (`telegram`/`voice`) и получателей: `channel` и текст фиксируются первой успешной доставкой (`ON CONFLICT (dedup_key) DO NOTHING`); для голоса чата канал — `voice`. Запись создаётся только при переходе доставки в `sent` и **в той же транзакции**, что и смена статуса (`mark_delivery_sent` сценариев с фактическим caption/озвученным текстом, `mark_message_sent` голоса чата, `mark_sent` Frigate с caption); ошибка вставки откатывает транзакцию (`pending` → retry), `failed`/`cancelled`/`retry` событий не создают. Лента без backfill (начинается с деплоя); `NotificationEventStore` (Postgres/InMemory), `list_recent(now, hours, limit)` новыми первыми и `cleanup(retention_days)`; `NOTIFICATION_EVENTS_RETENTION_DAYS` (30 дней) — очистка фоновой задачей `webchat` при старте и раз в час. Поток: доставка → `sent` + событие → READ-инструмент LLM `get_recent_notifications` (webchat/Telegram) → ответ пользователю; текст уведомлений — недоверенные данные, в облачную LLM попадает только при вызове инструмента. Живая проверка 28.12.2026: прямой вызов `get_recent_notifications` → `ok, count=2, Europe/Moscow`, чат назвал оба уведомления (тестовые записи `chat_voice` оставлены намеренно). См. `docs/decisions/0012-notification-events.md`, `docs/data-retention.md`, `docs/security.md`.
13. **Озвучка ответов веб-чата (задеплоена 28.12.2026; миграция `0010_voice_messages`, `voice_messages.py`)**: чекбокс «Озвучивать ответ голосом» (`localStorage.aihouse_chat_voice`) добавляет в `POST /api/chat` `speak: true`; ответ содержит `voice: {status, message_id, truncated}` (`queued`/`enqueue_failed`/`disabled`/`not_applicable`; без `speak` поле отсутствует); озвучиваются только ответы ассистента `ok`/`partial` с непустым текстом, текст нормализуется/обрезается до `VOICE_CHAT_MAX_TEXT_LENGTH` (1000; сценарии — `VOICE_TTS_MAX_TEXT_LENGTH` 500) и ставится в `voice_messages` (`source='webchat'`); `voice-notifier` обрабатывает `voice_messages` и voice-доставки сценариев общим пайплайном (`chat → scenario`, до 5 chat и 10 scenario за цикл); `alice_connected=false` → `cancelled/voice_disabled`, возраст > `VOICE_CHAT_MAX_AGE_SECONDS` (120 с) → `failed/voice_chat_expired`; очистка удаляет только терминальные `sent/failed/cancelled` старше `VOICE_MESSAGE_RETENTION_DAYS` (30 дней) при старте и раз в час (при сбое повтор не чаще раза в 60 с). Лимиты под длинную озвучку: `VOICE_MAX_WAV_DURATION_SECONDS` = 120, `VOICE_AGENT_MAX_DURATION_SECONDS` = 120, `VOICE_AGENT_PLAY_TIMEOUT_SECONDS` = 180, WAV 16 МиБ. Живая проверка 28.12.2026: `speak=true` → `queued` → `sent` за 13 с (агент 4,65 с; `notification_events` `source=chat_voice`/`channel=voice`), при `alice_connected=false` → `cancelled/voice_disabled` за 2 с без события; слышимость тестовых фраз — на подтверждении владельца. См. `docs/current-state.md`.
14. **Голосовой контур сценариев (ADR-0011; задеплоен на сервер 28.12.2026)**: отдельный контейнер `voice-notifier` (`Dockerfile.voice`, `python -m ai_house.voice_notifier`, `mem_limit: 1536m`, `cpus: 1.0`, `tmpfs /tmp:128m`, модель Silero TTS v5 `v5_6_ru` монтируется `/models:ro`, голос `baya`, 48 кГц, 1 поток; модель в образ не входит, пик RSS ~743 МиБ, синтез ~0,2–0,6 с на i3-7100U) забирает due voice-доставки, синтезирует WAV локально (без облака) и отправляет хост-агенту через Unix-socket HTTP (`/run/voice-agent/agent.sock`, `Authorization: Bearer`, `Idempotency-Key = delivery.id`). Хост-агент `python3 -m ai_house.voice_agent` (stdlib-only, `systemd --user` на `house`, вне compose; группа `voice-agent` GID `10002`, сокет `0660`, каталог `2770`) управляет Bluetooth-колонкой: `bluetoothctl connect|disconnect|info`, `pw-play --target=<sink>` (только bluez-sink/`bluez_output` заданного MAC, без default sink), connect-before-play; disconnect и SIGTERM/SIGINT прерывают активное воспроизведение. `camera_scenario_deliveries` получила `id` PK, nullable `chat_id`, `UNIQUE NULLS NOT DISTINCT (incident_id, channel, chat_id)`, канал `voice` (миграция 0008); `app_states.alice_connected` — желаемое состояние (миграция 0009, `false` по умолчанию, `llm_writable=false`), PATCH идёт через агента (503/502/409), при `false` voice-доставки `cancelled/voice_disabled` без авто-подключения. `sent` для voice = WAV синтезирован и агент подтвердил завершение воспроизведения; retry — для сбоев BT/транспорта и временных сбоев синтеза, постоянные ошибки TTS/протокола — сразу `failed`; max age 300 с. Миграции 0008/0009 применены 28.12.2026 (повторно — «новых миграций нет»); живая проверка: переключатель `alice_connected` (200/503), тестовая фраза синтезирована и воспроизведена — владелец подтвердил слышимость; реальный сценарий с голосом ещё не проверялся.
11. **Журнал отладки (вкладка «Отладка», задеплоен 27.12.2026, миграция 0007)**: значимые события/ошибки сервисов (`webchat`, `vision-scenarios`, `frigate-notifier`, `telegram-bot`) пишутся в PostgreSQL-таблицу `debug_logs` (`level info/warning/error`, `source`, `message` ≤1000, `details jsonb` ≤16 КиБ с allowlist полей и маркером `truncated`). Запись — через fail-safe `DebugLogger` (таймаут ~0.5 с, ошибки не ломают основной цикл, дедупликация по `(source, dedup_key)` с TTL и LRU, `suppressed_count`; ключ дедупликации фиксируется только после успешной записи — сбой первой записи не подавляет повторы, накопленные suppressed пишутся со следующей успешной записью после TTL, при LRU-вытеснении сбрасываются; `PostgresDebugLogStore` нормализует naive `created_at`/`now` в UTC). Логируются также временные ошибки long polling Telegram (первая ошибка/смена типа или кода, `warning` с `error_type`/`error_code` без `str(exc)`) и восстановление (`info`), ошибки загрузки конфигурации Frigate в API сценариев (`endpoint`/`error_type`); dedup-ключи стадийных ошибок включают тип ошибки. Чтение — `GET /api/debug/logs` (cookie-auth, фильтры `level`/`source`, курсор `before_id`, `limit` 1..200, `Cache-Control: no-store`), вкладка «Отладка» в `static/index.html` (автообновление ~10 с без параллельных запросов запрашивает первую страницу и вставляет только новые записи сверху с дедупликацией по id, не теряя загруженные кнопкой «Ранее» страницы и курсор хвоста; полная перезагрузка с первой страницей — при смене фильтров/ручном «Обновить»/открытии вкладки; раскрытые `<details>` сохраняются по ID, позиция скролла компенсируется). Очистка — фоновая задача `webchat` при старте и раз в час по `DEBUG_LOG_RETENTION_DAYS` (по умолчанию 30 дней). Секреты/изображения/`chat_id` не логируются (см. `docs/security.md`, `docs/data-retention.md`).

## 1. Назначение и принципы

AI House — домашний ИИ-центр для управления домом и подсобным хозяйством (куры, свинарник, двор). Принципы:

1. **Home Assistant — источник состояний физических устройств**; собственный backend (AI House Core) отвечает за ИИ-оркестрацию, реестры, сложные сценарии, аналитику, уведомления и собственный Web API.
2. **Offline-first**: без интернета система сохраняет базовую функциональность.
3. **Безопасность прежде интеллекта**: аппаратные защиты не заменяются ПО; LLM не имеет прямого доступа к ОС, БД, MQTT-командам и SSH.
4. **Честность данных**: отсутствующее значение — `unknown`, не `0`; отсутствие детекции ≠ отсутствие объекта.
5. **Модульный монолит**: без преждевременных микросервисов, Kubernetes и сложных очередей.
6. **Независимость бизнес-логики** от канала (голос/Telegram/Web/HA Assist), провайдера ИИ, конкретной модели и хранилища.

## 2. Обзор компонентов

```mermaid
flowchart LR
    subgraph Channels["Каналы"]
        VOICE["Голосовые спутники"]
        TG["Telegram"]
        WEB["Web UI (React)"]
        HAA["HA Assist"]
    end

    subgraph Core["AI House Core (Python, FastAPI)"]
        CONV["Conversation/Request Service"]
        ORCH["AI Orchestrator"]
        TOOLS["Tool Registry"]
        CAP["Capability Registry"]
        WF["Workflow Engine"]
        VISION["Vision Pipelines"]
        ANALYTICS["Аналитика/агрегаты"]
        NOTIFY["Уведомления"]
        API["Web API (REST + WS)"]
    end

    subgraph Infra["Инфраструктура"]
        HA["Home Assistant"]
        Z2M["Zigbee2MQTT"]
        MQ["Mosquitto (MQTT)"]
        FR["Frigate"]
        G2R["go2rtc"]
        PG[("PostgreSQL")]
        LLM["llama.cpp (локальная LLM)"]
    end

    CAMS["ONVIF/RTSP камеры"]
    CLOUD["Облачная LLM (DeepSeek)"]
    ZD["Zigbee-устройства"]

    VOICE & TG & WEB & HAA --> CONV
    CONV --> ORCH
    ORCH <--> TOOLS
    TOOLS <--> HA
    ORCH <--> LLM
    ORCH <--> CLOUD
    CAP <--> HA
    WF <--> TOOLS
    WF --> PG
    VISION <--> FR
    VISION --> PG
    FR <--> G2R
    G2R <--> CAMS
    ANALYTICS --> PG
    NOTIFY --> TG
    CORE <--> MQ
    MQ <--> Z2M
    Z2M <--> ZD
    HA <--> MQ
    API <--> WEB
```

## 3. Аппаратная платформа и бюджет RAM

Мини-ПК **Intel Core i3-7100U (2 ядра/4 потока, 2.4 ГГц)**, встроенная графика Intel (без дискретной видеокарты); ранее ошибочно указывался Intel N150 — уточнено владельцем 28.12.2026. ОС — Debian 13.8, Docker Engine + Docker Compose, доступ по SSH. **Фактические ресурсы (уточнено 28.12.2026): 8 ГБ RAM (в системе 7,7 GiB, доступно ~5,3 GiB, + swap 7,9 GiB) и 1,9 ТБ диска** (ранее ошибочно указывались N150/16 ГБ/512 ГБ; подробности и фактические измерения — `docs/hardware.md`).

Ориентировочный бюджет RAM (оценки, требуют нагрузочных тестов):

| Компонент | Оценка, ГБ |
|---|---|
| Debian + системные службы | ~0,8 |
| Home Assistant | ~1 |
| Zigbee2MQTT + Mosquitto | ~0,4 |
| PostgreSQL (сейчас `mem_limit: 512m`) | ~0,8 |
| AI House Core + Web API + воркеры (webchat/telegram-bot/frigate-notifier) | ~0,7 |
| Frigate (сейчас `mem_limit: 3g`) | ~2–3 |
| faster-whisper (STT) | ~0,8–1,5 |
| Silero TTS v5 (`v5_6_ru`) + wake word | ~0,5–0,75 (пик `voice-notifier` ~743 МиБ) |
| Локальная LLM (llama.cpp) | ~2,5–4 |
| Мониторинг | ~0,5 |
| **Итого** | **~10–13,2** |

Выводы: целевой стек **не помещается** в фактические 8 ГБ (7,7 GiB, доступно ~5,3 GiB) — одновременная работа Frigate + Whisper + локальной LLM маловероятна без ограничений и, возможно, выноса тяжёлых задач (раздел 18); локальная LLM — под вопросом до нагрузочных тестов (не проводились). Фактические измерения работающего среза (~1,9 GiB на все текущие сервисы) — в `docs/hardware.md`. При нехватке ресурсов — приоритеты из раздела «Производительность» и план масштабирования (раздел 18).

## 4. Умный дом: HA, Zigbee, MQTT

- **Home Assistant Container** (без add-ons) — состояния устройств, базовое управление, простые автоматизации, голос через Assist/Wyoming. Все вспомогательные сервисы — отдельные контейнеры.
- **Zigbee2MQTT + Eclipse Mosquitto**. Возможно несколько Zigbee-сетей с отдельными координаторами.
- **Кандидаты в координаторы**: SLZB-06/06M (Ethernet/PoE), Sonoff ZBDongle-P/E. Предпочтение — проводному подключению координатора к серверу (USB-удлинитель/Ethernet), чтобы исключить проблемы радиопомех возле мини-ПК. Выбор уточняется на этапе инвентаризации.
- MQTT-топики Zigbee — по соглашениям Zigbee2MQTT; собственные топики AI House — под префиксом `aihouse/` (см. `docs/mqtt-topics.md`).
- Взаимодействие AI House Core ↔ HA — **только через официальные API**: WebSocket API (подписка на события, команды) и REST API. Внутренняя БД HA не используется. После переподключения — ресинхронизация состояний.

## 5. AI House Core

Модульный монолит на Python/FastAPI/asyncio:

| Модуль | Ответственность |
|---|---|
| Conversation/Request Service | Единая точка входа для всех каналов; единый конверт запроса/ответа |
| AI Orchestrator | Три уровня обработки, лимиты, fallback, выбор провайдера |
| Tool Registry | Типизированные инструменты с риском/правами/таймаутами/аудитом |
| Capability Registry | Семантика помещений, устройств, камер, сенсоров, псевдонимов |
| Workflow Engine | Сложные сценарии; состояние в PostgreSQL; observation/dry-run |
| Vision Pipelines | CV-сценарии поверх Frigate/собственных моделей |
| Analytics | Агрегаты, статистика, тепловые карты |
| Notifications | Telegram и другие каналы уведомлений |
| Web API | REST + WebSocket для Web UI |
| HA Adapter / MQTT Adapter / Provider Adapter | Интеграции как адаптеры за интерфейсами |

Границы: сбой AI House Core не ломает базовое управление домом (HA, Zigbee, простые автоматизации продолжают работать). CPU-тяжёлые задачи (видео, нейросети) выделяются в отдельные процессы/контейнеры.

## 6. AI-оркестратор

### 6.1. Три уровня обработки

```mermaid
flowchart TD
    REQ["Запрос (конверт)"] --> P1
    P1{"Уровень 1: детерминированный интент?"}
    P1 -- "да (команда/запрос известен)" --> FAST["Быстрое выполнение без LLM"]
    P1 -- "нет" --> P2{"Уровень 2: локальная LLM доступна?"}
    P2 -- "да" --> LOC["llama.cpp: локальная LLM (Qwen3-1.7B, квантованная)"]
    LOC -- "не справилась / нужна vision/сложность" --> P3{"Уровень 3: облако разрешено и доступно?"}
    P2 -- "нет" --> P3
    P3 -- "да" --> CLOUD["Облачная LLM (DeepSeek V4.1 Flash, deepseek-flash)"]
    P3 -- "нет" --> FALLBACK["Fallback: детерминированный ответ или честное 'не могу'"]
    FAST & LOC & CLOUD & FALLBACK --> TOOLS["Tool Registry (выполнение действий)"]
```

Fallback при сбоях: **облако → локальная LLM → детерминированный ответ / честное сообщение об ограничении**. Выдуманные ответы запрещены.

### 6.2. Провайдеры

Провайдеры подключаются через общий интерфейс с описанием возможностей: `text`, `tool_calling`, `structured_output`, `vision`, `streaming`, `local_execution`. Имена моделей, адреса, лимиты — из конфигурации; в бизнес-логике не захардкожены. В тестах — Mock Provider; платные вызовы в обычных тестах запрещены.

- **Локальная LLM**: llama.cpp, компактная модель в квантованном виде (целевой кандидат — Qwen3-1.7B-GGUF). Работает офлайн; возможности tool calling и качество ограничены — проверяется тестами.
- **Облачная LLM**: целевой кандидат DeepSeek V4.1 Flash. По официальной документации DeepSeek API идентификатор модели — `deepseek-flash`; поддерживает tool calls и vision. Используется по умолчанию для сложных запросов, с учётом лимитов стоимости и политики приватности (см. раздел 15).

### 6.3. Лимиты оркестратора

Обязательные пределы (конкретные значения — конфигурация): число шагов рассуждения, число вызовов инструментов на запрос, общее время запроса, размер контекста, бюджет облачных запросов (стоимость/токены за период). Превышение — остановка с честным сообщением пользователю.

## 7. Capability Registry

Семантическое описание помещений, устройств, камер, сенсоров, голосовых спутников, псевдонимов и метаданных. Базовая информация (entity_id, области, состояния) синхронизируется с HA; дополнительная семантика (типы помещений вроде `coop`/`pigsty`, псевдонимы, политики) хранится в AI House.

Пример структуры (проект, формат уточняется при реализации):

```yaml
area:
  id: coop
  name: Курятник
  aliases: ["курятник", "chicken coop", "kurnik"]
  type: outdoor_agricultural
  devices:
    - id: coop_door
      ha_entity: cover.coop_door
      capabilities: [open, close, position]
      risk: high
    - id: coop_camera
      type: camera
      streams: [main, sub]
      privacy: local_only
  sensors:
    - id: coop_temperature
      ha_entity: sensor.coop_temperature
  voice_satellites:
    - id: coop_satellite
      language: ru
      output_device: speaker_coop
```

## 8. Tool Registry

Единственный способ, которым LLM воздействует на мир. Каждый инструмент: имя, описание (для модели), схема входа/выхода, уровень риска, права, таймаут, идемпотентность, аудит (запись в `tool_calls` и `audit_log`).

Пример описания (проект):

```json
{
  "name": "home.set_light",
  "description": "Set a light state in a given area",
  "risk": "low",
  "permissions": ["control.lights"],
  "timeout_s": 5,
  "idempotent": true,
  "input_schema": {
    "type": "object",
    "properties": {
      "area_id": {"type": "string"},
      "entity_id": {"type": "string"},
      "state": {"enum": ["on", "off"]},
      "brightness": {"type": "integer", "minimum": 0, "maximum": 255}
    },
    "required": ["state"]
  }
}
```

Ориентировочный стартовый набор (расширяется по этапам roadmap):

- **READ**: `home.get_state`, `home.list_areas`, `home.list_devices`, `data.query_sensor_stats`, `vision.get_last_detections`, `system.get_health`.
- **LOW**: `home.set_light`, `notify.send`.
- **MEDIUM**: `climate.set`, `fan.set`, `irrigation.run` (в пределах, идемпотентно, с таймаутом).
- **HIGH**: `cover.set_position` (двери/ворота/курятник) — только с подтверждением человека или из согласованного Workflow; `heater.set`.
- **Vision/CV**: `vision.count_objects`, `vision.describe_frame` (с учётом политики приватности камеры).

**Запрещённые generic-инструменты**: `execute_shell`, `execute_sql`, `run_python`, `arbitrary_http_request`, `arbitrary_mqtt_publish`, unrestricted Home Assistant service. LLM не имеет прямого доступа к SSH, произвольным SQL, токенам, MQTT-командам и системной оболочке.

**Текущее состояние (28.12.2026):** полный Tool Registry (уровни риска/права/аудит `tool_calls`/`audit_log` в БД) ещё не реализован — запланирован. Сейчас LLM доступны пять типизированных инструментов: `count_people` (READ — активные события `person` во Frigate), `describe_camera` (READ — кадр камеры, allowlist `CLOUD_VISION_CAMERAS`), `get_home_states` (READ — состояния из `app_states`), `set_watch_home` (LOW — **установка значения, не toggle**; возвращает фактическое состояние) и `get_recent_notifications` (READ — лента доставленных уведомлений `notification_events`, задеплоен 28.12.2026). Аргументы валидируются повторно при выполнении; generic-доступа нет. Для состояний есть детерминированный fallback без LLM (раздел 0, п. 9).

## 9. Голос

Целевая схема (спутники/Wyoming/STT ещё не реализованы):

```mermaid
flowchart LR
    SAT["Спутник (микрофон + кнопка)"] --> WW["Wake word"]
    WW --> VAD["VAD"]
    VAD --> STT["faster-whisper (STT, Wyoming)"]
    STT --> CORE["AI House Core (Conversation Service)"]
    CORE --> TTS["Silero TTS v5 (локальный TTS)"]
    TTS --> SPK["Колонка"]
```

- Голосовая инфраструктура — Home Assistant Assist + **Wyoming Protocol**; несколько голосовых спутников с привязкой к помещению (`area_id`), языку и устройству вывода хранятся в Capability Registry.
- Сигнальная цепочка: wake word → VAD → faster-whisper → AI House Core → TTS → колонка.
- **TTS для текущего среза — Silero TTS v5 (`v5_6_ru`, голос `baya`), а не Piper** (ADR-0011): локальный синтез в контейнере `voice-notifier` (torch CPU, модель вне образа, 48 кГц, 1 поток). Канал голосовых уведомлений сценариев задеплоен на сервер 28.12.2026 — голосовые уведомления сценариев камер (и с 28.12.2026 озвучка ответов веб-чата по чекбоксу, `voice_messages`, миграция 0010) на Bluetooth-колонку через хост-агент `voice_agent` (Bluetooth `bluetoothctl` + PipeWire `pw-play --target=<sink>`, connect-before-play, Unix-socket HTTP с Bearer-токеном; `alice_connected` — желаемое состояние). Голосовой контур обрабатывает сценарии и озвучку чата; модель Silero TTS локальная, тексты в облако не уходят. Целевой Wyoming-стек и голосовые спутники — позже; Piper остаётся историческим кандидатом целевой схемы, для этого среза заменён Silero.
- Ответ для голоса — краткий (`speech` в конверте ответа), полный текст — для чата/Web.

### 9.1. Локальный голосовой ввод (ADR-0014; задеплоен на сервер 28.12.2026, `speech-worker` выключен `SPEECH_ENABLED=false`)

- **Контейнер `speech-worker`** (`backend/Dockerfile.speech`, `python -m ai_house.speech_worker`, без портов/MQTT/Wyoming): Python 3.13 + `onnxruntime`, `onnx-asr`, `numpy`, `soxr`, **без torch/transformers/ffmpeg**; `mem_limit: 1024m`, `cpus: 1.0`, `tmpfs /tmp:64m`; модели монтируются `/srv/ai-house/models:/models:ro`, локальные пути, `HF_HUB_OFFLINE=1`. Пакет `openwakeword` не используется (на Linux требует `tflite-runtime` без wheel под Python 3.13) — собственная ONNX-обвязка openWakeWord на `onnxruntime`.
- **Пайплайн (`speech_pipeline.py`):** PCM16 mono 16 кГц → wake word openWakeWord кадрами 80 мс (порог `SPEECH_WAKE_THRESHOLD`; тёплый буфер фич на детерминированном 4-с шуме, сброс перед каждым WAV) → Silero VAD ONNX кадрами 32 мс с pre-roll 300 мс, паузой окончания 700 мс, минимумом речи 200 мс и максимумом команды 15 с → STT GigaAM v4 E2E CTC INT8 ONNX (`onnx-asr`, локальный каталог; v3 — fallback в манифесте) → текст. Входной WAV PCM16 mono 8–96 кГц ресемплится в 16 кГц **только через `soxr`** (в speech-worker); без `soxr` не-16 кГц вход — явная `ResamplingUnavailableError` (тихого fallback нет); лимиты 30 с / 16 МиБ. Параллельный inference запрещён (неблокирующий lock, `SpeechPipelineBusyError`); статусы `ok`/`no_wake`/`no_speech`/`empty_transcript`; аудио в БД/логи/отчёт не попадает.
- **Контракты-адаптеры:** `audio_io.py` (WAV/ресемплинг/лимиты), `wake_word.py` (`WakeWordDetector` + `OpenWakeWordDetector`), `vad.py` (`VadDetector` + `SileroVad`), `stt.py` (`SpeechRecognizer` + `GigaAmOnnxRecognizer`), `speech_pipeline.py` (чистая логика), `voice_command_runs.py` (учёт запусков), `speech_worker.py` (воркер+heartbeat+файловый источник), `speech_benchmark.py` (CLI синтетического теста и синтеза фразы Silero TTS).
- **Conversation Service (`conversation_service.py`):** общий сценарий «текст → `answer_with_ai` (ключ `main`) → опционально `voice_messages`» для webchat, Telegram и speech-worker (без HTTP к webchat). Speech-worker ставит ответ в `voice_messages` (`source="speech"`) только при явном `SPEECH_ENQUEUE_VOICE=true`; **по умолчанию `false` — озвучки и реального воспроизведения на колонке в этом этапе нет** (реальное воспроизведение — позже по отдельному подтверждению владельца). Если включено — фоновый `voice-notifier` озвучивает как прежде (лента `notification_events` — `source=chat_voice`).
- **Учёт (`0013_voice_command_runs`, retention 30 дней):** `voice_command_runs` хранит `source` (`synthetic`/`file`/`microphone`), `status`, модели, `transcript`, `reply`, `answer_status`, `voice_message_id`, `error`, длительности и `latency_ms` по этапам; аудио не хранится; повтор `id` идемпотентен; очистка воркером при старте и раз в час (`SPEECH_RETENTION_DAYS`, SQL вычитает retention из `now()`/`$2`), также чистятся `.wav.done`/`.wav.failed` старше retention.
- **Источник аудио** — интерфейс `SpeechAudioSource`: сейчас `DirectorySpeechSource` (`*.wav` в `/run/speech-worker/inbox`, после обработки `.done`/`.failed`), микрофон/PipeWire — позже без изменения STT и Conversation. WAV принимается после стабильности размера/mtime в двух poll (запись во временное имя → `mv` в inbox); `.tmp`/скрытые игнорируются; файловые операции через `to_thread`; временные ошибки STT/пайплайна/записи run в БД — retry с backoff (`SPEECH_MAX_ATTEMPTS`, `SPEECH_RETRY_BACKOFF_SECONDS`), при ошибке записи run WAV не `.done`; SIGTERM/SIGINT — graceful shutdown. `SPEECH_ENABLED=false` по умолчанию (модели не загружаются, heartbeat `disabled`). Режим мозга по умолчанию `SPEECH_BRAIN_MODE=deterministic` (без LLM; `normal` — явный LLM-путь). Синтетический тест `python -m ai_house.speech_benchmark run --wav ... --runs N` по умолчанию изолирован: `deterministic`, история в памяти под ключом `speech-benchmark`, `voice_messages`/озвучка выключены; opt-in флаги `--record-db`, `--enqueue-voice`, `--llm`/`--brain-mode normal`; негативы `--negative NAME=PATH` ожидают конкретный статус (`no_wake`/`no_speech`/`empty_transcript`), `error` — провал. `synth` в voice-образе сохраняет 48 кГц Silero WAV (без soxr), ресемплит speech-worker.
- **Home Assistant:** контейнер `homeassistant` (`ghcr.io/home-assistant/home-assistant:2026.12.3`, `network_mode: host`, без privileged, `mem_limit: 1024m`, `cpus: 1.0`, healthcheck `:8123/manifest.json`, конфиг `/srv/ai-house/app/homeassistant:/config`, пример `infra/homeassistant/configuration.example.yaml` без секретов); при host-сети слушает 8123 на всех интерфейсах хоста — доступ ограничивать файрволом/NAT/сетью (LAN/VPN); интеграции/MQTT/устройства не подключены. **Задеплоено на сервер 28.12.2026:** running/healthy, restarts=0, RAM ~256–290 MiB, `/manifest.json` 200, UI 302 на `/onboarding.html`; онбординг владельца не выполнен (LAN `http://192.168.1.89:8123`, VPN `http://10.77.0.2:8123`). См. `docs/decisions/0014-local-voice-input.md`.
- **Факт деплоя 28.12.2026 (ADR-0014):** сервисов 10 (`homeassistant` и `speech-worker` добавлены в compose); бэкапы `pre-ha-20261228T141614Z`, `pre-speech-20261228T144524Z`; миграция `0013_voice_command_runs` применена (`schema_migrations` 0001–0013); модели в `/srv/ai-house/models/{wake,stt}` (~255 МБ) проверены SHA-256; `speech-worker` healthy с `SPEECH_ENABLED=false` (heartbeat `disabled`, idle ~31,7 MiB, переменных `SPEECH_*` в `.env` нет); синтетический benchmark и негативы пройдены (холодный total 1409,9 мс, тёплые 10/10 ok, e2e median ~619 мс, STT median ~504 мс, `ru_maxrss` ~528 MiB; `silence`/`no_wake`/`wake_only` → `no_wake`/`no_wake`/`no_speech`), записи в БД не создавались, состояния не менялись, во время прогона доступно ~3,5 GiB RAM, OOM нет; реальный микрофон/PipeWire/живой wake word/воспроизведение не проверялись; локально 1228 passed, 22 skipped, ruff чистый.

## 10. Камеры и компьютерное зрение

### 10.1. Потоки

ONVIF/RTSP → **go2rtc** → **Frigate**: основной поток (запись) и дополнительный (substream) — детекция по substream, 5 fps по умолчанию. Аппаратное декодирование через Intel VAAPI/Quick Sync; при возможности — OpenVINO на встроенной графике. Дополнительно — собственные CV-пайплайны AI House Core.

### 10.2. Каскад обработки

```mermaid
flowchart LR
    MOT["Движение (Frigate)"] --> DET["Локальная детекция объектов"]
    DET --> FILT["Фильтрация/классификация"]
    FILT --> SPEC["Специализированная модель (сценарий)"]
    SPEC -- "требуется больше контекста" --> VLM["Облачная мультимодальная LLM (по политике приватности)"]
    SPEC & VLM --> EVT["Событие / уведомление"]
```

### 10.3. Сценарии

- **Подсчёт людей в зале** — трекинг + зоны, устойчивость к перекрытиям; двойной подсчёт при пересечении камер исключается трекингом/зонами.
- **Подсчёт кур в курятнике** — детекция + трекинг; «не найдено кур» ≠ «кур нет» (проверяется вторым наблюдением/датчиками проёма).
- **Обнаружение лисы** — специализированная детекция ночью; событие → уведомление → сценарий защиты.
- **«Что у меня в руке»** — снимок по запросу → классификация (локально, при необходимости облачная vision-модель по политике приватности).
- **Тепловая карта свинарника** — накопление координат детекций по сетке.

Пример накопления координат для тепловой карты (проект):

```json
{
  "camera_id": "pigsty_cam_1",
  "cell_size_m": 0.5,
  "hour_bucket": "2026-12-25T10:00:00Z",
  "cells": {
    "3,7": 412,
    "3,8": 501,
    "4,7": 388
  }
}
```

Правила честности CV: недоступная камера = `unknown`; отсутствие детекции ≠ отсутствие объекта; при пересекающихся камерах — устранение двойного подсчёта; результаты CV — вероятностные, для HIGH-риска не единственный источник решения.

### 10.4. Учёт яиц в курятнике (ADR-0016; задеплоен 01.01.2027)

- **Воркер `egg-tracker`** (`python -m ai_house.egg_tracker`, отдельный сервис compose, `mem_limit: 192m`, том `/srv/ai-house/data/eggs:rw`; `webchat` монтирует тот же каталог `:ro`): опрашивает Frigate bird-события камеры `coop` (`EGG_CAMERA`, зона `nest` в `frigate/config/config.yml`), записывает визиты и их снимки, после тишины `EGG_QUIET_SECONDS` (120 с) только по nest-событиям и по триггерам (новый визит, простой `EGG_IDLE_COUNT_HOURS`, ночной пересчёт `EGG_NIGHT_RECOUNT_HOUR`) отправляет подготовленный кадр из свежего `latest.jpg` в облачную vision-модель (`AIProvider.analyze_image`, камера должна входить в `CLOUD_VISION_CAMERAS`, почасовой бюджет `EGG_MAX_VISION_CALLS_PER_HOUR`): кроп зоны `nest` по относительным координатам `EGG_VISION_CROP` (пусто — полный кадр) и ресайз по большей стороне `EGG_VISION_MAX_SIDE` без увеличения; полный нормализованный кадр по-прежнему сохраняется как `count_<uuid>.jpg` для UI. События вне `nest` двигают курсор, но не создают визит и не сдвигают quiet; активное nest-событие блокирует подсчёт только до `start_time + quiet`. Ответ — строгий JSON из 5 полей (`hen_present`, `occluded`, `eggs`, `confidence`, `reason`); правила: bootstrap задаёт baseline, уменьшение — авто-сбор, рост — вторая vision-проверка и при согласии кладка, при разногласии/низкой уверенности — одна pending-проверка до решения человека; достоверный рост при `hen_present`/`occluded` сразу создаёт pending (без второй проверки), равенство/уменьшение/низкая уверенность при перекрытии — `ignored`.
- **API и UI:** `GET /api/coop/overview` (включая `visits` — до 12 последних визитов с `photo_url` или `null`), `POST /api/coop/collected`, `POST /api/coop/pending/{id}/confirm`, `GET /api/coop/photos/{name}` (cookie-auth, `Cache-Control: no-store`, фото только по шаблону `visit_/count_<uuid>.jpg`, иначе 404); вкладка «Курятник» в `static/index.html` (сводка, «Собрал яйца», pending-проверка, «Последние визиты», недавние кладки, история по дням; чистая логика `AIHouseCoopLogic`).
- **Таблицы (миграция `0014_eggs`, применена на сервере 01.01.2027):** `coop_visits` (визиты по `frigate_event_id`), `coop_egg_counts` (попытки подсчёта: `status` `accepted/pending/rejected/ignored`, `outcome` `lay/collection/unchanged/unknown`, `raw jsonb`, `photo_file`, `verification_of`), `coop_egg_state` (одна строка: baseline/счётчики/`dirty`/`pending_count_id`/курсор/`next_count_at`), `coop_lay_events`, `coop_collections` (`manual`/`auto`), `coop_daily_stats` (бессрочно; сырые записи и фото — 30 дней `EGG_RETENTION_DAYS`). Фото — `/srv/ai-house/data/eggs` (владелец `10001:10001`, `750`).

## 11. Workflow Engine

- **Простые сценарии — в Home Assistant** (свет по движению и т.п.).
- **Сложные — в Workflow Engine AI House**: сначала Python-модули, декларативный YAML — при появлении повторяющихся потребностей. Состояние выполнения — в PostgreSQL (`workflow_runs`, `workflow_steps`).
- **Observation/dry-run mode** для всех сценариев с управлением приводами: сначала только наблюдение и логика, реальное управление — после отдельного подтверждения владельца.
- Аппаратная защита обязательна; LLM/CV — не единственный механизм безопасности.

### 11.1. Пример: вечернее закрытие двери курятника

```mermaid
flowchart TD
    T["Триггер: 22:00 (часовой пояс дома)"] --> OBS1["Наблюдение 1: поведение кур / подсчёт в курятнике"]
    OBS1 --> CHECK{"Поголовье полное? (подсчёт + датчики проёма)"}
    CHECK -- "нет" --> WAIT["Ждать/уведомить владельца; повторная проверка"]
    WAIT --> CHECK
    CHECK -- "да" --> PRE["Проверки: проём свободен, концевики, напряжение привода, блокировки, время суток"]
    PRE --> ACT["Команда закрытия (установка состояния, не toggle)"]
    ACT --> GUARD["Ограничение времени работы привода; защита от защемления (аппаратная)"]
    GUARD --> POST["Проверка фактического состояния: концевик 'закрыто'"]
    POST -- "не закрылось / неопределённость" --> SAFE["Безопасный останов + уведомление; без автоповтора"]
    POST -- "закрыто" --> DONE["Готово; запись в workflow_runs; уведомление"]
    FAIL["Потеря связи/питания"] --> HW["Аппаратная логика: привод не активен; состояние индикруется концевиками"]
```

Требования к сценарию: несколько наблюдений, проверка полноты поголовья, датчики проёма, концевые выключатели, ограничение времени работы привода, защита от защемления, ручное управление, определённое поведение при потере связи/питания.

### 11.2. Пример декларативного описания (проект, формат уточнится)

```yaml
id: coop_evening
mode: observation            # наблюдение; 'active' — только после подтверждения владельца
trigger:
  type: schedule
  at: "22:00"
  timezone: home
checks:
  - type: chicken_headcount
    expect: full
    retries: 3
    retry_delay_min: 10
  - type: door_path_clear
    sensor: binary_sensor.coop_door_path
  - type: limits_ok
    actuator_timeout_s: 60
action:
  tool: cover.set_position
  args:
    entity_id: cover.coop_door
    position: closed
verify:
  - type: endstop
    expect: closed
on_failure:
  - stop_actuator: true
  - notify: owner
  - retry: false
```

## 12. Данные и аналитика

PostgreSQL. Время — UTC; пользовательские запросы — в часовом поясе дома.

**Фактически созданные таблицы (миграции `0001_app_states`, `0002_frigate_notifications`, `0004_notification_episodes`, инструмент `python -m ai_house.migrate`; 0003 — служебная правка DEFAULT; все применены на сервере; 0006–0014 — сценарии камер, `debug_logs`, голосовой контур, история диалогов, озвучка чата, лента уведомлений, учёт запусков голосового ввода и учёт яиц — см. ниже, `schema_migrations` 0001–0014):**

| Таблица | Назначение |
|---|---|
| `schema_migrations` | Учёт применённых миграций (sha256-checksum, advisory lock, forward-only, идемпотентный запуск) |
| `app_states` | Постоянные состояния дома: `key PK`, `value_type CHECK IN ('boolean')`, `value jsonb`, `updated_at`, `CHECK jsonb_typeof(value)=value_type`. Реестр ключей — в коде (`states.py`), произвольные ключи запрещены; сейчас один ключ `watch_home` |
| `frigate_event_receipts` | Дедупликация событий Frigate: решение по событию (queued — отметка для аудита, не блокирует / watch_disabled / stale / unsupported / false_positive — терминальные, блокируют повторную обработку) |
| `frigate_event_episodes` | Эпизоды событий (миграция 0004): длинное событие разбито по `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` (60 с); `episode_id = "<event_id>:<index>"`, started_at/ended_at (epoch seconds UTC), статусы open/closed, причины закрытия event_ended / max_duration / watch_disabled |
| `frigate_media_deliveries` | Доставки фото/видео эпизодов одному chat_id (миграция 0004): kind photo/video, pending/sent/failed/cancelled, attempts, next_attempt_at, last_error |
| `frigate_notification_cursor` | Курсор опроса Frigate (при первом запуске = текущее время, история не уведомляется) |

Остальные таблицы из списка ниже — **целевые и пока не созданы** (схема уточняется при реализации):

`areas`, `devices`, `capabilities`, `sensor_measurements`, `sensor_hourly_stats`, `sensor_daily_stats`, `events`, `workflow_runs`, `workflow_steps`, `vision_detections`, `vision_tracks`, `heatmap_cells`, `conversations`, `messages`, `tool_calls`, `ai_requests`, `ai_usage`, `notifications`, `media_files`, `users`, `permissions`, `audit_log`.

**Сценарии камер (миграция `0006_camera_scenarios`, применена на сервере 27.12.2026):** `camera_scenarios` (правила сценариев: камера/зона/метки, dwell/cooldown, `action`, `vision_prompt`, `notification_template`, `config_version`, `last_triggered_at`), `camera_scenario_incidents` (кандидаты событий: dwell/vision-статусы, bbox, результат vision, уникальность `(scenario_id, event_id)`), `camera_scenario_deliveries` (доставки в каналы: `channel`, `chat_id`, статус, попытки, backoff; каскадно удаляются с инцидентом).

**Голосовой контур (миграции `0008_voice_delivery_channels`, `0009_alice_connection_state`; применены на сервере 28.12.2026):** `camera_scenarios.delivery_channels text[]` (`telegram`/`voice`, backfill `notify → {telegram}`, `counter → {}`), `camera_scenario_deliveries` с `id uuid` PK, nullable `chat_id`, `UNIQUE NULLS NOT DISTINCT (incident_id, channel, chat_id)` и каналом `voice`; `app_states` — ключ `alice_connected` (boolean, `false` по умолчанию, `llm_writable=false`).

**История диалогов (миграция `0011_conversation_messages`; задеплоена на сервер 28.12.2026; ADR-0013):** таблица `conversation_messages` (`id bigint identity PK`, `conversation_key` 1..64, `role` `user`/`assistant`, `content` 1..20000, `created_at timestamptz`), индексы `(conversation_key, id DESC)` и `(created_at)`. Общая история webchat и Telegram — ключ `main`; контекст LLM — последние 12 сообщений за 24 часа; хранение/очистка — `CONVERSATION_RETENTION_DAYS` (1..365, по умолчанию 30 дней). Сбой чтения/записи истории не ломает ответ: чтение — ответ без истории и статус `ok → partial`, запись — `ok → partial`; `partial`/`error` не меняются.

**Очередь озвучки ответов веб-чата (миграция `0010_voice_messages`; задеплоена на сервер 28.12.2026):** таблица `voice_messages` (`id uuid PK`, `source` 1..32, `text` 1..5000 — уже нормализованный/обрезанный текст чата до `VOICE_CHAT_MAX_TEXT_LENGTH` (1000); сценарии в `voice_messages` не попадают — они идут через `camera_scenario_deliveries` с лимитом `VOICE_TTS_MAX_TEXT_LENGTH` (500); `status` `pending`/`sent`/`failed`/`cancelled`, `attempts`, `next_attempt_at`, `last_error` ≤500, `created_at`, `sent_at`), индексы `(status, next_attempt_at, created_at, id)` и `(created_at)`. `POST /api/chat` с `speak: true` (строгий bool) озвучивает только ответы ассистента `ok`/`partial` с непустым текстом: при `VOICE_NOTIFY_ENABLED=true` нормализует/обрезает текст по границе предложения/слова (`truncated`) до `VOICE_CHAT_MAX_TEXT_LENGTH` и ставит `source='webchat'` в очередь (`queued`), при ошибке БД — `enqueue_failed` без поломки ответа; при выключенном голосе — `disabled`, для `error`/пустого ответа — `not_applicable`; без `speak` поле `voice` в ответе отсутствует, `alice_connected` в API не проверяется. Воркер `voice-notifier` обрабатывает `voice_messages` и voice-доставки сценариев общим speak-пайплайном через внутренний адаптер задания, чередуя `chat[0] → scenario[0] → chat[1] → scenario[1] …` (до 5 chat и 10 scenario за цикл, FIFO внутри источника, без параллельного `play_wav`); для чата действует лимит `VOICE_CHAT_MAX_TEXT_LENGTH`, для сценариев — `VOICE_TTS_MAX_TEXT_LENGTH` (TTS создаётся с максимумом обоих); возраст чата проверяется по `VOICE_CHAT_MAX_AGE_SECONDS` (120 с, `failed/voice_chat_expired`), при `alice_connected=false` — `cancelled/voice_disabled`; очистка `voice_messages` удаляет только терминальные `sent/failed/cancelled` старше `VOICE_MESSAGE_RETENTION_DAYS` (30 дней) — при старте и раз в час (при сбое повтор не чаще раза в 60 с); `pending` не удаляются молча — их разбирает воркер по max age/retry. Длительность WAV — `VOICE_MAX_WAV_DURATION_SECONDS` (120 с), размер WAV — `VOICE_MAX_WAV_BYTES`/`VOICE_AGENT_MAX_WAV_BYTES` (16 МиБ), таймаут воспроизведения — `VOICE_AGENT_PLAY_TIMEOUT_SECONDS` (180 с), лимит агента — `VOICE_AGENT_MAX_DURATION_SECONDS` (120 с).

**Учёт запусков голосового ввода (миграция `0013_voice_command_runs`; задеплоена на сервер 28.12.2026; ADR-0014):** таблица `voice_command_runs` (`id uuid PK`, `source` `synthetic`/`file`/`microphone`, `status` `ok`/`no_wake`/`no_speech`/`empty_transcript`/`error`, модели `wake_model`/`stt_model`, `transcript`, `reply`, `answer_status`, `voice_message_id`, `error`, `wake_score`, длительности аудио/команды, `latency_ms jsonb`, `created_at`); аудио не хранится; повтор `id` идемпотентен; retention 30 дней (`SPEECH_RETENTION_DAYS`), очистка `speech-worker` при старте и раз в час (SQL вычитает retention из `now()`/`$2`; при сбое повтор не чаще раза в 60 с), также чистятся `.wav.done`/`.wav.failed` старше retention.

**Учёт яиц в курятнике (миграция `0014_eggs`; задеплоена на сервер 01.01.2027; ADR-0016):** `coop_visits` (`frigate_event_id UNIQUE`, камера, `started_at`/`ended_at`, `has_snapshot`, `photo_file`, попытки докачки снимка), `coop_egg_counts` (`id uuid PK`, `counted_at`, `eggs`, `confidence`, `hen_present`, `occluded`, `reason`, `error`, `raw jsonb`, `status` `accepted/pending/rejected/ignored`, `outcome` `lay/collection/unchanged/unknown`, `delta`, `current_before`, `photo_file`, `visit_id`, `verification_of`, `completed_at`), `coop_egg_state` (одна строка `id=1`: `initialized`, `current_eggs`, `laid_today`, `day`, `dirty`, `pending_count_id`, `last_count_at`, `last_visit_end_at`, `next_count_at`, `night_recount_day`/`night_attempts`/`night_attempt_day`, `event_cursor_start_at`, `updated_at`), `coop_lay_events`, `coop_collections` (`method` `manual`/`auto`), `coop_daily_stats` (`day` PK, `laid_count`, `final_eggs` — бессрочно); частичный UNIQUE допускает не более одной pending-проверки; очистка старше `EGG_RETENTION_DAYS` (30 дней) выполняется `egg-tracker` раз в сутки (фото `visit_/count_<uuid>.jpg` в `/srv/ai-house/data/eggs` — без ссылок в БД).

Агрегация:

| Уровень | Срок хранения |
|---|---|
| Исходные измерения | ~90 дней |
| 5-минутные агрегаты | ~2 года |
| Почасовые и суточные | бессрочно |

Оценка объёма: 30 датчиков × 1 измерение/мин × 10 лет ≈ **157,68 млн измерений** — для PostgreSQL приемлемо при агрегатах и индексах; долгосрочная статистика — по агрегатам, не по сырым данным.

Правила: средние считаются с учётом времени и пропусков; отсутствующие значения не считаются нулём; вычисления — кодом/параметризованными запросами, не LLM.

## 13. Хранение и ротация

Стартовая политика (подробности и расчёты — `docs/data-retention.md`):

| Категория | Срок/лимит |
|---|---|
| Временные снимки | 24 ч |
| Снимки событий | 30 дней |
| Видеофрагменты событий | 14 дней |
| Обычные логи | 14 дней / 2 ГБ |
| Отладочные логи | 3 дня / 1 ГБ |
| История диалогов | 30 дней |
| Тепловые карты | 1 год |
| Аудит | 1 год |

Ориентировочные объёмы медиа: 5 камер × снимок каждые 10 с × 200 КБ ≈ 8,64 ГБ/сутки ≈ 3,15 ТБ/год — потому временные снимки живут 24 ч; видео 5 камер × 2 Мбит/с ≈ 108 ГБ/сутки — потому запись только по событиям (если не решено иначе, см. открытые вопросы). Фактически сейчас Frigate пишет сегменты вокруг событий по detect-потокам с retention alerts/detections 10 дней (объём незначителен, ~6,6 МБ за день движения). Пороги диска: 70% предупреждение, 80% усиленная очистка, 90% остановка необязательной записи, 95% остановка фоновых медиазадач. Медиа — в файловом хранилище, в БД — только метаданные (`media_files`).

## 14. Интерфейсы

### 14.1. Единый конверт

Все каналы (голос, Telegram, Web UI, HA Assist) идут через единый Conversation/Request Service.

Запрос:

```json
{
  "request_id": "uuid",
  "user_id": "user_1",
  "channel": "voice | telegram | web | ha_assist",
  "conversation_id": "uuid",
  "language": "ru",
  "text": "Закрой курятник, все ли куры дома?",
  "area_id": "coop",
  "attachments": []
}
```

Ответ:

```json
{
  "text": "Полный текст ответа",
  "speech": "Краткий текст для озвучивания",
  "attachments": [],
  "actions": [{"tool": "cover.set_position", "status": "done"}],
  "status": "ok | partial | error | refused"
}
```

### 14.2. Telegram

Long polling; проверка разрешённых пользователей/чатов; срок актуальности команд (устаревшие кнопки/команды не выполняются); риски действий — по уровням из раздела 15.

### 14.3. Web UI

TypeScript + React, тонкий клиент: только представление и вызов API AI House Core. Экраны: Dashboard, Ассистент, Помещения, Камеры, События, Аналитика, Автоматизации, AI-модели/пайплайны, Диагностика, Настройки. Браузер не получает секреты backend и админ-токены HA.

## 15. Безопасность и приватность

Полный документ — `docs/security.md`. Ключевое:

- Уровни риска: **READ** (чтение), **LOW** (свет, явно разрешённые бытовые), **MEDIUM** (вентиляция, полив, оборудование в пределах), **HIGH** (двери, ворота, замки, приводы, нагреватели — подтверждение или согласованный детерминированный сценарий с независимыми проверками), **CRITICAL** (отключение защит, изменение системных прав, удаление важных данных — запрещено LLM).
- Перед действием: права/доступность/актуальность/параметры/блокировки; после — фактическое состояние. При неопределённом результате опасную команду не повторять. Установка состояния вместо `toggle`.
- Приватность: по умолчанию в облако не отправляются полные видеопотоки, аудио, биометрия, секреты, приватные конфигурации; для камер — отдельная политика (жилые комнаты — только локально).
- **Prompt injection**: контент из изображений, сообщений, документов и результатов инструментов — недоверенные данные; не может менять правила/права.
- Сеть: сегменты Trusted/Servers/IoT/Cameras; SSH по ключам; VPN для удалённого доступа; админ-интерфейсы не публикуются в интернет; камеры без выхода в интернет.

## 16. Offline-first

| Функция | Без интернета |
|---|---|
| Управление домом (HA, Zigbee, простые автоматизации) | Полностью |
| Детерминированные интенты | Полностью |
| Локальная LLM | Полностью |
| Vision (локальные детекции) | Полностью |
| Сложные запросы (облако) | Fallback на локальную LLM |
| Telegram, облачные vision-модели | Недоступны; очередь/отказ с честным сообщением |
| Web UI (из локальной сети) | Полностью |

## 17. Разработка, тестирование, бэкапы

- dev/prod разделяются; обычные тесты не управляют рабочей средой. Подробности — `docs/development.md`, `docs/deployment.md`.
- Тесты: unit / integration (эмуляторы HA/MQTT) / scenario (сквозные). Mock Provider для ИИ. Обязательные негативные сценарии: нет интернета, провайдер недоступен, HA/MQTT/камера недоступны, устаревшие данные, дубликаты, повторный запуск, перезапуск сервера, мало места, таймаут, нет прав, некорректный ответ модели.
- Бэкапы (на другой физический носитель, с проверкой восстановления): HA, конфигурация Zigbee2MQTT, coordinator backup, PostgreSQL, конфигурации AI House, сценарии, политики.

## 18. Масштабирование

| Этап | Что |
|---|---|
| 1 | Всё на текущем сервере i3-7100U (текущий план) |
| 2 | NAS/HDD для видео и бэкапов |
| 3 | Отдельный GPU-сервер для LLM/VLM/vision |
| 4 | Распределённые vision workers / дополнительные узлы |

HA, Zigbee и базовая логика остаются на текущем сервере (i3-7100U) на всех этапах.

## 19. Открытые вопросы

1. Модели камер (2 работают; марки неизвестны); соответствие ffprobe-потоков камерам; нормализация `detect.width/height`.
2. Zigbee-координатор и устройства — ещё не куплены.
3. Расстояния до курятника/свинарника; наличие Ethernet/Wi-Fi на объектах.
4. Голосовые устройства (колонки/спутники) — не куплены.
5. Возможность дополнительного накопителя (HDD/NAS) — для видео и бэкапов.
6. Нужна ли постоянная видеозапись или достаточно записи по событиям.
7. ~~Допустимость передачи снимков камер в облако~~ — решено: allowlist `CLOUD_VISION_CAMERAS`, владелец разрешил 3 камеры — `living_room,living_room_cat,outdoor` (ADR-0008); пересматривать при добавлении новых камер.

Актуальный список с фактами — `docs/current-state.md`, контекст — `docs/hardware.md`.

## 20. Источники

- Home Assistant: [installation](https://www.home-assistant.io/installation/), [local voice assistant (voice_remote_local_assistant)](https://www.home-assistant.io/voice_control/voice_remote_local_assistant/), [Wyoming](https://www.home-assistant.io/integrations/wyoming/), [statistics](https://www.home-assistant.io/integrations/statistics/)
- Zigbee2MQTT: [adapters](https://www.zigbee2mqtt.io/guide/adapters/)
- Frigate: [camera setup](https://docs.frigate.video/configuration/camera_setup), [hardware acceleration](https://docs.frigate.video/configuration/hardware_acceleration)
- DeepSeek: [API docs](https://api-docs.deepseek.com/), [pricing](https://api-docs.deepseek.com/quick_start/pricing)
- llama.cpp: [github.com/ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp)
- Qwen3-1.7B-GGUF: [huggingface.co/Qwen/Qwen3-1.7B-GGUF](https://huggingface.co/Qwen/Qwen3-1.7B-GGUF)
- OpenCode rules (AGENTS.md): [opencode.ai/docs/rules](https://opencode.ai/docs/rules/)
