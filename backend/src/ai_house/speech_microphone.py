"""Захват аудио с USB-микрофона через `parec` (PipeWire/Pulse), ADR-0015.

Поток читается из явно заданного Pulse-источника (не default, чтобы не
захватить другое устройство), режется на фиксированные кадры 80 мс PCM16
mono 16 кГц и складывается в ограниченную очередь (≤ `buffer_seconds`).
При EOF/обрыве/переполнении очередь сбрасывается, процесс перезапускается
с экспоненциальным backoff, а номер эпохи потока увеличивается — воркер
сбрасывает состояние потокового сегментера. Аудио живёт только в RAM,
на диск/в логи не пишется.
"""

from __future__ import annotations

import array
import asyncio
import logging
import math
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from ai_house.wake_word import WAKE_FRAME_BYTES

logger = logging.getLogger("ai_house.speech_microphone")

MICROPHONE_FRAME_BYTES = WAKE_FRAME_BYTES  # 80 мс PCM16 mono 16 кГц = 2560 байт
MICROPHONE_FRAME_MS = 80
_READ_CHUNK_BYTES = 4096
_TERMINATE_TIMEOUT_SECONDS = 2.0
_DEFAULT_READ_TIMEOUT_SECONDS = 10.0
_DEFAULT_STABLE_WINDOW_SECONDS = 30.0


class ParecStdout(Protocol):
    """Поток stdout процесса parec."""

    async def read(self, n: int = -1) -> bytes: ...


class ParecProcess(Protocol):
    """Минимальный контракт процесса parec (подменяется fake в тестах)."""

    stdout: ParecStdout
    returncode: int | None

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


ProcessFactory = Callable[[list[str]], Awaitable[ParecProcess]]
SleepFn = Callable[[float], Awaitable[None]]


class _QueueOverflowError(Exception):
    """Очередь кадров переполнена — нужен сброс и переподключение."""


@dataclass(frozen=True)
class MicrophoneFrame:
    """Кадр PCM16 mono 16 кГц из потока; epoch меняется при переподключении."""

    epoch: int
    data: bytes


def build_parec_command(source_name: str) -> list[str]:
    """Команда parec для явного источника Pulse/PipeWire (без shell)."""
    return [
        "parec",
        f"--device={source_name}",
        "--format=s16le",
        "--rate=16000",
        "--channels=1",
        "--raw",
        "--latency-msec=100",
        "--client-name=ai-house-speech-worker",
    ]


def apply_pcm_gain(pcm: bytes, gain_db: float) -> bytes:
    """Усиление PCM16 mono на gain_db; при 0 dB возвращает байты без изменений."""
    if gain_db == 0.0 or not pcm:
        return pcm
    if len(pcm) % 2 != 0:
        raise ValueError("PCM16: нечётное число байт")
    factor = 10.0 ** (gain_db / 20.0)
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    amplified = array.array(
        "h",
        (max(-32768, min(32767, int(round(sample * factor)))) for sample in samples),
    )
    if sys.byteorder != "little":
        amplified.byteswap()
    return amplified.tobytes()


async def _default_process_factory(command: list[str]) -> ParecProcess:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    if process.stdout is None:  # pragma: no cover - PIPE всегда задаёт stdout
        raise RuntimeError("parec без stdout")
    return process  # type: ignore[return-value]


