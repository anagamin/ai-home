# Развёртывание

> **Статус: минимальный срез развёрнут и работает.** На сервере работают Mosquitto, Frigate, webchat и telegram-bot; бэкапы, HA, Z2M, PostgreSQL, локальная LLM и голосовой стек — ещё нет. Полная сводка фактов — `docs/current-state.md`; ниже — фактическое состояние и целевая схема.

## 0. Фактическое состояние (декабрь 2026)

- **Сервер**: мини-ПК Intel N150, Debian 13.8, hostname `aihouse`, LAN IP `192.168.1.89`, пользователь `house`; SSH по ключам; Docker Engine + Compose; часы Europe/Moscow; данные в `/srv/ai-house`.
- **Работает** (compose-проект `ai-house` в `/srv/ai-house/app`; **compose.yaml, `mosquitto/config/*`, `frigate/config/config.yml` и `.env` живут только на сервере, в репозиторий не синхронизированы** — синхронизация очищенных примеров в очереди шагов):
  - `mosquitto` — `eclipse-mosquitto:2.0.23`, порт 1883 (LAN), данные в `/srv/ai-house/data/mosquitto`; MQTT-пользователь `frigate`, ACL `readwrite frigate/#`.
  - `frigate` — `ghcr.io/blakeblackshear/frigate:0.18.4`, порт 8971 (HTTPS, самоподписанный сертификат), device `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`, VAAPI (`preset-vaapi`) + OpenVINO GPU; камеры `living_room` (зал) и `outdoor` (улица); детекция `person` и MQTT-счётчики работают; `record.enabled: false`, `snapshots.enabled: true`, `retain.default: 7` (снапшоты включены ради событий — без них `/api/events` пуст). Внутренний API `http://frigate:5000` (без auth) доступен только внутри docker-сети, порт не публикуется.
  - `webchat` — сборка `./backend`, порт 8080, `env_file: .env`, healthcheck `/api/health`. Доступ: LAN `http://192.168.1.89:8080`, VPN `http://10.77.0.2:8080`.
  - `telegram-bot` — сборка `./backend`, `command: ["python", "-m", "ai_house.telegram_bot"]`, без портов, `env_file: .env`; long polling через прокси VPS; работает (проверено владельцем).
- **VPS (внешний доступ)**: Ubuntu 24.04, публичный IP `185.92.74.135`. WireGuard-хаб `wg0` `10.77.0.1/24` (ListenPort 51820, `ip_forward=1`, iptables `wg0→wg0 ACCEPT`); пиры: домашний сервер `10.77.0.2/32` (`AllowedIPs 10.77.0.0/24`, `PersistentKeepalive 25`), телефон `10.77.0.3/32` (split tunnel — только `10.77.0.0/24`). На VPS также `tinyproxy` (порт 8888, `Listen 10.77.0.1`, `Allow 10.77.0.2`, `ConnectPort 443`) — через него telegram-bot ходит в `api.telegram.org` (`TELEGRAM_PROXY_URL=http://10.77.0.1:8888`). С телефона по VPN доступны веб-чат (`http://10.77.0.2:8080`) и Frigate (`https://10.77.0.2:8971`).
- **Env на сервере** (`/srv/ai-house/app/.env`): имена и безопасные значения — в `docs/current-state.md` (раздел 5), полный аннотированный список — в [backend/.env.example](../backend/.env.example). Секреты — только на сервере.
- **Нет**: Home Assistant, Zigbee2MQTT, PostgreSQL, go2rtc, локальной LLM, голосового стека; **бэкапы не настроены**. Нагрузочные тесты не проводились. git в репозитории не инициализирован.

### 0.1. Порядок обновления backend на сервере (выполняет владелец)

1. Скопировать изменённые файлы `backend/` на сервер (например, `scp` в `/srv/ai-house/app/backend/`).
2. При необходимости обновить `/srv/ai-house/app/.env` (новые переменные — сначала добавить в `backend/.env.example` в репозитории).
3. Пересобрать и перезапустить зависящие сервисы (по одному, с проверкой healthcheck после каждого):

   ```bash
   cd /srv/ai-house/app
   docker compose up -d --build --force-recreate webchat telegram-bot
   ```

4. Проверить: `GET /api/health` у webchat; логи `docker compose logs -f telegram-bot` (токена в логах быть не должно).

Изменения серверных конфигов (compose, mosquitto, frigate) — только владелец; после стабилизации синхронизировать очищенные копии в репозиторий (`infra/`).

## 1. Целевая платформа

- **ОС**: Debian Minimal на мини-ПК Intel N150 (16 ГБ RAM, SSD 512 ГБ) — фактически установлена Debian 13.8 (см. раздел 0).
- **Контейнеры**: Docker Engine + Docker Compose.
- **Доступ**: SSH по ключам (парольный вход отключён); удалённый доступ — через VPN.
- Обновления ОС и образов — плановые, с проверкой бэкапов перед обновлением.

