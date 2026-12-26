# Текущее состояние проекта (handoff-документ)

> **Дата актуализации: 26 декабря 2026.** Это главный документ для новой сессии OpenCode: краткая сводка фактического состояния системы без чтения истории чата. Читать его **сразу после корневого `AGENTS.md`**, профильные `docs/` — по необходимости. Ничего сверх описанного здесь не считается существующим; спорное помечено как «не проверено/уточнить».

## 1. Где что лежит

| Место | Что |
|---|---|
| **Локальный репозиторий** `D:\work\AI_House` (Windows) | `docs/` (документация, ADR), `backend/` (пакет `ai_house` + тесты), `frontend/` и `infra/` (пока только AGENTS.md). **Git не инициализирован** — вопрос о инициализации открыт. |
| **Домашний сервер** `/srv/ai-house` (мини-ПК Intel N150) | Каталоги `app/ data/ media/ models/ logs/ backups/`. Compose-проект `ai-house` в `/srv/ai-house/app`: `compose.yaml`, `mosquitto/config/` (`mosquitto.conf`, `acl`, `passwd`), `frigate/config/config.yml`, `.env` (секреты). **Эти конфиги живут только на сервере и в репозиторий не синхронизированы** (осознанный долг, шаг 1 очереди). |
| **VPS** (внешний доступ) | Ubuntu 24.04, публичный IP `185.92.74.135`: WireGuard-хаб `wg0` (`10.77.0.1/24`, порт 51820) + `tinyproxy` (`10.77.0.1:8888`). |

## 2. Оборудование и сеть

- **Домашний сервер**: Intel N150, 16 ГБ RAM, SSD 512 ГБ, Debian 13.8, hostname `aihouse`, пользователь `house` (sudo). Wi-Fi интерфейс `wlp1s0`, LAN IP `192.168.1.89` (закреплён на роутере). SSH по ключам. Часовой пояс Europe/Moscow. Docker Engine + Compose.
- **VPS**: Ubuntu 24.04, root, публичный IP `185.92.74.135` (интерфейс `ens3`). UFW неактивен, панелей firewall у провайдера нет. WireGuard `wg0` `10.77.0.1/24`, `ListenPort 51820`, `net.ipv4.ip_forward=1`, `PostUp/PostDown` iptables `wg0→wg0 ACCEPT`. Пиры: домашний сервер `10.77.0.2/32`, телефон `10.77.0.3/32`.
- **Домашний сервер в VPN**: `wg0` `10.77.0.2/24`, peer VPS, `AllowedIPs 10.77.0.0/24`, `PersistentKeepalive 25`.
- **Телефон в VPN**: `10.77.0.3/24`, `AllowedIPs 10.77.0.0/24` (split tunnel — через VPN идёт только `10.77.0.0/24`), `Endpoint 185.92.74.135:51820`.
- **tinyproxy на VPS**: порт 8888, `Listen 10.77.0.1`, `Allow 10.77.0.2`, `ConnectPort 443` — через него telegram-bot ходит в `api.telegram.org`.
- **Камеры** (модели неизвестны): `living_room` — зал, IP `192.168.1.111`, detect идёт по sub-потоку `rtsp://<user>:<pass>@192.168.1.111:554/ch=1&subtype=1`; `outdoor` — улица, IP `192.168.1.46`, `rtsp://<user>:<pass>@192.168.1.46:554/onvif1`. Учетные данные — в конфиге Frigate на сервере (не в репозитории).

## 3. Что работает (фактически)

Compose-проект `ai-house` на сервере, все сервисы запущены:

| Сервис | Образ/сборка | Порты/доступ | Состояние |
|---|---|---|---|
| `mosquitto` | `eclipse-mosquitto:2.0.23` | 1883 (только LAN) | Работает; MQTT-пользователь `frigate`, ACL `readwrite frigate/#`; данные в `/srv/ai-house/data/mosquitto` |
| `frigate` | `ghcr.io/blakeblackshear/frigate:0.18.4` | 8971 (HTTPS, самоподписанный сертификат; предупреждение браузера — нормально) | Работает: VAAPI (`preset-vaapi`) + OpenVINO GPU, device `/dev/dri/renderD128`, `shm_size: 512mb`, `mem_limit: 3g`; 2 камеры; детекция `person` и MQTT-счётчики работают. `record.enabled: false`, `snapshots.enabled: true`, `retain.default: 7` (снапшоты включены ради событий — без них `/api/events` пуст). Порт 5000 (внутренний API, без auth) наружу **не публикуется** |
| `webchat` | сборка `./backend` | 8080; healthcheck `/api/health` | Работает: FastAPI + временная статическая страница; вход по паролю + HMAC-cookie (7 дней, `WEBCHAT_COOKIE_SECURE=false` — HTTP в LAN/VPN). LAN: `http://192.168.1.89:8080`; VPN: `http://10.77.0.2:8080` |
| `telegram-bot` | сборка `./backend`, `command: python -m ai_house.telegram_bot` | без портов | Работает (проверено владельцем): long polling Bot API через HTTP-прокси VPS (`TELEGRAM_PROXY_URL=http://10.77.0.1:8888` — с сервера Telegram напрямую недоступен); allowlist по числовым user id; только личный текстовый чат, `/start`/`/help`; тот же AI-мозг; история `tg_<chat_id>` |

