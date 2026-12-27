# AGENTS.md — infra (инфраструктура и развёртывание)

Правила для работы с Docker Compose и инфраструктурой. Общие правила — в корневом [AGENTS.md](../AGENTS.md); развёртывание — в [docs/deployment.md](../docs/deployment.md), оборудование и бюджет RAM — в [docs/hardware.md](../docs/hardware.md).

**Статус (актуально: 28.12.2026): развёрнуто и работает на сервере; серверные конфиги синхронизированы в этот каталог (включая сценарии камер).** В compose-проекте `ai-house` на сервере (`/srv/ai-house/app`, мини-ПК N150, Debian 13.8) фактически работают 7 сервисов: `eclipse-mosquitto:2.0.23` (порт 1883 публикуется на **всех интерфейсах хоста**, включая LAN и WireGuard; пользователь `frigate`, ACL `frigate/#`; healthcheck нет); `ghcr.io/blakeblackshear/frigate:0.18.4` (:8971 HTTPS с самоподписанным сертификатом; VAAPI + OpenVINO GPU, `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`; healthcheck встроен в образ — контейнер healthy; камеры `living_room`/`outdoor`: **`living_room` с 27.12.2026 переключён на main-поток `subtype=0` 1280×720, с 28.12.2026 detect 2560×1440 + per-camera `motion` (frame_height 200, threshold 25, contour_area 10, improve_contrast true) и `objects.filters` cat/dog (min_score 0.35, threshold 0.4, min_area 0.0008)** (бэкапы `pre-main-stream-20261227T160141Z` и `pre-catdetect-20261227T230914Z`; 28.12.2026 после рестарта поток работает — см. `docs/current-state.md`, раздел 3; 27.12.2026 RTSP-медиа были нестабильны — раздел 7), `outdoor` 640×720; 19 глобальных лейблов + стартовые `objects.filters`, у `living_room` на сервере свой per-camera `objects.track` 22 метки; запись включена — `record.enabled: true`, роли `[detect, record]`, пишутся detect-потоки, сегменты только вокруг событий, retention alerts/detections 10 дней; снапшоты включены, retain 7, quality 90; внутренний API :5000 не публикуется); `postgres:18.6-trixie` (контейнер `ai-house-postgres`; порт 5432 **не публикуется**, только docker-сеть; том `/srv/ai-house/data/postgresql`, healthcheck `pg_isready` в compose, `mem_limit: 512m`); `webchat` (сборка `./backend`, :8080, healthcheck `/api/health` в compose); `telegram-bot` (тот же образ, `python -m ai_house.telegram_bot`, без портов, healthcheck нет); `frigate-notifier` (тот же образ, `python -m ai_house.frigate_notifier`, без портов, `mem_limit: 192m`, healthcheck нет); `vision-scenarios` (тот же образ, `python -m ai_house.vision_scenarios`, сценарии камер, без портов, `mem_limit: 192m`, logging 10m×3, `depends_on` frigate started + postgres healthy, healthcheck нет; **задеплоен 27.12.2026**, парсер `data.box` исправлен и передеплоен 27.12.2026, исправления второго ревью вкладки «Отладка» передеплоены 27.12.2026, фактический замер RAM 35,43 МиБ / 192 МиБ; в БД 2 сценария владельца: `Впусти кота`, `Охрана растения`, инцидентов 0). В compose healthcheck настроен у `postgres` и `webchat` (у frigate — встроенный в образ; у mosquitto/telegram-bot/frigate-notifier/vision-scenarios — нет). Webchat/telegram-bot зависят от postgres (`service_healthy`) и frigate; notifier и vision-scenarios — от frigate + postgres (healthy). **`infra/compose.yaml` синхронизирован с серверным (7 сервисов); вкладка «Отладка» (журнал `debug_logs`, миграция 0007, API `/api/debug/logs`) и исправления её второго ревью (M1, m1–m5) задеплоены 27.12.2026; миграции на сервере 0001–0007 (`0006_camera_scenarios` и `0007_debug_logs` применены 27.12.2026), `.env` не менялся.** Внешний доступ — WireGuard-хаб на VPS (`10.77.0.1/24`, домашний сервер `10.77.0.2`, телефон `10.77.0.3`) + `tinyproxy` на VPS (`10.77.0.1:8888`, только `ConnectPort 443`, `Allow 10.77.0.2`) для доступа telegram-bot к `api.telegram.org`. **Compose-файл и конфиги сервера синхронизированы в этот каталог** (см. раздел «Структура каталога» ниже и [README.md](README.md)); `passwd` и `.env` — только на сервере, в репозиторий не входят. Home Assistant, Zigbee2MQTT, go2rtc, голосовой стек — не развёрнуты; регулярные бэкапы не настроены (есть разовые snapshot'ы для отката; последний — `/srv/ai-house/backups/pre-catdetect-20261227T230914Z/`: `compose.yaml`, `.env`, `frigate/config/config.yml`; предыдущие — `pre-debugfix-20261227T172454Z/` (`compose.yaml`, `.env`, `frigate-config.yml`, `backend.tar.gz`, дамп PostgreSQL `postgres.sql`), `pre-debuglogs-20261227T170852Z/` с дампом PostgreSQL, `pre-main-stream-20261227T160141Z/`, `pre-box-fix-20261227T151816Z/`, `pre-scenarios-20261227T150758Z/`). Всё ниже — целевые правила.

## Структура каталога (синхронизировано с сервером)

| Файл | Что это |
|---|---|
| `compose.yaml` | Production-версия compose-проекта `ai-house` (7 сервисов, включая `vision-scenarios`; синхронизирована с серверной версией, задеплоена 27.12.2026) |
| `frigate/config/config.example.yml` | Очищенный пример конфига Frigate 0.18.4: RTSP-учётные данные и MQTT-пароль заменены на плейсхолдеры `<RTSP_USER>`/`<RTSP_PASSWORD>`/`<MQTT_PASSWORD>`; пороги `objects.filters` — стартовые, подбираются по реальным кадрам; `living_room` — main-поток `subtype=0` + detect 2560×1440, per-camera `motion` и `objects.filters` cat/dog (синхронизировано 28.12.2026; зоны/переопределение `objects.track` на сервере в пример не дублируются) |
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
- Healthchecks — для всех долгоживущих сервисов; restart-политики (`restart: unless-stopped` или эквивалент). Сейчас в compose healthcheck задан у `postgres` и `webchat`; у `frigate` — встроенный в образ; у `mosquitto`/`telegram-bot`/`frigate-notifier`/`vision-scenarios` — целевое правило, ещё не выполнено.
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