class MicrophoneSpeechSource:
    """Потоковый источник аудио: parec → кадры 80 мс → bounded-очередь."""

    def __init__(
        self,
        source_name: str,
        *,
        buffer_seconds: int = 30,
        gain_db: float = 0.0,
        reconnect_backoff_seconds: float = 1.0,
        reconnect_max_backoff_seconds: float = 30.0,
        read_timeout_seconds: float = _DEFAULT_READ_TIMEOUT_SECONDS,
        stable_window_seconds: float = _DEFAULT_STABLE_WINDOW_SECONDS,
        process_factory: ProcessFactory | None = None,
        sleep: SleepFn | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        if not source_name.strip():
            raise ValueError("source_name не может быть пустым")
        if buffer_seconds <= 0:
            raise ValueError("buffer_seconds должен быть положительным")
        if reconnect_backoff_seconds <= 0 or reconnect_max_backoff_seconds <= 0:
            raise ValueError("backoff должен быть положительным")
        if reconnect_max_backoff_seconds < reconnect_backoff_seconds:
            raise ValueError("reconnect_max_backoff_seconds меньше начального backoff")
        if not math.isfinite(gain_db):
            raise ValueError("gain_db должен быть конечным числом")
        if read_timeout_seconds <= 0:
            raise ValueError("read_timeout_seconds должен быть положительным")
        if stable_window_seconds <= 0:
            raise ValueError("stable_window_seconds должен быть положительным")
        self._source_name = source_name
        self._buffer_seconds = buffer_seconds
        self._gain_db = gain_db
        self._reconnect_backoff_seconds = reconnect_backoff_seconds
        self._reconnect_max_backoff_seconds = reconnect_max_backoff_seconds
        self._read_timeout_seconds = read_timeout_seconds
        self._stable_window_seconds = stable_window_seconds
        self._process_factory = process_factory or _default_process_factory
        self._sleep = sleep
        self._monotonic = monotonic or time.monotonic
        self._max_frames = max(1, int(buffer_seconds * 1000.0 / MICROPHONE_FRAME_MS))
        self._queue: asyncio.Queue[MicrophoneFrame] = asyncio.Queue(maxsize=self._max_frames)
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._proc: ParecProcess | None = None
        self._epoch = 0

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def max_frames(self) -> int:
        return self._max_frames

    def build_command(self) -> list[str]:
        return build_parec_command(self._source_name)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001 - остановка не должна падать
                pass
        task = self._task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - фоновый цикл не роняет остановку
                pass
            self._task = None
        if proc is not None:
            await self._terminate(proc)

    async def get_frame(self, timeout: float | None = None) -> MicrophoneFrame | None:
        """Взять следующий кадр; при таймауте вернуть None (для heartbeat)."""
        try:
            if timeout is None:
                return await self._queue.get()
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def _sleep_or_stop(self, delay: float) -> None:
        if self._sleep is not None:
            await self._sleep(delay)
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
        except TimeoutError:
            pass

    async def _terminate(self, proc: ParecProcess | None) -> None:
        if proc is None:
            return
        if self._proc is proc:
            self._proc = None
        try:
            if proc.returncode is None:
                proc.terminate()
        except Exception:  # noqa: BLE001 - процесс мог уже завершиться
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_TIMEOUT_SECONDS)
            return
        except Exception:  # noqa: BLE001 - добиваем при зависании
            pass
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001
            pass

    async def _run_loop(self) -> None:
        backoff = self._reconnect_backoff_seconds
        while not self._stop_event.is_set():
            self._epoch += 1
            epoch = self._epoch
            self._drain_queue()
            frames_read = 0
            first_frame_at: float | None = None
            reason = "eof"
            proc: ParecProcess | None = None
            try:
                proc = await self._process_factory(self.build_command())
                self._proc = proc
                buffer = bytearray()
                while not self._stop_event.is_set():
                    try:
                        chunk = await asyncio.wait_for(
                            proc.stdout.read(_READ_CHUNK_BYTES),
                            timeout=self._read_timeout_seconds,
                        )
                    except TimeoutError:
                        reason = "timeout"
                        break
                    if not chunk:
                        reason = "eof"
                        break
                    buffer.extend(chunk)
                    while len(buffer) >= MICROPHONE_FRAME_BYTES:
                        frame = bytes(buffer[:MICROPHONE_FRAME_BYTES])
                        del buffer[:MICROPHONE_FRAME_BYTES]
                        if self._gain_db != 0.0:
                            frame = apply_pcm_gain(frame, self._gain_db)
                        if self._queue.full():
                            reason = "overflow"
                            raise _QueueOverflowError
                        self._queue.put_nowait(MicrophoneFrame(epoch=epoch, data=frame))
                        frames_read += 1
                        if frames_read == 1:
                            first_frame_at = self._monotonic()
                            logger.info(
                                "Захват с микрофона подключён (источник %s, кадр %s мс)",
                                self._source_name,
                                MICROPHONE_FRAME_MS,
                            )
            except asyncio.CancelledError:
                raise
            except _QueueOverflowError:
                reason = "overflow"
            except Exception as exc:  # noqa: BLE001 - сбой parec не роняет воркер
                reason = type(exc).__name__
            finally:
                await self._terminate(proc)
                self._drain_queue()
            if self._stop_event.is_set():
                break
            returncode = proc.returncode if proc is not None else None
            stable = (
                first_frame_at is not None
                and (self._monotonic() - first_frame_at) >= self._stable_window_seconds
            )
            if stable:
                backoff = self._reconnect_backoff_seconds
            delay = backoff
            backoff = min(backoff * 2.0, self._reconnect_max_backoff_seconds)
            logger.warning(
                "Поток с микрофона прерван (%s, returncode=%s), переподключение через %.1f с",
                reason,
                returncode,
                delay,
            )
            await self._sleep_or_stop(delay)