С телефона по VPN доступны `http://10.77.0.2:8080` (веб-чат) и `https://10.77.0.2:8971` (Frigate, самоподписанный сертификат).

## 4. Фактическая архитектура среза

```
веб-чат (:8080, LAN/VPN)  ─┐
                            ├─ AI-мозг v1 (brain.py, история в памяти)
Telegram-бот (long polling  │      │
 через tinyproxy на VPS)  ─┘      │ прямой DeepSeek API
                                  ▼
                    https://api.deepseek.com, модель deepseek-flash
                    (tool calls + vision, non-thinking)
                                  │ инструменты (tools.py)
                    ├─ count_people   → Frigate /api/events (активные person)
                    └─ describe_camera→ Frigate /api/<cam>/latest.webp + vision DeepSeek
                                       (только камеры из CLOUD_VISION_CAMERAS)

Frigate → Mosquitto: топики frigate/<camera>/person (счётчики).
WireGuard-хаб на VPS: home 10.77.0.2 ↔ VPS 10.77.0.1 ↔ phone 10.77.0.3.
webchat/telegram-bot сами MQTT пока не используют.
```

Ключевые факты по backend:

- Пакет `ai_house` (src-layout), Python **3.13.13-slim-trixie в Docker** (локальные тесты шли на Python 3.14). Модули: `config.py`, `security.py`, `frigate.py`, `intents.py`, `service.py`, `api.py`, `main.py`, `llm.py`, `tools.py`, `conversations.py`, `brain.py`, `telegram.py`, `telegram_bot.py`, `static/index.html`.
- **170 тестов pytest** (`backend/tests/`, fake-провайдеры и `httpx.MockTransport`, без сети), `ruff` чистый.
- Fallback: сбой/отсутствие LLM → детерминированный подсчёт людей («сколько человек…») или честное сообщение об ошибке. Выдуманных данных нет.
- **История проверок (нейтрально, без утверждения причины):** ранее наблюдался отказ `describe_camera(outdoor)` (бот говорил, что может только считать людей); после настройки/пересоздания контейнеров проверено владельцем вживую — `describe_camera` работает для **обеих** камер (`living_room` и `outdoor`), кадры уходят в DeepSeek. Конкретная причина сбоя достоверно не установлена.
- Лимиты: `LLM_MAX_TOOL_ROUNDS=4`, `LLM_MAX_TOKENS=1024`, таймаут LLM 30 с.
- История диалога — в памяти (≈12 реплик, TTL ≈24 ч, ≤200 диалогов), теряется при рестарте.
- INFO-логи `httpx`/`httpcore` в telegram-bot приглушены (токен в URL Bot API не должен попадать в логи; утечка была исправлена).

## 5. Env-переменные (сервер `/srv/ai-house/app/.env`)

Только имена и безопасные значения; **секреты не приводить нигде**. Полный список с комментариями — в [backend/.env.example](../backend/.env.example).

| Переменная | Фактическое значение (безопасная часть) |
|---|---|
| `WEBCHAT_PASSWORD` | секрет (≥ 12 симв.) |
| `WEBCHAT_SESSION_SECRET` | секрет (≥ 32 симв.) |
| `WEBCHAT_COOKIE_SECURE` | `false` (HTTP в LAN/VPN) |
| `WEBCHAT_SESSION_TTL_SECONDS` | `604800` |
| `FRIGATE_URL` | `http://frigate:5000` |
| `FRIGATE_TIMEOUT_SECONDS` | `3.0` |
| `LLM_API_KEY` | секрет (ключ DeepSeek) |
| `LLM_BASE_URL` | `https://api.deepseek.com` |
| `LLM_MODEL` | `deepseek-flash` |
| `LLM_TIMEOUT_SECONDS` | `30.0` |
| `LLM_MAX_TOOL_ROUNDS` | `4` |
| `LLM_MAX_TOKENS` | `1024` |
| `CLOUD_VISION_CAMERAS` | `living_room,outdoor` (владелец разрешил обе камеры; `describe_camera` проверен вживую для обеих — кадры уходят в DeepSeek) |
| `HOUSE_TIMEZONE` | `Europe/Moscow` |
| `TELEGRAM_BOT_TOKEN` | секрет |
| `TELEGRAM_ALLOWED_USER_IDS` | числовые id (секретоподобное — не публиковать) |
| `TELEGRAM_PROXY_URL` | `http://10.77.0.1:8888` |
| `TELEGRAM_API_BASE_URL` | `https://api.telegram.org` |
| `TELEGRAM_POLL_TIMEOUT_SECONDS` | `25` |

