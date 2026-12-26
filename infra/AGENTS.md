# AGENTS.md — infra (инфраструктура и развёртывание)

Правила для работы с Docker Compose и инфраструктурой. Общие правила — в корневом [AGENTS.md](../AGENTS.md); развёртывание — в [docs/deployment.md](../docs/deployment.md), оборудование и бюджет RAM — в [docs/hardware.md](../docs/hardware.md).

**Статус (актуально: 26.12.2026): развёрнуто и работает на сервере; серверные конфиги пока не в репозитории.** В compose-проекте `ai-house` на сервере (`/srv/ai-house/app`, мини-ПК N150, Debian 13.8) фактически работают: `eclipse-mosquitto:2.0.23` (:1883, пользователь `frigate`, ACL `frigate/#`); `ghcr.io/blakeblackshear/frigate:0.18.4` (:8971 HTTPS с самоподписанным сертификатом; VAAPI + OpenVINO GPU, `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`; камеры `living_room`/`outdoor`; запись выключена, снапшоты включены, retention 7; внутренний API :5000 не публикуется); `webchat` (сборка `./backend`, :8080, healthcheck `/api/health`); `telegram-bot` (тот же образ, `python -m ai_house.telegram_bot`, без портов). Внешний доступ — WireGuard-хаб на VPS (`10.77.0.1/24`, домашний сервер `10.77.0.2`, телефон `10.77.0.3`) + `tinyproxy` на VPS (`10.77.0.1:8888`, только `ConnectPort 443`, `Allow 10.77.0.2`) для доступа telegram-bot к `api.telegram.org`. **Compose-файл, конфиги mosquitto/frigate и `.env` живут только на сервере и в репозиторий не синхронизированы** (синхронизация очищённых примеров — в очереди шагов, [../docs/current-state.md](../docs/current-state.md)). Home Assistant, Zigbee2MQTT, PostgreSQL, go2rtc, голосовой стек — не развёрнуты; бэкапы не настроены. Всё ниже — целевые правила.

## Docker Compose: базовые правила

- **Фиксировать теги образов; не использовать `latest` в production.** Обновление образа = осознанное изменение с проверкой.
- dev и prod — **раздельные compose-проекты** (разные имена проектов, каталоги, переменные). Обычные тесты не должны управлять prod-окружением.
- Данные сервера — в `/srv/ai-house/{app,data,media,models,logs,backups}`; тома монтируются оттуда. Ничего тяжёлого (медиа, модели, БД) — внутрь контейнеров и образов.
- Порядок запуска и зависимости: `depends_on` с условиями healthcheck — базовые зависимости (PostgreSQL, Mosquitto) стартуют раньше зависящих сервисов (AI House Core, HA, Z2M, Frigate, голосовой стек).
- Home Assistant Container = **без add-ons**: все сервисы (Mosquitto, Zigbee2MQTT, Frigate, go2rtc, Whisper, Piper и т.д.) — отдельными контейнерами; не пытаться «доставить add-on».

## Ресурсы и надёжность

- **Ограничения CPU/RAM для тяжёлых сервисов** (Frigate, llama.cpp, Whisper) — в рамках бюджета RAM сервера (~10–13,2 ГБ из 16 на весь стек, см. [docs/hardware.md](../docs/hardware.md)); иначе один сервис может положить остальные.
- Healthchecks — для всех долгоживущих сервисов; restart-политики (`restart: unless-stopped` или эквивалент).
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

Валидация compose-файлов и подобные проверки будут добавлены при появлении файлов. Сейчас — не выдумывайте команды и результаты проверок; в отчёте указывайте, что именно не проверено и почему.
