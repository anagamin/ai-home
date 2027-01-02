---
name: deploy-backend
description: Обновление backend AI House на домашнем сервере (preflight, бэкап, синхронизация, сборка затронутых образов, миграции, пересоздание сервисов, проверки, откат, запись в deploy-log); применять только после явного подтверждения владельца.
---

# Деплой backend AI House на сервер

## Границы и вход

- Работы на сервере — **только по явному подтверждению владельца**; production-миграция и восстановление БД требуют отдельного подтверждения. Серверные конфиги (compose, Frigate, Mosquitto) правит только владелец.
- Сервер: `/srv/ai-house/app`, compose-проект `ai-house`, 11 сервисов: `mosquitto`, `frigate`, `postgres`, `webchat`, `telegram-bot`, `frigate-notifier`, `vision-scenarios`, `egg-tracker`, `voice-notifier`, `homeassistant`, `speech-worker`. Источник правды по compose — [infra/compose.yaml](../../../infra/compose.yaml) (серверная копия синхронизирована).
- У сервисов с backend отдельные образы `ai-house-*` и своя сборка: `webchat`, `telegram-bot`, `frigate-notifier`, `vision-scenarios`, `egg-tracker`, `voice-notifier` (`Dockerfile.voice`), `speech-worker` (`Dockerfile.speech`). `Settings.from_env()` вызывают все семь, а также `migrate`; ошибка валидации валит старт любого из них.
- Секреты — только в `/srv/ai-house/app/.env` (права `600`) и `backend/voice-agent.env` (на сервере, `600 house`). Не выводить значения в команды/логи/отчёт, не коммитить, не добавлять в документацию. В репозитории — только [backend/.env.example](../../../backend/.env.example).
- Перед деплоем зафиксировать коммит, ADR, состав изменений; после — запись в [docs/deploy-log.md](../../../docs/deploy-log.md) (см. «Завершение»).

## 1. Preflight

1. Определить затронутые сервисы: какие модули `backend/`, `compose.yaml`, конфиги Frigate/агента и env меняются. При изменении общего backend-кода или `.env` пересобираются все семь backend-сервисов; точечно — только затронутые (например, `webchat` + `egg-tracker`).
2. `git status`: рабочее дерево чистое или содержит только осознанно деплоимые правки; не смешивать деплой с чужими незакоммиченными изменениями. На сервер уходит код из `HEAD`.
3. Локальные проверки в `backend/`: `python -m pytest`, `ruff check .`, `ruff format --check .` (typecheck не настроен); при изменении UI — `node`-скрипты `check_debug_ui_logic.js`, `check_scenarios_ui_logic.js`, `check_chat_ui_logic.js`, `check_coop_ui_logic.js`; синтаксис JS/`infra/compose.yaml` (PyYAML; docker в окружении разработки недоступен).
4. На сервере зафиксировать для отката текущие image ID и `StartedAt`, `RestartCount`, `OOMKilled`, `docker compose ps`, свободную память/диск, состояния `watch_home`/`alice_connected`, диапазон `schema_migrations`:

   ```bash
   cd /srv/ai-house/app
   docker compose ps
   docker compose images
   docker inspect --format '{{.Name}} image={{.Image}} started={{.State.StartedAt}} restarts={{.RestartCount}} oom={{.State.OOMKilled}}' $(docker compose ps -q)
   free -h
   df -h /srv
   ```

## 2. Бэкап

Каталог `/srv/ai-house/backups/pre-<slug>-<YYYYMMDDTHHMMSSZ>/` (UTC), права каталога `700`, `.env` — `600`; секреты не печатать. Обязательный состав: `compose.yaml`, `.env`, `frigate/config/config.yml`, `backend.tar.gz`, дамп PostgreSQL `postgres.sql`:

