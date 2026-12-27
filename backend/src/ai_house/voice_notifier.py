"""Воркер голосовых уведомлений сценариев: `python -m ai_house.voice_notifier`.

Каждый цикл забирает due-доставки канала `voice` (`due_deliveries`), проверяет
постоянное состояние `alice_connected` (до проверки возраста, перед TTS и после
TTS, а также после неуспешного/прерванного play), синтезирует текст (Silero TTS,
в отдельном потоке) и отправляет WAV локальному хост-агенту по Unix-сокету с
идемпотентным ключом `str(delivery.id)`. Временные сбои (агент недоступен,
таймаут, TTS-сбой, connect failure) — bounded retry с backoff; постоянные
(TTS-конфигурация, невалидный WAV, ошибка протокола агента) — сразу `failed`.
При `alice_connected=false` доставка отменяется (`cancelled/voice_disabled`).
Текст сообщений, токены и секреты в логи не попадают.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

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
from ai_house.voice_tts import (
    InvalidWavError,
    SileroSynthesizer,
    TTSConfigurationError,
    TTSError,
    TTSTextError,
    VoiceSynthesizer,
    inspect_wav,
)

logger = logging.getLogger("ai_house.voice_notifier")

_DELIVERY_BATCH_LIMIT = 10


class VoiceScenarioWorker:
    """Последовательная обработка voice-доставок (один воркер, один цикл)."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: ScenarioStore,
        tts: VoiceSynthesizer,
        agent: VoiceAgentGateway,
        state_store: StateStore,
        clock: Callable[[], float] | None = None,
        debug_log: DebugLogger | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._tts = tts
        self._agent = agent
        self._state_store = state_store
        self._clock = clock or (lambda: datetime.now(tz=UTC).timestamp())
        self._debug = debug_log or DebugLogger(None, "voice-notifier")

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

    async def run_once(self) -> None:
        """Один цикл: pending voice-доставки по одной, без параллельного звука."""
        now_dt = datetime.fromtimestamp(self._clock(), tz=UTC)
        try:
            deliveries = await self._store.due_deliveries(
                now_dt, channel="voice", limit=_DELIVERY_BATCH_LIMIT
            )
        except DatabaseError as exc:
            logger.warning("Хранилище сценариев недоступно — цикл голосовых доставок пропущен")
            await self._db_stage_error("due_deliveries", exc)
            return
        for delivery in deliveries:
            if delivery.channel != "voice":
                continue
            try:
                await self._process_delivery(delivery)
            except DatabaseError as exc:
                logger.warning("Сбой хранилища при голосовой доставке — повторим в следующем цикле")
                await self._db_stage_error("deliver_one", exc)
                return
            except Exception as exc:  # noqa: BLE001 - один сбой не должен ронять цикл
                logger.warning(
                    "Неожиданная ошибка голосовой доставки %s (%s)",
                    delivery.incident_id,
                    type(exc).__name__,
                )
                await self._dlog(
                    "warning",
                    "Неожиданная ошибка голосовой доставки",
                    {
                        "incident_id": str(delivery.incident_id),
                        "event_id": delivery.event_id,
                        "channel": "voice",
                        "error_type": type(exc).__name__,
                    },
                    dedup_key=f"delivery_unexpected:{delivery.incident_id}",
                )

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

    async def _load_alice_connected(self, delivery: ScenarioDelivery) -> bool | None:
        """Читает alice_connected; при ошибке хранилища обрабатывает доставку и возвращает None."""
        try:
            state = await self._state_store.get_state(ALICE_CONNECTED)
        except StatesUnavailableError as exc:
            await self._schedule_retry(delivery, "voice_state_unavailable", type(exc).__name__)
            return None
        except (UnknownStateError, StateError) as exc:
            await self._fail(delivery, "voice_state_error", type(exc).__name__)
            return None
        return bool(state.value)

    async def _cancel_voice_disabled(self, delivery: ScenarioDelivery) -> None:
        await self._store.mark_delivery_cancelled(delivery.id, "voice_disabled")
        logger.info("Голосовая доставка %s отменена: alice_connected=false", delivery.incident_id)
        await self._dlog(
            "info",
            "Голосовая доставка отменена",
            {
                "incident_id": str(delivery.incident_id),
                "event_id": delivery.event_id,
                "channel": "voice",
                "status": "cancelled",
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

    async def _cancel_if_disabled_after_play_failure(self, delivery: ScenarioDelivery) -> bool:
        if not await self._alice_disabled_after_play_failure():
            return False
        await self._cancel_voice_disabled(delivery)
        return True

    async def _process_delivery(self, delivery: ScenarioDelivery) -> None:
        if delivery.channel != "voice":
            return
        # Сначала alice_connected, затем возраст: выключенный голос — cancelled, не expired.
        connected = await self._load_alice_connected(delivery)
        if connected is None:
            return
        if not connected:
            await self._cancel_voice_disabled(delivery)
            return
        now = self._clock()
        now_dt = datetime.fromtimestamp(now, tz=UTC)
        created_at = delivery.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        age = (now_dt - created_at).total_seconds()
        if age > self._settings.voice_delivery_max_age_seconds:
            await self._store.mark_delivery_failed(
                delivery.id, "voice_delivery_expired", delivery.attempts
            )
            logger.info(
                "Голосовая доставка %s устарела (%.0f с) — failed", delivery.incident_id, age
            )
            await self._dlog(
                "warning",
                "Голосовая доставка устарела",
                {
                    "incident_id": str(delivery.incident_id),
                    "event_id": delivery.event_id,
                    "channel": "voice",
                    "status": "failed",
                    "reason": "voice_delivery_expired",
                    "attempts": delivery.attempts,
                },
            )
            return
        text = (delivery.message_text or "").strip()
        if not text:
            await self._fail(delivery, "voice_empty_text", "EmptyText")
            return
        limit = self._settings.voice_tts_max_text_length
        if len(text) > limit:
            text = text[:limit].rstrip()
            if not text:
                await self._fail(delivery, "voice_empty_text", "EmptyText")
                return
        # Перепроверка перед TTS: флаг мог измениться после первого чтения.
        connected = await self._load_alice_connected(delivery)
        if connected is None:
            return
        if not connected:
            await self._cancel_voice_disabled(delivery)
            return
        try:
            wav = await asyncio.to_thread(self._tts.synthesize, text)
        except TTSConfigurationError as exc:
            await self._fail(delivery, "tts_configuration_error", type(exc).__name__)
            return
        except TTSTextError as exc:
            await self._fail(delivery, "voice_invalid_text", type(exc).__name__)
            return
        except TTSError as exc:
            await self._schedule_retry(delivery, "tts_error", type(exc).__name__)
            return
        except Exception as exc:  # noqa: BLE001
            await self._schedule_retry(delivery, "tts_unexpected_error", type(exc).__name__)
            return
        # Перепроверка после TTS: пока синтезировали текст, голос могли выключить.
        connected = await self._load_alice_connected(delivery)
        if connected is None:
            return
        if not connected:
            await self._cancel_voice_disabled(delivery)
            return
        if not isinstance(wav, bytes):
            await self._fail(delivery, "voice_invalid_wav", "InvalidWavType")
            return
        try:
            inspect_wav(
                wav,
                max_bytes=self._settings.voice_max_wav_bytes,
                max_duration_seconds=self._settings.voice_max_wav_duration_seconds,
            )
        except InvalidWavError as exc:
            await self._fail(delivery, "voice_invalid_wav", type(exc).__name__)
            return
        try:
            # VoiceAgentGateway асинхронный (httpx): await не блокирует event loop,
            # wait_for ограничивает ожидание таймаутом воспроизведения.
            result = await asyncio.wait_for(
                self._agent.play_wav(wav, idempotency_key=str(delivery.id)),
                timeout=self._settings.voice_agent_play_timeout_seconds,
            )
        except VoiceAgentProtocolError as exc:
            if await self._cancel_if_disabled_after_play_failure(delivery):
                return
            await self._fail(delivery, "voice_agent_protocol_error", type(exc).__name__)
            return
        except VoiceAgentConnectionError as exc:
            if await self._cancel_if_disabled_after_play_failure(delivery):
                return
            await self._schedule_retry(delivery, "voice_connection_failed", type(exc).__name__)
            return
        except VoiceAgentUnavailableError as exc:
            if await self._cancel_if_disabled_after_play_failure(delivery):
                return
            await self._schedule_retry(delivery, "voice_agent_unavailable", type(exc).__name__)
            return
        except TimeoutError as exc:
            if await self._cancel_if_disabled_after_play_failure(delivery):
                return
            await self._schedule_retry(delivery, "voice_agent_timeout", type(exc).__name__)
            return
        except Exception as exc:  # noqa: BLE001
            if await self._cancel_if_disabled_after_play_failure(delivery):
                return
            await self._schedule_retry(delivery, "voice_agent_unexpected_error", type(exc).__name__)
            return
        if not result.played:
            if await self._cancel_if_disabled_after_play_failure(delivery):
                return
            await self._schedule_retry(delivery, "voice_not_played", "VoiceAgentPlayResult")
            return
        await self._store.mark_delivery_sent(
            delivery.id, datetime.fromtimestamp(self._clock(), tz=UTC)
        )
        logger.info(
            "Голосовая доставка %s воспроизведена%s",
            delivery.incident_id,
            " (дубликат)" if result.duplicate else "",
        )
        await self._dlog(
            "info",
            "Голосовая доставка воспроизведена",
            {
                "incident_id": str(delivery.incident_id),
                "event_id": delivery.event_id,
                "channel": "voice",
                "status": "sent",
                "attempts": delivery.attempts + 1,
                "duration_seconds": result.duration_seconds,
                "reason": "duplicate" if result.duplicate else "played",
            },
        )

    async def _fail(self, delivery: ScenarioDelivery, code: str, error_type: str) -> None:
        attempts = delivery.attempts + 1
        await self._store.mark_delivery_failed(delivery.id, code, attempts)
        logger.warning(
            "Голосовая доставка %s: постоянная ошибка — failed (%s)",
            delivery.incident_id,
            code,
        )
        await self._dlog(
            "error",
            "Голосовая доставка не удалась",
            {
                "incident_id": str(delivery.incident_id),
                "event_id": delivery.event_id,
                "channel": "voice",
                "status": "failed",
                "attempts": attempts,
                "reason": code,
                "error_type": error_type,
            },
        )

    async def _schedule_retry(self, delivery: ScenarioDelivery, code: str, error_type: str) -> None:
        now = self._clock()
        attempts = delivery.attempts + 1
        base_details: dict[str, object] = {
            "incident_id": str(delivery.incident_id),
            "event_id": delivery.event_id,
            "channel": "voice",
            "error_type": error_type,
        }
        if attempts >= self._settings.voice_delivery_max_attempts:
            await self._store.mark_delivery_failed(delivery.id, code, attempts)
            logger.warning(
                "Голосовая доставка %s: исчерпаны попытки (%s) — failed (%s)",
                delivery.incident_id,
                attempts,
                code,
            )
            await self._dlog(
                "error",
                "Голосовая доставка не удалась",
                {**base_details, "status": "failed", "attempts": attempts, "reason": code},
            )
            return
        delay = backoff_seconds(attempts)
        next_attempt_at = datetime.fromtimestamp(now + delay, tz=UTC)
        await self._store.mark_delivery_retry(delivery.id, attempts, next_attempt_at, code)
        logger.info(
            "Голосовая доставка %s: повтор через %.0f с (попытка %s, %s)",
            delivery.incident_id,
            delay,
            attempts,
            code,
        )
        await self._dlog(
            "warning",
            "Повтор голосовой доставки",
            {
                **base_details,
                "status": "pending",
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
            max_text_length=settings.voice_tts_max_text_length,
        )
        worker = VoiceScenarioWorker(
            settings=settings,
            store=PostgresScenarioStore(database),
            tts=tts,
            agent=agent,
            state_store=PostgresStateStore(database),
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