## 2. Home Assistant Container

- HA Container — **без add-ons**. Все сервисы (Mosquitto, Zigbee2MQTT, Frigate, go2rtc, faster-whisper, Piper и т.д.) — **отдельными контейнерами**, скоординированными через Docker Compose.
- Конфигурация HA — в `/srv/ai-house/app/homeassistant` (том контейнера).

## 3. Каталоги на сервере

```
/srv/ai-house/
├── app/        # конфигурации приложений (HA и др.)
├── data/       # данные приложений и БД (тома PostgreSQL и т.п.)
├── media/      # снимки, видеофрагменты (файловое хранилище; в БД — только метаданные)
├── models/     # локальные модели (LLM, детекторы, TTS/STT)
├── logs/       # логи вне Docker-логов (если нужны)
└── backups/    # локальные копии (основной бэкап — на другом носителе)
```

## 4. dev / prod

- **dev и prod разделяются**: разные compose-проекты (имена/каталоги/переменные), dev — на отдельной машине/вирталке (эмуляторы HA/MQTT, Mock Provider).
- **Обычные тесты никогда не управляют prod** (не перезапускают сервисы, не пишут в prod-БД, не шлют реальные уведомления).
- Секреты — через env/секрет-файлы; в репозитории только `.env.example`.

## 5. Сервисы и правила Compose

- Фиксированные теги образов; **без `latest` в production**.
- Ограничения CPU/RAM для тяжёлых сервисов (Frigate, LLM, Whisper) — в рамках бюджета RAM (`docs/hardware.md`).
- `logging: driver: json-file` с `max-size`/`max-file` для каждого сервиса.
- Healthchecks + restart-политики (`unless-stopped`).
- Порядок запуска: базовые зависимости (PostgreSQL, Mosquitto) → HA/Z2M → AI House Core → Frigate/go2rtc → голосовой стек. `depends_on` с условиями healthcheck.
- **Админ-порты не публиковать наружу** (только локальная сеть/VPN).
- **Не монтировать Docker socket** без явной необходимости и обоснования.

### 5.1. Пример сервиса telegram-bot

Telegram-бот использует тот же Docker-образ, что и веб-чат, — меняется только команда. Полный compose-файл живёт на сервере (`/srv/ai-house/app/compose.yaml`) и в репозиторий пока не синхронизирован; пример сервиса для него:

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
    # без портов: бот сам ходит в Telegram (long polling)
```

Общий `env_file: .env` с webchat: боту нужны те же переменные Frigate/LLM плюс `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS` и при необходимости `TELEGRAM_PROXY_URL`. Пустой токен — процесс завершается с кодом 0, так что сервис можно не отключать.

**Внешний шаг (выполнен на VPS)**: `api.telegram.org` недоступен с домашнего сервера напрямую, поэтому на VPS (`10.77.0.1` в WireGuard-сети) поднят HTTP-прокси `tinyproxy` (`Listen 10.77.0.1`, порт 8888, `Allow 10.77.0.2`, `ConnectPort 443`), и в `.env` задано `TELEGRAM_PROXY_URL=http://10.77.0.1:8888`. Прокси принимает подключения только из VPN-сети.

## 6. Порядок первоначального запуска (план, этап 1–3)

1. Установка Debian Minimal, настройка SSH по ключам, часы/NTP, статический адрес/hostname.
2. Установка Docker Engine и Compose plugin.
3. Создание каталогов `/srv/ai-house/...` и прав.
4. Запуск базовых сервисов (PostgreSQL, Mosquitto) и проверка healthcheck'ов.
5. Home Assistant Container, первый вход, резервирование токенов в секрет-хранилище.
6. Zigbee2MQTT + координатор; сопряжение устройств.
7. AI House Core (после реализации этапа 3).
8. Остальные сервисы — по roadmap.

Конкретные команды будут добавлены при реализации; сейчас их нет — не выдумывать.

## 7. Обновления

- Перед обновлением: проверить бэкап, зафиксировать текущие версии образов.
- Обновлять по одному сервису; после каждого — проверка healthcheck и базовой функциональности.
- Откат — к зафиксированной версии образа/конфигурации.
- Обновления HA и Frigate — с чтением breaking changes их официальной документации.

## 8. Бэкапы

Что копируется (регулярно, по расписанию):

- Home Assistant (конфигурация).
- Конфигурация Zigbee2MQTT + **coordinator backup**.
- PostgreSQL (дампы: measurements/агрегаты, реестры, сценарии, политики).
- Конфигурации AI House, сценарии (Workflow), политики.
- `.env`-секреты — через защищённое хранилище, не в открытом виде рядом с бэкапами.

Правила:

- Хранение — **на другом физическом носителе** (внешний диск/NAS; этап 2 roadmap).
- **Проверка восстановления** — периодическая и после изменения схемы бэкапа; непроверенный бэкап = отсутствующий.
- Скрипты бэкапа/восстановления будут добавлены при реализации (каталог `scripts/`).