```bash
cd /srv/ai-house/app
B=/srv/ai-house/backups/pre-<slug>-$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 700 "$B"
cp -a compose.yaml "$B"/
install -m 600 .env "$B"/.env
cp -a frigate/config/config.yml "$B"/
tar -czf "$B/backend.tar.gz" backend
docker compose exec -T postgres pg_dump -U ai_house ai_house > "$B/postgres.sql"
```

Дополнительно: при изменении HA — `homeassistant/configuration.yaml`; при изменении голосового хост-агента/`voice-agent.env` — `voice-agent.env`; при изменении моделей — `infra/models/speech-models.json` и список SHA (если применимо). Дамп обязателен при миграциях; `backend.tar.gz` содержит серверный `voice-agent.env`, каталог бэкапа `700`.

## 3. Синхронизация

1. Синхронизировать `backend/` из `HEAD` (например `git archive`), не удаляя серверные файлы (`backend/voice-agent.env` и др.) и не копируя `.venv`, кэши, чужие незакоммиченные правки:

   ```bash
   git archive --format=tar HEAD backend | ssh house@192.168.1.89 'tar -xf - -C /srv/ai-house/app'
   ```

   После копирования сверить ключевые файлы. Если менялся backend, серверный `compose.yaml` — из [infra/compose.yaml](../../../infra/compose.yaml) (фактический `frigate/config/config.yml` с секретами правит владелец; в репозиторий — только `config.example.yml`).
2. Убедиться в наличии каталогов с владельцем `10001:10001`: `/srv/ai-house/data/speech-worker` и `inbox` (`inbox` создаётся заранее, иначе Docker создаст точку монтирования от root и heartbeat упадёт с `PermissionError`); `/srv/ai-house/data/eggs` (`750`); `/srv/ai-house/data/voice-agent` (`2770 house:voice-agent`, GID `10002`).
3. Новые env-переменные сначала добавить в [backend/.env.example](../../../backend/.env.example), затем — в серверный `.env` (права `600`, LF без CRLF). Многострочный `LLM_SYSTEM_PROMPT_EXTRA` — в одинарных кавычках (без `$`-интерполяции) или одной строкой с `\n` в двойных; управляющие символы кроме `\n`/`\t` и длина >4000 — ошибка `Settings.from_env()` у всех сервисов. Значения не выводить.
4. `cd /srv/ai-house/app && docker compose config -q` — должно завершиться без ошибок (проверяет compose/интерполяцию, не валидацию приложения).

## 4. Сборка и миграции

```bash
cd /srv/ai-house/app
docker compose build <затронутые сервисы>
# полный набор при общем backend: webchat telegram-bot frigate-notifier vision-scenarios egg-tracker voice-notifier speech-worker
```

- После изменения `.env` проверить валидацию **в свежесобранном образе** (не в старом образе, который не знает новых переменных):

  ```bash
  docker compose run --rm --no-deps webchat python -c "from ai_house.config import Settings; Settings.from_env(); print('ok')"
  ```

  Должно вывести `ok`; текст промпта не печатать.
- Миграции — только из свежего образа `webchat`:

  ```bash
  docker compose run --rm --no-deps webchat python -m ai_house.migrate
  docker compose run --rm --no-deps webchat python -m ai_house.migrate   # повторно: «Схема актуальна: новых миграций нет»
  ```

  Миграции forward-only; мигратор использует `schema_migrations`, advisory lock, sha256-checksum, идемпотентен. Запускать старый мигратор против новой схемы нельзя (`unknown_in_db`); откат схемы — только восстановление БД из `postgres.sql` бэкапа с отдельного подтверждения владельца.

## 5. Пересоздание сервисов

Пересоздавать затронутые сервисы по одному, проверяя healthcheck/логи после каждого; незатронутые (обычно `frigate`, `postgres`, `mosquitto`, `homeassistant`) не перезапускать:

```bash
docker compose up -d --force-recreate <сервис>
```

