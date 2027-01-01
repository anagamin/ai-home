"""Воркер голосового ввода: `python -m ai_house.speech_worker`.

Источник аудио выбирается `SPEECH_AUDIO_SOURCE` (ADR-0015): `inbox` (по
умолчанию) — каталог `SPEECH_INBOX_DIR` с WAV-файлами (`DirectorySpeechSource`);
`microphone` — поток с USB-микрофона через `parec` (`MicrophoneSpeechSource`),
который режется потоковым сегментером (`StreamingSpeechSegmenter`) на команды.
Файл принимается только после стабильного размера/mtime (рекомендуется запись
во временное имя → атомарный `mv` в inbox). Воркер пишет heartbeat-файл для
healthcheck, ведёт учёт запусков в `voice_command_runs` (retention 30 дней,
для микрофона `source='microphone'` и стабильный id события), чистит старые
`.done`/`.failed` и постановку ответа в `voice_messages` выполняет только при
явном `SPEECH_ENQUEUE_VOICE=true` (по умолчанию false — без реального
воспроизведения на колонке на этом этапе).

При `SPEECH_ENABLED=false` модели не загружаются: воркер держит heartbeat
со статусом `disabled` и ждёт остановки (без restart-loop контейнера).
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from ai_house.audio_io import (
    AudioTooLargeError,
    AudioTooLongError,
    DecodedAudio,
    InvalidAudioError,
    SpeechAudioError,
    decode_wav,
)
from ai_house.brain import answer_with_ai
from ai_house.config import Settings, SettingsError
from ai_house.conversation_service import ConversationResult, handle_text_message
from ai_house.conversations import (
    MAIN_CONVERSATION_KEY,
    PostgresConversationStore,
)
from ai_house.db import Database, DatabaseError
from ai_house.debug_log import DebugLogger, DebugLogLevel, PostgresDebugLogStore
from ai_house.frigate import FrigateClient
from ai_house.llm import DeepSeekProvider
from ai_house.notification_events import PostgresNotificationEventStore
from ai_house.speech_microphone import MicrophoneSpeechSource
from ai_house.speech_pipeline import (
    CapturedSpeech,
    PipelineResult,
    SpeechPipeline,
    SpeechPipelineBusyError,
    StreamingSpeechSegmenter,
    create_speech_pipeline,
)
from ai_house.states import PostgresStateStore
from ai_house.stt import STTError, STTTranscriptionError
from ai_house.vad import VadError
from ai_house.voice_command_runs import (
    PostgresVoiceCommandRunStore,
    VoiceCommandRun,
    VoiceCommandRunStore,
)
from ai_house.voice_messages import PostgresVoiceMessageStore
from ai_house.wake_word import WakeWordError

logger = logging.getLogger("ai_house.speech_worker")

_CLEANUP_INTERVAL_SECONDS = 3600.0
_CLEANUP_RETRY_SECONDS = 60.0
_MAX_TEXT_LENGTH = 20000
_MAX_RETRY_BACKOFF_SECONDS = 300.0
_MICROPHONE_HEARTBEAT_FRAMES = 100  # ~8 с при кадрах 80 мс
_MICROPHONE_STALL_SECONDS = 15.0  # нет кадров дольше — heartbeat degraded


@dataclass(frozen=True)
class AudioClip:
    """Входной аудиоклип из источника (имя + сырые байты WAV)."""

    name: str
    data: bytes


class SpeechAudioSource(Protocol):
    """Интерфейс источника аудио: файл/синтетика сейчас, микрофон позже."""

    async def poll(self, limit: int = 1) -> list[AudioClip]: ...

    def complete(self, clip: AudioClip, success: bool) -> None: ...

    def cleanup_processed(self, retention_days: int, now: datetime) -> int: ...


class DirectorySpeechSource:
    """Файловый источник: `*.wav` из inbox; после обработки — `.done`/`.failed`."""

    def __init__(self, inbox_dir: str, *, max_bytes: int) -> None:
        self._inbox = Path(inbox_dir)
        self._max_bytes = max_bytes
        # имя → (size, mtime_ns): файл считается готовым после двух одинаковых poll
        self._seen_stats: dict[str, tuple[int, int]] = {}

    def ensure_ready(self) -> None:
        self._inbox.mkdir(parents=True, exist_ok=True)

    async def poll(self, limit: int = 1) -> list[AudioClip]:
        return await asyncio.to_thread(self._poll_sync, limit)

    def _poll_sync(self, limit: int) -> list[AudioClip]:
        self.ensure_ready()
        clips: list[AudioClip] = []
        current_names: set[str] = set()
        for path in sorted(self._inbox.glob("*.wav")):
            if path.name.startswith(".") or not path.is_file():
                continue
            current_names.add(path.name)
            try:
                stat = path.stat()
            except OSError as exc:
                logger.warning("Не удалось проверить WAV в inbox (%s)", type(exc).__name__)
                continue
            key = (int(stat.st_size), int(stat.st_mtime_ns))
            if self._seen_stats.get(path.name) != key:
                # Файл мог ещё дописываться: запоминаем состояние и ждём следующий цикл.
                self._seen_stats[path.name] = key
                continue
            if len(clips) >= limit:
                continue
            try:
                with path.open("rb") as stream:
                    data = stream.read(self._max_bytes + 1)
            except OSError as exc:
                logger.warning("Не удалось прочитать WAV из inbox (%s)", type(exc).__name__)
                self._seen_stats.pop(path.name, None)
                continue
            clips.append(AudioClip(name=path.name, data=data))
        for name in list(self._seen_stats):
            if name not in current_names:
                del self._seen_stats[name]
        return clips

    def complete(self, clip: AudioClip, success: bool) -> None:
        name = Path(clip.name).name
        self._seen_stats.pop(name, None)
        path = self._inbox / name
        if not path.exists():
            return
        suffix = ".done" if success else ".failed"
        target = path.with_name(path.name + suffix)
        counter = 1
        while target.exists():
            target = path.with_name(f"{path.name}.{counter}{suffix}")
            counter += 1
        try:
            path.rename(target)
        except OSError as exc:
            logger.warning("Не удалось переименовать WAV в inbox (%s)", type(exc).__name__)

    def cleanup_processed(self, retention_days: int, now: datetime) -> int:
        """Удаляет `.wav.done`/`.wav.failed` старше retention_days по mtime."""
        if retention_days < 1:
            raise ValueError("retention_days должен быть положительным")
        cutoff = now.timestamp() - retention_days * 86400.0
        removed = 0
        for pattern in ("*.wav.done", "*.wav.failed"):
            for path in self._inbox.glob(pattern):
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink()
                        removed += 1
                except OSError as exc:
                    logger.warning("Не удалось удалить обработанный WAV (%s)", type(exc).__name__)
        return removed


def _error_code(exc: Exception) -> str:
    if isinstance(exc, AudioTooLargeError):
        return "audio_too_large"
    if isinstance(exc, AudioTooLongError):
        return "audio_too_long"
    if isinstance(exc, InvalidAudioError):
        return "invalid_audio"
    if isinstance(exc, SpeechAudioError):
        return "invalid_audio"
    if isinstance(exc, WakeWordError):
        return "wake_word_error"
    if isinstance(exc, VadError):
        return "vad_error"
    if isinstance(exc, STTError):
        return "stt_error"
    if isinstance(exc, SpeechPipelineBusyError):
        return "pipeline_busy"
    return "unexpected_error"


def _is_retryable(exc: Exception) -> bool:
    """Временные сбои STT/занятости пайплайна — повтор с backoff, файл не теряем."""
    return isinstance(exc, STTTranscriptionError | SpeechPipelineBusyError)


class SpeechWorker:
    """Обработка голосовых команд: один клип за цикл, без параллельного inference."""

    def __init__(
        self,
        *,
        settings: Settings,
        source: SpeechAudioSource | None = None,
        microphone: MicrophoneSpeechSource | None = None,
        segmenter: StreamingSpeechSegmenter | None = None,
        pipeline: SpeechPipeline,
        run_store: VoiceCommandRunStore,
        handle_text: Callable[[str], Awaitable[ConversationResult]],
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
        debug_log: DebugLogger | None = None,
    ) -> None:
        self._settings = settings
        self._source = source
        self._microphone = microphone
        self._segmenter = segmenter
        self._pipeline = pipeline
        self._run_store = run_store
        self._handle_text = handle_text
        self._clock = clock or (lambda: time.time())
        self._monotonic = monotonic or time.monotonic
        self._debug = debug_log or DebugLogger(None, "speech-worker")
        self._heartbeat_path = Path(settings.speech_heartbeat_path)
        self._last_cleanup: float | None = None
        self._cleanup_retry_at: float | None = None
        self._attempts: dict[str, int] = {}
        self._retry_at: dict[str, float] = {}
        self._wake_model_label = settings.speech_wake_model_name
        self._stt_model_label = self._stt_label(settings)

    @staticmethod
    def _stt_label(settings: Settings) -> str:
        label = f"{settings.speech_stt_model_name}:{settings.speech_stt_quantization}"
        if settings.speech_stt_model_revision:
            label = f"{label}@{settings.speech_stt_model_revision}"
        return label[:128]

    def write_heartbeat(self, status: str = "ready") -> None:
        """Обновить heartbeat-файл (mtime/содержимое без секретов)."""
        try:
            self._heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            self._heartbeat_path.write_text(f"{status} {int(self._clock())}\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("Не удалось обновить heartbeat speech-worker (%s)", type(exc).__name__)

    async def _debug_log(
        self,
        level: DebugLogLevel,
        message: str,
        details: dict[str, object] | None = None,
        *,
        dedup_key: str | None = None,
    ) -> None:
        await self._debug.log(level, message, details, dedup_key=dedup_key)

    async def _maybe_cleanup(self, now: float) -> None:
        if self._cleanup_retry_at is not None and now < self._cleanup_retry_at:
            return
        if self._last_cleanup is not None and now - self._last_cleanup < _CLEANUP_INTERVAL_SECONDS:
            return
        retention_days = self._settings.speech_retention_days
        now_dt = datetime.fromtimestamp(now, tz=UTC)
        try:
            removed = await self._run_store.cleanup(retention_days, now=now_dt)
        except DatabaseError as exc:
            self._cleanup_retry_at = now + _CLEANUP_RETRY_SECONDS
            logger.warning("Очистка voice_command_runs не выполнена (%s)", type(exc).__name__)
            await self._debug_log(
                "warning",
                "Ошибка очистки голосовых запусков",
                {"stage": "cleanup_voice_command_runs", "error_type": type(exc).__name__},
                dedup_key=f"db:cleanup_voice_command_runs:{type(exc).__name__}",
            )
            return
        removed_files = 0
        if self._source is not None:
            try:
                removed_files = await asyncio.to_thread(
                    self._source.cleanup_processed, retention_days, now_dt
                )
            except Exception as exc:  # noqa: BLE001 - очистка файлов не роняет цикл
                logger.warning("Очистка обработанных WAV не выполнена (%s)", type(exc).__name__)
        self._last_cleanup = now
        self._cleanup_retry_at = None
        if removed or removed_files:
            logger.info("Очистка голосовых запусков: БД=%s, файлов=%s", removed, removed_files)
            await self._debug_log(
                "info",
                "Очистка голосовых запусков",
                {
                    "removed": removed,
                    "removed_files": removed_files,
                    "retention_days": retention_days,
                },
            )

    async def run_once(self) -> None:
        """Один цикл: heartbeat, очистка, не более одного готового WAV из источника."""
        if self._source is None:
            return
        self.write_heartbeat("ready")
        now = self._clock()
        await self._maybe_cleanup(now)
        try:
            clips = await self._source.poll(limit=1)
        except Exception as exc:  # noqa: BLE001 - сбой источника не роняет цикл,
            # следующий poll повторит попытку (файл не помечается обработанным)
            logger.warning("Источник аудио недоступен (%s)", type(exc).__name__)
            await self._debug_log(
                "warning",
                "Источник аудио недоступен",
                {"stage": "source_poll", "error_type": type(exc).__name__},
                dedup_key=f"source_poll:{type(exc).__name__}",
            )
            return
        for clip in clips:
            retry_at = self._retry_at.get(clip.name)
            if retry_at is not None and now < retry_at:
                continue
            await self._process_clip(clip)
        self.write_heartbeat("ready")

    async def _record_run(self, run: VoiceCommandRun) -> bool:
        try:
            await self._run_store.add(run)
        except DatabaseError as exc:
            logger.warning("Не удалось сохранить голосовой запуск (%s)", type(exc).__name__)
            await self._debug_log(
                "warning",
                "Не удалось сохранить голосовой запуск",
                {"stage": "record_run", "error_type": type(exc).__name__},
                dedup_key=f"record_run:{type(exc).__name__}",
            )
            return False
        except ValueError as exc:
            logger.warning("Некорректная запись голосового запуска (%s)", type(exc).__name__)
            return False
        return True

    def _schedule_retry(self, clip_name: str, now: float) -> bool:
        """Запланировать повтор; False — попытки исчерпаны."""
        attempts = self._attempts.get(clip_name, 0) + 1
        self._attempts[clip_name] = attempts
        if attempts >= self._settings.speech_max_attempts:
            return False
        backoff = min(
            self._settings.speech_retry_backoff_seconds * (2 ** (attempts - 1)),
            _MAX_RETRY_BACKOFF_SECONDS,
        )
        self._retry_at[clip_name] = now + backoff
        return True

    def _clear_retry(self, clip_name: str) -> None:
        self._attempts.pop(clip_name, None)
        self._retry_at.pop(clip_name, None)

    async def _complete(self, clip: AudioClip, success: bool) -> None:
        try:
            await asyncio.to_thread(self._source.complete, clip, success)
        except Exception as exc:  # noqa: BLE001 - ошибка rename не роняет воркер
            logger.warning("Не удалось пометить WAV обработанным (%s)", type(exc).__name__)
        self._clear_retry(clip.name)

    async def _finish_run(
        self, clip: AudioClip, run: VoiceCommandRun, *, complete_success: bool
    ) -> None:
        recorded = await self._record_run(run)
        if not recorded:
            now = self._clock()
            if self._schedule_retry(clip.name, now):
                await self._debug_log(
                    "warning",
                    "Запуск не сохранён — файл остаётся в inbox для повтора",
                    {"stage": "record_run", "attempt": self._attempts[clip.name]},
                    dedup_key=f"record_retry:{clip.name}",
                )
                return
            # Попытки записи исчерпаны: не помечаем .done, фиксируем .failed.
            await self._complete(clip, False)
            return
        await self._complete(clip, complete_success)

    async def _handle_retryable_error(
        self, clip: AudioClip, error_code: str, error_type: str, now: float
    ) -> bool:
        if not self._schedule_retry(clip.name, now):
            return False
        logger.warning("Временная ошибка голосового клипа (%s), повтор позже", error_code)
        await self._debug_log(
            "warning",
            "Временная ошибка обработки голосового клипа",
            {
                "stage": "retry",
                "reason": error_code,
                "error_type": error_type,
                "attempt": self._attempts[clip.name],
            },
            dedup_key=f"retry:{error_code}:{error_type}",
        )
        return True

    def _base_latency(self, started: float) -> dict[str, float]:
        return {"total_ms": round((time.perf_counter() - started) * 1000.0, 2)}

    async def _process_clip(self, clip: AudioClip) -> None:
        started = time.perf_counter()
        self.write_heartbeat("busy")
        decoded: DecodedAudio | None = None
        result: PipelineResult | None = None
        error_code: str | None = None
        error_type: str | None = None
        retryable = False
        try:
            decoded = decode_wav(
                clip.data,
                max_bytes=self._settings.speech_max_audio_bytes,
                max_duration_seconds=self._settings.speech_max_audio_seconds,
            )
            result = await asyncio.to_thread(self._pipeline.process, decoded.pcm)
        except Exception as exc:  # noqa: BLE001 - классифицируется и не роняет воркер
            error_code = _error_code(exc)
            error_type = type(exc).__name__
            retryable = _is_retryable(exc)
            logger.warning("Голосовой клип не обработан: %s (%s)", error_code, error_type)
            await self._debug_log(
                "warning",
                "Ошибка обработки голосового клипа",
                {"stage": "pipeline", "reason": error_code, "error_type": error_type},
                dedup_key=f"pipeline:{error_code}:{error_type}",
            )

        if error_code is not None and retryable:
            if await self._handle_retryable_error(
                clip, error_code, error_type or "", self._clock()
            ):
                self.write_heartbeat("ready")
                return

        if decoded is not None and result is not None and result.status == "ok":
            await self._handle_recognized(clip, decoded, result, started)
            return

        now_dt = datetime.fromtimestamp(self._clock(), tz=UTC)
        if decoded is not None and result is not None:
            run = VoiceCommandRun(
                id=uuid.uuid4(),
                source="file",
                status=result.status,
                wake_model=self._wake_model_label,
                stt_model=self._stt_model_label,
                wake_score=result.wake_score,
                audio_duration_seconds=decoded.duration_seconds,
                command_duration_seconds=result.command_duration_seconds,
                latency_ms=dict(result.latency_ms),
                created_at=now_dt,
            )
            await self._finish_run(clip, run, complete_success=True)
        else:
            run = VoiceCommandRun(
                id=uuid.uuid4(),
                source="file",
                status="error",
                wake_model=self._wake_model_label,
                stt_model=self._stt_model_label,
                error=error_code or "unexpected_error",
                audio_duration_seconds=decoded.duration_seconds if decoded else None,
                latency_ms=self._base_latency(started),
                created_at=now_dt,
            )
            await self._finish_run(clip, run, complete_success=False)
        self.write_heartbeat("ready")

    async def _handle_recognized(
        self,
        clip: AudioClip,
        decoded: DecodedAudio,
        result: PipelineResult,
        started: float,
    ) -> None:
        transcript = result.transcript or ""
        self.write_heartbeat("busy")
        handler_started = time.perf_counter()
        try:
            conversation: ConversationResult = await self._handle_text(transcript)
        except Exception as exc:  # noqa: BLE001 - сбой мозга/LLM/БД не роняет воркер
            error_code = "handler_error"
            logger.warning("Ошибка обработки голосовой команды (%s)", type(exc).__name__)
            await self._debug_log(
                "warning",
                "Ошибка обработки голосовой команды",
                {"stage": "conversation", "error_type": type(exc).__name__},
                dedup_key=f"conversation:{type(exc).__name__}",
            )
            latency = dict(result.latency_ms)
            latency["brain_ms"] = round((time.perf_counter() - handler_started) * 1000.0, 2)
            latency["total_ms"] = self._base_latency(started)["total_ms"]
            run = VoiceCommandRun(
                id=uuid.uuid4(),
                source="file",
                status="error",
                wake_model=self._wake_model_label,
                stt_model=self._stt_model_label,
                transcript=transcript[:_MAX_TEXT_LENGTH] or None,
                error=error_code,
                wake_score=result.wake_score,
                audio_duration_seconds=decoded.duration_seconds,
                command_duration_seconds=result.command_duration_seconds,
                latency_ms=latency,
                created_at=datetime.fromtimestamp(self._clock(), tz=UTC),
            )
            await self._finish_run(clip, run, complete_success=False)
            self.write_heartbeat("ready")
            return
        brain_ms = round((time.perf_counter() - handler_started) * 1000.0, 2)
        latency = dict(result.latency_ms)
        latency["brain_ms"] = brain_ms
        latency["total_ms"] = self._base_latency(started)["total_ms"]
        answer = conversation.answer
        voice_message_id = None
        if conversation.voice is not None and conversation.voice.status == "queued":
            voice_message_id = conversation.voice.message_id
        run = VoiceCommandRun(
            id=uuid.uuid4(),
            source="file",
            status="ok",
            wake_model=self._wake_model_label,
            stt_model=self._stt_model_label,
            transcript=transcript[:_MAX_TEXT_LENGTH] or None,
            reply=answer.reply[:_MAX_TEXT_LENGTH],
            answer_status=answer.status,
            voice_message_id=voice_message_id,
            wake_score=result.wake_score,
            audio_duration_seconds=decoded.duration_seconds,
            command_duration_seconds=result.command_duration_seconds,
            latency_ms=latency,
            created_at=datetime.fromtimestamp(self._clock(), tz=UTC),
        )
        await self._finish_run(clip, run, complete_success=True)
        self.write_heartbeat("ready")

    async def _record_microphone_run(
        self,
        run: VoiceCommandRun,
        *,
        sleep: Callable[[float], Awaitable[None]],
    ) -> bool:
        """Записать запуск с микрофона; повторы идут с тем же run.id (идемпотентно)."""
        attempts = 0
        while True:
            attempts += 1
            try:
                await self._run_store.add(run)
                return True
            except DatabaseError as exc:
                if attempts >= self._settings.speech_max_attempts:
                    logger.warning(
                        "Не удалось сохранить запуск с микрофона (source=microphone, %s)",
                        type(exc).__name__,
                    )
                    await self._debug_log(
                        "warning",
                        "Не удалось сохранить голосовой запуск",
                        {
                            "stage": "record_run",
                            "source": "microphone",
                            "error_type": type(exc).__name__,
                        },
                        dedup_key=f"record_run:microphone:{type(exc).__name__}",
                    )
                    return False
                backoff = min(
                    self._settings.speech_retry_backoff_seconds * (2 ** (attempts - 1)),
                    _MAX_RETRY_BACKOFF_SECONDS,
                )
                logger.warning(
                    "Не удалось сохранить запуск с микрофона (%s), повтор через %.1f с",
                    type(exc).__name__,
                    backoff,
                )
                await sleep(backoff)
            except ValueError as exc:
                logger.warning("Некорректная запись голосового запуска (%s)", type(exc).__name__)
                return False

    async def _record_microphone_result(
        self,
        event_id: uuid.UUID,
        result: PipelineResult,
        *,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        run = VoiceCommandRun(
            id=event_id,
            source="microphone",
            status=result.status,
            wake_model=self._wake_model_label,
            stt_model=self._stt_model_label,
            transcript=(result.transcript or "")[:_MAX_TEXT_LENGTH] or None,
            wake_score=result.wake_score,
            audio_duration_seconds=result.input_duration_seconds,
            command_duration_seconds=result.command_duration_seconds,
            latency_ms=dict(result.latency_ms),
            created_at=datetime.fromtimestamp(self._clock(), tz=UTC),
        )
        await self._record_microphone_run(run, sleep=sleep)

    async def _handle_microphone_outcome(
        self,
        *,
        event_id: uuid.UUID,
        outcome: CapturedSpeech | PipelineResult,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self.write_heartbeat("busy")
        if isinstance(outcome, PipelineResult):
            await self._record_microphone_result(event_id, outcome, sleep=sleep)
            return
        segmenter = self._segmenter
        if segmenter is None:
            logger.warning("Потоковый сегментер не настроен")
            return
        result: PipelineResult | None = None
        attempts = 0
        while True:
            attempts += 1
            try:
                result = await asyncio.to_thread(segmenter.transcribe_captured, outcome)
                break
            except Exception as exc:  # noqa: BLE001 - классифицируется, воркер не падает
                error_code = _error_code(exc)
                error_type = type(exc).__name__
                if _is_retryable(exc) and attempts < self._settings.speech_max_attempts:
                    backoff = min(
                        self._settings.speech_retry_backoff_seconds * (2 ** (attempts - 1)),
                        _MAX_RETRY_BACKOFF_SECONDS,
                    )
                    logger.warning(
                        "Временная ошибка распознавания с микрофона (%s), повтор через %.1f с",
                        error_code,
                        backoff,
                    )
                    await self._debug_log(
                        "warning",
                        "Временная ошибка распознавания с микрофона",
                        {
                            "stage": "microphone_stt",
                            "reason": error_code,
                            "error_type": error_type,
                            "attempt": attempts,
                        },
                        dedup_key=f"microphone_stt:{error_code}:{error_type}",
                    )
                    await sleep(backoff)
                    continue
                logger.warning("Команда с микрофона не распознана: %s (%s)", error_code, error_type)
                await self._debug_log(
                    "warning",
                    "Ошибка распознавания с микрофона",
                    {
                        "stage": "microphone_stt",
                        "reason": error_code,
                        "error_type": error_type,
                        "attempt": attempts,
                    },
                    dedup_key=f"microphone_stt:{error_code}:{error_type}",
                )
                run = VoiceCommandRun(
                    id=event_id,
                    source="microphone",
                    status="error",
                    wake_model=self._wake_model_label,
                    stt_model=self._stt_model_label,
                    error=error_code,
                    wake_score=outcome.wake_score,
                    audio_duration_seconds=outcome.input_duration_seconds,
                    command_duration_seconds=outcome.command_duration_seconds,
                    latency_ms={
                        "wake_ms": outcome.wake_ms,
                        "vad_ms": outcome.vad_ms,
                        "total_ms": round(outcome.wake_ms + outcome.vad_ms, 2),
                    },
                    created_at=datetime.fromtimestamp(self._clock(), tz=UTC),
                )
                await self._record_microphone_run(run, sleep=sleep)
                return
        if result is None:
            return
        if result.status == "ok":
            await self._handle_microphone_recognized(event_id, outcome, result, sleep=sleep)
            return
        await self._record_microphone_result(event_id, result, sleep=sleep)

    async def _handle_microphone_recognized(
        self,
        event_id: uuid.UUID,
        captured: CapturedSpeech,
        result: PipelineResult,
        *,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        transcript = result.transcript or ""
        self.write_heartbeat("busy")
        handler_started = time.perf_counter()
        try:
            conversation: ConversationResult = await self._handle_text(transcript)
        except Exception as exc:  # noqa: BLE001 - сбой мозга/LLM/БД не роняет воркер
            error_code = "handler_error"
            logger.warning("Ошибка обработки голосовой команды (%s)", type(exc).__name__)
            await self._debug_log(
                "warning",
                "Ошибка обработки голосовой команды",
                {"stage": "conversation", "error_type": type(exc).__name__},
                dedup_key=f"conversation:{type(exc).__name__}",
            )
            latency = dict(result.latency_ms)
            brain_ms = round((time.perf_counter() - handler_started) * 1000.0, 2)
            latency["brain_ms"] = brain_ms
            latency["total_ms"] = round(float(result.latency_ms.get("total_ms", 0.0)) + brain_ms, 2)
            run = VoiceCommandRun(
                id=event_id,
                source="microphone",
                status="error",
                wake_model=self._wake_model_label,
                stt_model=self._stt_model_label,
                transcript=transcript[:_MAX_TEXT_LENGTH] or None,
                error=error_code,
                wake_score=result.wake_score,
                audio_duration_seconds=captured.input_duration_seconds,
                command_duration_seconds=result.command_duration_seconds,
                latency_ms=latency,
                created_at=datetime.fromtimestamp(self._clock(), tz=UTC),
            )
            await self._record_microphone_run(run, sleep=sleep)
            return
        brain_ms = round((time.perf_counter() - handler_started) * 1000.0, 2)
        latency = dict(result.latency_ms)
        latency["brain_ms"] = brain_ms
        latency["total_ms"] = round(float(result.latency_ms.get("total_ms", 0.0)) + brain_ms, 2)
        answer = conversation.answer
        voice_message_id = None
        if conversation.voice is not None and conversation.voice.status == "queued":
            voice_message_id = conversation.voice.message_id
        run = VoiceCommandRun(
            id=event_id,
            source="microphone",
            status="ok",
            wake_model=self._wake_model_label,
            stt_model=self._stt_model_label,
            transcript=transcript[:_MAX_TEXT_LENGTH] or None,
            reply=answer.reply[:_MAX_TEXT_LENGTH],
            answer_status=answer.status,
            voice_message_id=voice_message_id,
            wake_score=result.wake_score,
            audio_duration_seconds=captured.input_duration_seconds,
            command_duration_seconds=result.command_duration_seconds,
            latency_ms=latency,
            created_at=datetime.fromtimestamp(self._clock(), tz=UTC),
        )
        await self._record_microphone_run(run, sleep=sleep)

    def _microphone_heartbeat_status(self, last_frame_at: float) -> str:
        if self._monotonic() - last_frame_at >= _MICROPHONE_STALL_SECONDS:
            return "degraded"
        return "ready"

    async def _run_microphone_forever(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        microphone = self._microphone
        segmenter = self._segmenter
        if microphone is None or segmenter is None:
            raise RuntimeError("источник-микрофон и сегментер не настроены")
        await microphone.start()
        self.write_heartbeat("ready")
        current_epoch: int | None = None
        frames_since_heartbeat = 0
        last_frame_at = self._monotonic()
        try:
            while stop_event is None or not stop_event.is_set():
                frame = await microphone.get_frame(timeout=self._settings.speech_poll_seconds)
                if frame is None:
                    self.write_heartbeat(self._microphone_heartbeat_status(last_frame_at))
                    frames_since_heartbeat = 0
                    await self._maybe_cleanup(self._clock())
                    continue
                last_frame_at = self._monotonic()
                if current_epoch is None:
                    current_epoch = frame.epoch
                elif frame.epoch != current_epoch:
                    current_epoch = frame.epoch
                    await asyncio.to_thread(segmenter.reset)
                    logger.info("Поток с микрофона перезапущен — состояние сегментера сброшено")
                try:
                    outcome = await asyncio.to_thread(segmenter.feed, frame.data)
                except Exception as exc:  # noqa: BLE001 - ошибка кадра не роняет воркер
                    logger.warning("Кадр с микрофона не обработан (%s)", type(exc).__name__)
                    await self._debug_log(
                        "warning",
                        "Ошибка обработки кадра микрофона",
                        {
                            "stage": "microphone_frame",
                            "error_type": type(exc).__name__,
                        },
                        dedup_key=f"microphone_frame:{type(exc).__name__}",
                    )
                    await asyncio.to_thread(segmenter.reset)
                    continue
                if outcome is not None:
                    event_id = uuid.uuid4()
                    self.write_heartbeat("busy")
                    await self._handle_microphone_outcome(
                        event_id=event_id, outcome=outcome, sleep=sleep
                    )
                    self.write_heartbeat(self._microphone_heartbeat_status(last_frame_at))
                    frames_since_heartbeat = 0
                    await self._maybe_cleanup(self._clock())
                    continue
                frames_since_heartbeat += 1
                if frames_since_heartbeat >= _MICROPHONE_HEARTBEAT_FRAMES:
                    frames_since_heartbeat = 0
                    self.write_heartbeat("ready")
                    await self._maybe_cleanup(self._clock())
        finally:
            await microphone.stop()

    async def run_forever(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if self._microphone is not None:
            await self._run_microphone_forever(stop_event=stop_event, sleep=sleep)
            return
        poll_seconds = self._settings.speech_poll_seconds
        while stop_event is None or not stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:  # noqa: BLE001 - цикл воркера не должен падать
                logger.exception("Неожиданная ошибка цикла speech-worker")
                await self._debug_log(
                    "error",
                    "Неожиданная ошибка цикла speech-worker",
                    {"error_type": type(exc).__name__},
                    dedup_key="cycle_unexpected_error",
                )
            await sleep(poll_seconds)


async def _run_idle(
    settings: Settings,
    *,
    stop_event: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    heartbeat_path = Path(settings.speech_heartbeat_path)

    def touch() -> None:
        try:
            heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            heartbeat_path.write_text(f"disabled {int(time.time())}\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("Не удалось обновить heartbeat speech-worker (%s)", type(exc).__name__)

    while stop_event is None or not stop_event.is_set():
        touch()
        await sleep(settings.speech_poll_seconds)
    return 0


async def run(
    *,
    stop_event: asyncio.Event | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    """Собрать зависимости и запустить воркер; вернуть код выхода."""
    settings = Settings.from_env()
    if not settings.speech_enabled:
        logger.info("Голосовой ввод выключен: SPEECH_ENABLED=false")
        return await _run_idle(settings, stop_event=stop_event, sleep=sleep)
    if not settings.postgres_password:
        logger.error(
            "Голосовой ввод требует PostgreSQL: POSTGRES_PASSWORD пуст; контейнер будет перезапущен"
        )
        return 1

    pipeline = create_speech_pipeline(settings)
    database = Database(settings)
    debug_log = DebugLogger(PostgresDebugLogStore(database), "speech-worker")
    try:
        pipeline.load()
    except (WakeWordError, VadError, STTError) as exc:
        logger.error("Модели голосового ввода недоступны: %s", exc)
        await debug_log.error(
            "Модели голосового ввода недоступны",
            {"stage": "models_init", "error_type": type(exc).__name__},
        )
        await database.close()
        return 1

    source: DirectorySpeechSource | None = None
    microphone: MicrophoneSpeechSource | None = None
    segmenter: StreamingSpeechSegmenter | None = None
    if settings.speech_audio_source == "microphone":
        microphone = MicrophoneSpeechSource(
            settings.speech_microphone_source,
            buffer_seconds=settings.speech_microphone_buffer_seconds,
            gain_db=settings.speech_microphone_gain_db,
            reconnect_backoff_seconds=(settings.speech_microphone_reconnect_backoff_seconds),
            reconnect_max_backoff_seconds=(
                settings.speech_microphone_reconnect_max_backoff_seconds
            ),
        )
        segmenter = pipeline.create_segmenter()
        logger.info("Источник аудио: микрофон (%s)", settings.speech_microphone_source)
    else:
        source = DirectorySpeechSource(
            settings.speech_inbox_dir, max_bytes=settings.speech_max_audio_bytes
        )
        try:
            source.ensure_ready()
        except OSError as exc:
            logger.error("Каталог inbox недоступен (%s)", type(exc).__name__)
            await debug_log.error(
                "Каталог inbox недоступен",
                {"stage": "source_init", "error_type": type(exc).__name__},
            )
            await database.close()
            return 1

    frigate = FrigateClient(settings.frigate_url, settings.frigate_timeout_seconds)
    ai_provider: DeepSeekProvider | None = None
    if settings.speech_brain_mode == "normal" and settings.llm_api_key:
        ai_provider = DeepSeekProvider(
            settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            timeout_seconds=settings.llm_timeout_seconds,
            max_tokens=settings.llm_max_tokens,
        )
    conversations = PostgresConversationStore(database)
    states = PostgresStateStore(database)
    notifications = PostgresNotificationEventStore(database)
    voice_messages = PostgresVoiceMessageStore(database)
    run_store = PostgresVoiceCommandRunStore(database)

    async def handle_text(text: str) -> ConversationResult:
        return await handle_text_message(
            text,
            settings=settings,
            frigate=frigate,
            ai=ai_provider,
            conversations=conversations,
            states=states,
            notifications=notifications,
            voice_messages=voice_messages,
            speak=settings.speech_enqueue_voice,
            source="speech",
            conversation_key=MAIN_CONVERSATION_KEY,
            debug_log=debug_log,
            answer_fn=answer_with_ai,
        )

    worker = SpeechWorker(
        settings=settings,
        source=source,
        microphone=microphone,
        segmenter=segmenter,
        pipeline=pipeline,
        run_store=run_store,
        handle_text=handle_text,
        debug_log=debug_log,
    )
    try:
        logger.info("Воркер голосового ввода запущен")
        await debug_log.info(
            "Воркер голосового ввода запущен",
            {
                "status": "started",
                "brain_mode": settings.speech_brain_mode,
                "enqueue_voice": settings.speech_enqueue_voice,
                "audio_source": settings.speech_audio_source,
            },
        )
        await worker.run_forever(stop_event=stop_event, sleep=sleep)
        logger.info("Воркер голосового ввода остановлен")
        await debug_log.info("Воркер голосового ввода остановлен", {"status": "stopped"})
    except asyncio.CancelledError:
        logger.info("Воркер голосового ввода остановлен")
        await debug_log.info("Воркер голосового ввода остановлен", {"status": "stopped"})
    finally:
        await frigate.aclose()
        if ai_provider is not None:
            await ai_provider.aclose()
        await database.close()
    return 0


async def _run_with_signals() -> int:
    """Graceful shutdown по SIGTERM/SIGINT (как у сервисов compose)."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            # Windows/вне main-потока: мягкий fallback через signal.signal.
            try:
                signal.signal(
                    sig,
                    lambda *_args, event=stop_event, active_loop=loop: (
                        active_loop.call_soon_threadsafe(event.set)
                    ),
                )
            except (ValueError, OSError):
                pass
    return await run(stop_event=stop_event)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        code = asyncio.run(_run_with_signals())
    except KeyboardInterrupt:
        code = 0
    except SettingsError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
