"""Воркер голосовых уведомлений: `python -m ai_house.voice_notifier`.

Каждый цикл забирает due-задания из двух источников: голосовые сообщения
чата (`voice_messages`, до 5 за цикл) и voice-доставки сценариев
(`camera_scenario_deliveries`, до 10 за цикл) и обрабатывает их по очереди
`chat[0] → scenario[0] → chat[1] → scenario[1] …` (чат первым, без
параллельного воспроизведения). Оба источника проходят общий speak-пайплайн
через внутренний адаптер задания: проверка постоянного состояния
`alice_connected` (до проверки возраста, перед TTS, после TTS и после
неуспешного/прерванного play), проверка возраста (`voice_delivery_expired`
для сценариев, `voice_chat_expired` для чата), нормализация текста, синтез
Silero TTS в отдельном потоке и отправка WAV локальному хост-агенту по
Unix-сокету с идемпотентным ключом `str(id)`. Временные сбои (агент
недоступен, таймаут, TTS-сбой, connect failure) — bounded retry с backoff;
постоянные (TTS-конфигурация, невалидный WAV, ошибка протокола агента) —
сразу `failed`. При `alice_connected=false` задание отменяется
(`cancelled/voice_disabled`). Текст сообщений, токены и секреты в логи не
попадают.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Literal, Protocol

from ai_house.config import Settings, SettingsError
from ai_house.db import Database, DatabaseError
from ai_house.debug_log import DebugLogger, DebugLogLevel, PostgresDebugLogStore
from ai_house.frigate_notifier import backoff_seconds
from ai_house.scenarios import (
    PostgresScenarioStore,
    ScenarioDelivery,
    ScenarioStore,
)
from ai_house.states import (
    ALICE_CONNECTED,
    PostgresStateStore,
    StateError,
    StateStore,
    StatesUnavailableError,
    UnknownStateError,
)
from ai_house.voice_client import (
    VoiceAgentClient,
    VoiceAgentConnectionError,
    VoiceAgentGateway,
    VoiceAgentProtocolError,
    VoiceAgentUnavailableError,
)
from ai_house.voice_messages import (
    PostgresVoiceMessageStore,
    VoiceMessage,
    VoiceMessageStore,
)
from ai_house.voice_tts import (
    InvalidWavError,
    SileroSynthesizer,
    TTSConfigurationError,
    TTSError,
    TTSTextError,
    VoiceSynthesizer,
    inspect_wav,
    normalize_voice_text,
)

logger = logging.getLogger("ai_house.voice_notifier")

_DELIVERY_BATCH_LIMIT = 10
_CHAT_BATCH_LIMIT = 5
_CLEANUP_INTERVAL_SECONDS = 3600.0
_CLEANUP_RETRY_SECONDS = 60.0


class _VoiceTask(Protocol):
    """Внутренний адаптер задания для общего speak-пайплайна."""

    kind: Literal["scenario", "chat"]

    @property
    def key(self) -> uuid.UUID: ...
    @property
    def created_at(self) -> datetime: ...
    @property
    def attempts(self) -> int: ...
    @property
    def raw_text(self) -> str | None: ...
    @property
    def max_age_seconds(self) -> float: ...
    @property
    def expired_error(self) -> str: ...
    @property
    def status_field(self) -> str: ...
    @property
    def sent_debug_message(self) -> str: ...
    @property
    def cancelled_debug_message(self) -> str: ...
    @property
    def expired_debug_message(self) -> str: ...
    @property
    def failed_debug_message(self) -> str: ...
    @property
    def retry_debug_message(self) -> str: ...
    def log_label(self) -> str: ...
    def base_details(self) -> dict[str, object]: ...
    async def mark_sent(self, now: datetime, delivered_text: str) -> bool: ...
    async def mark_failed(self, error: str, attempts: int) -> bool: ...
    async def mark_cancelled(self, error: str) -> bool: ...
    async def mark_retry(self, attempts: int, next_attempt_at: datetime, error: str) -> bool: ...


class _ScenarioDeliveryTask:
    kind: Literal["scenario", "chat"] = "scenario"

    def __init__(
        self, delivery: ScenarioDelivery, store: ScenarioStore, max_age_seconds: float
    ) -> None:
        self._delivery = delivery
        self._store = store
        self._max_age_seconds = max_age_seconds

    @property
    def key(self) -> uuid.UUID:
        return self._delivery.id

    @property
    def created_at(self) -> datetime:
        return self._delivery.created_at

    @property
    def attempts(self) -> int:
        return self._delivery.attempts

    @property
    def raw_text(self) -> str | None:
        return self._delivery.message_text

    @property
    def max_age_seconds(self) -> float:
        return self._max_age_seconds

    @property
    def expired_error(self) -> str:
        return "voice_delivery_expired"

    @property
    def status_field(self) -> str:
        return "status"

    @property
    def sent_debug_message(self) -> str:
        return "Голосовая доставка воспроизведена"

    @property
    def cancelled_debug_message(self) -> str:
        return "Голосовая доставка отменена"

    @property
    def expired_debug_message(self) -> str:
        return "Голосовая доставка устарела"

    @property
    def failed_debug_message(self) -> str:
        return "Голосовая доставка не удалась"

    @property
    def retry_debug_message(self) -> str:
        return "Повтор голосовой доставки"

    def log_label(self) -> str:
        return f"Голосовая доставка {self._delivery.incident_id}"

    def base_details(self) -> dict[str, object]:
        return {
            "incident_id": str(self._delivery.incident_id),
            "event_id": self._delivery.event_id,
            "channel": "voice",
        }

    async def mark_sent(self, now: datetime, delivered_text: str) -> bool:
        return await self._store.mark_delivery_sent(self._delivery.id, now, delivered_text)

    async def mark_failed(self, error: str, attempts: int) -> bool:
        return await self._store.mark_delivery_failed(self._delivery.id, error, attempts)

    async def mark_cancelled(self, error: str) -> bool:
        return await self._store.mark_delivery_cancelled(self._delivery.id, error)

    async def mark_retry(self, attempts: int, next_attempt_at: datetime, error: str) -> bool:
        return await self._store.mark_delivery_retry(
            self._delivery.id, attempts, next_attempt_at, error
        )


class _ChatMessageTask:
    kind: Literal["scenario", "chat"] = "chat"

    def __init__(
        self, message: VoiceMessage, store: VoiceMessageStore, max_age_seconds: float
    ) -> None:
        self._message = message
        self._store = store
        self._max_age_seconds = max_age_seconds

    @property
    def key(self) -> uuid.UUID:
        return self._message.id

    @property
    def created_at(self) -> datetime:
        return self._message.created_at

    @property
    def attempts(self) -> int:
        return self._message.attempts

    @property
    def raw_text(self) -> str | None:
        return self._message.text

    @property
    def max_age_seconds(self) -> float:
        return self._max_age_seconds

    @property
    def expired_error(self) -> str:
        return "voice_chat_expired"

    @property
    def status_field(self) -> str:
        return "voice_status"

    @property
    def sent_debug_message(self) -> str:
        return "Голосовое сообщение воспроизведено"

    @property
    def cancelled_debug_message(self) -> str:
        return "Голосовое сообщение отменено"

    @property
    def expired_debug_message(self) -> str:
        return "Голосовое сообщение устарело"

    @property
    def failed_debug_message(self) -> str:
        return "Голосовое сообщение не удалось"

    @property
    def retry_debug_message(self) -> str:
        return "Повтор голосового сообщения"

    def log_label(self) -> str:
        return f"Голосовое сообщение {self._message.id}"

    def base_details(self) -> dict[str, object]:
        return {"voice_message_id": str(self._message.id)}

    async def mark_sent(self, now: datetime, delivered_text: str) -> bool:
        return await self._store.mark_message_sent(self._message.id, now)

    async def mark_failed(self, error: str, attempts: int) -> bool:
        return await self._store.mark_message_failed(self._message.id, error, attempts)

    async def mark_cancelled(self, error: str) -> bool:
        return await self._store.mark_message_cancelled(self._message.id, error)

    async def mark_retry(self, attempts: int, next_attempt_at: datetime, error: str) -> bool:
        return await self._store.mark_message_retry(
            self._message.id, attempts, next_attempt_at, error
        )


class VoiceScenarioWorker:
    """Последовательная обработка голосовых заданий (один воркер, один цикл).

    Несмотря на имя, обрабатывает два источника: сообщения чата
    (`voice_messages`) и voice-доставки сценариев (`camera_scenario_deliveries`).
    """

    def __init__(
        self,
        *,
        settings: Settings,
        store: ScenarioStore,
        tts: VoiceSynthesizer,
        agent: VoiceAgentGateway,
        state_store: StateStore,
        voice_messages: VoiceMessageStore | None = None,
        clock: Callable[[], float] | None = None,
        debug_log: DebugLogger | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._voice_messages = voice_messages
        self._tts = tts
        self._agent = agent
        self._state_store = state_store
        self._clock = clock or (lambda: datetime.now(tz=UTC).timestamp())
        self._debug = debug_log or DebugLogger(None, "voice-notifier")
        self._last_cleanup: float | None = None
        self._cleanup_retry_at: float | None = None

    async def _dlog(
        self,
        level: DebugLogLevel,
        message: str,
        details: dict[str, object] | None = None,
        *,
        dedup_key: str | None = None,
        dedup_ttl_seconds: float | None = None,
    ) -> None:
        await self._debug.log(
            level, message, details, dedup_key=dedup_key, dedup_ttl_seconds=dedup_ttl_seconds
        )

    async def _db_stage_error(self, stage: str, exc: Exception) -> None:
        await self._dlog(
            "warning",
            "Сбой хранилища голосовых доставок",
            {"stage": stage, "error_type": type(exc).__name__},
            dedup_key=f"db:{stage}:{type(exc).__name__}",
        )

    async def _maybe_cleanup(self, now: float) -> None:
        """Очистка старых терминальных голосовых сообщений при старте и раз в час.

        `self._last_cleanup` обновляется только после успешной очистки; при сбое
        повтор — не чаще раза в `_CLEANUP_RETRY_SECONDS` (60 с), чтобы не спамить
        каждый цикл при постоянной ошибке БД.
        """
        if self._voice_messages is None:
            return
        if self._cleanup_retry_at is not None and now < self._cleanup_retry_at:
            return
        if self._last_cleanup is not None and now - self._last_cleanup < _CLEANUP_INTERVAL_SECONDS:
            return
        retention_days = self._settings.voice_message_retention_days
        now_dt = datetime.fromtimestamp(now, tz=UTC)
        try:
            removed = await self._voice_messages.cleanup(retention_days, now=now_dt)
        except DatabaseError as exc:
            self._cleanup_retry_at = now + _CLEANUP_RETRY_SECONDS
            logger.warning("Очистка старых голосовых сообщений не выполнена — продолжаем цикл")
            await self._db_stage_error("cleanup_voice_messages", exc)
            return
        self._last_cleanup = now
        self._cleanup_retry_at = None
        if removed:
            logger.info(
                "Очистка голосовых сообщений: удалено записей старше %s дней: %s",
                retention_days,
                removed,
            )
            await self._dlog(
                "info",
                "Очистка старых голосовых сообщений",
                {"removed": removed, "retention_days": retention_days},
            )

    async def run_once(self) -> None:
        """Один цикл: due-сообщения чата и voice-доставки сценариев по очереди."""
        now = self._clock()
        await self._maybe_cleanup(now)
        now_dt = datetime.fromtimestamp(now, tz=UTC)

        chat_messages: list[VoiceMessage] = []
        if self._voice_messages is not None:
            try:
                chat_messages = await self._voice_messages.due_messages(
                    now_dt, limit=_CHAT_BATCH_LIMIT
                )
            except DatabaseError as exc:
                logger.warning("Хранилище голосовых сообщений недоступно — пропускаем чат")
                await self._db_stage_error("due_messages", exc)

        deliveries: list[ScenarioDelivery] = []
        try:
            deliveries = await self._store.due_deliveries(
                now_dt, channel="voice", limit=_DELIVERY_BATCH_LIMIT
            )
        except DatabaseError as exc:
            logger.warning("Хранилище сценариев недоступно — цикл голосовых доставок пропущен")
            await self._db_stage_error("due_deliveries", exc)

        chat_tasks: list[_VoiceTask] = []
        if self._voice_messages is not None:
            chat_tasks = [
                _ChatMessageTask(
                    message, self._voice_messages, self._settings.voice_chat_max_age_seconds
                )
                for message in chat_messages
            ]
        scenario_tasks: list[_VoiceTask] = [
            _ScenarioDeliveryTask(
                delivery, self._store, self._settings.voice_delivery_max_age_seconds
            )
            for delivery in deliveries
            if delivery.channel == "voice"
        ]

        # Чередование: чат первым; сбой БД по заданию останавливает только свой источник.
        chat_stopped = False
        scenario_stopped = False
        for index in range(max(len(chat_tasks), len(scenario_tasks))):
            if index < len(chat_tasks) and not chat_stopped:
                chat_stopped = await self._process_task_guarded(chat_tasks[index])
            if index < len(scenario_tasks) and not scenario_stopped:
                scenario_stopped = await self._process_task_guarded(scenario_tasks[index])

    async def _process_task_guarded(self, task: _VoiceTask) -> bool:
        """Обрабатывает задание; True — сбой БД (остановить этот источник в цикле)."""
        try:
            await self._process_task(task)
        except DatabaseError as exc:
            stage = "deliver_one" if task.kind == "scenario" else "message_one"
            if task.kind == "scenario":
                logger.warning("Сбой хранилища при голосовой доставке — повторим в следующем цикле")
            else:
                logger.warning(
                    "Сбой хранилища при обработке голосового сообщения — повторим в следующем цикле"
                )
            await self._db_stage_error(stage, exc)
            return True
        except Exception as exc:  # noqa: BLE001 - один сбой не должен ронять цикл
            logger.warning(
                "%s: неожиданная ошибка (%s)",
                task.log_label(),
                type(exc).__name__,
            )
            details = task.base_details()
            details["error_type"] = type(exc).__name__
            await self._dlog(
                "warning",
                "Неожиданная ошибка голосовой доставки",
                details,
                dedup_key=f"delivery_unexpected:{task.key}",
            )
        return False

    async def run_forever(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Рабочий цикл: run_once → пауза POLL_SECONDS; неожиданные сбои логируются."""
        poll_seconds = self._settings.voice_notify_poll_seconds
        while stop_event is None or not stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("Неожиданная ошибка цикла голосовых уведомлений")
                await self._dlog(
                    "error",
                    "Неожиданная ошибка цикла голосовых уведомлений",
                    {"error_type": type(exc).__name__},
                    dedup_key="cycle_unexpected_error",
                )
            await sleep(poll_seconds)

    async def _load_alice_connected(self, task: _VoiceTask) -> bool | None:
        """Читает alice_connected; при ошибке обрабатывает задание и возвращает None."""
        try:
            state = await self._state_store.get_state(ALICE_CONNECTED)
        except StatesUnavailableError as exc:
            await self._schedule_retry(task, "voice_state_unavailable", type(exc).__name__)
            return None
        except (UnknownStateError, StateError) as exc:
            await self._fail(task, "voice_state_error", type(exc).__name__)
            return None
        return bool(state.value)

    async def _cancel_voice_disabled(self, task: _VoiceTask) -> None:
        await task.mark_cancelled("voice_disabled")
        logger.info("%s: отменено — alice_connected=false", task.log_label())
        await self._dlog(
            "info",
            task.cancelled_debug_message,
            {
                **task.base_details(),
                task.status_field: "cancelled",
                "reason": "voice_disabled",
            },
        )

    async def _alice_disabled_after_play_failure(self) -> bool:
        """Тихая перепроверка флага после неуспешного/прерванного play (без ретраев)."""
        try:
            state = await self._state_store.get_state(ALICE_CONNECTED)
        except (StatesUnavailableError, UnknownStateError, StateError):
            return False
        return not bool(state.value)

    async def _cancel_if_disabled_after_play_failure(self, task: _VoiceTask) -> bool:
        if not await self._alice_disabled_after_play_failure():
            return False
        await self._cancel_voice_disabled(task)
        return True

    async def _process_task(self, task: _VoiceTask) -> None:
        # Сначала alice_connected, затем возраст: выключенный голос — cancelled, не expired.
        connected = await self._load_alice_connected(task)
        if connected is None:
            return
        if not connected:
            await self._cancel_voice_disabled(task)
            return
        now = self._clock()
        now_dt = datetime.fromtimestamp(now, tz=UTC)
        created_at = task.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        age = (now_dt - created_at).total_seconds()
        if age > task.max_age_seconds:
            await task.mark_failed(task.expired_error, task.attempts)
            logger.info(
                "%s устарело (%.0f с) — failed (%s)",
                task.log_label(),
                age,
                task.expired_error,
            )
            await self._dlog(
                "warning",
                task.expired_debug_message,
                {
                    **task.base_details(),
                    task.status_field: "failed",
                    "reason": task.expired_error,
                    "attempts": task.attempts,
                },
            )
            return
        max_text_length = (
            self._settings.voice_chat_max_text_length
            if task.kind == "chat"
            else self._settings.voice_tts_max_text_length
        )
        text, _ = normalize_voice_text(task.raw_text, max_text_length)
        if not text:
            await self._fail(task, "voice_empty_text", "EmptyText")
            return
        # Перепроверка перед TTS: флаг мог измениться после первого чтения.
        connected = await self._load_alice_connected(task)
        if connected is None:
            return
        if not connected:
            await self._cancel_voice_disabled(task)
            return
        try:
            wav = await asyncio.to_thread(self._tts.synthesize, text)
        except TTSConfigurationError as exc:
            await self._fail(task, "tts_configuration_error", type(exc).__name__)
            return
        except TTSTextError as exc:
            await self._fail(task, "voice_invalid_text", type(exc).__name__)
            return
        except TTSError as exc:
            await self._schedule_retry(task, "tts_error", type(exc).__name__)
            return
        except Exception as exc:  # noqa: BLE001
            await self._schedule_retry(task, "tts_unexpected_error", type(exc).__name__)
            return
        # Перепроверка после TTS: пока синтезировали текст, голос могли выключить.
        connected = await self._load_alice_connected(task)
        if connected is None:
            return
        if not connected:
            await self._cancel_voice_disabled(task)
            return
        if not isinstance(wav, bytes):
            await self._fail(task, "voice_invalid_wav", "InvalidWavType")
            return
        try:
            inspect_wav(
                wav,
                max_bytes=self._settings.voice_max_wav_bytes,
                max_duration_seconds=self._settings.voice_max_wav_duration_seconds,
            )
        except InvalidWavError as exc:
            await self._fail(task, "voice_invalid_wav", type(exc).__name__)
            return
        try:
            # VoiceAgentGateway асинхронный (httpx): await не блокирует event loop,
            # wait_for ограничивает ожидание таймаутом воспроизведения.
            result = await asyncio.wait_for(
                self._agent.play_wav(wav, idempotency_key=str(task.key)),
                timeout=self._settings.voice_agent_play_timeout_seconds,
            )
        except VoiceAgentProtocolError as exc:
            if await self._cancel_if_disabled_after_play_failure(task):
                return
            await self._fail(task, "voice_agent_protocol_error", type(exc).__name__)
            return
        except VoiceAgentConnectionError as exc:
            if await self._cancel_if_disabled_after_play_failure(task):
                return
            await self._schedule_retry(task, "voice_connection_failed", type(exc).__name__)
            return
        except VoiceAgentUnavailableError as exc:
            if await self._cancel_if_disabled_after_play_failure(task):
                return
            await self._schedule_retry(task, "voice_agent_unavailable", type(exc).__name__)
            return
        except TimeoutError as exc:
            if await self._cancel_if_disabled_after_play_failure(task):
                return
            await self._schedule_retry(task, "voice_agent_timeout", type(exc).__name__)
            return
        except Exception as exc:  # noqa: BLE001
            if await self._cancel_if_disabled_after_play_failure(task):
                return
            await self._schedule_retry(task, "voice_agent_unexpected_error", type(exc).__name__)
            return
        if not result.played:
            if await self._cancel_if_disabled_after_play_failure(task):
                return
            await self._schedule_retry(task, "voice_not_played", "VoiceAgentPlayResult")
            return
        await task.mark_sent(datetime.fromtimestamp(self._clock(), tz=UTC), text)
        logger.info(
            "%s воспроизведено%s",
            task.log_label(),
            " (дубликат)" if result.duplicate else "",
        )
        await self._dlog(
            "info",
            task.sent_debug_message,
            {
                **task.base_details(),
                task.status_field: "sent",
                "attempts": task.attempts + 1,
                "duration_seconds": result.duration_seconds,
                "reason": "duplicate" if result.duplicate else "played",
            },
        )

    async def _fail(self, task: _VoiceTask, code: str, error_type: str) -> None:
        attempts = task.attempts + 1
        await task.mark_failed(code, attempts)
        logger.warning("%s: постоянная ошибка — failed (%s)", task.log_label(), code)
        await self._dlog(
            "error",
            task.failed_debug_message,
            {
                **task.base_details(),
                task.status_field: "failed",
                "attempts": attempts,
                "reason": code,
                "error_type": error_type,
            },
        )

    async def _schedule_retry(self, task: _VoiceTask, code: str, error_type: str) -> None:
        now = self._clock()
        attempts = task.attempts + 1
        base_details: dict[str, object] = {
            **task.base_details(),
            "error_type": error_type,
        }
        if attempts >= self._settings.voice_delivery_max_attempts:
            await task.mark_failed(code, attempts)
            logger.warning(
                "%s: исчерпаны попытки (%s) — failed (%s)",
                task.log_label(),
                attempts,
                code,
            )
            await self._dlog(
                "error",
                task.failed_debug_message,
                {
                    **base_details,
                    task.status_field: "failed",
                    "attempts": attempts,
                    "reason": code,
                },
            )
            return
        delay = backoff_seconds(attempts)
        next_attempt_at = datetime.fromtimestamp(now + delay, tz=UTC)
        await task.mark_retry(attempts, next_attempt_at, code)
        logger.info(
            "%s: повтор через %.0f с (попытка %s, %s)",
            task.log_label(),
            delay,
            attempts,
            code,
        )
        await self._dlog(
            "warning",
            task.retry_debug_message,
            {
                **base_details,
                task.status_field: "pending",
                "attempt": attempts,
                "next_attempt_at": next_attempt_at.isoformat(),
                "reason": code,
            },
        )