- Если менялся `voice_agent.py` (хост-агент вне compose): после копирования backend перезапустить агент от `house` и проверить `/v1/status` с токеном (без токена — 401):

  ```bash
  systemctl --user restart ai-house-voice-agent
  curl --unix-socket /srv/ai-house/data/voice-agent/agent.sock \
    -H "Authorization: Bearer $VOICE_AGENT_TOKEN" http://localhost/v1/status
  ```

  `VOICE_AUDIO_SINK` опционален и на сервере не задан — sink ищется по MAC.
- Если менялся конфиг Frigate: `docker compose restart frigate`, дождаться healthy, проверить `/api/config` и `/api/stats`.

## 6. Чек-лист проверок

- [ ] `docker compose ps`: все 11 сервисов up; пересозданные healthy, если healthcheck есть (встроенный у `frigate`; в compose — у `webchat`, `postgres`, `homeassistant`, `speech-worker`; у `mosquitto`, `telegram-bot`, `frigate-notifier`, `vision-scenarios`, `egg-tracker`, `voice-notifier` healthcheck нет).
- [ ] `RestartCount=0`, `OOMKilled=false` у пересозданных контейнеров (`docker inspect`).
- [ ] `http://127.0.0.1:8080/api/health` → 200; `GET /api/coop/overview` без cookie → 401; профильные API/UI (`/api/states`, `/api/cameras`, `/api/scenarios/options`, `/api/debug/logs`, `/api/coop/overview` с cookie).
- [ ] Логи затронутых сервисов (`docker compose logs --since ... <сервисы>`): без `ERROR`, traceback, `SettingsError`, секретов.
- [ ] `schema_migrations` — ожидаемый диапазон (сейчас 0001–0014); повторный `migrate` — «новых миграций нет».
- [ ] `watch_home` и `alice_connected` не изменились (сейчас `watch_home=false`, `alice_connected=true`).
- [ ] Профильные проверки изменения: `docker stats --no-stream` и `free -h`; Frigate `/api/stats` (камеры ~5 fps, skipped/reconnects), `/api/cameras`; для HA — `/manifest.json`; для speech — heartbeat `ready`, `pactl list source-outputs`; для агента — `/v1/status`.
- [ ] Явно записать, что **не проверено** (визуальный UI, живой сценарий, слышимость, длительная работа и т.п.).

## 7. Откат

- Файлы: вернуть `compose.yaml`, `.env`, `frigate/config/config.yml`, `backend/` из snapshot `pre-<slug>-.../` (распаковать `backend.tar.gz`), пересобрать/пересоздать только затронутые сервисы.
- Код: прежние image ID (из фиксации preflight) либо прежний коммит (`git checkout <sha>` → сборка) и `docker compose up -d --force-recreate <сервисы>`.
- БД: восстановление из `postgres.sql` — **только с отдельного явного подтверждения владельца** (перезапись данных); предварительно остановить пишущие сервисы. Старый код с новой схемой совместим только для аддитивных миграций; старый `migrate` не запускать (`unknown_in_db`). Перед откатом кода без голосового контура удалить/отменить voice-строки `camera_scenario_deliveries` (`channel='voice'`).
- Откат также фиксировать новой записью в [docs/deploy-log.md](../../../docs/deploy-log.md) сверху с причиной и фактическим состоянием; старые записи не редактировать.

## 8. Завершение

1. Запись в [docs/deploy-log.md](../../../docs/deploy-log.md) — **сверху** (append-only, старые записи не переписывать) по шаблону из журнала: **Дата**, **Коммит/ADR**, **Бэкап** (`/srv/ai-house/backups/<имя>/`, права/состав), **Изменено**, **Сборка/сервисы/миграции**, **Проверено**, **Не проверено**, **Откат**.
2. Обновить [docs/current-state.md](../../../docs/current-state.md): только актуальные факты (заменять, не дописывать), дата в шапке; при необходимости — профильные docs. Секреты не вносить.
3. `git status`/`git diff` — без секретов и лишних файлов; `git commit`, `git push origin main`. Чужие незакоммиченные изменения не трогать. Эксплуатационные процедуры — [docs/deployment.md](../../../docs/deployment.md).
