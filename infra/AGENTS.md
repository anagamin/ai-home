# AGENTS.md — infra (инфраструктура и развёртывание)

Правила для работы с Docker Compose и инфраструктурой. Общие правила — в корневом [AGENTS.md](../AGENTS.md); развёртывание — в [docs/deployment.md](../docs/deployment.md), оборудование и бюджет RAM — в [docs/hardware.md](../docs/hardware.md), фактическое состояние сервера — в [docs/current-state.md](../docs/current-state.md).

## Структура каталога

| Файл | Что это |
|---|---|
| `compose.yaml` | Production-версия compose-проекта `ai-house` (синхронизируется с серверной копией; состав сервисов, порты и лимиты — только в файле) |
| `frigate/config/config.example.yml` | Очищенный пример конфига Frigate с плейсхолдерами вместо учётных данных; пороги `objects.filters` — стартовые, зоны и камеры синхронизируются с сервером (полные параметры — `docs/current-state.md`) |
| `mosquitto/config/mosquitto.conf` | Копия серверного конфига Mosquitto |
| `mosquitto/config/acl` | ACL: пользователь `frigate`, `topic readwrite frigate/#` |
| `voice-agent/ai-house-voice-agent.service` | systemd --user юнит хост-агента (`python3 -m ai_house.voice_agent`, пользователь `house`, Unix-сокет) |
| `voice-agent/README.md` | Установка хост-агента: общий GID 10002, каталог сокета `2770`, `voice-agent.env`, проверка `curl --unix-socket` |
| `homeassistant/configuration.example.yaml` | Пример `configuration.yaml` для Home Assistant Container (базовый UI, без секретов/интеграций/MQTT/устройств) |
| `models/speech-models.json` | Манифест локальных ONNX-моделей голосового ввода (URL, ревизия, размер, SHA-256, целевые пути; весов в git нет) |
| `../scripts/fetch_speech_models.sh` | Скачивание и SHA-256-проверка моделей из манифеста |
| [README.md](README.md) | Руководство по файлам инфраструктуры, сервисам, env и порядку внедрения |

**НЕ коммитятся** (живут только на сервере): `mosquitto/config/passwd` (хэши паролей), `.env` (все секреты; в репозитории его заменяет [../backend/.env.example](../backend/.env.example)), фактический `frigate/config/config.yml` с учётными данными камер.

## Docker Compose: базовые правила

- **Фиксировать теги образов; не использовать `latest` в production.** Обновление образа = осознанное изменение с проверкой.
- dev и prod — **раздельные compose-проекты** (разные имена проектов, каталоги, переменные). Обычные тесты не должны управлять prod-окружением.
- Данные сервера — в `/srv/ai-house/{app,data,media,models,logs,backups}`; тома монтируются оттуда. Ничего тяжёлого (медиа, модели, БД) — внутрь контейнеров и образов.
- Порядок запуска и зависимости: `depends_on` с условиями healthcheck — базовые зависимости (PostgreSQL, Mosquitto) стартуют раньше зависящих сервисов (AI House Core, HA, Z2M, Frigate, голосовой стек).
- Home Assistant Container = **без add-ons**: все сервисы (Mosquitto, Zigbee2MQTT, Frigate, go2rtc, Whisper, Piper и т.д.) — отдельными контейнерами; не пытаться «доставить add-on».

## Ресурсы и надёжность

- **Ограничения CPU/RAM для тяжёлых сервисов** (Frigate, llama.cpp, Whisper) — в рамках бюджета RAM сервера (фактически **~7,7 GiB**; целевой стек ~10–13,2 ГБ не помещается, см. [docs/hardware.md](../docs/hardware.md)); иначе один сервис может положить остальные. Фактические лимиты и порты сервисов — в `compose.yaml`.
- Healthchecks — для всех долгоживущих сервисов; restart-политики (`restart: unless-stopped` или эквивалент). Текущий набор healthcheck'ов — в `compose.yaml`; для сервисов без healthcheck его стоит добавить при доработке.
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

Файлы каталога существуют; синтаксис YAML всех файлов проверяется Python + PyYAML (см. [README.md](README.md)). `docker compose config` на машине репозитория не запускается: docker недоступен в окружении разработки, а `build.context: ./backend` относительно `infra/` указывает на несуществующий `infra/backend` (пути верны только на сервере, где compose лежит в `/srv/ai-house/app`). Перед применением изменений на сервере владельцу стоит выполнить `docker compose config -q` уже в `/srv/ai-house/app`. Не выдумывайте результаты проверок; в отчёте указывайте, что именно не проверено и почему.
