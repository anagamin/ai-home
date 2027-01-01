"""Тесты MicrophoneSpeechSource: parec, кадры, gain, EOF/reconnect, overflow, stop."""

from __future__ import annotations

import asyncio
import struct

from speech_test_utils import make_pcm

from ai_house.speech_microphone import (
    MICROPHONE_FRAME_BYTES,
    MicrophoneSpeechSource,
    apply_pcm_gain,
    build_parec_command,
)

SOURCE_NAME = "alsa_input.usb-ME6S_MS_N-B_R-UN__3db_ME6S-00.mono-fallback"


class FakeStdout:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        block_after: bool,
        eof_after: asyncio.Event | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._block_after = block_after
        self._eof_after = eof_after

    async def read(self, n: int = -1) -> bytes:
        if self._chunks:
            item = self._chunks.pop(0)
            if n >= 0 and len(item) > n:
                self._chunks.insert(0, item[n:])
                return item[:n]
            return item
        if self._eof_after is not None:
            event = self._eof_after
            self._eof_after = None
            await event.wait()
            return b""
        if self._block_after:
            await asyncio.Event().wait()
        return b""


class FakeProcess:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        block_after: bool = True,
        eof_after: asyncio.Event | None = None,
    ) -> None:
        self.stdout = FakeStdout(chunks, block_after=block_after, eof_after=eof_after)
        self.returncode: int | None = None
        self.terminated = 0
        self.killed = 0

    def terminate(self) -> None:
        self.terminated += 1
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0


def frame(fill: int) -> bytes:
    return make_pcm(0.08, fill_byte=fill)


def test_build_parec_command_uses_explicit_source() -> None:
    command = build_parec_command(SOURCE_NAME)
    assert command[0] == "parec"
    assert f"--device={SOURCE_NAME}" in command
    assert "--format=s16le" in command
    assert "--rate=16000" in command
    assert "--channels=1" in command
    assert "--raw" in command
    assert all("@DEFAULT_SOURCE@" not in item for item in command)


def test_apply_gain_zero_returns_same_bytes_and_nonzero_clips() -> None:
    pcm = struct.pack("<4h", 1000, -1000, 32767, -32768)
    assert apply_pcm_gain(pcm, 0.0) == pcm
    amplified = apply_pcm_gain(pcm, 6.0)
    samples = struct.unpack("<4h", amplified)
    factor = 10.0 ** (6.0 / 20.0)
    assert samples[0] == round(1000 * factor)
    assert samples[1] == round(-1000 * factor)
    assert samples[2] == 32767
    assert samples[3] == -32768


def test_source_assembles_fixed_frames_gain_zero_and_explicit_device() -> None:
    async def scenario() -> None:
        first = frame(0x11)
        second = frame(0x22)
        commands: list[list[str]] = []
        proc = FakeProcess(
            [first[:1000], first[1000:] + second[:500], second[500:]],
            block_after=True,
        )

        async def factory(cmd: list[str]) -> FakeProcess:
            commands.append(cmd)
            return proc

        source = MicrophoneSpeechSource(
            SOURCE_NAME,
            buffer_seconds=30,
            gain_db=0.0,
            process_factory=factory,
        )
        await source.start()
        try:
            item1 = await source.get_frame(timeout=2.0)
            item2 = await source.get_frame(timeout=2.0)
        finally:
            await source.stop()
        assert commands == [[*build_parec_command(SOURCE_NAME)]]
        assert item1 is not None and item2 is not None
        assert item1.epoch == 1 and item2.epoch == 1
        assert len(item1.data) == MICROPHONE_FRAME_BYTES
        assert item1.data == first  # gain=0 не меняет PCM
        assert item2.data == second
        assert proc.terminated >= 1

    asyncio.run(scenario())


