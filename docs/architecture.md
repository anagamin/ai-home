# Архитектура AI House

> **Статус: целевая архитектура; реализован минимальный вертикальный срез.** Этот документ описывает целевую архитектуру. Фактическое состояние — в `docs/current-state.md`. Ниже — раздел «Текущее состояние реализации» с осознанными отклонениями среза от цели.

## 0. Текущее состояние реализации

Фактическое состояние (адреса, порты, env, очередь шагов, открытые пункты) — [`docs/current-state.md`](current-state.md); история деплоев и проверок — [`docs/deploy-log.md`](deploy-log.md). Ниже — отклонения текущего среза от целевой архитектуры.

1. **Облачная LLM DeepSeek — основной мозг v1**, детерминированный разбор — fallback (целевой порядок обратный; локальная LLM отложена, ADR-0003). Сбой LLM → детерминированный ответ или честная ошибка.
2. **Telegram ходит в Bot API через tinyproxy на VPS** за WireGuard; внешний доступ к чату/Frigate — через WireGuard-хаб на VPS (ADR-0002, ADR-0004).
3. **Статическая страница вместо React Web UI** (ADR-0005): вкладки «Чат» (озвучка), «Состояния», «Камеры», «Сценарии», «Курятник», «Отладка»; React — целевой.
4. **Общая история webchat и Telegram в PostgreSQL** (`conversation_messages`, ключ `main`, последние 12 сообщений за 24 ч, retention 30 дней, деградация `partial`; ADR-0013) заменяет in-memory ADR-0007; `InMemoryConversationStore` — только тесты/явная инъекция.
5. **Frigate**: 4 камеры (`living_room`, `living_room_cat` — detect-only кроп окна через встроенный go2rtc, `outdoor`, `coop`); снапшоты и запись detect-потоков вокруг событий включены (ADR-0006, ADR-0009), API `:5000` наружу не публикуется; 19 глобальных лейблов (без `truck`), motion masks не настроены; параметры — `infra/frigate/config/config.example.yml` и `current-state.md`.
6. **Облачный vision** — только камеры из `CLOUD_VISION_CAMERAS` (ADR-0008, ADR-0010): `describe_camera` — один кадр по запросу; сценарии — полный кадр события после dwell в пределах почасового бюджета; фото в Telegram — кроп по bbox (fallback — полный снимок).
7. **Tool Registry неполный**: пять типизированных инструментов (подробнее §8); без generic-доступа; аудит/риски в БД — целевое.
8. **Backend не использует MQTT**: Frigate публикует счётчики в Mosquitto, AI House работает с Frigate по REST. Уведомления — воркер `frigate-notifier` (REST-опрос, эпизоды 60 с: фото в начале + видео в конце, дедупликация/ретраи в PostgreSQL, ADR-0009).
9. **Fallback состояний**: детерминированный разбор команд слежения работает без LLM; при недоступной БД — честное «состояние неизвестно».
10. **Сценарии камер** (ADR-0010): правила в PostgreSQL, CRUD `/api/scenarios`, зоны из Frigate, dwell по накопленным зонам события (выход из зоны внутри события не виден), атомарный cooldown, опциональная vision-проверка в фоне, воркер `vision-scenarios` независим от `watch_home`; каналы `telegram`/`voice` (ADR-0011).
11. **Журнал отладки**: `debug_logs` в PostgreSQL, fail-safe `DebugLogger` (таймаут ~0.5 с, дедупликация, `details` ≤16 КиБ), API `GET /api/debug/logs` (cookie-auth, фильтры, курсор), очистка 30 дней; секреты/изображения/`chat_id` не логируются.
12. **Лента `notification_events`** (ADR-0012): одна запись на логическое уведомление (сценарий/голос чата/Frigate), дедуп по `dedup_key`, атомарно с `sent`, без backfill; READ-инструмент `get_recent_notifications`; текст — недоверенные данные.
13. **Озвучка чата**: чекбокс «Озвучивать ответ голосом» → `POST /api/chat` с `speak: true`, очередь `voice_messages`; `voice-notifier` обрабатывает чат и сценарии общим пайплайном; `alice_connected=false` → `cancelled/voice_disabled`.
14. **Голосовой контур сценариев** (ADR-0011): `voice-notifier` + хост-агент `voice_agent` (systemd --user, Unix-socket HTTP с Bearer, `bluetoothctl`/`pw-play`, connect-before-play), каналы `telegram`/`voice`, `alice_connected`; Silero TTS v5 локально.
15. **Локальный голосовой ввод** (ADR-0014, ADR-0015): `speech-worker` (openWakeWord + Silero VAD + GigaAM v4 ONNX), источники `microphone` (`ME6S`, `parec`) и `inbox`, общий Conversation Service, `voice_command_runs`; Home Assistant Container; фактические `SPEECH_*` — `current-state.md` §5.
16. **Учёт яиц** (ADR-0016): `egg-tracker`, таблицы `coop_*`, vision-подсчёт по подготовленному кадру, API `/api/coop/*` и вкладка «Курятник».
17. **Нет Zigbee2MQTT, локальной LLM, Whisper/Wyoming, спутников, React, Workflow Engine** — целевые компоненты.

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

