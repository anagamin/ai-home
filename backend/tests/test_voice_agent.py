"""Тесты голосового хост-агента: без реальных Bluetooth/PipeWire и сети."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest
from voice_test_utils import make_wav

from ai_house.voice_agent import (
    AgentError,
    AgentPlayResult,
    CommandCancelledError,
    CommandResult,
    CommandTimeoutError,
    SubprocessCommandRunner,
    VoiceAgent,
    VoiceAgentConfig,
    VoiceAgentConfigError,
    VoiceAgentHTTPServer,
    VoiceAgentRequestHandler,
    VoiceAgentServer,
    main,
)
from ai_house.voice_client import (
    VoiceAgentClient,
    VoiceAgentProtocolError,
)

TOKEN = "voice-agent-secret-token"
MAC = "AA:BB:CC:DD:EE:FF"
BLUEZ_SINK = "bluez_output.AA_BB_CC_DD_EE_FF.1"


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRunner:
    """Fake bluetoothctl/pactl/pw-play: записывает вызовы и моделирует состояние."""

    def __init__(self, *, mac: str = MAC, bluez_sink: str = BLUEZ_SINK) -> None:
        self.mac = mac
        self.bluez_sink = bluez_sink
        self.connected = False
        self.sinks: list[str] = []
        self.default_sink = ""
        self.calls: list[tuple[tuple[str, ...], float]] = []
        self.connect_succeeds = True
        self.disconnect_succeeds = True
        self.sink_on_connect = True
        self.info_returncode = 0
        self.play_returncode = 0
        self.play_error: Exception | None = None
        self.play_gate: threading.Event | None = None
        self.play_entered = threading.Event()
        self.play_finished = threading.Event()
        self.play_cancelled = False
        self.play_paths: list[str] = []
        self.play_targets: list[str | None] = []
        self.play_payloads: list[bytes] = []
        self.active_plays = 0
        self.max_active_plays = 0
        self._lock = threading.Lock()

    def run(self, args: Sequence[str], timeout_seconds: float) -> CommandResult:
        command = tuple(args)
        with self._lock:
            self.calls.append((command, timeout_seconds))
        if command[0] == "bluetoothctl":
            return self._run_bluetoothctl(command)
        if command[0] == "pactl":
            return self._run_pactl(command)
        if command[0] == "pw-play":
            return self._run_pw_play(command, None)
        raise AssertionError(f"неожиданная команда: {command}")

    def run_cancellable(
        self,
        args: Sequence[str],
        timeout_seconds: float,
        cancel_event: threading.Event,
    ) -> CommandResult:
        command = tuple(args)
        with self._lock:
            self.calls.append((command, timeout_seconds))
        if command[0] == "pw-play":
            return self._run_pw_play(command, cancel_event)
        raise AssertionError(f"неожиданная cancellable-команда: {command}")

    def _run_bluetoothctl(self, command: tuple[str, ...]) -> CommandResult:
        action = command[1]
        assert command[2] == self.mac
        if action == "info":
            if self.info_returncode != 0:
                return CommandResult(self.info_returncode, "", "error")
            state = "yes" if self.connected else "no"
            return CommandResult(0, f"Device {self.mac}\n\tConnected: {state}\n", "")
        if action == "connect":
            if not self.connect_succeeds:
                return CommandResult(1, "Failed to connect", "error")
            self.connected = True
            if self.sink_on_connect and self.bluez_sink not in self.sinks:
                self.sinks.append(self.bluez_sink)
            return CommandResult(0, "Connection successful", "")
        if action == "disconnect":
            if not self.disconnect_succeeds:
                return CommandResult(1, "Failed to disconnect", "error")
            self.connected = False
            if self.bluez_sink in self.sinks:
                self.sinks.remove(self.bluez_sink)
            return CommandResult(0, "Successful disconnected", "")
        raise AssertionError(f"неожиданное действие bluetoothctl: {command}")

    def _run_pactl(self, command: tuple[str, ...]) -> CommandResult:
        if command[1:4] == ("list", "short", "sinks"):
            lines = [
                f"{index}\t{name}\tPipeWire\ts16le 2ch 48000Hz\tRUNNING"
                for index, name in enumerate(self.sinks)
            ]
            return CommandResult(0, "\n".join(lines), "")
        if command[1:] == ("get-default-sink",):
            return CommandResult(0, f"{self.default_sink}\n" if self.default_sink else "", "")
        raise AssertionError(f"неожиданная команда pactl: {command}")

    def _run_pw_play(
        self, command: tuple[str, ...], cancel_event: threading.Event | None
    ) -> CommandResult:
        args = list(command[1:])
        target: str | None = None
        if args and args[0].startswith("--target="):
            target = args.pop(0).split("=", 1)[1]
        assert len(args) == 1, f"неожиданные аргументы pw-play: {command}"
        path = args[0]
        with self._lock:
            self.play_targets.append(target)
            self.play_paths.append(path)
            self.active_plays += 1
            self.max_active_plays = max(self.max_active_plays, self.active_plays)
        try:
            assert os.path.isfile(path), "временный WAV должен существовать во время pw-play"
            with open(path, "rb") as handle:
                with self._lock:
                    self.play_payloads.append(handle.read())
            self.play_entered.set()
            if cancel_event is not None and cancel_event.is_set():
                with self._lock:
                    self.play_cancelled = True
                raise CommandCancelledError("cancelled")
            if self.play_gate is not None:
                deadline = time.monotonic() + 5.0
                while not self.play_gate.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        with self._lock:
                            self.play_cancelled = True
                        raise CommandCancelledError("cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AssertionError("таймаут ожидания gate в тесте")
                    self.play_gate.wait(timeout=min(0.01, remaining))
            if self.play_error is not None:
                raise self.play_error
            return CommandResult(self.play_returncode, "", "")
        finally:
            with self._lock:
                self.active_plays -= 1
            self.play_finished.set()


def make_config(tmp_path: Path | None = None, **overrides: object) -> VoiceAgentConfig:
    values: dict[str, object] = {
        "socket_path": "/tmp/voice-agent-test.sock",
        "token": TOKEN,
        "bluetooth_mac": MAC,
        "connect_timeout_seconds": 0.2,
        "command_timeout_seconds": 0.1,
        "play_timeout_seconds": 0.5,
        "max_wav_bytes": 200_000,
        "max_duration_seconds": 2.0,
        "idempotency_ttl_seconds": 60.0,
        "idempotency_max_entries": 2,
        "poll_interval_seconds": 0.01,
        "tmp_dir": str(tmp_path) if tmp_path is not None else None,
    }
    values.update(overrides)
    return VoiceAgentConfig(**values)  # type: ignore[arg-type]


def make_agent(
    tmp_path: Path | None = None,
    *,
    runner: FakeRunner | None = None,
    clock: FakeClock | None = None,
    **overrides: object,
) -> tuple[VoiceAgent, FakeRunner, FakeClock]:
    fake_runner = runner or FakeRunner()
    fake_clock = clock or FakeClock()
    agent = VoiceAgent(
        make_config(tmp_path, **overrides),
        runner=fake_runner,
        clock=fake_clock,
        sleep=fake_clock.advance,
    )
    return agent, fake_runner, fake_clock


# --- Конфигурация ---


def test_config_from_env_defaults_and_normalization() -> None:
    config = VoiceAgentConfig.from_env(
        {
            "VOICE_AGENT_TOKEN": "token-123",
            "VOICE_BLUETOOTH_MAC": "aa:bb:cc:dd:ee:ff",
        }
    )
    assert config.socket_path == "/run/voice-agent/agent.sock"
    assert config.token == "token-123"
    assert config.bluetooth_mac == "AA:BB:CC:DD:EE:FF"
    assert config.audio_sink == ""
    assert config.connect_timeout_seconds == 15.0
    assert config.command_timeout_seconds == 5.0
    assert config.play_timeout_seconds == 180.0
    assert config.max_wav_bytes == 10 * 1024 * 1024
    assert config.max_duration_seconds == 120.0
    assert config.idempotency_ttl_seconds == 600.0
    assert config.idempotency_max_entries == 512
    assert config.poll_interval_seconds == 0.5
    assert config.tmp_dir is None


def test_config_from_env_custom_values() -> None:
    config = VoiceAgentConfig.from_env(
        {
            "VOICE_AGENT_SOCKET": "/run/custom/agent.sock",
            "VOICE_AGENT_TOKEN": "token-123",
            "VOICE_BLUETOOTH_MAC": "AA:BB:CC:DD:EE:FF",
            "VOICE_AUDIO_SINK": "bluez_output.AA_BB_CC_DD_EE_FF.1",
            "VOICE_AGENT_TMP_DIR": "/run/user/1000",
            "VOICE_AGENT_CONNECT_TIMEOUT_SECONDS": "20",
            "VOICE_AGENT_COMMAND_TIMEOUT_SECONDS": "2.5",
            "VOICE_AGENT_PLAY_TIMEOUT_SECONDS": "30",
            "VOICE_AGENT_MAX_WAV_BYTES": "500000",
            "VOICE_AGENT_MAX_DURATION_SECONDS": "15",
            "VOICE_AGENT_IDEMPOTENCY_TTL_SECONDS": "120",
            "VOICE_AGENT_IDEMPOTENCY_MAX_ENTRIES": "10",
            "VOICE_AGENT_POLL_INTERVAL_SECONDS": "0.1",
        }
    )
    assert config.socket_path == "/run/custom/agent.sock"
    assert config.audio_sink == "bluez_output.AA_BB_CC_DD_EE_FF.1"
    assert config.tmp_dir == "/run/user/1000"
    assert config.connect_timeout_seconds == 20.0
    assert config.command_timeout_seconds == 2.5
    assert config.play_timeout_seconds == 30.0
    assert config.max_wav_bytes == 500000
    assert config.max_duration_seconds == 15.0
    assert config.idempotency_ttl_seconds == 120.0
    assert config.idempotency_max_entries == 10
    assert config.poll_interval_seconds == 0.1


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({}, "VOICE_AGENT_TOKEN"),
        ({"VOICE_AGENT_TOKEN": "bad token", "VOICE_BLUETOOTH_MAC": MAC}, "VOICE_AGENT_TOKEN"),
        ({"VOICE_AGENT_TOKEN": "токен", "VOICE_BLUETOOTH_MAC": MAC}, "VOICE_AGENT_TOKEN"),
        ({"VOICE_AGENT_TOKEN": TOKEN}, "VOICE_BLUETOOTH_MAC"),
        (
            {"VOICE_AGENT_TOKEN": TOKEN, "VOICE_BLUETOOTH_MAC": "AA:BB:CC:DD:EE"},
            "VOICE_BLUETOOTH_MAC",
        ),
        (
            {
                "VOICE_AGENT_TOKEN": TOKEN,
                "VOICE_BLUETOOTH_MAC": MAC,
                "VOICE_AGENT_SOCKET": "relative.sock",
            },
            "VOICE_AGENT_SOCKET",
        ),
        (
            {
                "VOICE_AGENT_TOKEN": TOKEN,
                "VOICE_BLUETOOTH_MAC": MAC,
                "VOICE_AUDIO_SINK": "bad sink",
            },
            "VOICE_AUDIO_SINK",
        ),
        (
            {
                "VOICE_AGENT_TOKEN": TOKEN,
                "VOICE_BLUETOOTH_MAC": MAC,
                "VOICE_AGENT_TMP_DIR": "relative",
            },
            "VOICE_AGENT_TMP_DIR",
        ),
        (
            {
                "VOICE_AGENT_TOKEN": TOKEN,
                "VOICE_BLUETOOTH_MAC": MAC,
                "VOICE_AGENT_CONNECT_TIMEOUT_SECONDS": "0.5",
            },
            "VOICE_AGENT_CONNECT_TIMEOUT_SECONDS",
        ),
        (
            {
                "VOICE_AGENT_TOKEN": TOKEN,
                "VOICE_BLUETOOTH_MAC": MAC,
                "VOICE_AGENT_MAX_WAV_BYTES": "10",
            },
            "VOICE_AGENT_MAX_WAV_BYTES",
        ),
        (
            {
                "VOICE_AGENT_TOKEN": TOKEN,
                "VOICE_BLUETOOTH_MAC": MAC,
                "VOICE_AGENT_POLL_INTERVAL_SECONDS": "abc",
            },
            "VOICE_AGENT_POLL_INTERVAL_SECONDS",
        ),
    ],
)
def test_config_from_env_validation(env: Mapping[str, str], match: str) -> None:
    with pytest.raises(VoiceAgentConfigError, match=match):
        VoiceAgentConfig.from_env(env)


def test_config_error_does_not_echo_secret_or_mac() -> None:
    secret = "super-secret-token-value"
    with pytest.raises(VoiceAgentConfigError) as exc_info:
        VoiceAgentConfig.from_env(
            {"VOICE_AGENT_TOKEN": f"{secret} bad", "VOICE_BLUETOOTH_MAC": MAC}
        )
    assert secret not in str(exc_info.value)
    with pytest.raises(VoiceAgentConfigError) as exc_info:
        VoiceAgentConfig.from_env({"VOICE_AGENT_TOKEN": TOKEN, "VOICE_BLUETOOTH_MAC": "not-a-mac"})
    assert "not-a-mac" not in str(exc_info.value)


def test_main_bad_config_returns_2() -> None:
    assert main(env={"VOICE_AGENT_TOKEN": TOKEN, "VOICE_BLUETOOTH_MAC": "bad"}) == 2


# --- Авторизация ---


def test_verify_authorization_constant_time_compare() -> None:
    agent, _, _ = make_agent()
    assert agent.verify_authorization(f"Bearer {TOKEN}") is True
    assert agent.verify_authorization("Bearer wrong") is False
    assert agent.verify_authorization(f"Basic {TOKEN}") is False
    assert agent.verify_authorization(TOKEN) is False
    assert agent.verify_authorization("") is False
    assert agent.verify_authorization(None) is False


# --- status / connection ---


def test_status_reports_connected_sink_and_busy() -> None:
    agent, runner, _ = make_agent()
    status = agent.status()
    assert (status.connected, status.sink_available, status.busy) == (False, False, False)

    runner.connected = True
    assert agent.status().connected is True
    assert agent.status().sink_available is False

    runner.sinks = [BLUEZ_SINK]
    status = agent.status()
    assert (status.connected, status.sink_available, status.busy) == (True, True, False)
    assert runner.calls[0][0] == ("bluetoothctl", "info", MAC)


def test_status_sink_matching_rules() -> None:
    agent, runner, _ = make_agent(audio_sink="")
    runner.connected = True
    runner.sinks = ["bluez_output.11_22_33_44_55_66.1"]
    assert agent.status().sink_available is False  # другой MAC
    runner.sinks = ["bluez_output.aa_bb_cc_dd_ee_ff.1"]  # регистр не важен
    assert agent.status().sink_available is True
    runner.default_sink = "alsa_output.pci"
    runner.sinks = []
    assert agent.status().sink_available is False  # default sink не используется
    assert ("pactl", "get-default-sink") not in [call[0] for call in runner.calls]

    explicit, explicit_runner, _ = make_agent(audio_sink="my_sink")
    explicit_runner.sinks = [BLUEZ_SINK]
    assert explicit.status().sink_available is False
    explicit_runner.sinks = [BLUEZ_SINK, "my_sink"]
    assert explicit.status().sink_available is True


def test_status_sink_found_by_mac_without_explicit_sink_and_any_suffix() -> None:
    for sink in (
        "bluez_output.AA_BB_CC_DD_EE_FF",
        "bluez_output.AA_BB_CC_DD_EE_FF.1",
        "bluez_output.AA_BB_CC_DD_EE_FF.2",
        "bluez_output.aa_bb_cc_dd_ee_ff.3",
    ):
        agent, runner, _ = make_agent(audio_sink="")
        runner.connected = True
        runner.sinks = [sink]
        assert agent.status().sink_available is True
        assert agent._find_sink() == sink


def test_find_sink_prefers_exact_mac_name_over_suffixed() -> None:
    agent, runner, _ = make_agent(audio_sink="")
    runner.sinks = [
        "bluez_output.AA_BB_CC_DD_EE_FF.1",
        "bluez_output.AA_BB_CC_DD_EE_FF",
        "bluez_output.AA_BB_CC_DD_EE_FF.2",
    ]
    assert agent._find_sink() == "bluez_output.AA_BB_CC_DD_EE_FF"


def test_find_sink_returns_first_suffixed_match_in_pactl_order() -> None:
    agent, runner, _ = make_agent(audio_sink="")
    runner.sinks = [
        "alsa_output.default",
        "bluez_output.11_22_33_44_55_66.1",
        "bluez_output.AA_BB_CC_DD_EE_FF.2",
        "bluez_output.AA_BB_CC_DD_EE_FF.1",
    ]
    assert agent._find_sink() == "bluez_output.AA_BB_CC_DD_EE_FF.2"


def test_find_sink_does_not_match_partial_mac_or_foreign_bluez_names() -> None:
    agent, runner, _ = make_agent(audio_sink="")
    runner.sinks = [
        "bluez_output.AA_BB_CC_DD_EE_FF_extra",
        "bluez_output.AA_BB_CC_DD_EE_FFX.1",
        "my_bluez_output.AA_BB_CC_DD_EE_FF.1",
        "bluez_output.11_22_33_44_55_66.1",
    ]
    assert agent._find_sink() is None
    runner.connected = True
    runner.default_sink = "bluez_output.AA_BB_CC_DD_EE_FF.1"
    assert agent.status().sink_available is False


def test_status_ignores_other_bluez_mac_and_requires_configured_sink() -> None:
    agent, runner, _ = make_agent()
    runner.connected = True
    runner.sinks = ["bluez_output.11_22_33_44_55_66.1", "alsa_output.default"]
    runner.default_sink = "alsa_output.default"
    assert agent.status().sink_available is False

    explicit, explicit_runner, _ = make_agent(audio_sink="my_sink")
    explicit_runner.connected = True
    explicit_runner.sinks = [BLUEZ_SINK]
    explicit_runner.default_sink = BLUEZ_SINK
    assert explicit.status().sink_available is False  # только явно заданный sink


def test_status_handles_command_errors_as_false() -> None:
    class BrokenRunner:
        def run(self, args: Sequence[str], timeout_seconds: float) -> CommandResult:
            raise CommandTimeoutError("timeout")

    agent = VoiceAgent(make_config(), runner=BrokenRunner())
    status = agent.status()
    assert (status.connected, status.sink_available, status.busy) == (False, False, False)


def test_set_connection_true_connects_and_waits_sink() -> None:
    agent, runner, _ = make_agent()
    result = agent.set_connection(True)
    assert (result.connected, result.sink_available, result.changed) == (True, True, True)
    assert ("bluetoothctl", "connect", MAC) in [call[0] for call in runner.calls]
    assert runner.connected is True
    assert BLUEZ_SINK in runner.sinks


def test_set_connection_true_idempotent_when_already_connected() -> None:
    agent, runner, _ = make_agent()
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    result = agent.set_connection(True)
    assert (result.connected, result.sink_available, result.changed) == (True, True, False)
    commands = [call[0] for call in runner.calls]
    assert ("bluetoothctl", "connect", MAC) not in commands


def test_set_connection_true_already_connected_without_sink() -> None:
    agent, runner, _ = make_agent()
    runner.connected = True
    result = agent.set_connection(True)
    assert (result.connected, result.sink_available, result.changed) == (True, False, False)


def test_set_connection_true_fails_when_command_fails() -> None:
    agent, runner, _ = make_agent()
    runner.connect_succeeds = False
    result = agent.set_connection(True)
    assert (result.connected, result.sink_available, result.changed) == (False, False, False)
    assert runner.connected is False


def test_set_connection_true_command_failure_does_not_wait_full_timeout() -> None:
    agent, runner, clock = make_agent(connect_timeout_seconds=15.0)
    runner.connect_succeeds = False
    result = agent.set_connection(True)
    assert (result.connected, result.sink_available, result.changed) == (False, False, False)
    assert 1.5 <= clock.now - 1000.0 <= 2.5  # короткая выдержка, а не 15 с


def test_set_connection_true_reports_actual_connected_when_sink_missing() -> None:
    agent, runner, _ = make_agent(connect_timeout_seconds=0.05)
    runner.sink_on_connect = False
    result = agent.set_connection(True)
    assert (result.connected, result.sink_available, result.changed) == (True, False, True)
    assert runner.connected is True  # фактическое состояние Bluetooth из info


def test_set_connection_true_times_out_waiting_sink() -> None:
    agent, runner, clock = make_agent(connect_timeout_seconds=0.05)
    runner.sink_on_connect = False
    result = agent.set_connection(True)
    assert result.connected is True  # фактическое состояние из bluetoothctl info
    assert result.sink_available is False
    assert runner.connected is True  # bluetooth подключён, но sink не появился
    assert clock.now > 1000.0  # ожидание было с паузой poll_interval


def test_set_connection_false_idempotent_and_disconnects() -> None:
    agent, runner, _ = make_agent()
    result = agent.set_connection(False)
    assert (result.connected, result.changed) == (False, False)
    assert ("bluetoothctl", "disconnect", MAC) not in [call[0] for call in runner.calls]

    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    result = agent.set_connection(False)
    assert (result.connected, result.sink_available, result.changed) == (False, False, True)
    assert runner.connected is False


def test_set_connection_false_reports_actual_when_disconnect_fails() -> None:
    agent, runner, _ = make_agent(connect_timeout_seconds=0.05)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    runner.disconnect_succeeds = False
    result = agent.set_connection(False)
    assert (result.connected, result.changed) == (True, False)
    assert runner.connected is True


# --- play ---


def test_play_connects_before_play_and_removes_temp_file(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    wav = make_wav(0.1, sample_rate=48000)
    result = agent.play_wav(wav, "delivery-1")
    assert result == AgentPlayResult(
        played=True, duplicate=False, duration_seconds=pytest.approx(0.1, abs=0.001)
    )
    commands = [call[0] for call in runner.calls]
    assert ("bluetoothctl", "connect", MAC) in commands
    pw_play_index = next(i for i, cmd in enumerate(commands) if cmd[0] == "pw-play")
    connect_index = commands.index(("bluetoothctl", "connect", MAC))
    assert connect_index < pw_play_index
    assert runner.play_payloads == [wav]
    assert runner.play_paths[0].startswith(str(tmp_path))
    pw_play_call = next(call[0] for call in runner.calls if call[0][0] == "pw-play")
    assert pw_play_call == ("pw-play", f"--target={BLUEZ_SINK}", runner.play_paths[0])
    assert list(tmp_path.iterdir()) == []  # временный файл удалён


def test_play_finds_sink_by_mac_with_any_suffix(tmp_path: Path) -> None:
    for suffix in ("", ".1", ".2"):
        agent, runner, _ = make_agent(tmp_path, audio_sink="")
        sink = f"bluez_output.AA_BB_CC_DD_EE_FF{suffix}"
        runner.connected = True
        runner.sinks = [sink]
        result = agent.play_wav(make_wav(0.05), f"key-{suffix or 'exact'}")
        assert result.played is True
        assert runner.play_targets == [sink]


def test_play_explicit_audio_sink_has_priority_over_mac_sink(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, audio_sink="my_sink")
    runner.connected = True
    runner.sinks = [BLUEZ_SINK, "my_sink"]
    runner.default_sink = BLUEZ_SINK
    result = agent.play_wav(make_wav(0.05), "delivery-1")
    assert result.played is True
    assert runner.play_targets == ["my_sink"]


def test_play_fails_when_only_other_bluez_mac_sink_and_default_present(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, connect_timeout_seconds=0.05)
    runner.connected = True
    runner.sinks = ["bluez_output.11_22_33_44_55_66.1", "alsa_output.default"]
    runner.default_sink = "bluez_output.AA_BB_CC_DD_EE_FF.1"
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "delivery-1")
    assert exc_info.value.code == "bluetooth_unavailable"
    assert runner.play_paths == []
    assert list(tmp_path.iterdir()) == []


def test_play_uses_configured_audio_sink_as_target(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, audio_sink="my_sink")
    runner.connected = True
    runner.sinks = [BLUEZ_SINK, "my_sink"]
    result = agent.play_wav(make_wav(0.05), "delivery-1")
    assert result.played is True
    assert runner.play_targets == ["my_sink"]
    assert ("pw-play", "--target=my_sink", runner.play_paths[0]) in [
        call[0] for call in runner.calls
    ]


def test_play_fails_when_configured_sink_missing_even_with_bluez_sink(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, audio_sink="missing_sink", connect_timeout_seconds=0.05)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    runner.default_sink = BLUEZ_SINK
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "delivery-1")
    assert exc_info.value.code == "bluetooth_unavailable"
    assert runner.play_paths == []
    assert list(tmp_path.iterdir()) == []


def test_play_fails_without_sink_when_only_default_sink_present(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, connect_timeout_seconds=0.05)
    runner.connected = True
    runner.sinks = ["alsa_output.default"]
    runner.default_sink = "alsa_output.default"
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "delivery-1")
    assert exc_info.value.code == "bluetooth_unavailable"
    assert runner.play_paths == []
    assert list(tmp_path.iterdir()) == []


def test_play_when_already_connected_does_not_connect_again(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    result = agent.play_wav(make_wav(0.05), "delivery-1")
    assert result.played is True
    commands = [call[0] for call in runner.calls]
    assert ("bluetoothctl", "connect", MAC) not in commands
    assert [cmd[0] for cmd in commands].count("pw-play") == 1


def test_play_idempotency_duplicate_ttl_and_lru(tmp_path: Path) -> None:
    agent, runner, clock = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    wav = make_wav(0.05)
    first = agent.play_wav(wav, "key-1")
    assert (first.played, first.duplicate) == (True, False)
    second = agent.play_wav(wav, "key-1")
    assert (second.played, second.duplicate) == (True, True)
    assert second.duration_seconds == first.duration_seconds
    assert [cmd[0][0] for cmd in runner.calls].count("pw-play") == 1

    # LRU: максимум 2 записи; key-1 вытесняется после key-2, key-3.
    agent.play_wav(wav, "key-2")
    agent.play_wav(wav, "key-3")
    assert [cmd[0][0] for cmd in runner.calls].count("pw-play") == 3
    assert agent.play_wav(wav, "key-2").duplicate is True
    assert agent.play_wav(wav, "key-1").duplicate is False  # вытеснен → играем снова
    assert [cmd[0][0] for cmd in runner.calls].count("pw-play") == 4

    # TTL: после истечения ключ играет заново.
    clock.advance(60.0)
    assert agent.play_wav(wav, "key-3").duplicate is False
    assert [cmd[0][0] for cmd in runner.calls].count("pw-play") == 5


def test_play_failed_attempt_is_not_remembered_and_temp_cleaned(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    runner.play_returncode = 1
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "key-1")
    assert exc_info.value.code == "playback_failed"
    assert list(tmp_path.iterdir()) == []

    runner.play_returncode = 0
    result = agent.play_wav(make_wav(0.05), "key-1")
    assert result.duplicate is False
    assert [cmd[0][0] for cmd in runner.calls].count("pw-play") == 2


def test_play_validation_errors(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, max_wav_bytes=2000, max_duration_seconds=1.0)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "")
    assert exc_info.value.code == "invalid_idempotency_key"
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "bad key")
    assert exc_info.value.code == "invalid_idempotency_key"
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "ключ")
    assert exc_info.value.code == "invalid_idempotency_key"
    with pytest.raises(ValueError):
        agent.play_wav(b"garbage", "key-1")
    with pytest.raises(ValueError):
        agent.play_wav(make_wav(0.2, sample_rate=48000), "key-1")  # > 2000 байт
    with pytest.raises(ValueError):
        agent.play_wav(make_wav(1.5, sample_rate=8000), "key-1")  # > 1.0 с
    assert runner.play_paths == []


def test_play_bluetooth_unavailable_does_not_play(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, connect_timeout_seconds=0.05)
    runner.connect_succeeds = False
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "key-1")
    assert exc_info.value.code == "bluetooth_unavailable"
    assert runner.play_paths == []
    assert list(tmp_path.iterdir()) == []


def test_play_playback_timeout_and_command_error(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    runner.play_error = CommandTimeoutError("timeout")
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "key-1")
    assert exc_info.value.code == "playback_timeout"
    assert list(tmp_path.iterdir()) == []

    runner.play_error = CommandTimeoutError("timeout")
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "key-2")
    assert exc_info.value.code == "playback_timeout"


def test_play_serializes_concurrent_requests_and_reports_busy(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    gate = threading.Event()
    runner.play_gate = gate
    results: list[AgentPlayResult] = []
    errors: list[BaseException] = []

    def first() -> None:
        try:
            results.append(agent.play_wav(make_wav(0.05), "key-1"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def second() -> None:
        try:
            results.append(agent.play_wav(make_wav(0.05), "key-2"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread1 = threading.Thread(target=first)
    thread1.start()
    assert runner.play_entered.wait(timeout=2.0)
    assert agent.status().busy is True
    thread2 = threading.Thread(target=second)
    thread2.start()
    time.sleep(0.1)
    assert thread2.is_alive()  # второй запрос ждёт завершения первого
    assert results == []
    assert runner.max_active_plays == 1
    gate.set()
    thread1.join(timeout=2.0)
    thread2.join(timeout=2.0)
    assert errors == []
    assert len(results) == 2
    assert runner.max_active_plays == 1  # одновременного воспроизведения не было
    assert agent.status().busy is False


def test_play_duplicate_after_successful_play_does_not_call_pw_play_again(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    wav = make_wav(0.2, sample_rate=48000)
    assert agent.play_wav(wav, "same-key").duplicate is False
    assert agent.play_wav(wav, "same-key").duplicate is True
    assert sum(1 for call in runner.calls if call[0][0] == "pw-play") == 1


def test_set_connection_false_interrupts_active_playback(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    gate = threading.Event()
    runner.play_gate = gate
    errors: list[str] = []

    def play() -> None:
        try:
            agent.play_wav(make_wav(0.05), "key-1")
        except AgentError as exc:
            errors.append(exc.code)

    thread = threading.Thread(target=play)
    thread.start()
    try:
        assert runner.play_entered.wait(timeout=2.0)
        started = time.monotonic()
        result = agent.set_connection(False)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0  # не ждём завершения pw-play (gate не отпущен)
        assert result.connected is False
        assert result.changed is True
        assert runner.connected is False
        assert runner.play_cancelled is True
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert errors == ["playback_cancelled"]
        assert list(tmp_path.iterdir()) == []
        # Идемпотентный повтор disconnect не запускает bluetoothctl disconnect снова.
        calls_before = len(runner.calls)
        second = agent.set_connection(False)
        assert second.connected is False and second.changed is False
        new_calls = [call[0] for call in runner.calls[calls_before:]]
        assert ("bluetoothctl", "disconnect", MAC) not in new_calls
    finally:
        gate.set()
        thread.join(timeout=2.0)


def test_shutdown_cancels_active_playback_and_removes_temp_wav(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    gate = threading.Event()
    runner.play_gate = gate
    errors: list[str] = []

    def play() -> None:
        try:
            agent.play_wav(make_wav(0.05), "key-1")
        except AgentError as exc:
            errors.append(exc.code)

    thread = threading.Thread(target=play)
    thread.start()
    try:
        assert runner.play_entered.wait(timeout=2.0)
        agent.shutdown()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert runner.play_cancelled is True
        assert errors == ["playback_cancelled"]
        assert list(tmp_path.iterdir()) == []
        with pytest.raises(AgentError) as exc_info:
            agent.play_wav(make_wav(0.05), "key-2")
        assert exc_info.value.code == "shutting_down"
        assert list(tmp_path.iterdir()) == []
    finally:
        gate.set()
        thread.join(timeout=2.0)


def test_play_cancelled_before_start_does_not_call_pw_play(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    # Подменяем _find_sink так, чтобы между проверкой и стартом отменить play.
    original_ensure = agent._ensure_connected_locked

    def ensure_and_cancel(cancel_event: threading.Event | None = None) -> str | None:
        sink = original_ensure(cancel_event)
        assert cancel_event is not None
        cancel_event.set()
        return sink

    agent._ensure_connected_locked = ensure_and_cancel  # type: ignore[method-assign]
    with pytest.raises(AgentError) as exc_info:
        agent.play_wav(make_wav(0.05), "key-1")
    assert exc_info.value.code == "playback_cancelled"
    assert runner.play_paths == []
    assert list(tmp_path.iterdir()) == []


def test_request_handler_sets_socket_timeout() -> None:
    assert VoiceAgentRequestHandler.timeout is not None
    assert VoiceAgentRequestHandler.timeout > 0


def test_subprocess_runner_cancellable_terminates_process() -> None:
    runner = SubprocessCommandRunner()
    cancel_event = threading.Event()
    timer = threading.Timer(0.1, cancel_event.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(CommandCancelledError):
            runner.run_cancellable(
                (sys.executable, "-c", "import time; time.sleep(10)"),
                timeout_seconds=10.0,
                cancel_event=cancel_event,
            )
    finally:
        timer.cancel()
    assert time.monotonic() - started < 3.0


# --- HTTP-слой (без Unix-сокета: loopback TCP-сервер с тем же обработчиком) ---


class _TestHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: type[VoiceAgentRequestHandler],
        agent: VoiceAgent,
    ) -> None:
        self.agent = agent
        super().__init__(server_address, handler)


@contextmanager
def http_server(agent: VoiceAgent) -> Iterator[tuple[str, int]]:
    server = _TestHTTPServer(("127.0.0.1", 0), VoiceAgentRequestHandler, agent)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    host, port = server.server_address
    try:
        yield host, port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def http_request(
    address: tuple[str, int],
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, object] | None]:
    host, port = address
    connection = http.client.HTTPConnection(host, port, timeout=5.0)
    try:
        connection.request(method, path, body=body, headers=dict(headers or {}))
        response = connection.getresponse()
        data = response.read()
        return response.status, json.loads(data.decode("utf-8")) if data else None
    finally:
        connection.close()


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_http_auth_status_and_routing() -> None:
    agent, runner, _ = make_agent()
    with http_server(agent) as address:
        for headers in (
            {},
            {"Authorization": "Bearer wrong"},
            {"Authorization": f"Basic {TOKEN}"},
            {"Authorization": TOKEN},
        ):
            status, body = http_request(address, "GET", "/v1/status", headers=headers)
            assert status == 401
            assert body == {"error": "unauthorized"}

        status, body = http_request(address, "GET", "/v1/status", headers=AUTH)
        assert status == 200
        assert body == {
            "protocol_version": 1,
            "connected": False,
            "sink_available": False,
            "busy": False,
        }

        runner.connected = True
        runner.sinks = [BLUEZ_SINK]
        status, body = http_request(address, "GET", "/v1/status", headers=AUTH)
        assert status == 200
        assert body is not None
        assert body["connected"] is True and body["sink_available"] is True

        assert http_request(address, "GET", "/v1/unknown", headers=AUTH)[0] == 404
        assert http_request(address, "POST", "/v1/status", body=b"{}", headers=AUTH)[0] == 405
        assert http_request(address, "GET", "/v1/connection", headers=AUTH)[0] == 405


def test_http_connection_endpoint_validation_and_behavior() -> None:
    agent, runner, _ = make_agent()
    json_auth = {**AUTH, "Content-Type": "application/json"}
    with http_server(agent) as address:
        status, body = http_request(
            address, "POST", "/v1/connection", body=b"{not json", headers=json_auth
        )
        assert status == 400 and body == {"error": "invalid_json"}
        for bad_body in (
            b"[]",
            b"{}",
            b'{"connected": "yes"}',
            b'{"connected": true, "extra": 1}',
        ):
            status, body = http_request(
                address, "POST", "/v1/connection", body=bad_body, headers=json_auth
            )
            assert status == 400, bad_body
            assert body == {"error": "invalid_request"}

        status, body = http_request(
            address, "POST", "/v1/connection", body=b'{"connected": true}', headers=json_auth
        )
        assert status == 200
        assert body == {"connected": True, "sink_available": True, "changed": True}
        assert runner.connected is True

        status, body = http_request(
            address, "POST", "/v1/connection", body=b'{"connected": true}', headers=json_auth
        )
        assert status == 200
        assert body == {"connected": True, "sink_available": True, "changed": False}

        status, body = http_request(
            address, "POST", "/v1/connection", body=b'{"connected": false}', headers=json_auth
        )
        assert status == 200
        assert body == {"connected": False, "sink_available": False, "changed": True}

        status, body = http_request(
            address, "POST", "/v1/connection", body=b'{"connected": false}', headers=json_auth
        )
        assert status == 200
        assert body == {"connected": False, "sink_available": False, "changed": False}


def test_http_play_validation_errors_bodies_have_no_leaks(tmp_path: Path) -> None:
    agent, runner, _ = make_agent(tmp_path, max_wav_bytes=2000)
    with http_server(agent) as address:
        valid_wav = make_wav(0.02, sample_rate=8000)
        auth_play = {**AUTH, "Content-Type": "audio/wav", "Idempotency-Key": "key-1"}

        status, body = http_request(
            address,
            "POST",
            "/v1/play",
            body=valid_wav,
            headers={
                "Content-Type": "audio/wav",
                "Idempotency-Key": "key-1",
            },
        )
        assert status == 401 and body == {"error": "unauthorized"}

        status, body = http_request(
            address,
            "POST",
            "/v1/play",
            body=valid_wav,
            headers={**AUTH, "Content-Type": "application/json", "Idempotency-Key": "key-1"},
        )
        assert status == 415 and body == {"error": "unsupported_media_type"}

        status, body = http_request(
            address,
            "POST",
            "/v1/play",
            body=valid_wav,
            headers={**AUTH, "Content-Type": "audio/wav"},
        )
        assert status == 400 and body == {"error": "invalid_idempotency_key"}

        status, body = http_request(
            address,
            "POST",
            "/v1/play",
            body=b"not-a-wav",
            headers=auth_play,
        )
        assert status == 400 and body == {"error": "invalid_wav"}

        too_large = make_wav(0.1, sample_rate=48000)
        assert len(too_large) > 2000
        status, body = http_request(address, "POST", "/v1/play", body=too_large, headers=auth_play)
        assert status == 413 and body == {"error": "request_too_large"}

        # Успешное воспроизведение и duplicate по тому же ключу.
        status, body = http_request(address, "POST", "/v1/play", body=valid_wav, headers=auth_play)
        assert status == 200 and body is not None
        assert body["played"] is True and body["duplicate"] is False
        assert body["duration_seconds"] == pytest.approx(0.02, abs=0.001)
        status, body = http_request(address, "POST", "/v1/play", body=valid_wav, headers=auth_play)
        assert status == 200 and body is not None
        assert body["played"] is True and body["duplicate"] is True
        assert sum(1 for call in runner.calls if call[0][0] == "pw-play") == 1

        # В телах ошибок нет токена, MAC и путей.
        for payload in (body,):
            dumped = json.dumps(payload, ensure_ascii=False)
            assert TOKEN not in dumped
            assert MAC not in dumped
            assert str(tmp_path) not in dumped
    assert list(tmp_path.iterdir()) == []


def test_http_play_unavailable_and_playback_errors(tmp_path: Path) -> None:
    no_bt_agent, no_bt_runner, _ = make_agent(tmp_path, connect_timeout_seconds=0.05)
    no_bt_runner.connect_succeeds = False
    headers = {**AUTH, "Content-Type": "audio/wav", "Idempotency-Key": "key-1"}
    wav = make_wav(0.02, sample_rate=8000)
    with http_server(no_bt_agent) as address:
        status, body = http_request(address, "POST", "/v1/play", body=wav, headers=headers)
        assert status == 503 and body == {"error": "bluetooth_unavailable"}
        assert no_bt_runner.play_paths == []

    fail_agent, fail_runner, _ = make_agent(tmp_path)
    fail_runner.connected = True
    fail_runner.sinks = [BLUEZ_SINK]
    fail_runner.play_returncode = 1
    with http_server(fail_agent) as address:
        status, body = http_request(address, "POST", "/v1/play", body=wav, headers=headers)
        assert status == 503 and body == {"error": "playback_failed"}

    timeout_agent, timeout_runner, _ = make_agent(tmp_path)
    timeout_runner.connected = True
    timeout_runner.sinks = [BLUEZ_SINK]
    timeout_runner.play_error = CommandTimeoutError("timeout")
    with http_server(timeout_agent) as address:
        status, body = http_request(address, "POST", "/v1/play", body=wav, headers=headers)
        assert status == 503 and body == {"error": "playback_timeout"}
    assert list(tmp_path.iterdir()) == []


def test_agent_logs_do_not_contain_token_or_mac(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    agent, runner, _ = make_agent(tmp_path)
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    agent.status()
    agent.set_connection(True)
    agent.set_connection(False)
    agent.play_wav(make_wav(0.05), "key-1")
    runner.play_returncode = 1
    with pytest.raises(AgentError):
        agent.play_wav(make_wav(0.05), "key-2")
    assert TOKEN not in caplog.text
    assert MAC not in caplog.text


# --- Unix-сокет (только POSIX: на Windows AF_UNIX отсутствует) ---


@pytest.mark.skipif(VoiceAgentHTTPServer is None, reason="Unix-сокеты недоступны на платформе")
def test_unix_server_socket_mode_client_and_cleanup(tmp_path: Path) -> None:
    socket_path = tmp_path / "voice-agent" / "agent.sock"
    runner = FakeRunner()
    clock = FakeClock()
    config = make_config(socket_path=str(socket_path))
    server = VoiceAgentServer(config, runner=runner, clock=clock, sleep=clock.advance)
    server.start()
    try:
        assert socket_path.exists()
        assert stat.S_ISSOCK(socket_path.lstat().st_mode)
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o660

        async def scenario() -> None:
            client = VoiceAgentClient(
                str(socket_path), TOKEN, timeout_seconds=2.0, play_timeout_seconds=2.0
            )
            try:
                status = await client.status()
                assert status.protocol_version == 1
                assert status.connected is False
                connected = await client.set_connected(True)
                assert connected.connected is True and connected.changed is True
                played = await client.play_wav(make_wav(0.05, sample_rate=8000), "delivery-1")
                assert played.played is True and played.duplicate is False
                again = await client.play_wav(make_wav(0.05, sample_rate=8000), "delivery-1")
                assert again.played is True and again.duplicate is True
            finally:
                await client.aclose()

            bad = VoiceAgentClient(str(socket_path), "wrong-token", timeout_seconds=2.0)
            try:
                with pytest.raises(VoiceAgentProtocolError):
                    await bad.status()
            finally:
                await bad.aclose()

        asyncio.run(scenario())
    finally:
        server.stop()
    assert not socket_path.exists()


@pytest.mark.skipif(VoiceAgentHTTPServer is None, reason="Unix-сокеты недоступны на платформе")
def test_unix_server_refuses_non_socket_path_and_replaces_stale_socket(tmp_path: Path) -> None:
    occupied = tmp_path / "occupied.sock"
    occupied.write_text("user file")
    agent, _, _ = make_agent()
    with pytest.raises(RuntimeError):
        VoiceAgentServer(make_config(socket_path=str(occupied))).start()
    assert occupied.read_text() == "user file"  # чужой файл не удалён

    stale = tmp_path / "stale.sock"
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw.bind(str(stale))
    raw.close()
    assert stale.exists()
    server = VoiceAgentServer(make_config(socket_path=str(stale)))
    server.start()
    try:
        assert stale.exists()
    finally:
        server.stop()
    assert not stale.exists()


@pytest.mark.skipif(VoiceAgentHTTPServer is None, reason="Unix-сокеты недоступны на платформе")
def test_unix_server_does_not_remove_socket_in_use(tmp_path: Path) -> None:
    socket_path = tmp_path / "agent.sock"
    first = VoiceAgentServer(make_config(socket_path=str(socket_path)))
    first.start()
    second = VoiceAgentServer(make_config(socket_path=str(socket_path)))
    try:
        with pytest.raises(RuntimeError, match="используется"):
            second.start()
        assert socket_path.exists()
        # Первый сервер продолжает работать и удаляет сокет при остановке.
    finally:
        second.stop()
        first.stop()
    assert not socket_path.exists()


@pytest.mark.skipif(VoiceAgentHTTPServer is None, reason="Unix-сокеты недоступны на платформе")
def test_server_stop_cancels_active_playback_and_removes_temp_wav(tmp_path: Path) -> None:
    socket_path = tmp_path / "agent.sock"
    runner = FakeRunner()
    clock = FakeClock()
    runner.connected = True
    runner.sinks = [BLUEZ_SINK]
    gate = threading.Event()
    runner.play_gate = gate
    server = VoiceAgentServer(
        make_config(socket_path=str(socket_path), tmp_dir=str(tmp_path)),
        runner=runner,
        clock=clock,
        sleep=clock.advance,
    )
    server.start()
    errors: list[str] = []

    def play() -> None:
        try:
            server.agent.play_wav(make_wav(0.05), "key-1")
        except AgentError as exc:
            errors.append(exc.code)

    thread = threading.Thread(target=play)
    thread.start()
    try:
        assert runner.play_entered.wait(timeout=2.0)
        server.stop()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert runner.play_cancelled is True
        assert errors == ["playback_cancelled"]
        assert list(tmp_path.glob("*.wav")) == []
        assert not socket_path.exists()
    finally:
        gate.set()
        thread.join(timeout=2.0)
        server.stop()
        server.agent.shutdown()


@pytest.mark.skipif(
    os.name != "posix" or VoiceAgentHTTPServer is None,
    reason="SIGTERM-проверка требует POSIX и Unix-сокетов",
)
def test_main_stops_on_sigterm_and_removes_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "agent.sock"
    backend_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update(
        {
            "VOICE_AGENT_SOCKET": str(socket_path),
            "VOICE_AGENT_TOKEN": TOKEN,
            "VOICE_BLUETOOTH_MAC": MAC,
            "PYTHONPATH": str(backend_dir / "src"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "ai_house.voice_agent"],
        cwd=str(backend_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not socket_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert socket_path.exists()
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=5.0)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5.0)
    assert process.returncode == 0
    assert not socket_path.exists()
    stderr = process.stderr.read().decode("utf-8", errors="replace") if process.stderr else ""
    assert TOKEN not in stderr
    assert MAC not in stderr
