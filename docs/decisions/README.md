# ADR — Architecture Decision Records

Реестр архитектурных решений проекта AI House. Новые решения фиксируются здесь после согласования с владельцем (см. корневой `AGENTS.md`, раздел «Что читать перед задачей»). История деплоев, проверок и бэкапов — в [`docs/deploy-log.md`](../deploy-log.md).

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
| [0002](0002-wireguard-vps-tinyproxy.md) | WireGuard-хаб на VPS + tinyproxy (внешний доступ, прокси для Telegram) | Принято |
| [0003](0003-deepseek-primary-llm-v1.md) | DeepSeek (прямой API) — основной LLM v1, детерминированный fallback; локальная LLM отложена | Принято |
| [0004](0004-telegram-long-polling.md) | Telegram-канал: long polling через VPS-прокси, allowlist, только текст | Принято |
| [0005](0005-static-webchat-page.md) | Временная статическая страница веб-чата в backend до React UI | Принято |
| [0006](0006-frigate-snapshots.md) | Frigate: снапшоты включены при изначально выключенной записи; API 5000 не публикуется | Принято |
| [0007](0007-in-memory-conversations.md) | История диалога в памяти до PostgreSQL | Заменено ADR-0013 |
| [0008](0008-cloud-vision-allowlist.md) | Политика облачного vision: allowlist `CLOUD_VISION_CAMERAS`, по умолчанию пусто | Принято |
| [0009](0009-persistent-states-and-frigate-notifications.md) | Постоянные состояния (`app_states`, `watch_home`) и уведомления о детекциях Frigate (REST polling → Telegram, эпизоды 60 с: фото в начале + видео в конце, запись detect-потока, дедупликация в БД) | Принято |
| [0010](0010-camera-scenarios.md) | Сценарии камер: правила в PostgreSQL с web-CRUD, зоны из Frigate, dwell/cooldown, облачная vision-проверка после dwell (allowlist, бюджет), отдельный воркер `vision-scenarios` | Принято |
| [0011](0011-voice-notifications.md) | Голосовые уведомления сценариев: `voice-notifier` (Silero TTS v5) + хост-агент `voice_agent` через Unix-socket HTTP с Bearer-токеном; каналы доставки, `alice_connected`, идемпотентность | Принято |
| [0012](0012-notification-events.md) | Лента доставленных уведомлений `notification_events` (дедуп по `dedup_key`, атомарная запись при переходе в `sent`, retention 30 дней) и READ-инструмент `get_recent_notifications` | Принято |
| [0013](0013-shared-conversation-history.md) | Общая персистентная история диалога webchat и Telegram в PostgreSQL (`conversation_messages`, ключ `main`, деградация с `partial`); заменяет ADR-0007 | Принято |
| [0014](0014-local-voice-input.md) | Локальный голосовой ввод: `speech-worker` (openWakeWord ONNX + Silero VAD + GigaAM v4 через `onnx-asr`), общий Conversation Service, `voice_command_runs`; Home Assistant Container | Принято |
| [0015](0015-microphone-capture.md) | Захват аудио с USB-микрофона в локальный голосовой ввод: `speech-worker` читает PulseAudio-источник `ME6S` через `parec`, `StreamingSpeechSegmenter`, очередь/backoff, аудио только в RAM | Принято |
| [0016](0016-egg-tracking.md) | Учёт яиц в курятнике (`egg-tracker`): bird-события `coop`/зона `nest`, vision-подсчёт по подготовленному кадру, bootstrap/unchanged/collection/lay/pending, API `/api/coop/*` и вкладка «Курятник» | Принято |