Мини-ПК **Intel Core i3-7100U (2 ядра/4 потока, 2.4 ГГц)**, встроенная графика Intel (без дискретной видеокарты). ОС — Debian 13.8, Docker Engine + Docker Compose, доступ по SSH. **Фактические ресурсы: 8 ГБ RAM (в системе 7,7 GiB, доступно ~5,3 GiB, + swap 7,9 GiB) и 1,9 ТБ диска** (подробности — `docs/hardware.md`).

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

**Текущее состояние:** полный Tool Registry (уровни риска/права/аудит `tool_calls`/`audit_log` в БД) не реализован. LLM доступны пять типизированных инструментов: `count_people` (READ — активные события `person` во Frigate), `describe_camera` (READ — кадр камеры, allowlist `CLOUD_VISION_CAMERAS`), `get_home_states` (READ — состояния из `app_states`), `set_watch_home` (LOW — **установка значения, не toggle**; возвращает фактическое состояние) и `get_recent_notifications` (READ — лента доставленных уведомлений `notification_events`). Аргументы валидируются повторно; generic-доступа нет. Для состояний есть детерминированный fallback без LLM (раздел 0, п. 9).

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

- Голосовая инфраструктура — Home Assistant Assist + **Wyoming Protocol**; спутники с привязкой к помещению (`area_id`), языку и устройству вывода хранятся в Capability Registry. Цепочка: wake word → VAD → STT → AI House Core → TTS → колонка.
- **TTS текущего среза — Silero TTS v5 (`v5_6_ru`, голос `baya`) вместо Piper** (ADR-0011): локальный синтез в `voice-notifier` (torch CPU, модель вне образа, 48 кГц, 1 поток). Голосовые уведомления сценариев и озвучка ответов веб-чата идут на Bluetooth-колонку через хост-агент `voice_agent` (`bluetoothctl` + PipeWire `pw-play --target=<sink>`, connect-before-play, Unix-socket HTTP с Bearer-токеном; `alice_connected` — желаемое состояние); тексты в облако не уходят. Целевой Wyoming-стек и спутники — позже; Piper остаётся историческим кандидатом.
- Ответ для голоса — краткий (`speech`), полный текст — для чата/Web.

### 9.1. Локальный голосовой ввод (ADR-0014, ADR-0015)

