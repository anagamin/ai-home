# ADR — Architecture Decision Records

Реестр архитектурных решений проекта AI House. Новые решения фиксируются здесь после согласования с владельцем (см. корневой `AGENTS.md`, раздел «Что читать перед задачей»).

## Шаблон ADR

Имя файла: `NNNN-краткое-имя.md` (номер по порядку).

```markdown
# ADR-NNNN: <Заголовок>

## Статус
<Предложено | Принято | Заменено (ADR-XXXX) | Отклонено>

## Контекст
<Какая проблема решается; какие ограничения и требования влияют>

## Решение
<Что решено делать; ключевые детали>

## Последствия
<Что становится проще/сложнее; риски; что требуется для реализации>

## Альтернативы
<Какие варианты рассматривались и почему отвергнуты>
```

## Список решений

| № | Решение | Статус |
|---|---|---|
| [0001](0001-initial-architecture.md) | Начальная архитектура системы | Принято |
| [0002](0002-wireguard-vps-tinyproxy.md) | WireGuard-хаб на VPS + tinyproxy (внешний доступ, прокси для Telegram) | Принято (реализовано) |
| [0003](0003-deepseek-primary-llm-v1.md) | DeepSeek (прямой API) — основной LLM v1, детерминированный fallback; локальная LLM отложена | Принято (реализовано) |
| [0004](0004-telegram-long-polling.md) | Telegram-канал: long polling через VPS-прокси, allowlist, только текст | Принято (реализовано) |
| [0005](0005-static-webchat-page.md) | Временная статическая страница веб-чата в backend до React UI | Принято (временное) |
| [0006](0006-frigate-snapshots.md) | Frigate: снапшоты включены (retention 7) при изначально выключенной записи; API 5000 не публикуется | Принято (реализовано; запись впоследствии включена — ADR-0009) |
| [0007](0007-in-memory-conversations.md) | История диалога в памяти до PostgreSQL | Заменено ADR-0013 |
| [0008](0008-cloud-vision-allowlist.md) | Политика облачного vision: allowlist `CLOUD_VISION_CAMERAS`, по умолчанию пусто | Принято (реализовано) |
| [0009](0009-persistent-states-and-frigate-notifications.md) | Постоянные состояния (`app_states` в PostgreSQL, `get_home_states`/`set_watch_home`) и уведомления о детекциях Frigate (REST polling → Telegram, эпизоды по 60 с: фото в начале + видео в конце, запись detect-потока, дедупликация в БД) | Принято (реализовано) |
| [0010](0010-camera-scenarios.md) | Сценарии камер: правила в PostgreSQL с web-CRUD, зоны из Frigate, dwell/cooldown, опциональная облачная vision-проверка снимка события после dwell (с 29.12.2026 задеплоено на сервер, коммиты `b411090`/`c002b1d` — полный кадр без кропа; allowlist `CLOUD_VISION_CAMERAS`, бюджет вызовов), отдельный воркер `vision-scenarios` независимо от `watch_home` | Принято (код и тесты, находки независимого ревью закрыты; задеплоено на сервер 27.12.2026, миграция 0006 применена; с 29.12.2026 на сервере vision-проверка полного кадра, бэкап `pre-visionfull-20261228T213725Z`, пересобран/пересоздан только `vision-scenarios`; дефект формата `data.box` исправлен и передеплоен 27.12.2026; живой сценарий/уведомление ещё не проверялись) |
| [0011](0011-voice-notifications.md) | Голосовые уведомления сценариев: отдельный контейнер `voice-notifier` (Silero TTS v5 `v5_6_ru`, голос `baya`) + хост-агент `voice_agent` через Unix-socket HTTP с Bearer-токеном; `delivery_channels`/`actions`, `alice_connected`, идемпотентность по `delivery.id`, connect-before-play на bluez-sink, развязка `vision-scenarios` от обязательного Telegram | Принято (задеплоено 28.12.2026; миграции 0008/0009 применены; живая проверка переключателя и тестовой фразы; реальный сценарий с голосом не проверялся) |
| [0012](0012-notification-events.md) | Лента доставленных уведомлений `notification_events` (сценарии, голос чата, Frigate; дедуп по `dedup_key`, атомарная запись при переходе доставки в `sent`, без backfill, retention 30 дней) и READ-инструмент LLM `get_recent_notifications` | Принято (реализовано и задеплоено на сервер 28.12.2026; миграция 0012 применена; живая проверка `get_recent_notifications` — `ok, count=2`; одно логическое уведомление сценария = одна запись, канал первой доставки) |
| [0013](0013-shared-conversation-history.md) | Общая персистентная история диалога webchat и Telegram в PostgreSQL (`conversation_messages`, ключ `main`, последние 12 сообщений за 24 ч, retention 30 дней, деградация с `partial`); заменяет ADR-0007 | Принято (реализовано и задеплоено на сервер 28.12.2026; миграция 0011 применена; проверено сохранение истории после рестарта `webchat`; живой обмен Telegram↔webchat — на подтверждении владельца) |
| [0014](0014-local-voice-input.md) | Локальный голосовой ввод: `speech-worker` (openWakeWord ONNX + Silero VAD + GigaAM v4 E2E CTC INT8 через `onnx-asr`, без torch/ffmpeg), общий Conversation Service, очередь `voice_messages`, учёт запусков `voice_command_runs` (0013, retention 30 дней), синтетический benchmark; подготовка Home Assistant Container (`network_mode: host`, без privileged, пример конфига) | Принято (реализовано и задеплоено на сервер 28.12.2026: `homeassistant` и `speech-worker` (выключен `SPEECH_ENABLED=false`), миграция 0013 применена, модели ~255 МБ скачаны и проверены SHA-256, синтетический benchmark и негативы пройдены; онбординг HA, реальный микрофон/wake word на живой речи и воспроизведение не проверялись) |
