# AGENTS.md — infra (инфраструктура и развёртывание)

Правила для работы с Docker Compose и инфраструктурой. Общие правила — в корневом [AGENTS.md](../AGENTS.md); развёртывание — в [docs/deployment.md](../docs/deployment.md), оборудование и бюджет RAM — в [docs/hardware.md](../docs/hardware.md).

**Статус (актуально: 28.12.2026): развёрнуто и работает на сервере; серверные конфиги синхронизированы в этот каталог (включая сценарии камер и голосовой контур).** В compose-проекте `ai-house` на сервере (`/srv/ai-house/app`, мини-ПК Intel Core i3-7100U, 8 ГБ RAM / 7,7 GiB, 1,9 ТБ, Debian 13.8) фактически работают 10 сервисов: `eclipse-mosquitto:2.0.23` (порт 1883 публикуется на **всех интерфейсах хоста**, включая LAN и WireGuard; пользователь `frigate`, ACL `frigate/#`; healthcheck нет); `ghcr.io/blakeblackshear/frigate:0.18.4` (:8971 HTTPS с самоподписанным сертификатом; VAAPI + OpenVINO GPU, `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`; healthcheck встроен в образ — контейнер healthy; камеры `living_room`/`living_room_cat`/`outdoor`: **`living_room` с 27.12.2026 переключён на main-поток `subtype=0` 1280×720, detect 1280×720 (с 28.12.2026 кратковременно 2560×1440 с per-camera `motion`/`objects.filters` cat/dog — отменено в тот же день); `living_room_cat` (с 28.12.2026) — detect-only кроп окна через встроенный go2rtc (1620×480 @5fps, track cat/dog, motion 100/25/10/improve_contrast false, фильтры cat/dog 0.35/0.4/0.0008, зоны `cat_await`/`cat_plant` в координатах кропа)** (бэкапы `pre-main-stream-20261227T160141Z`, `pre-catdetect-20261227T230914Z`, `pre-catzoom-20261228T125039Z`; 28.12.2026 после рестарта потоки работают, нагрузка `frigate` 94–125% CPU / 1,35 GiB RAM — см. `docs/current-state.md`, раздел 3; 27.12.2026 RTSP-медиа были нестабильны — раздел 7), `outdoor` 640×720; 19 глобальных лейблов + стартовые `objects.filters`, у `living_room` на сервере свой per-camera `objects.track` 22 метки; запись включена — `record.enabled: true`, роли `[detect, record]` у `living_room`/`outdoor`, у `living_room_cat` только `[detect]`, пишутся detect-потоки, сегменты только вокруг событий, retention alerts/detections 10 дней; снапшоты включены, retain 7, quality 90; внутренний API :5000 не публикуется); `postgres:18.6-trixie` (контейнер `ai-house-postgres`; порт 5432 **не публикуется**, только docker-сеть; том `/srv/ai-house/data/postgresql`, healthcheck `pg_isready` в compose, `mem_limit: 512m`); `webchat` (сборка `./backend`, :8080, healthcheck `/api/health` в compose; с 28.12.2026 — том сокета `/srv/ai-house/data/voice-agent:/run/voice-agent` и `group_add: ["10002"]`); `telegram-bot` (тот же образ, `python -m ai_house.telegram_bot`, без портов, healthcheck нет); `frigate-notifier` (тот же образ, `python -m ai_house.frigate_notifier`, без портов, `mem_limit: 192m`, healthcheck нет); `vision-scenarios` (тот же образ, `python -m ai_house.vision_scenarios`, сценарии камер, без портов, `mem_limit: 192m`, logging 10m×3, `depends_on` frigate started + postgres healthy, healthcheck нет; **задеплоен 27.12.2026**, парсер `data.box` исправлен и передеплоен 27.12.2026, исправления второго ревью вкладки «Отладка» передеплоены 27.12.2026, фактический замер RAM 35,43 МиБ / 192 МиБ; в БД 2 сценария владельца: `Впусти кота`, `Охрана растения`, с 28.12.2026 у обоих `delivery_channels={telegram,voice}` (`actions=["telegram","voice"]`) и оба переведены на камеру `living_room_cat`; инцидентов 3 (1 expired dog 27.12, 2 rejected cat 28.12 10:03/10:08 UTC до перевода), доставок 0 — живое срабатывание на `living_room_cat` ещё не проверено); `voice-notifier` (образ `Dockerfile.voice` 1,65 ГБ, backend + torch CPU; `python -m ai_house.voice_notifier`; без портов, `mem_limit: 1536m`, `cpus: 1.0`, `tmpfs /tmp:128m`, `group_add: ["10002"]`, тома `/srv/ai-house/models:/models:ro` и `/srv/ai-house/data/voice-agent:/run/voice-agent`, `depends_on` postgres healthy, logging 10m×3, healthcheck нет; Silero TTS v5 `v5_6_ru`/`baya`/48 кГц/1 поток; **задеплоен 28.12.2026**, живая проверка тестовой фразы — владелец подтвердил слышимость; с 28.12.2026 обрабатывает также очередь озвучки ответов веб-чата `voice_messages` (миграция 0010, общий пайплайн `chat → scenario`), после загрузки Silero RAM 601,3 MiB / 1,5 GiB (39%), было 33,28 MiB / 1,5 GiB до загрузки, CPU ~0,2–0,5%, restarts=0; хост-агент `ai-house-voice-agent` — вне compose, `systemd --user` `house`, enabled/active, сокет `/srv/ai-house/data/voice-agent/agent.sock` 0660, каталог 2770 `house:voice-agent` GID 10002, `voice-agent.env` 600); **homeassistant** (`ghcr.io/home-assistant/home-assistant:2026.12.3`, `network_mode: host` — 8123 на всех интерфейсах хоста, без privileged, `mem_limit: 1024m`, `cpus: 1.0`, конфиг `/srv/ai-house/app/homeassistant/configuration.yaml` из примера без секретов; задеплоен 28.12.2026, running/healthy, restarts=0, RAM ~256–290 MiB; онбординг не выполнен, интеграции/MQTT/устройства не подключены); **speech-worker** (`Dockerfile.speech`, `python -m ai_house.speech_worker`, без портов, `mem_limit: 1024m`, `cpus: 1.0`, `tmpfs /tmp:64m`, тома `/srv/ai-house/models:/models:ro` и `/srv/ai-house/data/speech-worker:/run/speech-worker`, heartbeat-healthcheck; задеплоен 28.12.2026 с `SPEECH_ENABLED=false`, `SPEECH_BRAIN_MODE=deterministic`, `SPEECH_ENQUEUE_VOICE=false`, переменных `SPEECH_*` в `.env` нет; healthy, idle ~31,7 MiB, модели ~255 МБ проверены SHA-256; каталоги `speech-worker`/`inbox` должны принадлежать `10001:10001` — инцидент `PermissionError` heartbeat исправлен; синтетический benchmark/негативы пройдены, реальный микрофон/wake word/воспроизведение не проверялись). В compose healthcheck настроен у `postgres`, `webchat`, `homeassistant` (manifest.json) и `speech-worker` (heartbeat) (у frigate — встроенный в образ; у mosquitto/telegram-bot/frigate-notifier/vision-scenarios/voice-notifier — нет). Webchat/telegram-bot зависят от postgres (`service_healthy`) и frigate; notifier и vision-scenarios — от frigate + postgres (healthy); voice-notifier — от postgres (healthy). **`infra/compose.yaml` синхронизирован с серверным (10 сервисов, включая `homeassistant` и `speech-worker`); вкладка «Отладка» (журнал `debug_logs`, миграция 0007, API `/api/debug/logs`) и исправления её второго ревью (M1, m1–m5) задеплоены 27.12.2026, голосовой контур (`voice-notifier` + хост-агент, ADR-0011) задеплоен 28.12.2026; блок `LLM_SYSTEM_PROMPT_EXTRA` / общей истории `main` / озвучки чата / ленты уведомлений (`get_recent_notifications`) задеплоен 28.12.2026 (compose не менялся, 5 образов пересобраны, 5 сервисов пересозданы, 8 up, `webchat` healthy, restarts=0, `frigate`/`postgres`/`mosquitto` не перезапускались; бэкап `pre-chatvoice-20261228T093753Z`); миграции на сервере 0001–0013 (`0006_camera_scenarios`, `0007_debug_logs` — 27.12.2026; `0008_voice_delivery_channels`, `0009_alice_connection_state`, `0010_voice_messages`, `0011_conversation_messages`, `0012_notification_events`, `0013_voice_command_runs` — 28.12.2026), `.env` дополнен `VOICE_*` (`VOICE_NOTIFY_ENABLED=true`; `VOICE_AUDIO_SINK` удалён 28.12.2026 — опционален, не задан, sink ищется по MAC; 28.12.2026 добавлены `LLM_SYSTEM_PROMPT_EXTRA` (текст только на сервере) и `VOICE_CHAT_MAX_TEXT_LENGTH=1000`, подняты лимиты 180 с / 120 с / 16 МиБ, `VOICE_TTS_MAX_TEXT_LENGTH=500` оставлен; `voice-agent.env` без изменений, агент на дефолтах 180/120/16 МиБ), 28.12.2026 задеплоены правки CSS формы сценария и поиска sink по MAC (бэкап `pre-voicefix-20261228T075821Z`) и блок чат/история/лента (бэкап `pre-chatvoice-20261228T093753Z`).** Внешний доступ — WireGuard-хаб на VPS (`10.77.0.1/24`, домашний сервер `10.77.0.2`, телефон `10.77.0.3`) + `tinyproxy` на VPS (`10.77.0.1:8888`, только `ConnectPort 443`, `Allow 10.77.0.2`) для доступа telegram-bot к `api.telegram.org`. **Compose-файл и конфиги сервера синхронизированы в этот каталог** (см. раздел «Структура каталога» ниже и [README.md](README.md)); `passwd` и `.env` — только на сервере, в репозиторий не входят. Zigbee2MQTT, отдельный контейнер go2rtc (используется встроенный в Frigate go2rtc 1.9.14), Whisper/Wyoming, голосовые спутники — не развёрнуты; Home Assistant Container задеплоен 28.12.2026 (running/healthy, `network_mode: host`, онбординг не выполнен, интеграции/MQTT/устройства не подключены); локальный голосовой ввод `speech-worker` (GigaAM v4 + openWakeWord «Нафаня» + Silero VAD) задеплоен 28.12.2026, но выключен `SPEECH_ENABLED=false` и проверен только синтетикой (реальный микрофон/PipeWire/живой wake word/воспроизведение ответа не проверялись, своя wake-word модель не обучена); Silero TTS v5 + Bluetooth-колонка для голосовых уведомлений сценариев и озвучки чата — развёрнуты 28.12.2026; регулярные бэкапы не настроены (есть разовые snapshot'ы для отката; последние — `/srv/ai-house/backups/pre-speech-20261228T144524Z/` (`compose.yaml`, `.env`, `homeassistant/configuration.yaml`, `backend.tar.gz`, `postgres.sql`; права 600/700) и `/srv/ai-house/backups/pre-ha-20261228T141614Z/` (`compose.yaml`, `.env`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`); предыдущие — `pre-catzoom-20261228T125039Z/`: `compose.yaml`, `.env`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql`, `pre-chatvoice-20261228T093753Z/`: `compose.yaml`, `.env`, `voice-agent.env`, `frigate/config/config.yml`, `backend.tar.gz`, `postgres.sql` (28.12.2026), `pre-voicefix-20261228T075821Z/`: `compose.yaml`, `.env`, `voice-agent.env`, `backend.tar.gz` (~340K), `pre-voice-20261228T000318Z/`: `compose.yaml`, `.env`, `backend.tar.gz`, `postgres.sql` (~380K), `pre-catdetect-20261227T230914Z/` (`compose.yaml`, `.env`, `frigate/config/config.yml`), `pre-debugfix-20261227T172454Z/` (`compose.yaml`, `.env`, `frigate-config.yml`, `backend.tar.gz`, дамп PostgreSQL `postgres.sql`), `pre-debuglogs-20261227T170852Z/` с дампом PostgreSQL, `pre-main-stream-20261227T160141Z/`, `pre-box-fix-20261227T151816Z/`, `pre-scenarios-20261227T150758Z/`). Всё ниже — целевые правила.

## Структура каталога (синхронизировано с сервером)

| Файл | Что это |
|---|---|
| `compose.yaml` | Production-версия compose-проекта `ai-house` (10 сервисов, включая `vision-scenarios`, `voice-notifier`, `homeassistant` и `speech-worker`; синхронизирована с серверной версией, задеплоена 28.12.2026) |
| `frigate/config/config.example.yml` | Очищенный пример конфига Frigate 0.18.4: RTSP-учётные данные и MQTT-пароль заменены на плейсхолдеры `<RTSP_USER>`/`<RTSP_PASSWORD>`/`<MQTT_PASSWORD>`; пороги `objects.filters` — стартовые, подбираются по реальным кадрам; `living_room` — main-поток `subtype=0` + detect 1280×720 (апскейл 2560×1440 и per-camera `motion`/`filters` отменены 28.12.2026), встроенный `go2rtc` + камера `living_room_cat` (1620×480, зоны `cat_await`/`cat_plant`, track cat/dog) (синхронизировано 28.12.2026; зоны/переопределение `objects.track` `living_room` на сервере в пример не дублируются) |
| `mosquitto/config/mosquitto.conf` | Копия серверного конфига Mosquitto 2.0.23 |
| `mosquitto/config/acl` | ACL: пользователь `frigate`, `topic readwrite frigate/#` |
| [README.md](README.md) | Соотношение файлов с сервером, env-переменные новых сервисов, порядок внедрения изменений |

**НЕ коммитятся** (живут только на сервере): `mosquitto/config/passwd` (хэши паролей), `.env` (все секреты; в репозитории его заменяет [../backend/.env.example](../backend/.env.example)), фактический `frigate/config/config.yml` с учётными данными камер.

## Docker Compose: базовые правила

- **Фиксировать теги образов; не использовать `latest` в production.** Обновление образа = осознанное изменение с проверкой.
- dev и prod — **раздельные compose-проекты** (разные имена проектов, каталоги, переменные). Обычные тесты не должны управлять prod-окружением.
- Данные сервера — в `/srv/ai-house/{app,data,media,models,logs,backups}`; тома монтируются оттуда. Ничего тяжёлого (медиа, модели, БД) — внутрь контейнеров и образов.
- Порядок запуска и зависимости: `depends_on` с условиями healthcheck — базовые зависимости (PostgreSQL, Mosquitto) стартуют раньше зависящих сервисов (AI House Core, HA, Z2M, Frigate, голосовой стек).
- Home Assistant Container = **без add-ons**: все сервисы (Mosquitto, Zigbee2MQTT, Frigate, go2rtc, Whisper, Piper и т.д.) — отдельными контейнерами; не пытаться «доставить add-on».

## Ресурсы и надёжность

- **Ограничения CPU/RAM для тяжёлых сервисов** (Frigate, llama.cpp, Whisper) — в рамках бюджета RAM сервера (фактически **~7,7 GiB**; целевой стек ~10–13,2 ГБ не помещается, см. [docs/hardware.md](../docs/hardware.md)); иначе один сервис может положить остальные.
- Healthchecks — для всех долгоживущих сервисов; restart-политики (`restart: unless-stopped` или эквивалент). Сейчас в compose healthcheck задан у `postgres` и `webchat`; у `frigate` — встроенный в образ; у `mosquitto`/`telegram-bot`/`frigate-notifier`/`vision-scenarios`/`voice-notifier` — целевое правило, ещё не выполнено.
- Логирование: `logging: driver: json-file` с `max-size`/`max-file` **для каждого сервиса** (лимиты — по [docs/data-retention.md](../docs/data-retention.md)).

Пример фрагмента (принцип, без версий):

```yaml
services:
  example:
    image: "vendor/name:<фиксированный-тег>"
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    deploy:
      resources:
        limits:
          memory: 512M
    healthcheck:
      test: ["CMD", "<healthcheck-команда>"]
      interval: 30s
      timeout: 5s
```

## Безопасность

- Секреты — только через env-переменные/секрет-файлы; `.env` в `.gitignore`; в репозитории — только `.env.example` с безопасными значениями-плейсхолдерами.
- **Админ-порты наружу не публиковать**: админ-интерфейсы (HA, Frigate, Mosquitto, PostgreSQL, AI House Core dev-инструменты) — только во внутренней сети/через VPN-доступ к хосту.
- **Не монтировать Docker socket** в контейнеры без явной необходимости; если смонтирован — это критичный риск, требующий обоснования и фиксации в ADR.
- Сеть: сегментация Trusted/Servers/IoT/Cameras; камеры — без выхода в интернет; см. [docs/security.md](../docs/security.md).
- MQTT: отдельные учётные записи и ACL для каждого сервиса (см. [docs/mqtt-topics.md](../docs/mqtt-topics.md)).

## Эксплуатация и бэкапы

**Без подтверждения владельца запрещено**: перезапуск prod-сервисов, prod-миграции, деплой, изменение данных/томов, команды с `--force`, удаление бэкапов, изменение конфигурации безопасности.

Обновления (плановые): проверить бэкап → зафиксировать текущие версии → обновлять по одному сервису → проверка healthcheck и базовой функциональности; откат — к зафиксированной версии. Breaking changes образа/HA/Frigate — по их официальной документации.

Бэкапы (регулярно, по расписанию, **на другой физический носитель**, с **проверкой восстановления**):

- Home Assistant (конфигурация);
- конфигурация Zigbee2MQTT + **coordinator backup**;
- PostgreSQL (дампы);
- конфигурации AI House, сценарии, политики.

Подробная схема: [docs/deployment.md](../docs/deployment.md). Скрипты бэкапа/восстановления будут добавлены в `scripts/` при реализации.

## Проверки

Файлы каталога существуют; синтаксис YAML всех файлов проверен (Python + PyYAML, см. [README.md](README.md)). `docker compose config` на машине репозитория не запускался: docker недоступен в окружении разработки, а `build.context: ./backend` относительно `infra/` указывает на несуществующий `infra/backend` (пути верны только на сервере, где compose лежит в `/srv/ai-house/app`). Перед применением изменений на сервере владельцу стоит выполнить `docker compose config -q` уже в `/srv/ai-house/app`. Не выдумывайте результаты проверок; в отчёте указывайте, что именно не проверено и почему.