- **Контейнер `speech-worker`** (`backend/Dockerfile.speech`, `python -m ai_house.speech_worker`, без портов/MQTT/Wyoming): Python 3.13 + `onnxruntime`, `onnx-asr`, `numpy`, `soxr`, без torch/ffmpeg; модели монтируются `/models:ro`, `HF_HUB_OFFLINE=1`; параметры контейнера — `infra/compose.yaml`.
- **Пайплайн (`speech_pipeline.py`)**: PCM16 mono 16 кГц → wake word openWakeWord ONNX кадрами 80 мс → Silero VAD ONNX (предбуфер 300 мс, пауза 700 мс, речь 200 мс–15 с) → STT GigaAM v4 E2E CTC INT8 ONNX (`onnx-asr`; v3 — fallback в манифесте) → текст. Ресемплинг в 16 кГц только через `soxr`; лимиты 30 с / 16 МиБ; параллельный inference запрещён (busy); статусы `ok`/`no_wake`/`no_speech`/`empty_transcript`; аудио в БД/логи не попадает.
- **Контракты**: `audio_io.py`, `wake_word.py`, `vad.py`, `stt.py`, `speech_pipeline.py`, `voice_command_runs.py`, `speech_worker.py`, `speech_benchmark.py`; для микрофона — `speech_microphone.py` (`MicrophoneSpeechSource`) и `StreamingSpeechSegmenter` (ADR-0015).
- **Conversation Service (`conversation_service.py`)**: общий сценарий «текст → `answer_with_ai` (ключ `main`) → опционально `voice_messages`» для webchat, Telegram и speech-worker; ответ ставится в `voice_messages` (`source="speech"`) только при `SPEECH_ENQUEUE_VOICE=true`; озвучка — `voice-notifier` (`notification_events` `source=chat_voice`).
- **Учёт (`voice_command_runs`)**: `source` (`synthetic`/`file`/`microphone`), `status`, модели, `transcript`, `reply`, `answer_status`, `voice_message_id`, `error`, длительности и `latency_ms`; аудио нет; повтор `id` идемпотентен; очистка по `SPEECH_RETENTION_DAYS` и `.wav.done`/`.wav.failed` в inbox.
- **Источники аудио** (`SpeechAudioSource`): `microphone` (PulseAudio/`parec`, явный источник `ME6S`, кадры 80 мс, очередь, таймаут чтения, backoff 1→30 с, `degraded`-heartbeat) и `inbox` (`DirectorySpeechSource`: WAV после стабильности размера, `.tmp`/скрытые игнорируются, retry/backoff, `.done`/`.failed`, graceful shutdown). Поддержка `SPEECH_ENABLED`, `SPEECH_BRAIN_MODE` (`deterministic` — без облачной LLM, `normal` — явный LLM-путь) и фактические значения сервера — `current-state.md` §5. `speech_benchmark` по умолчанию изолирован (`deterministic`, история в памяти); opt-in `--record-db`/`--enqueue-voice`/`--llm`.
- **Home Assistant**: контейнер `homeassistant` (HA Container, `network_mode: host`, без privileged, пример `infra/homeassistant/configuration.example.yaml` без секретов); при host-сети слушает 8123 на всех интерфейсах — ограничивать файрволом/NAT/сетью; онбординг/интеграции/MQTT/устройства не выполнены (фактическое — `current-state.md`). См. `docs/decisions/0014-local-voice-input.md`.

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

### 10.4. Учёт яиц в курятнике (ADR-0016)

