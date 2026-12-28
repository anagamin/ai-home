# Голосовой хост-агент (systemd --user на сервере)

`python3 -m ai_house.voice_agent` запускается на хосте (не в контейнере) под
пользователем `house`, слушает Unix-сокет и управляет Bluetooth-колонкой через
`bluetoothctl` и воспроизведением через `pw-play --target=<sink>` (PipeWire;
default sink не используется). TCP-порта нет; токен и MAC в логи не пишутся.
Код агента — `backend/src/ai_house/voice_agent.py` (только стандартная
библиотека Python).

## 1. Общий GID и каталог сокета

Контейнеры `webchat` и `voice-notifier` работают под UID/GID 10001 (`webchat`),
поэтому для доступа к сокету используется общий дополнительный GID `10002`:

```bash
# один раз на хосте: системная группа voice-agent с GID 10002
getent group voice-agent || sudo groupadd --system --gid 10002 voice-agent
id house  # при желании: sudo usermod -aG voice-agent house (владельцу каталога не обязательно)

sudo install -d -m 2770 -o house -g voice-agent /srv/ai-house/data/voice-agent
```

Режим `2770` (setgid) наследует группу `voice-agent` на создаваемый агентом
сокет; агент выставляет сокету права `0660`. В `infra/compose.yaml` сервисам
`webchat` и `voice-notifier` добавлен `group_add: ["10002"]` и смонтирован
каталог `/srv/ai-house/data/voice-agent:/run/voice-agent` (права `0666` не
используются). Если GID `10002` на хосте занят — выберите другой и поправьте
`group_add` в compose и группу каталога.

## 2. Файл окружения агента

Создайте `/srv/ai-house/app/backend/voice-agent.env` (не в git) с владельцем
`house` и правами `600`:

```bash
sudo install -m 600 -o house -g house /dev/null /srv/ai-house/app/backend/voice-agent.env
# заполните файл (редактором от root или house), затем при необходимости поправьте владельца:
sudo chown house:house /srv/ai-house/app/backend/voice-agent.env
sudo chmod 600 /srv/ai-house/app/backend/voice-agent.env
# проверка, что юнит под house сможет прочитать файл:
sudo -u house head -c 0 /srv/ai-house/app/backend/voice-agent.env && echo OK
```

```dotenv
VOICE_AGENT_SOCKET=/srv/ai-house/data/voice-agent/agent.sock
VOICE_AGENT_TOKEN=<тот же токен, что VOICE_AGENT_TOKEN в .env контейнеров>
VOICE_BLUETOOTH_MAC=AA:BB:CC:DD:EE:FF
# опционально: имя sink PipeWire; по умолчанию не задано — поиск
# bluez_output.<MAC> с любым суффиксом (.1/.2) по VOICE_BLUETOOTH_MAC
# (точное имя предпочтительнее, при нескольких — первое по списку);
# default sink не используется
# VOICE_AUDIO_SINK=
# опционально: таймауты и лимиты (значения по умолчанию; TMP_DIR — tmpfs)
# VOICE_AGENT_TMP_DIR=/dev/shm
# bluetoothctl connect/disconnect и ожидание sink (каждый этап ограничен этим
# таймаутом; суммарно до 2× = 30 с). Клиентский VOICE_AGENT_TIMEOUT_SECONDS
# (в .env контейнеров, по умолчанию 45 с) должен быть больше суммы.
# VOICE_AGENT_CONNECT_TIMEOUT_SECONDS=15.0
# VOICE_AGENT_COMMAND_TIMEOUT_SECONDS=5.0
# VOICE_AGENT_PLAY_TIMEOUT_SECONDS=180.0
# Лимиты WAV агента должны быть >= лимитов воркера
# (VOICE_MAX_WAV_BYTES/VOICE_MAX_WAV_DURATION_SECONDS в .env контейнеров).
# VOICE_AGENT_MAX_WAV_BYTES=16777216
# VOICE_AGENT_MAX_DURATION_SECONDS=120.0
# VOICE_AGENT_IDEMPOTENCY_TTL_SECONDS=600.0
# VOICE_AGENT_IDEMPOTENCY_MAX_ENTRIES=512
# VOICE_AGENT_POLL_INTERVAL_SECONDS=0.5
```

В `.env` compose-проекта нужны те же `VOICE_AGENT_SOCKET=/run/voice-agent/agent.sock`
(путь внутри контейнера), `VOICE_AGENT_TOKEN`, `VOICE_BLUETOOTH_MAC`;
`VOICE_AUDIO_SINK` опционален — если не задан (или пуст), агент находит sink
по MAC с любым суффиксом `.1`/`.2`; default sink не используется —
см. `backend/.env.example`.