## 6. Как выполняются проверки

Локально, из `backend/` (venv с `pip install -e ".[dev]"`; на момент актуализации venv в репозитории нет — создать при необходимости):

```bash
python -m pytest          # 170 тестов, без сети/реального Frigate/реальной LLM
ruff check .              # линтер (чистый)
ruff format --check .     # форматирование
```

Серверные проверки (healthcheck, логи, curl Frigate) — только владелец через SSH или по согласованной инструкции.

## 7. Известные проблемы и непроверенное

- **ffprobe-потоки**: наблюдались HEVC 2304×2592 12 fps и HEVC 640×368 20 fps — какой поток какой камере соответствует, **не уточнено**; при необходимости ограничить `detect.width/height` для снижения нагрузки.
- **MQTT-пароль `frigate`**: после утечки в чат сменён или нет — **не подтверждено** (проверить/сменить).
- **Приватные ключи WireGuard home/phone на VPS**: удаление после настройки рекомендовано, факт очистки **не подтверждён** (проверка).
- Модели камер неизвестны; Zigbee-координатор и устройства не куплены/не подключены; голосовых устройств нет.
- Нагрузочные тесты (RAM при Frigate + LLM и т.п.) не проводились.
- Бэкапы не настроены; git не инициализирован; compose/конфиги сервера не в репозитории.

## 8. Чего нет (не предполагать существующим)

Home Assistant, Zigbee2MQTT, PostgreSQL, локальная LLM, голосовой стек (Whisper/Piper/Wyoming), React-фронтенд, полный Tool Registry (риски/права/аудит в БД), Workflow Engine, уведомления по событиям, go2rtc, бэкапы.

## 9. Очередь следующих шагов (предлагаемая)

1. Синхронизировать серверные конфиги в репозиторий (compose, очищенные примеры mosquitto/frigate, список env) и решить вопрос инициализации git.
2. Бэкапы (`.env`, конфиги Frigate/Mosquitto, WireGuard, политика медиа) + проверка восстановления.
3. Локальная LLM fallback (llama.cpp, компактная модель, RAM-тесты на N150).
4. Home Assistant + Zigbee2MQTT + координатор и инструменты HA.
5. PostgreSQL + персистентная история/аудит.
6. Голос (Whisper/Piper), React Web UI, уведомления и сценарии.

## 10. Правила для новой сессии

1. Сначала прочитать корневой `AGENTS.md`, затем этот документ, затем профильные `docs/`.
2. **Серверные изменения — только владелец**, по инструкции от агента или через SSH руками владельца. Агент не деплоит, не перезапускает prod-сервисы, не правит серверные конфиги без явного подтверждения.
3. Секреты — только в `/srv/ai-house/app/.env` на сервере. Не коммитить, не логировать, не вставлять в документацию и ответы.
4. Не выдумывать факты о состоянии системы; сверять с этим документом и кодом; спорное помечать «не проверено/уточнить».
5. После любых изменений, влияющих на состояние системы, — обновить `docs/current-state.md` и релевантные docs (это обязанность сессии, сделавшей изменение).
6. Код менять в `backend/` (тесты `pytest` + `ruff` обязательны); серверные конфиги — через процедуру из `docs/deployment.md`.

## 11. Шаблон стартового промпта для новой сессии OpenCode

```text
Работаем в D:\work\AI_House (репозиторий проекта AI House, git не инициализирован).
Сначала прочитай: AGENTS.md, docs/current-state.md (главный handoff-документ,
дата актуализации указана в нём), затем профильные docs/ по задаче.

Задача: <что нужно сделать>.

Правила: сервер (192.168.1.89, /srv/ai-house/app) и VPS (185.92.74.135) — только
через меня и только по явному подтверждению; секреты не коммитить и не логировать;
факты сверять с docs/current-state.md, не выдумывать; после изменений обновить
docs/current-state.md; в backend/ после изменений запускать pytest и ruff.
```