- **Воркер `egg-tracker`** (`python -m ai_house.egg_tracker`, отдельный сервис compose, `mem_limit: 192m`, том `/srv/ai-house/data/eggs:rw`; `webchat` монтирует тот же каталог `:ro`): опрашивает Frigate bird-события камеры `coop` (`EGG_CAMERA`, зона `nest` в `frigate/config/config.yml`), записывает визиты и их снимки, после тишины `EGG_QUIET_SECONDS` (120 с) только по nest-событиям и по триггерам (новый визит, простой `EGG_IDLE_COUNT_HOURS`, ночной пересчёт `EGG_NIGHT_RECOUNT_HOUR`) отправляет подготовленный кадр из свежего `latest.jpg` в облачную vision-модель (`AIProvider.analyze_image`, камера должна входить в `CLOUD_VISION_CAMERAS`, почасовой бюджет `EGG_MAX_VISION_CALLS_PER_HOUR`): кроп зоны `nest` по относительным координатам `EGG_VISION_CROP` (пусто — полный кадр) и ресайз по большей стороне `EGG_VISION_MAX_SIDE` без увеличения; полный нормализованный кадр по-прежнему сохраняется как `count_<uuid>.jpg` для UI. События вне `nest` двигают курсор, но не создают визит и не сдвигают quiet; активное nest-событие блокирует подсчёт только до `start_time + quiet`. Ответ — строгий JSON из 5 полей (`hen_present`, `occluded`, `eggs`, `confidence`, `reason`); правила: bootstrap задаёт baseline, уменьшение — авто-сбор, рост — вторая vision-проверка и при согласии кладка, при разногласии/низкой уверенности — одна pending-проверка до решения человека; достоверный рост при `hen_present`/`occluded` сразу создаёт pending (без второй проверки), равенство/уменьшение/низкая уверенность при перекрытии — `ignored`.
- **API и UI:** `GET /api/coop/overview` (включая `visits` — до 12 последних визитов с `photo_url` или `null`), `POST /api/coop/collected`, `POST /api/coop/pending/{id}/confirm`, `GET /api/coop/photos/{name}` (cookie-auth, `Cache-Control: no-store`, фото только по шаблону `visit_/count_<uuid>.jpg`, иначе 404); вкладка «Курятник» в `static/index.html` (сводка, «Собрал яйца», pending-проверка, «Последние визиты», недавние кладки, история по дням; чистая логика `AIHouseCoopLogic`).
- **Таблицы (миграция `0014_eggs`):** `coop_visits` (визиты по `frigate_event_id`), `coop_egg_counts` (попытки подсчёта: `status` `accepted/pending/rejected/ignored`, `outcome` `lay/collection/unchanged/unknown`, `raw jsonb`, `photo_file`, `verification_of`), `coop_egg_state` (одна строка: baseline/счётчики/`dirty`/`pending_count_id`/курсор/`next_count_at`), `coop_lay_events`, `coop_collections` (`manual`/`auto`), `coop_daily_stats` (бессрочно; сырые записи и фото — 30 дней `EGG_RETENTION_DAYS`). Фото — `/srv/ai-house/data/eggs` (владелец `10001:10001`, `750`).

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

**Фактически созданные таблицы (миграции `0001–0014`, инструмент `python -m ai_house.migrate`; 0003 — служебная правка DEFAULT; подробнее — ниже):**

| Таблица | Назначение |
|---|---|
| `schema_migrations` | Учёт применённых миграций (sha256-checksum, advisory lock, forward-only, идемпотентный запуск) |
| `app_states` | Постоянные состояния дома: `key PK`, `value_type CHECK IN ('boolean')`, `value jsonb`, `updated_at`, `CHECK jsonb_typeof(value)=value_type`. Реестр ключей — в коде (`states.py`), произвольные ключи запрещены; ключи `watch_home`, `alice_connected` |
| `frigate_event_receipts` | Дедупликация событий Frigate: решение по событию (queued — отметка для аудита, не блокирует / watch_disabled / stale / unsupported / false_positive — терминальные, блокируют повторную обработку) |
| `frigate_event_episodes` | Эпизоды событий (миграция 0004): длинное событие разбито по `FRIGATE_NOTIFY_EVENT_MAX_SECONDS` (60 с); `episode_id = "<event_id>:<index>"`, started_at/ended_at (epoch seconds UTC), статусы open/closed, причины закрытия event_ended / max_duration / watch_disabled |
| `frigate_media_deliveries` | Доставки фото/видео эпизодов одному chat_id (миграция 0004): kind photo/video, pending/sent/failed/cancelled, attempts, next_attempt_at, last_error |
| `frigate_notification_cursor` | Курсор опроса Frigate (при первом запуске = текущее время, история не уведомляется) |

Остальные таблицы из списка ниже — **целевые и пока не созданы** (схема уточняется при реализации):