**Порядок для контейнерной части (миграции 0008/0009):** текущий старый образ
`webchat` не содержит новых миграций, поэтому сначала соберите свежий образ
(`docker compose build webchat`), затем примените миграции уже из него
(`docker compose run --rm webchat python -m ai_house.migrate`), и только потом
поднимите сервисы (`docker compose up -d --build voice-notifier webchat`; при
необходимости пересоберите и остальные backend-сервисы — у них отдельные образы
`ai-house-*`). Модель `v5_6_ru.pt` кладётся в `/srv/ai-house/models/silero/`
и монтируется в контейнер только для чтения.
Таймауты: клиентский `VOICE_AGENT_TIMEOUT_SECONDS` (по умолчанию 45 с) должен
быть больше суммы `connect` + ожидания sink агента (по умолчанию 15 + 15 = 30 с);
`VOICE_AGENT_PLAY_TIMEOUT_SECONDS` (по умолчанию 180 с, общий для клиента и агента)
— больше connect/ожидания sink плюс максимальной длительности WAV (120 с; запас
под длинную озвучку чата — до 1000 символов). На сервере 28.12.2026 значения подняты
(`VOICE_AGENT_PLAY_TIMEOUT_SECONDS=180`, `VOICE_MAX_WAV_DURATION_SECONDS=120`,
`VOICE_MAX_WAV_BYTES=16777216`), `voice-agent.env` без изменений (3 ключа) — агент работает
на новых дефолтах 180/120/16 МиБ.

## 3. Установка user-юнита

```bash
mkdir -p ~/.config/systemd/user
cp /srv/ai-house/app/infra/voice-agent/ai-house-voice-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ai-house-voice-agent.service
systemctl --user status ai-house-voice-agent.service
```

В юните `Environment=VOICE_AGENT_TMP_DIR=/dev/shm` задан **до**
`EnvironmentFile=`, поэтому `voice-agent.env` может переопределить `TMP_DIR`.
Пользовательские сервисы PipeWire/WirePlumber должны быть активны без сессии
(`loginctl enable-linger house`; drop-in WirePlumber для headless уже настроен
на сервере — см. `docs/current-state.md`). Логи агента — в journal:
`journalctl --user -u ai-house-voice-agent -f`.

## 4. Проверка

```bash
# токен и параметры из voice-agent.env (выполнять от house; файл принадлежит house)
set -a
. /srv/ai-house/app/backend/voice-agent.env
set +a

curl --unix-socket /srv/ai-house/data/voice-agent/agent.sock \
  -H "Authorization: Bearer $VOICE_AGENT_TOKEN" \
  http://localhost/v1/status
# ожидается: {"protocol_version":1,"connected":false,"sink_available":false,"busy":false}

curl --unix-socket /srv/ai-house/data/voice-agent/agent.sock \
  -H "Authorization: Bearer $VOICE_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"connected":true}' \
  http://localhost/v1/connection

curl --unix-socket /srv/ai-house/data/voice-agent/agent.sock \
  -H "Authorization: Bearer $VOICE_AGENT_TOKEN" \
  -H "Content-Type: audio/wav" -H "Idempotency-Key: manual-test-1" \
  --data-binary @test.wav \
  http://localhost/v1/play
```

Без заголовка/с неверным токеном — 401. `POST /v1/connection` всегда возвращает
фактическое состояние (`connected` из `bluetoothctl info`, `sink_available` —
найден ли явно заданный sink или `bluez_output` нужного MAC с любым суффиксом
`.1`/`.2`). `POST /v1/play`
повторно с тем же `Idempotency-Key` после успеха возвращает `duplicate=true` без
повторного звука. Кэш идемпотентности **in-memory**: после перезапуска агента
повторный запрос с тем же ключом может воспроизвести звук снова (доставка
at-least-once). Второй одновременный запрос воспроизведения/подключения ждёт
завершения первого; `GET /v1/status` в это время отдаёт `busy=true`. Запрос
`POST /v1/connection {"connected":false}` во время активного `pw-play` прерывает
его (terminate), дожидается завершения и отключает колонку.

## 5. Остановка

`systemctl --user stop ai-house-voice-agent` (SIGTERM) — агент прерывает активный
`pw-play` (terminate), удаляет временный WAV, завершает сервер и удаляет файл
сокета. При старте мёртвый (не отвечающий на connect) сокет заменяется; если
сокет уже слушает другой процесс — агент не удаляет его и завершается с ошибкой.
Для автозапуска после перезагрузки — `enable` + `linger`. Временные WAV
создаются в `VOICE_AGENT_TMP_DIR` (в юните задано `/dev/shm` — tmpfs; по
умолчанию в коде — системный temp) и удаляются в `finally`; путь генерирует сам
агент, из запроса пути не принимаются. Лимиты WAV агента
(`VOICE_AGENT_MAX_WAV_BYTES`/`VOICE_AGENT_MAX_DURATION_SECONDS`) должны быть не
меньше лимитов воркера (`VOICE_MAX_WAV_BYTES`/`VOICE_MAX_WAV_DURATION_SECONDS`).
Сокет при чтении тела запроса и дрейне имеет таймаут (10 с).