def test_eof_reconnects_with_backoff_and_new_epoch() -> None:
    async def scenario() -> None:
        first = frame(0x31)
        second = frame(0x32)
        commands: list[list[str]] = []
        allow_eof = asyncio.Event()
        processes = [
            FakeProcess([first], block_after=False, eof_after=allow_eof),
            FakeProcess([second], block_after=True),
        ]
        delays: list[float] = []
        allow_reconnect = asyncio.Event()
        sleep_started = asyncio.Event()

        async def factory(cmd: list[str]) -> FakeProcess:
            commands.append(cmd)
            if processes:
                return processes.pop(0)
            return FakeProcess([], block_after=True)

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)
            sleep_started.set()
            await allow_reconnect.wait()

        source = MicrophoneSpeechSource(
            SOURCE_NAME,
            reconnect_backoff_seconds=1.0,
            reconnect_max_backoff_seconds=30.0,
            process_factory=factory,
            sleep=fake_sleep,
        )
        await source.start()
        try:
            item1 = await source.get_frame(timeout=2.0)
            assert item1 is not None
            assert item1.epoch == 1
            assert item1.data == first
            allow_eof.set()
            await asyncio.wait_for(sleep_started.wait(), timeout=2.0)
            assert delays == [1.0]
            allow_reconnect.set()
            item2 = await source.get_frame(timeout=2.0)
            assert item2 is not None
            assert item2.epoch == 2
            assert item2.data == second
        finally:
            allow_reconnect.set()
            await source.stop()
        assert len(commands) >= 2

    asyncio.run(scenario())


def test_overflow_resets_queue_and_reconnects() -> None:
    async def scenario() -> None:
        frames = [frame(0x40 + index) for index in range(15)]
        first_proc = FakeProcess(frames, block_after=True)
        second_frame = frame(0x55)
        processes = [first_proc, FakeProcess([second_frame], block_after=True)]
        commands: list[list[str]] = []
        delays: list[float] = []
        allow_reconnect = asyncio.Event()
        sleep_started = asyncio.Event()

        async def factory(cmd: list[str]) -> FakeProcess:
            commands.append(cmd)
            if processes:
                return processes.pop(0)
            return FakeProcess([], block_after=True)

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)
            sleep_started.set()
            await allow_reconnect.wait()

        source = MicrophoneSpeechSource(
            SOURCE_NAME,
            buffer_seconds=1,  # 12 кадров по 80 мс
            process_factory=factory,
            sleep=fake_sleep,
        )
        assert source.max_frames == 12
        await source.start()
        try:
            await asyncio.wait_for(sleep_started.wait(), timeout=2.0)
            # При переполнении старая очередь сброшена.
            assert await source.get_frame(timeout=0.05) is None
            assert delays == [1.0]
            allow_reconnect.set()
            item = await source.get_frame(timeout=2.0)
            assert item is not None
            assert item.epoch == 2
            assert item.data == second_frame
        finally:
            allow_reconnect.set()
            await source.stop()
        assert first_proc.terminated >= 1
        assert len(commands) >= 2

    asyncio.run(scenario())


def test_spawn_failure_reconnects_with_backoff() -> None:
    async def scenario() -> None:
        processes: list[FakeProcess] = [FakeProcess([frame(0x61)], block_after=True)]
        commands: list[list[str]] = []
        delays: list[float] = []

        async def factory(cmd: list[str]) -> FakeProcess:
            commands.append(cmd)
            if not commands or len(commands) == 1:
                raise FileNotFoundError("parec")
            if processes:
                return processes.pop(0)
            return FakeProcess([], block_after=True)

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)

        source = MicrophoneSpeechSource(
            SOURCE_NAME,
            reconnect_backoff_seconds=0.5,
            reconnect_max_backoff_seconds=4.0,
            process_factory=factory,
            sleep=fake_sleep,
        )
        await source.start()
        try:
            item = await source.get_frame(timeout=2.0)
            assert item is not None
            assert item.epoch == 2
            assert item.data == frame(0x61)
        finally:
            await source.stop()
        assert delays == [0.5]

    asyncio.run(scenario())


