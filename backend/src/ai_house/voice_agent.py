"""Голосовой хост-агент: Bluetooth-колонка и воспроизведение WAV (stdlib-only).

Запускается на хосте под пользователем `house` (systemd --user):
`python3 -m ai_house.voice_agent`. Слушает Unix-сокет (без TCP), протокол v1:
- `GET /v1/status` → `{protocol_version: 1, connected, sink_available, busy}`;
- `POST /v1/connection` `{connected: bool}` → `{connected, sink_available, changed}`;
- `POST /v1/play` (WAV, `Content-Type: audio/wav`, `Idempotency-Key`) →
  `{played, duplicate, duration_seconds}`.

Авторизация — `Authorization: Bearer <VOICE_AGENT_TOKEN>` (constant-time
сравнение). Команды только фиксированные, через subprocess без shell:
`bluetoothctl connect|disconnect|info <MAC>`, `pactl ...`, и воспроизведение
`pw-play --target=<sink> <tmpfile>` (sink — явно заданный `VOICE_AUDIO_SINK`
или, если он не задан, `bluez_output.<MAC>` с любым суффиксом `.N`; default
sink не используется). Операции
connect/disconnect/play сериализуются глобальной блокировкой; второй запрос
ждёт завершения первого (статус при этом показывает `busy=true`). Запрос
`POST /v1/connection {"connected": false}` и остановка агента по SIGTERM/SIGINT
прерывают активное воспроизведение (`pw-play` завершается terminate, временный
WAV удаляется). Повторный `POST /v1/play` с тем же `Idempotency-Key` после
успеха не играет звук повторно (`duplicate=true`). Токен, MAC, содержимое WAV и
пути не логируются. Ошибки — HTTP 4xx/503/500 с телом `{error: <код>}`.
"""

from __future__ import annotations

import errno
import hmac
import json
import logging
import os
import re
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Protocol
from urllib.parse import urlsplit

from ai_house.voice_tts import (
    InvalidWavError,
    WavTooLargeError,
    inspect_wav,
)

logger = logging.getLogger("ai_house.voice_agent")

PROTOCOL_VERSION = 1
_DEFAULT_VOICE_AGENT_SOCKET = "/run/voice-agent/agent.sock"
_DEFAULT_CONNECT_TIMEOUT_SECONDS = 15.0
# После неуспешного bluetoothctl connect не ждём полный таймаут появления sink.
_CONNECT_FAILURE_WAIT_SECONDS = 2.0
_DEFAULT_COMMAND_TIMEOUT_SECONDS = 5.0
_DEFAULT_PLAY_TIMEOUT_SECONDS = 180.0
_REQUEST_SOCKET_TIMEOUT_SECONDS = 10.0
_SHUTDOWN_PLAYBACK_WAIT_SECONDS = 5.0
# 16 МиБ: PCM16 mono 48 кГц × 120 с ≈ 11,5 МБ > 10 МиБ.
_DEFAULT_MAX_WAV_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_DURATION_SECONDS = 120.0
_DEFAULT_IDEMPOTENCY_TTL_SECONDS = 600.0
_DEFAULT_IDEMPOTENCY_MAX_ENTRIES = 512
_DEFAULT_POLL_INTERVAL_SECONDS = 0.5
_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
_SINK_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[\x21-\x7E]{1,128}$")
_MAX_JSON_BODY_BYTES = 4096
# Ограниченное чтение тела при раннем отказе (чтобы клиент успел прочитать ответ).
_MAX_DRAIN_BYTES = 10 * 1024 * 1024


class VoiceAgentConfigError(ValueError):
    """Невалидная конфигурация агента (значения токена/секретов не выводятся)."""