async def run() -> int:
    """Запускает воркер голосовых уведомлений; возвращает код выхода."""
    settings = Settings.from_env()
    if not settings.voice_notify_enabled:
        logger.info("Голосовые уведомления выключены: VOICE_NOTIFY_ENABLED=false")
        return 0
    if not settings.postgres_password:
        logger.error(
            "Голосовые уведомления требуют PostgreSQL: POSTGRES_PASSWORD пуст; "
            "контейнер будет перезапущен"
        )
        return 1
    database = Database(settings)
    debug_log = DebugLogger(PostgresDebugLogStore(database), "voice-notifier")
    agent = VoiceAgentClient(
        settings.voice_agent_socket,
        settings.voice_agent_token,
        timeout_seconds=settings.voice_agent_timeout_seconds,
        play_timeout_seconds=settings.voice_agent_play_timeout_seconds,
    )
    try:
        tts = SileroSynthesizer(
            model_path=settings.voice_tts_model_path,
            model_id=settings.voice_tts_model_id,
            speaker=settings.voice_tts_speaker,
            sample_rate=settings.voice_tts_sample_rate,
            threads=settings.voice_tts_threads,
            # TTS должен принимать и сценарные тексты, и более длинные ответы чата.
            max_text_length=max(
                settings.voice_tts_max_text_length, settings.voice_chat_max_text_length
            ),
        )
        voice_messages = PostgresVoiceMessageStore(database)
        worker = VoiceScenarioWorker(
            settings=settings,
            store=PostgresScenarioStore(database),
            tts=tts,
            agent=agent,
            state_store=PostgresStateStore(database),
            voice_messages=voice_messages,
            debug_log=debug_log,
        )
        try:
            tts.check_available()
        except TTSConfigurationError as exc:
            logger.error("TTS недоступен: %s", exc)
            await debug_log.error(
                "TTS недоступен",
                {
                    "stage": "tts_init",
                    "error_type": type(exc).__name__,
                    "reason": "model_unavailable",
                },
            )
            return 1
        try:
            logger.info("Воркер голосовых уведомлений запущен")
            await debug_log.info("Воркер голосовых уведомлений запущен", {"status": "started"})
            await worker.run_forever()
        except asyncio.CancelledError:
            logger.info("Воркер голосовых уведомлений останавливается")
            await debug_log.info("Воркер голосовых уведомлений остановлен", {"status": "stopped"})
    except TTSConfigurationError as exc:
        logger.error("Ошибка конфигурации TTS: %s", exc)
        await debug_log.error(
            "Ошибка конфигурации TTS",
            {"stage": "tts_init", "error_type": type(exc).__name__},
        )
        return 1
    finally:
        await agent.aclose()
        await database.close()
    return 0


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        code = asyncio.run(run())
    except KeyboardInterrupt:
        code = 0
    except SettingsError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