def test_stop_terminates_running_process() -> None:
    async def scenario() -> None:
        proc = FakeProcess([], block_after=True)

        async def factory(_cmd: list[str]) -> FakeProcess:
            return proc

        source = MicrophoneSpeechSource(SOURCE_NAME, process_factory=factory)
        await source.start()
        assert await source.get_frame(timeout=0.05) is None
        await source.stop()
        assert proc.terminated >= 1
        assert source._task is None  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_read_stall_without_eof_reconnects() -> None:
    async def scenario() -> None:
        commands: list[list[str]] = []
        first_proc = FakeProcess([], block_after=True)
        second_frame = frame(0x71)
        processes = [first_proc, FakeProcess([second_frame], block_after=True)]
        delays: list[float] = []
        sleep_started = asyncio.Event()
        allow_reconnect = asyncio.Event()

        async def factory(cmd: list[str]) -> FakeProcess:
            commands.append(cmd)
            if processes:
                return processes.pop(0)
            return FakeProcess([], block_after=True)

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)
            sleep_started.set()
            await allow_reconnect.wait()

        source = MicrophoneSpeechSource(
            SOURCE_NAME,
            read_timeout_seconds=0.05,
            reconnect_backoff_seconds=1.0,
            process_factory=factory,
            sleep=fake_sleep,
        )
        await source.start()
        try:
            await asyncio.wait_for(sleep_started.wait(), timeout=2.0)
            assert first_proc.terminated >= 1
            assert delays == [1.0]
            allow_reconnect.set()
            item = await source.get_frame(timeout=2.0)
            assert item is not None
            assert item.epoch == 2
            assert item.data == second_frame
        finally:
            allow_reconnect.set()
            await source.stop()
        assert len(commands) >= 2

    asyncio.run(scenario())


def test_reconnect_log_includes_parec_returncode(caplog) -> None:
    async def scenario() -> None:
        proc = FakeProcess([], block_after=False)
        proc.returncode = 1
        sleep_started = asyncio.Event()
        allow_sleep = asyncio.Event()
        delays: list[float] = []

        async def factory(_cmd: list[str]) -> FakeProcess:
            return proc

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)
            sleep_started.set()
            await allow_sleep.wait()

        source = MicrophoneSpeechSource(SOURCE_NAME, process_factory=factory, sleep=fake_sleep)
        await source.start()
        try:
            await asyncio.wait_for(sleep_started.wait(), timeout=2.0)
            assert delays == [1.0]
        finally:
            allow_sleep.set()
            await source.stop()

    with caplog.at_level("WARNING", logger="ai_house.speech_microphone"):
        asyncio.run(scenario())
    assert "returncode=1" in caplog.text


def test_backoff_grows_without_stable_window() -> None:
    async def scenario() -> None:
        now = [0.0]
        delays: list[float] = []
        commands: list[list[str]] = []
        proc_short = FakeProcess([frame(0x11)], block_after=False)
        blocking = FakeProcess([], block_after=True)

        async def factory(cmd: list[str]) -> FakeProcess:
            commands.append(cmd)
            call = len(commands)
            if call == 1:
                raise FileNotFoundError("parec")
            if call == 2:
                return proc_short
            return blocking

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)

        source = MicrophoneSpeechSource(
            SOURCE_NAME,
            reconnect_backoff_seconds=1.0,
            reconnect_max_backoff_seconds=8.0,
            stable_window_seconds=30.0,
            process_factory=factory,
            sleep=fake_sleep,
            monotonic=lambda: now[0],
        )
        await source.start()
        try:
            for _ in range(100):
                if len(delays) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert delays[:2] == [1.0, 2.0]
        finally:
            await source.stop()

    asyncio.run(scenario())


def test_backoff_resets_only_after_stable_window() -> None:
    async def scenario() -> None:
        now = [0.0]
        delays: list[float] = []
        commands: list[list[str]] = []
        allow_eof = asyncio.Event()
        proc_stable = FakeProcess([frame(0x21)], block_after=False, eof_after=allow_eof)
        blocking = FakeProcess([], block_after=True)

        async def factory(cmd: list[str]) -> FakeProcess:
            commands.append(cmd)
            call = len(commands)
            if call == 1:
                raise FileNotFoundError("parec")
            if call == 2:
                return proc_stable
            return blocking

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)

        source = MicrophoneSpeechSource(
            SOURCE_NAME,
            reconnect_backoff_seconds=1.0,
            reconnect_max_backoff_seconds=8.0,
            stable_window_seconds=30.0,
            process_factory=factory,
            sleep=fake_sleep,
            monotonic=lambda: now[0],
        )
        await source.start()
        try:
            item = await source.get_frame(timeout=2.0)
            assert item is not None
            assert item.data == frame(0x21)
            now[0] = 31.0
            allow_eof.set()
            for _ in range(100):
                if len(delays) >= 2:
                    break
                await asyncio.sleep(0.01)
            # После стабильного окна (≥30 с) backoff сброшен: задержка initial, не 2*initial.
            assert delays[:2] == [1.0, 1.0]
        finally:
            allow_eof.set()
            await source.stop()

    asyncio.run(scenario())