@dataclass(frozen=True)
class VoiceAgentConfig:
    """Настройки агента из окружения."""

    socket_path: str
    token: str
    bluetooth_mac: str
    audio_sink: str = ""
    connect_timeout_seconds: float = _DEFAULT_CONNECT_TIMEOUT_SECONDS
    command_timeout_seconds: float = _DEFAULT_COMMAND_TIMEOUT_SECONDS
    play_timeout_seconds: float = _DEFAULT_PLAY_TIMEOUT_SECONDS
    max_wav_bytes: int = _DEFAULT_MAX_WAV_BYTES
    max_duration_seconds: float = _DEFAULT_MAX_DURATION_SECONDS
    idempotency_ttl_seconds: float = _DEFAULT_IDEMPOTENCY_TTL_SECONDS
    idempotency_max_entries: int = _DEFAULT_IDEMPOTENCY_MAX_ENTRIES
    poll_interval_seconds: float = _DEFAULT_POLL_INTERVAL_SECONDS
    tmp_dir: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> VoiceAgentConfig:
        source: Mapping[str, str] = os.environ if env is None else env
        socket_path = source.get("VOICE_AGENT_SOCKET", "").strip() or _DEFAULT_VOICE_AGENT_SOCKET
        if not socket_path.startswith("/") or any(
            ch.isspace() or not ch.isprintable() for ch in socket_path
        ):
            raise VoiceAgentConfigError(
                "VOICE_AGENT_SOCKET должен быть абсолютным путём к Unix-сокету без пробелов"
            )
        token = source.get("VOICE_AGENT_TOKEN", "").strip()
        if not token:
            raise VoiceAgentConfigError("VOICE_AGENT_TOKEN обязателен")
        if not token.isascii() or any(ch.isspace() or not ch.isprintable() for ch in token):
            raise VoiceAgentConfigError(
                "VOICE_AGENT_TOKEN должен содержать только печатаемые ASCII-символы без пробелов"
            )
        mac = source.get("VOICE_BLUETOOTH_MAC", "").strip()
        if not mac or _MAC_RE.fullmatch(mac) is None:
            raise VoiceAgentConfigError(
                "VOICE_BLUETOOTH_MAC должен быть в формате AA:BB:CC:DD:EE:FF"
            )
        audio_sink = source.get("VOICE_AUDIO_SINK", "").strip()
        if audio_sink and _SINK_RE.fullmatch(audio_sink) is None:
            raise VoiceAgentConfigError("VOICE_AUDIO_SINK: недопустимое имя sink")
        tmp_dir = source.get("VOICE_AGENT_TMP_DIR", "").strip() or None
        if tmp_dir is not None and (
            not tmp_dir.startswith("/")
            or any(ch.isspace() or not ch.isprintable() for ch in tmp_dir)
        ):
            raise VoiceAgentConfigError("VOICE_AGENT_TMP_DIR должен быть абсолютным путём")
        return cls(
            socket_path=socket_path,
            token=token,
            bluetooth_mac=mac.upper(),
            audio_sink=audio_sink,
            connect_timeout_seconds=_env_float(
                source,
                "VOICE_AGENT_CONNECT_TIMEOUT_SECONDS",
                _DEFAULT_CONNECT_TIMEOUT_SECONDS,
                1.0,
                120.0,
            ),
            command_timeout_seconds=_env_float(
                source,
                "VOICE_AGENT_COMMAND_TIMEOUT_SECONDS",
                _DEFAULT_COMMAND_TIMEOUT_SECONDS,
                0.5,
                60.0,
            ),
            play_timeout_seconds=_env_float(
                source,
                "VOICE_AGENT_PLAY_TIMEOUT_SECONDS",
                _DEFAULT_PLAY_TIMEOUT_SECONDS,
                1.0,
                600.0,
            ),
            max_wav_bytes=_env_int(
                source,
                "VOICE_AGENT_MAX_WAV_BYTES",
                _DEFAULT_MAX_WAV_BYTES,
                1024,
                100 * 1024 * 1024,
            ),
            max_duration_seconds=_env_float(
                source,
                "VOICE_AGENT_MAX_DURATION_SECONDS",
                _DEFAULT_MAX_DURATION_SECONDS,
                0.5,
                600.0,
            ),
            idempotency_ttl_seconds=_env_float(
                source,
                "VOICE_AGENT_IDEMPOTENCY_TTL_SECONDS",
                _DEFAULT_IDEMPOTENCY_TTL_SECONDS,
                1.0,
                86400.0,
            ),
            idempotency_max_entries=_env_int(
                source,
                "VOICE_AGENT_IDEMPOTENCY_MAX_ENTRIES",
                _DEFAULT_IDEMPOTENCY_MAX_ENTRIES,
                1,
                10000,
            ),
            poll_interval_seconds=_env_float(
                source,
                "VOICE_AGENT_POLL_INTERVAL_SECONDS",
                _DEFAULT_POLL_INTERVAL_SECONDS,
                0.05,
                5.0,
            ),
            tmp_dir=tmp_dir,
        )