`areas`, `devices`, `capabilities`, `sensor_measurements`, `sensor_hourly_stats`, `sensor_daily_stats`, `events`, `workflow_runs`, `workflow_steps`, `vision_detections`, `vision_tracks`, `heatmap_cells`, `conversations`, `messages`, `tool_calls`, `ai_requests`, `ai_usage`, `notifications`, `media_files`, `users`, `permissions`, `audit_log`.

**Сценарии камер (миграция `0006_camera_scenarios`):** `camera_scenarios` (камера/зона/метки, dwell/cooldown, `action`, `vision_prompt`, `notification_template`, `config_version`, `last_triggered_at`), `camera_scenario_incidents` (dwell/vision-статусы, bbox, результат vision, уникальность `(scenario_id, event_id)`), `camera_scenario_deliveries` (канал, `chat_id`, статус, попытки, backoff; каскад с инцидентом).

**Голосовой контур (миграции `0008_voice_delivery_channels`, `0009_alice_connection_state`):** `camera_scenarios.delivery_channels text[]` (`telegram`/`voice`, backfill `notify → {telegram}`, `counter → {}`), `camera_scenario_deliveries` с `id uuid PK`, nullable `chat_id`, `UNIQUE NULLS NOT DISTINCT (incident_id, channel, chat_id)`; `app_states` — ключ `alice_connected` (boolean, `false` по умолчанию, `llm_writable=false`).

**История диалогов (миграция `0011_conversation_messages`; ADR-0013):** `conversation_messages` (`id bigint identity PK`, `conversation_key` 1..64, `role` `user`/`assistant`, `content` 1..20000, `created_at timestamptz`), индексы `(conversation_key, id DESC)` и `(created_at)`; ключ `main`, контекст — последние 12 сообщений за 24 ч, хранение/очистка `CONVERSATION_RETENTION_DAYS` (1..365, по умолчанию 30 дней). Сбой чтения/записи не ломает ответ: чтение — ответ без истории и `ok → partial`, запись — `ok → partial`; `partial`/`error` не меняются.

**Очередь озвучки ответов веб-чата (миграция `0010_voice_messages`):** `voice_messages` (`id uuid PK`, `source` 1..32, `text` 1..5000 — нормализованный/обрезанный текст до `VOICE_CHAT_MAX_TEXT_LENGTH` = 1000; сценарии идут через `delivery_channels` с лимитом `VOICE_TTS_MAX_TEXT_LENGTH` = 500; `status` `pending`/`sent`/`failed`/`cancelled`, `attempts`, `next_attempt_at`, `last_error` ≤500, `created_at`, `sent_at`), индексы `(status, next_attempt_at, created_at, id)`, `(created_at)`. `POST /api/chat` с `speak: true` озвучивает только ответы `ok`/`partial` с текстом: нормализует/обрезает (`truncated`) и ставит `source='webchat'` в очередь (`queued`); ошибка БД — `enqueue_failed` без поломки ответа; при выключенном голосе — `disabled`, для `error`/пустого — `not_applicable`; без `speak` поля `voice` нет. `voice-notifier` обрабатывает чат и voice-доставки сценариев общим пайплайном, чередуя `chat/scenario` (до 5 chat и 10 scenario за цикл, FIFO, без параллельного `play_wav`); возраст чата — `VOICE_CHAT_MAX_AGE_SECONDS` (120 с, `failed/voice_chat_expired`), при `alice_connected=false` — `cancelled/voice_disabled`. Очистка удаляет только терминальные `sent/failed/cancelled` старше `VOICE_MESSAGE_RETENTION_DAYS` (30 дней) при старте и раз в час; `pending` разбирает воркер по max age/retry. Лимиты WAV: 120 с / 16 МиБ; воспроизведение 180 с.

**Учёт запусков голосового ввода (миграция `0013_voice_command_runs`; ADR-0014):** `voice_command_runs` (`id uuid PK`, `source` `synthetic`/`file`/`microphone`, `status` `ok`/`no_wake`/`no_speech`/`empty_transcript`/`error`, модели, `transcript`, `reply`, `answer_status`, `voice_message_id`, `error`, `wake_score`, длительности/`latency_ms jsonb`, `created_at`); аудио не хранится; повтор `id` идемпотентен; retention 30 дней (`SPEECH_RETENTION_DAYS`), очистка `speech-worker` при старте и раз в час, также `.wav.done`/`.wav.failed` старше retention.