def _env_float(
    env: Mapping[str, str], name: str, default: float, minimum: float, maximum: float
) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise VoiceAgentConfigError(f"{name} должен быть числом") from exc
    if not minimum <= value <= maximum:
        raise VoiceAgentConfigError(f"{name} должен быть в диапазоне {minimum}..{maximum}")
    return value


def _env_int(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise VoiceAgentConfigError(f"{name} должен быть целым числом") from exc
    if not minimum <= value <= maximum:
        raise VoiceAgentConfigError(f"{name} должен быть в диапазоне {minimum}..{maximum}")
    return value


@dataclass(frozen=True)
class CommandResult:
    """Результат запуска фиксированной команды."""

    returncode: int
    stdout: str
    stderr: str


class CommandError(Exception):
    """Ошибка выполнения внешней команды."""


class CommandTimeoutError(CommandError):
    """Команда не уложилась в таймаут."""


class CommandCancelledError(CommandError):
    """Команда прервана по внешнему запросу (например, disconnect во время pw-play)."""


class CommandExecutionError(CommandError):
    """Команду не удалось запустить."""


class CommandRunner(Protocol):
    """Интерфейс запуска команд (в тестах подменяется fake-раннером)."""

    def run(self, args: Sequence[str], timeout_seconds: float) -> CommandResult: ...

    def run_cancellable(
        self,
        args: Sequence[str],
        timeout_seconds: float,
        cancel_event: threading.Event,
    ) -> CommandResult: ...


class SubprocessCommandRunner:
    """Запуск фиксированных команд без shell и с таймаутом."""

    def run(self, args: Sequence[str], timeout_seconds: float) -> CommandResult:
        try:
            completed = subprocess.run(
                list(args),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise CommandTimeoutError("timeout") from exc
        except OSError as exc:
            raise CommandExecutionError("exec_failed") from exc
        return CommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )

    def run_cancellable(
        self,
        args: Sequence[str],
        timeout_seconds: float,
        cancel_event: threading.Event,
    ) -> CommandResult:
        """Запуск с возможностью прервать процесс (terminate) по cancel_event."""
        try:
            process = subprocess.Popen(
                list(args),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
            )
        except OSError as exc:
            raise CommandExecutionError("exec_failed") from exc
        deadline = time.monotonic() + timeout_seconds
        try:
            while True:
                if cancel_event.is_set():
                    self._terminate(process)
                    raise CommandCancelledError("cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._terminate(process)
                    raise CommandTimeoutError("timeout")
                try:
                    stdout, stderr = process.communicate(timeout=min(0.05, remaining))
                except subprocess.TimeoutExpired:
                    continue
                return CommandResult(
                    returncode=process.returncode,
                    stdout=stdout or "",
                    stderr=stderr or "",
                )
        except Exception:
            if process.poll() is None:
                self._terminate(process)
            raise

    @staticmethod
    def _terminate(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.communicate(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                pass
        except (OSError, ValueError):
            pass


class AgentError(Exception):
    """Ошибка выполнения операции агентом (код безопасен для HTTP-ответа)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class AgentStatus:
    """Фактическое состояние Bluetooth-колонки и агента."""

    connected: bool
    sink_available: bool
    busy: bool


@dataclass(frozen=True)
class AgentConnectionResult:
    """Результат `POST /v1/connection`."""

    connected: bool
    sink_available: bool
    changed: bool


@dataclass(frozen=True)
class AgentPlayResult:
    """Результат `POST /v1/play`."""

    played: bool
    duplicate: bool
    duration_seconds: float


class VoiceAgent:
    """Ядро агента: Bluetooth-подключение, проверка sink и воспроизведение WAV."""

    def __init__(
        self,
        config: VoiceAgentConfig,
        *,
        runner: CommandRunner | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._config = config
        self._runner: CommandRunner = runner or SubprocessCommandRunner()
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._op_lock = threading.Lock()
        self._busy = False
        self._idempotency: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._idempotency_guard = threading.Lock()
        # Активные/ожидающие воспроизведения: cancel_event -> done_event.
        self._play_cancel_guard = threading.Lock()
        self._play_events: dict[threading.Event, threading.Event] = {}
        self._shutdown = False

    @property
    def config(self) -> VoiceAgentConfig:
        return self._config

    @property
    def max_wav_bytes(self) -> int:
        return self._config.max_wav_bytes

    def verify_authorization(self, header: str | None) -> bool:
        """Constant-time проверка заголовка `Authorization: Bearer <token>`."""
        if not header:
            return False
        expected = f"Bearer {self._config.token}".encode()
        try:
            provided = header.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(provided, expected)

    # --- Команды и состояние ---

    def _query_connected(self) -> bool:
        args = ("bluetoothctl", "info", self._config.bluetooth_mac)
        try:
            result = self._runner.run(args, self._config.command_timeout_seconds)
        except CommandError:
            return False
        if result.returncode != 0:
            return False
        return any(line.strip().lower() == "connected: yes" for line in result.stdout.splitlines())

    def _list_sink_names(self) -> list[str]:
        args = ("pactl", "list", "short", "sinks")
        try:
            result = self._runner.run(args, self._config.command_timeout_seconds)
        except CommandError:
            return []
        if result.returncode != 0:
            return []
        names: list[str] = []
        for line in result.stdout.splitlines():
            parts = line.split("\t") if "\t" in line else line.split()
            if len(parts) >= 2 and parts[1]:
                names.append(parts[1])
        return names

    def _find_sink(self) -> str | None:
        """Sink доступен только если найден явно заданный или bluez_output нужного MAC.

        Без явного `VOICE_AUDIO_SINK` ищется имя вида
        `bluez_output.<MAC с '_'>` с любым суффиксом (например, `.1`, `.2`) без
        учёта регистра. Точное имя без суффикса предпочтительнее; при нескольких
        совпадениях с суффиксом берётся первое по списку `pactl`.
        Default sink не используется: звук должен идти только на нужную колонку.
        """
        names = self._list_sink_names()
        configured = self._config.audio_sink
        if configured:
            return configured if configured in names else None
        mac_token = self._config.bluetooth_mac.upper().replace(":", "_")
        exact = f"bluez_output.{mac_token}".lower()
        fallback: str | None = None
        for name in names:
            lower = name.lower()
            if lower == exact:
                return name
            if fallback is None and lower.startswith(exact + "."):
                fallback = name
        return fallback

    def status(self) -> AgentStatus:
        """`GET /v1/status`: фактическое состояние без ожидания блокировки операций."""
        connected = self._query_connected()
        sink_available = self._find_sink() is not None
        return AgentStatus(connected=connected, sink_available=sink_available, busy=self._busy)

    def cancel_playback(self) -> None:
        """Запросить прерывание активного/ожидающего воспроизведения."""
        with self._play_cancel_guard:
            events = list(self._play_events)
        for event in events:
            event.set()

    def shutdown(self) -> None:
        """Остановка агента: прервать pw-play и дождаться удаления временных WAV."""
        with self._play_cancel_guard:
            self._shutdown = True
            events = list(self._play_events)
            done_events = list(self._play_events.values())
        for event in events:
            event.set()
        for done in done_events:
            done.wait(timeout=_SHUTDOWN_PLAYBACK_WAIT_SECONDS)

    def set_connection(self, connected: bool) -> AgentConnectionResult:
        """Подключение/отключение колонки (идемпотентно, фактическое состояние)."""
        if not connected:
            # Не ждать окончания воспроизведения: прерываем pw-play до захвата op_lock.
            self.cancel_playback()
        with self._op_lock:
            self._busy = True
            try:
                was_connected = self._query_connected()
                if connected:
                    if was_connected:
                        sink = self._find_sink() is not None
                        return AgentConnectionResult(
                            connected=True, sink_available=sink, changed=False
                        )
                    return self._connect_locked()
                if not was_connected:
                    sink = self._find_sink() is not None
                    return AgentConnectionResult(
                        connected=False, sink_available=sink, changed=False
                    )
                return self._disconnect_locked()
            finally:
                self._busy = False

    def _connect_locked(self, cancel_event: threading.Event | None = None) -> AgentConnectionResult:
        immediate_check = False
        wait_seconds = self._config.connect_timeout_seconds
        try:
            result = self._runner.run(
                ("bluetoothctl", "connect", self._config.bluetooth_mac),
                self._config.connect_timeout_seconds,
            )
            if result.returncode != 0:
                logger.info(
                    "Voice agent: bluetoothctl connect завершился с кодом %s",
                    result.returncode,
                )
                wait_seconds = min(
                    self._config.connect_timeout_seconds, _CONNECT_FAILURE_WAIT_SECONDS
                )
        except CommandError as exc:
            logger.warning(
                "Voice agent: ошибка запуска bluetoothctl connect (%s)", type(exc).__name__
            )
            immediate_check = True
            wait_seconds = 0.0
        deadline = self._clock() + wait_seconds
        while True:
            if cancel_event is not None and cancel_event.is_set():
                break
            if self._query_connected() and self._find_sink() is not None:
                logger.info("Voice agent: колонка подключена, sink доступен")
                return AgentConnectionResult(connected=True, sink_available=True, changed=True)
            if immediate_check or self._clock() >= deadline:
                break
            self._sleep(self._config.poll_interval_seconds)
        connected = self._query_connected()
        sink = self._find_sink() is not None
        changed = connected  # _connect_locked вызывается только из состояния "не подключено"
        logger.warning(
            "Voice agent: подключение не удалось (connected=%s sink_available=%s)",
            connected,
            sink,
        )
        return AgentConnectionResult(connected=connected, sink_available=sink, changed=changed)

    def _disconnect_locked(self) -> AgentConnectionResult:
        try:
            result = self._runner.run(
                ("bluetoothctl", "disconnect", self._config.bluetooth_mac),
                self._config.connect_timeout_seconds,
            )
            if result.returncode != 0:
                logger.info(
                    "Voice agent: bluetoothctl disconnect завершился с кодом %s",
                    result.returncode,
                )
        except CommandError as exc:
            logger.warning(
                "Voice agent: ошибка запуска bluetoothctl disconnect (%s)", type(exc).__name__
            )
        deadline = self._clock() + self._config.connect_timeout_seconds
        while self._query_connected():
            if self._clock() >= deadline:
                break
            self._sleep(self._config.poll_interval_seconds)
        actual = self._query_connected()
        sink = self._find_sink() is not None
        changed = not actual
        logger.info("Voice agent: отключение %s", "выполнено" if changed else "не подтверждено")
        return AgentConnectionResult(connected=actual, sink_available=sink, changed=changed)

    def _ensure_connected_locked(self, cancel_event: threading.Event | None = None) -> str | None:
        """Connect-before-play: подключить колонку, дождаться sink и вернуть его имя."""
        if self._query_connected():
            sink = self._find_sink()
            if sink is not None:
                return sink
            deadline = self._clock() + self._config.connect_timeout_seconds
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                sink = self._find_sink()
                if sink is not None:
                    return sink if self._query_connected() else None
                if self._clock() >= deadline:
                    return None
                self._sleep(self._config.poll_interval_seconds)
        result = self._connect_locked(cancel_event=cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            return None
        if not result.connected or not result.sink_available:
            return None
        return self._find_sink()

    # --- Идемпотентность ---

    def _prune_idempotency(self, now: float) -> None:
        expired = [key for key, (expires_at, _) in self._idempotency.items() if expires_at <= now]
        for key in expired:
            del self._idempotency[key]
        while len(self._idempotency) > self._config.idempotency_max_entries:
            self._idempotency.popitem(last=False)

    def _lookup_idempotency(self, key: str) -> float | None:
        with self._idempotency_guard:
            now = self._clock()
            self._prune_idempotency(now)
            entry = self._idempotency.get(key)
            if entry is None:
                return None
            self._idempotency.move_to_end(key)
            return entry[1]

    def _remember_idempotency(self, key: str, duration_seconds: float) -> None:
        with self._idempotency_guard:
            now = self._clock()
            self._idempotency[key] = (
                now + self._config.idempotency_ttl_seconds,
                duration_seconds,
            )
            self._idempotency.move_to_end(key)
            self._prune_idempotency(now)

    # --- Воспроизведение ---

    def play_wav(self, wav: bytes, idempotency_key: str) -> AgentPlayResult:
        """Проверка WAV, connect-before-play, `pw-play`, идемпотентность."""
        if _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key or "") is None:
            raise AgentError("invalid_idempotency_key")
        info = inspect_wav(
            wav,
            max_bytes=self._config.max_wav_bytes,
            max_duration_seconds=self._config.max_duration_seconds,
        )
        cancel_event = threading.Event()
        done_event = threading.Event()
        with self._play_cancel_guard:
            if self._shutdown:
                raise AgentError("shutting_down")
            self._play_events[cancel_event] = done_event
        try:
            with self._op_lock:
                self._busy = True
                try:
                    cached = self._lookup_idempotency(idempotency_key)
                    if cached is not None:
                        logger.info("Voice agent: повтор запроса воспроизведения (duplicate)")
                        return AgentPlayResult(played=True, duplicate=True, duration_seconds=cached)
                    if cancel_event.is_set():
                        raise AgentError("playback_cancelled")
                    sink = self._ensure_connected_locked(cancel_event)
                    if sink is None:
                        if cancel_event.is_set():
                            raise AgentError("playback_cancelled")
                        raise AgentError("bluetooth_unavailable")
                    self._play_file_locked(wav, sink, cancel_event)
                    self._remember_idempotency(idempotency_key, info.duration_seconds)
                    logger.info(
                        "Voice agent: воспроизведение завершено (duration=%.2f с)",
                        info.duration_seconds,
                    )
                    return AgentPlayResult(
                        played=True, duplicate=False, duration_seconds=info.duration_seconds
                    )
                finally:
                    self._busy = False
        finally:
            with self._play_cancel_guard:
                self._play_events.pop(cancel_event, None)
            done_event.set()

    def _play_file_locked(
        self,
        wav: bytes,
        sink: str,
        cancel_event: threading.Event,
    ) -> None:
        if _SINK_RE.fullmatch(sink) is None:
            raise AgentError("sink_unavailable")
        if cancel_event.is_set():
            raise AgentError("playback_cancelled")
        path: str | None = None
        try:
            try:
                fd, path = tempfile.mkstemp(
                    prefix="aihouse-voice-",
                    suffix=".wav",
                    dir=self._config.tmp_dir,
                )
                with os.fdopen(fd, "wb") as handle:
                    handle.write(wav)
            except OSError as exc:
                raise AgentError("temp_file_failed") from exc
            args = ("pw-play", f"--target={sink}", path)
            run_cancellable = getattr(self._runner, "run_cancellable", None)
            try:
                if callable(run_cancellable):
                    result = run_cancellable(args, self._config.play_timeout_seconds, cancel_event)
                else:
                    result = self._runner.run(args, self._config.play_timeout_seconds)
            except CommandCancelledError as exc:
                logger.info("Voice agent: воспроизведение прервано")
                raise AgentError("playback_cancelled") from exc
            except CommandTimeoutError as exc:
                logger.warning("Voice agent: воспроизведение превысило таймаут")
                raise AgentError("playback_timeout") from exc
            except CommandError as exc:
                logger.warning("Voice agent: не удалось запустить pw-play (%s)", type(exc).__name__)
                raise AgentError("playback_failed") from exc
            if result.returncode != 0:
                if cancel_event.is_set():
                    logger.info("Voice agent: воспроизведение прервано")
                    raise AgentError("playback_cancelled")
                logger.warning("Voice agent: pw-play завершился с кодом %s", result.returncode)
                raise AgentError("playback_failed")
        finally:
            if path is not None:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("Voice agent: не удалось удалить временный WAV")


class VoiceAgentRequestHandler(BaseHTTPRequestHandler):
    """HTTP-обработчик протокола v1 (работает поверх Unix-сокета)."""

    server_version = "AIHouseVoiceAgent/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # Таймаут чтения тела/дрейна на клиентском соединении (StreamRequestHandler.setup).
    timeout = _REQUEST_SOCKET_TIMEOUT_SECONDS

    server: VoiceAgentHTTPServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        logger.debug("Voice agent HTTP: " + format, *args)

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, limit: int) -> bytes | None:
        header = self.headers.get("Content-Length")
        if header is None:
            self._send_json(400, {"error": "content_length_required"})
            self.close_connection = True
            return None
        try:
            length = int(header)
        except ValueError:
            self._send_json(400, {"error": "invalid_content_length"})
            self.close_connection = True
            return None
        if length < 0:
            self._send_json(400, {"error": "invalid_content_length"})
            self.close_connection = True
            return None
        if length > limit:
            self._drain_request_body()
            self.close_connection = True
            self._send_json(413, {"error": "request_too_large"})
            return None
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            self._send_json(400, {"error": "incomplete_body"})
            self.close_connection = True
            return None
        return body

    def _drain_request_body(self) -> None:
        """Читает небольшое тело запроса при раннем отказе (без ожидания клиента)."""
        header = self.headers.get("Content-Length")
        if header is None:
            return
        try:
            length = int(header)
        except ValueError:
            return
        if not 0 < length <= _MAX_DRAIN_BYTES:
            return
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _reject_with_close(self, status: int, error: str) -> None:
        self._drain_request_body()
        self.close_connection = True
        self._send_json(status, {"error": error})

    def _dispatch(self, method: str) -> None:
        agent: VoiceAgent = self.server.agent
        if not agent.verify_authorization(self.headers.get("Authorization")):
            if method == "POST":
                self._reject_with_close(401, "unauthorized")
            else:
                self.close_connection = True
                self._send_json(401, {"error": "unauthorized"})
            return
        path = urlsplit(self.path).path
        if path == "/v1/status":
            if method != "GET":
                if method == "POST":
                    self._reject_with_close(405, "method_not_allowed")
                else:
                    self._send_json(405, {"error": "method_not_allowed"})
                return
            status = agent.status()
            self._send_json(
                200,
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "connected": status.connected,
                    "sink_available": status.sink_available,
                    "busy": status.busy,
                },
            )
            return
        if path == "/v1/connection":
            if method != "POST":
                self._send_json(405, {"error": "method_not_allowed"})
                return
            # Тело читается с ограничением; ошибки Content-Length ниже закрывают соединение.
            body = self._read_body(_MAX_JSON_BODY_BYTES)
            if body is None:
                return
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"error": "invalid_json"})
                return
            if (
                not isinstance(payload, dict)
                or set(payload.keys()) != {"connected"}
                or not isinstance(payload["connected"], bool)
            ):
                self._send_json(400, {"error": "invalid_request"})
                return
            result = agent.set_connection(payload["connected"])
            self._send_json(
                200,
                {
                    "connected": result.connected,
                    "sink_available": result.sink_available,
                    "changed": result.changed,
                },
            )
            return
        if path == "/v1/play":
            if method != "POST":
                self._send_json(405, {"error": "method_not_allowed"})
                return
            content_type = self.headers.get("Content-Type", "")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type != "audio/wav":
                self._reject_with_close(415, "unsupported_media_type")
                return
            idempotency_key = self.headers.get("Idempotency-Key", "")
            if not idempotency_key:
                self._reject_with_close(400, "invalid_idempotency_key")
                return
            body = self._read_body(agent.max_wav_bytes)
            if body is None:
                return
            try:
                result = agent.play_wav(body, idempotency_key)
            except WavTooLargeError:
                self._send_json(413, {"error": "wav_too_large"})
            except InvalidWavError:
                self._send_json(400, {"error": "invalid_wav"})
            except AgentError as exc:
                if exc.code == "invalid_idempotency_key":
                    self._send_json(400, {"error": exc.code})
                else:
                    self._send_json(503, {"error": exc.code})
            else:
                self._send_json(
                    200,
                    {
                        "played": result.played,
                        "duplicate": result.duplicate,
                        "duration_seconds": result.duration_seconds,
                    },
                )
            return
        self._send_json(404, {"error": "not_found"})

    def _handle(self, method: str) -> None:
        try:
            self._dispatch(method)
        except Exception as exc:  # noqa: BLE001 - защита от утечки деталей наружу
            logger.error("Voice agent: внутренняя ошибка запроса (%s)", type(exc).__name__)
            try:
                self._send_json(500, {"error": "internal_error"})
            except OSError:
                pass
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802 - имя задано BaseHTTPRequestHandler
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")


_UnixStreamServerBase = getattr(socketserver, "UnixStreamServer", None)
if _UnixStreamServerBase is not None:

    class VoiceAgentHTTPServer(socketserver.ThreadingMixIn, _UnixStreamServerBase):  # type: ignore[misc, valid-type]
        """Threading UnixStreamServer с доступом к агенту через `server.agent`."""

        daemon_threads = True

        def __init__(
            self, socket_path: str, handler: type[BaseHTTPRequestHandler], agent: VoiceAgent
        ) -> None:
            self.agent = agent
            super().__init__(socket_path, handler)

else:  # pragma: no cover - платформы без AF_UNIX (Windows)
    VoiceAgentHTTPServer = None  # type: ignore[assignment,misc]


def _socket_is_alive(socket_path: str) -> bool:
    """Проверяет, слушает ли кто-то Unix-сокет (короткий connect)."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.5)
        probe.connect(socket_path)
    except (ConnectionRefusedError, FileNotFoundError):
        return False
    except TimeoutError:
        return True
    except OSError as exc:
        return exc.errno not in (errno.ENOENT, errno.ECONNREFUSED)
    else:
        return True
    finally:
        probe.close()


def _cleanup_socket_file(socket_path: str) -> None:
    try:
        if stat.S_ISSOCK(os.lstat(socket_path).st_mode):
            os.unlink(socket_path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def create_unix_server(socket_path: str, agent: VoiceAgent) -> VoiceAgentHTTPServer:
    """Создаёт Unix-сервер: каталог, сокет с правами 0660, очистка стале-сокета."""
    if VoiceAgentHTTPServer is None:
        raise RuntimeError("Unix-сокеты не поддерживаются на этой платформе")
    parent = os.path.dirname(socket_path)
    if parent:
        os.makedirs(parent, mode=0o770, exist_ok=True)
    if os.path.lexists(socket_path):
        if not stat.S_ISSOCK(os.lstat(socket_path).st_mode):
            raise RuntimeError("путь сокета занят не Unix-сокетом")
        if _socket_is_alive(socket_path):
            raise RuntimeError("сокет уже используется другим процессом")
        os.unlink(socket_path)
    old_umask = os.umask(0o117)
    try:
        httpd = VoiceAgentHTTPServer(socket_path, VoiceAgentRequestHandler, agent)
    except Exception:
        _cleanup_socket_file(socket_path)
        raise
    finally:
        os.umask(old_umask)
    try:
        os.chmod(socket_path, 0o660)
    except OSError:
        httpd.server_close()
        _cleanup_socket_file(socket_path)
        raise
    return httpd


class VoiceAgentServer:
    """Управление жизненным циклом HTTP-сервера агента (старт/остановка)."""

    def __init__(
        self,
        config: VoiceAgentConfig,
        *,
        runner: CommandRunner | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self.agent = VoiceAgent(config, runner=runner, clock=clock, sleep=sleep)
        self._httpd: VoiceAgentHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def httpd(self) -> VoiceAgentHTTPServer | None:
        return self._httpd

    def start(self) -> None:
        if self._httpd is not None:
            raise RuntimeError("сервер уже запущен")
        httpd = create_unix_server(self.config.socket_path, self.agent)
        self._httpd = httpd
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="voice-agent-http",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        thread, self._thread = self._thread, None
        # Прерываем активный pw-play и дожидаемся удаления временного WAV.
        self.agent.shutdown()
        if httpd is None:
            return
        httpd.shutdown()
        httpd.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
        _cleanup_socket_file(self.config.socket_path)


def install_signal_handlers(stop_event: threading.Event) -> None:
    """SIGTERM/SIGINT → установка stop_event (если платформа/поток позволяют)."""

    def _handler(signum: int, frame: object) -> None:
        logger.info("Voice agent: получен сигнал остановки")
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    """Точка входа `python -m ai_house.voice_agent`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        config = VoiceAgentConfig.from_env(env)
    except VoiceAgentConfigError as exc:
        logger.error("Ошибка конфигурации голосового агента: %s", exc)
        return 2
    stop_event = threading.Event()
    install_signal_handlers(stop_event)
    server = VoiceAgentServer(config)
    try:
        server.start()
    except RuntimeError as exc:
        logger.error("Не удалось запустить голосовой агент: %s", exc)
        return 1
    except Exception as exc:  # noqa: BLE001 - не запускаем контейнер/сервис с трейсбеком
        logger.error("Не удалось запустить голосовой агент (%s)", type(exc).__name__)
        return 1
    logger.info("Голосовой агент запущен")
    try:
        while not stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        logger.info("Голосовой агент остановлен")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