**Учёт яиц в курятнике (миграция `0014_eggs`; ADR-0016):** `coop_visits` (`frigate_event_id UNIQUE`, камера, `started_at`/`ended_at`, `has_snapshot`, `photo_file`, попытки докачки), `coop_egg_counts` (`id uuid PK`, `counted_at`, `eggs`, `confidence`, `hen_present`, `occluded`, `reason`, `error`, `raw jsonb`, `status` `accepted/pending/rejected/ignored`, `outcome` `lay/collection/unchanged/unknown`, `delta`, `current_before`, `photo_file`, `visit_id`, `verification_of`, `completed_at`), `coop_egg_state` (`id=1`: `initialized`, `current_eggs`, `laid_today`, `day`, `dirty`, `pending_count_id`, `last_count_at`, `last_visit_end_at`, `next_count_at`, `night_recount_day`/`night_attempts`/`night_attempt_day`, `event_cursor_start_at`, `updated_at`), `coop_lay_events`, `coop_collections` (`manual`/`auto`), `coop_daily_stats` (`day` PK, `laid_count`, `final_eggs` — бессрочно); частичный UNIQUE допускает не более одной pending-проверки; очистка старше `EGG_RETENTION_DAYS` (30 дней) — `egg-tracker` раз в сутки (фото `visit_/count_<uuid>.jpg` в `/srv/ai-house/data/eggs` — без ссылок в БД).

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

Объёмы медиа, пороги диска и расчёты — `docs/data-retention.md`; фактически Frigate пишет сегменты вокруг событий по detect-потокам (retention alerts/detections 10 дней). Медиа — в файловом хранилище, в БД — только метаданные (`media_files`).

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

1. Модели камер (4 работают; марки неизвестны); соответствие ffprobe-потоков камерам; нормализация `detect.width/height`.
2. Zigbee-координатор и устройства — ещё не куплены.
3. Расстояния до курятника/свинарника; наличие Ethernet/Wi-Fi на объектах.
4. Голосовые устройства: спутники не куплены (есть BT-колонка и USB-микрофон `ME6S`); своя wake-word модель не обучена.
5. Возможность дополнительного накопителя (HDD/NAS) — для видео и бэкапов.
6. Нужна ли постоянная видеозапись или достаточно записи по событиям.
7. ~~Допустимость передачи снимков камер в облако~~ — решено: allowlist `CLOUD_VISION_CAMERAS` (фактический список — `current-state.md` §5; ADR-0008); пересматривать при добавлении новых камер.

Актуальный список с фактами — `docs/current-state.md`, контекст — `docs/hardware.md`.

## 20. Источники

- Home Assistant: [installation](https://www.home-assistant.io/installation/), [local voice assistant (voice_remote_local_assistant)](https://www.home-assistant.io/voice_control/voice_remote_local_assistant/), [Wyoming](https://www.home-assistant.io/integrations/wyoming/), [statistics](https://www.home-assistant.io/integrations/statistics/)
- Zigbee2MQTT: [adapters](https://www.zigbee2mqtt.io/guide/adapters/)
- Frigate: [camera setup](https://docs.frigate.video/configuration/camera_setup), [hardware acceleration](https://docs.frigate.video/configuration/hardware_acceleration)
- DeepSeek: [API docs](https://api-docs.deepseek.com/), [pricing](https://api-docs.deepseek.com/quick_start/pricing)
- llama.cpp: [github.com/ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp)
- Qwen3-1.7B-GGUF: [huggingface.co/Qwen/Qwen3-1.7B-GGUF](https://huggingface.co/Qwen/Qwen3-1.7B-GGUF)
- OpenCode rules (AGENTS.md): [opencode.ai/docs/rules](https://opencode.ai/docs/rules/)
