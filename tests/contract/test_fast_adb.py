"""Contract tests for the optional `FastAdbSession` (no adb, no hardware).

The shell is a real `/bin/sh` speaking the session's framing protocol; stub
executables on `PATH` stand in for the device-side tools. Binary `screencap`
output is served from a fixture, so the header parse and BGRA conversion are
exercised byte-for-byte.
"""

from __future__ import annotations

import asyncio
import stat
import struct
import sys
import time
from concurrent.futures import CancelledError as FuturesCancelledError
from pathlib import Path
from typing import Any

import pytest

from emuctl._proc import InteractiveProcess, ProcessResult
from emuctl._sync import FastAdbSessionSync
from emuctl.errors import ControllerClosedError, DeviceStateError, InvalidArgumentError
from emuctl.fast import (
    FastAdbSession,
    FastCapability,
    Frame,
    FrameFormat,
    TouchAxis,
    TouchDevice,
    build_swipe_events,
    build_tap_events,
    parse_getevent,
    parse_raw_probe,
    rgba_to_bgra,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fixtures")

SERIAL = "127.0.0.1:5582"
WIDTH = 4
HEIGHT = 3
PIXEL = bytes((10, 20, 30, 255))


def _raw_frame() -> bytes:
    header = struct.pack("<iiii", WIDTH, HEIGHT, 1, 1)
    return header + PIXEL * (WIDTH * HEIGHT)


def _png_stub() -> bytes:
    ihdr = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


GETEVENT_POWER_ONLY = """\
add device 1: /dev/input/event0
  name:     "Power Button"
  events:
    KEY (0001): 0074
  input props:
    <none>
"""

GETEVENT_MULTITOUCH = """\
add device 1: /dev/input/event0
  name:     "Power Button"
  events:
    KEY (0001): 0074
  input props:
    <none>
add device 2: /dev/input/event3
  name:     "virtio_input_multi_touch_1"
  events:
    KEY (0001): 014a
    ABS (0003): 002f  : value 0, min 0, max 9, fuzz 0, flat 0, resolution 0
                0030  : value 0, min 0, max 255, fuzz 0, flat 0, resolution 0
                0035  : value 0, min 0, max 419, fuzz 0, flat 0, resolution 0
                0036  : value 0, min 0, max 633, fuzz 0, flat 0, resolution 0
                0039  : value 0, min 0, max 65535, fuzz 0, flat 0, resolution 0
                003a  : value 0, min 0, max 255, fuzz 0, flat 0, resolution 0
  input props:
    INPUT_PROP_DIRECT
"""


GETEVENT_UNRELEASABLE = """\
add device 2: /dev/input/event4
  name:     "touch-no-release"
  events:
    ABS (0003): 0035  : value 0, min 0, max 419, fuzz 0, flat 0, resolution 0
                0036  : value 0, min 0, max 633, fuzz 0, flat 0, resolution 0
  input props:
    <none>
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture()
def device_bin(tmp_path: Path) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    raw = tmp_path / "raw.bin"
    raw.write_bytes(_raw_frame())
    input_log = tmp_path / "input.log"
    getevent = tmp_path / "getevent.txt"
    getevent.write_text(GETEVENT_POWER_ONLY)
    _write_executable(
        bin_dir / "getprop",
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  ro.build.version.sdk) echo 34 ;;\n"
        "  ro.product.cpu.abi) echo x86_64 ;;\n"
        "  *) echo unknown ;;\n"
        "esac\n",
    )
    _write_executable(bin_dir / "wm", f'#!/bin/sh\necho "Physical size: {WIDTH}x{HEIGHT}"\n')
    _write_executable(bin_dir / "getevent", f'#!/bin/sh\ncat "{getevent}"\n')
    _write_executable(bin_dir / "screencap", f'#!/bin/sh\ncat "{raw}"\n')
    _write_executable(bin_dir / "input", f'#!/bin/sh\necho "$@" >> "{input_log}"\n')
    _write_executable(bin_dir / "uname", "#!/bin/sh\necho x86_64\n")
    return bin_dir, raw, input_log


class _ShellExecutor:
    """Duck-typed ProcessExecutor: a real POSIX shell behind the adb argv."""

    def __init__(self, bin_dir: Path, png: bytes) -> None:
        self.env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
        self.png = png
        self.spawns: list[list[str]] = []
        self.runs: list[list[str]] = []
        self._procs: list[InteractiveProcess] = []

    async def spawn_interactive(self, argv: list[str], *, operation: str) -> InteractiveProcess:
        self.spawns.append(list(argv))
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env,
        )
        handle = InteractiveProcess(proc, argv=argv, operation=operation)
        self._procs.append(handle)
        return handle

    async def run(self, argv: list[str], *, operation: str, timeout: float | None) -> ProcessResult:
        self.runs.append(list(argv))
        assert argv[-2:] == ["screencap", "-p"]
        return ProcessResult(stdout=self.png, stderr=b"", returncode=0)

    async def close(self) -> None:
        for handle in list(self._procs):
            await handle.close()


def _open(executor: _ShellExecutor, **kwargs: object) -> FastAdbSession:
    session = FastAdbSession(SERIAL, _executor=executor, **kwargs)  # ty: ignore[invalid-argument-type]
    asyncio.run(session.open())
    return session


# ── pure helpers ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "sdk", "header_size", "colorspace"),
    [
        ("419 633 1 1", 34, 16, 1),
        ("419 633 1", 29, 12, None),
        ("419 633 1 0", 29, 12, 0),
        ("419 633 1", 34, 16, None),
    ],
)
def test_parse_raw_probe_header_sizes(text: str, sdk: int, header_size: int, colorspace: int | None) -> None:
    probe = parse_raw_probe(text, sdk=sdk)
    assert probe.width == 419
    assert probe.height == 633
    assert probe.pixel_format == 1
    assert probe.header_size == header_size
    assert probe.colorspace == colorspace


@pytest.mark.parametrize("text", ["", "1 2", "0 633 1", "419 0 1", "99999 633 1"])
def test_parse_raw_probe_rejects_implausible_headers(text: str) -> None:
    with pytest.raises(InvalidArgumentError):
        parse_raw_probe(text, sdk=34)


def test_parse_raw_probe_rejects_unknown_pixel_format_when_asked_for_bpp() -> None:
    probe = parse_raw_probe("419 633 4", sdk=34)
    with pytest.raises(InvalidArgumentError):
        _ = probe.bytes_per_pixel


def test_rgba_to_bgra_swaps_red_and_blue() -> None:
    assert rgba_to_bgra(bytes((10, 20, 30, 255, 1, 2, 3, 4))) == bytes((30, 20, 10, 255, 3, 2, 1, 4))
    with pytest.raises(InvalidArgumentError):
        rgba_to_bgra(b"\x00\x01\x02")


def test_frame_validates_packed_size() -> None:
    frame = Frame(data=b"\x00" * (WIDTH * HEIGHT * 4), width=WIDTH, height=HEIGHT, format=FrameFormat.BGRA)
    assert frame.channels == 4
    with pytest.raises(InvalidArgumentError):
        Frame(data=b"\x00", width=WIDTH, height=HEIGHT, format=FrameFormat.BGRA)
    assert Frame(data=b"png", width=1, height=1, format=FrameFormat.PNG).channels == 0


def test_parse_getevent_prefers_multitouch_and_reads_axes() -> None:
    devices = parse_getevent(GETEVENT_MULTITOUCH)
    assert [device.path for device in devices] == ["/dev/input/event3"]
    device = devices[0]
    assert device.multitouch
    assert device.name == "virtio_input_multi_touch_1"
    assert device.axes[0x35] == TouchAxis(0, 419)
    assert device.axes[0x36] == TouchAxis(0, 633)
    assert 0x14A in device.keys


def test_parse_getevent_ignores_non_touch_devices() -> None:
    assert parse_getevent(GETEVENT_POWER_ONLY) == ()


def _decode(data: bytes, bits: int = 64) -> list[tuple[int, int, int]]:
    struct_format = struct.Struct("<qqHHi" if bits == 64 else "<llHHi")
    size = struct_format.size
    return [struct_format.unpack(data[index : index + size])[2:] for index in range(0, len(data), size)]


def test_build_tap_events_uses_slot_tracking_pressure_and_release() -> None:
    device = parse_getevent(GETEVENT_MULTITOUCH)[0]
    down, up = build_tap_events(
        device, x=419 - 1, y=633 - 1, screen_width=419, screen_height=633, tracking_id=7
    )
    events = _decode(down)
    assert (3, 0x2F, 0) in events  # ABS_MT_SLOT
    assert (3, 0x39, 7) in events  # ABS_MT_TRACKING_ID
    assert (3, 0x35, 418) in events
    assert (3, 0x36, 632) in events
    assert (3, 0x3A, 127) in events  # pressure midpoint
    assert (1, 0x14A, 1) in events  # BTN_TOUCH down
    assert events[-1] == (0, 0, 0)  # SYN_REPORT
    release = _decode(up)
    assert (3, 0x39, -1) in release
    assert (1, 0x14A, 0) in release
    assert release[-1] == (0, 0, 0)


def test_build_events_support_32_bit_structs() -> None:
    device = parse_getevent(GETEVENT_MULTITOUCH)[0]
    down, _ = build_tap_events(device, x=10, y=10, screen_width=419, screen_height=633, bits=32)
    assert len(down) % 16 == 0


def test_build_swipe_events_interpolates_and_releases() -> None:
    device = parse_getevent(GETEVENT_MULTITOUCH)[0]
    down, moves, up = build_swipe_events(
        device, x1=0, y1=0, x2=400, y2=600, screen_width=419, screen_height=633, steps=4
    )
    xs = [_decode(move)[1][2] for move in moves]
    assert xs == sorted(xs)
    assert xs[-1] == 400
    assert (3, 0x39, -1) in _decode(up)


# ── session negotiation / fallback ──────────────────────────────────────────


async def _with_session(executor: _ShellExecutor, body, **kwargs: Any):
    session = FastAdbSession(SERIAL, _executor=executor, **kwargs)  # ty: ignore[invalid-argument-type]
    await session.open()
    try:
        return await body(session)
    finally:
        await session.close()


def test_open_negotiates_raw_screenshot(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> Frame:
        assert session.capabilities == frozenset({FastCapability.RAW_SCREENSHOT})
        assert session.screen_size == (WIDTH, HEIGHT)
        assert session.sdk == 34
        return await session.screenshot()

    frame = asyncio.run(_with_session(executor, body))
    assert frame.format is FrameFormat.BGRA
    # R,G,B,A -> B,G,R,A
    assert frame.data[:4] == bytes((30, 20, 10, 255))
    assert len(frame.data) == WIDTH * HEIGHT * 4
    assert executor.spawns and executor.spawns[0][-2:] == ["shell", "-T"]


def test_open_without_raw_prefers_png(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> Frame:
        assert session.capabilities == frozenset()
        return await session.screenshot()

    frame = asyncio.run(_with_session(executor, body, prefer_raw_screenshot=False))
    assert frame.format is FrameFormat.PNG
    assert frame.width == WIDTH and frame.height == HEIGHT
    assert executor.runs and executor.runs[0][-3:] == ["exec-out", "screencap", "-p"]


def test_raw_failure_falls_back_to_png_and_drops_capability(
    device_bin: tuple[Path, Path, Path],
) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> tuple[Frame, frozenset[FastCapability]]:
        async def broken(deadline: float | None, start: float) -> Frame:
            raise ValueError("simulated raw corruption")

        session._capture_raw = broken  # ty: ignore[invalid-assignment]
        frame = await session.screenshot()
        return frame, session.capabilities

    frame, capabilities = asyncio.run(_with_session(executor, body))
    assert frame.format is FrameFormat.PNG
    assert FastCapability.RAW_SCREENSHOT not in capabilities


def test_raw_header_timeout_falls_back_and_keeps_capability(
    device_bin: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> tuple[Frame, frozenset[FastCapability]]:
        _write_executable(
            device_bin[0] / "screencap",
            f'#!/bin/sh\nsleep 0.4\ncat "{device_bin[1]}"\n',
        )
        monkeypatch.setattr("emuctl.fast._RAW_HEADER_TIMEOUT_S", 0.05)
        frame = await session.screenshot()
        return frame, session.capabilities

    frame, capabilities = asyncio.run(_with_session(executor, body))
    assert frame.format is FrameFormat.PNG
    assert FastCapability.RAW_SCREENSHOT in capabilities


def test_misdetected_raw_header_falls_back_to_png(device_bin: tuple[Path, Path, Path]) -> None:
    # A device that reports API 29 but emits the newer 16-byte header: the
    # negotiated 12-byte read must be rejected by the exact tail check, not
    # returned as a shifted frame.
    (device_bin[0] / "getprop").write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  ro.build.version.sdk) echo 29 ;;\n"
        "  ro.product.cpu.abi) echo x86_64 ;;\n"
        "  *) echo unknown ;;\n"
        "esac\n"
    )
    device_bin[1].write_bytes(_raw_frame())
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> tuple[Frame, frozenset[FastCapability]]:
        assert session._raw_header_size == 12
        frame = await session.screenshot()
        return frame, session.capabilities

    frame, capabilities = asyncio.run(_with_session(executor, body))
    assert frame.format is FrameFormat.PNG
    assert FastCapability.RAW_SCREENSHOT not in capabilities


def test_tap_falls_back_to_input_when_no_touch_device(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> None:
        await session.tap(11, 22)

    asyncio.run(_with_session(executor, body))
    assert device_bin[2].read_text().split() == ["tap", "11", "22"]


class _FakeWriter:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.closed = False
        self.alive = True
        self.pid = 1

    async def write(self, data: bytes, *, timeout: float | None = None, operation: str = "write") -> None:
        self.writes.append(data)

    async def close(self) -> None:
        self.closed = True
        self.alive = False


def test_tap_uses_direct_touch_when_negotiated(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> _FakeWriter:
        writer = _FakeWriter()
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)
        await session.tap(10, 20)
        return writer

    writer = asyncio.run(_with_session(executor, body))
    assert len(writer.writes) == 2
    down, up = _decode(writer.writes[0]), _decode(writer.writes[1])
    assert down[-1] == (0, 0, 0)
    assert (3, 0x39, -1) in up
    assert not device_bin[2].exists() or "tap" not in device_bin[2].read_text()


def test_reconnect_repairs_a_dead_shell(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> tuple[Frame, int]:
        shell = session._shell
        assert shell is not None
        await shell.write(b"exit\n", timeout=1)
        await asyncio.sleep(0.2)
        frame = await session.screenshot()
        return frame, len(executor.spawns)

    frame, spawns = asyncio.run(_with_session(executor, body))
    assert frame.format is FrameFormat.BGRA
    assert spawns == 2


def test_sync_facade_round_trip(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())
    facade = FastAdbSessionSync(SERIAL, _executor=executor)
    facade.open()
    assert FastCapability.RAW_SCREENSHOT in facade.capabilities
    assert facade.screen_size == (WIDTH, HEIGHT)
    frame = facade.screenshot()
    assert frame.format is FrameFormat.BGRA
    facade.tap(1, 2)
    facade.close()
    facade.close()
    with pytest.raises(ControllerClosedError):
        facade.screenshot()


def test_use_before_open_is_rejected(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())
    session = FastAdbSession(SERIAL, _executor=executor)  # ty: ignore[invalid-argument-type]
    with pytest.raises(InvalidArgumentError):
        asyncio.run(session.screenshot())
    asyncio.run(session.close())


def test_constructor_rejects_bad_inputs() -> None:
    with pytest.raises(InvalidArgumentError):
        FastAdbSession("bad serial")
    with pytest.raises(InvalidArgumentError):
        FastAdbSession(SERIAL, adb_server_port=0)
    with pytest.raises(InvalidArgumentError):
        FastAdbSession(SERIAL, touch_device="/dev/input/mouse0")
    with pytest.raises(InvalidArgumentError):
        FastAdbSession(SERIAL, hold_ms=5000)


def test_direct_session_honours_adb_server_port_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADB_SERVER_PORT", "5041")

    assert FastAdbSession(SERIAL).adb_prefix == ("adb", "-P", "5041")
    # An explicit overlay wins over the process environment, and an explicit
    # constructor argument wins over both.
    assert FastAdbSession(SERIAL, env={"ADB_SERVER_PORT": "5555"}).adb_prefix == ("adb", "-P", "5555")
    assert FastAdbSession(SERIAL, adb_server_port=1234, env={"ADB_SERVER_PORT": "5555"}).adb_prefix == (
        "adb",
        "-P",
        "1234",
    )


def test_direct_session_rejects_an_invalid_adb_server_port_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADB_SERVER_PORT", "not-a-port")
    with pytest.raises(InvalidArgumentError):
        FastAdbSession(SERIAL)


def test_probe_touch_negotiates_a_writer(device_bin: tuple[Path, Path, Path]) -> None:
    (device_bin[0].parent / "getevent.txt").write_text(GETEVENT_MULTITOUCH)
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def scenario() -> tuple[FastAdbSession, _FakeWriter]:
        writer = _FakeWriter()
        session = FastAdbSession(SERIAL, _executor=executor)  # ty: ignore[invalid-argument-type]

        async def writer_command(path: str, deadline: float | None, start: float) -> str:
            assert path == "/dev/input/event3"
            return f"exec cat > {path}"

        async def spawn_writer(command: str, deadline: float | None, start: float) -> Any:
            assert command == "exec cat > /dev/input/event3"
            return writer

        session._touch_writer_command = writer_command  # ty: ignore[invalid-assignment]
        session._spawn_touch_writer = spawn_writer  # ty: ignore[invalid-assignment]
        await session.open()
        return session, writer

    session, writer = asyncio.run(scenario())
    assert FastCapability.DIRECT_TOUCH in session.capabilities
    assert session.touch_device is not None
    assert session._touch_writer is writer
    asyncio.run(session.close())


def test_probe_touch_rejects_unreleasable_devices(device_bin: tuple[Path, Path, Path]) -> None:
    (device_bin[0].parent / "getevent.txt").write_text(GETEVENT_UNRELEASABLE)
    executor = _ShellExecutor(device_bin[0], _png_stub())
    command_called = False

    async def scenario() -> frozenset[FastCapability]:
        nonlocal command_called
        session = FastAdbSession(SERIAL, _executor=executor)  # ty: ignore[invalid-argument-type]

        async def writer_command(path: str, deadline: float | None, start: float) -> str:
            nonlocal command_called
            command_called = True
            return f"exec cat > {path}"

        async def spawn_writer(command: str, deadline: float | None, start: float) -> _FakeWriter:
            return _FakeWriter()

        session._touch_writer_command = writer_command  # ty: ignore[invalid-assignment]
        session._spawn_touch_writer = spawn_writer  # ty: ignore[invalid-assignment]
        await session.open()
        try:
            return session.capabilities
        finally:
            await session.close()

    capabilities = asyncio.run(scenario())
    assert FastCapability.DIRECT_TOUCH not in capabilities
    assert command_called is False


class _FailOnReleaseWriter(_FakeWriter):
    """Down succeeds, the release write dies (the classic stuck-finger path)."""

    def __init__(self, on_fail: Any = None) -> None:
        super().__init__()
        self.writes_attempted = 0
        self._on_fail = on_fail

    async def write(self, data: bytes, *, timeout: float | None = None, operation: str = "write") -> None:
        self.writes_attempted += 1
        if self.writes_attempted == 2:
            self.alive = False
            if self._on_fail is not None:
                await self._on_fail()
            raise BrokenPipeError("writer died before the release")
        self.writes.append(data)


def test_failed_direct_release_does_not_tap_twice(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> _FailOnReleaseWriter:
        writer = _FailOnReleaseWriter()
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)
        await session.tap(10, 20)
        return writer

    writer = asyncio.run(_with_session(executor, body))
    assert writer.writes_attempted == 2
    # The release went through `input motionevent UP`, and the fallback tap was
    # deliberately skipped because the down already reached the device.
    assert device_bin[2].read_text().split() == ["motionevent", "UP", "0", "0"]


class _InterruptOnReleaseWriter(_FakeWriter):
    """Down succeeds, then the release raises KeyboardInterrupt mid-gesture."""

    async def write(self, data: bytes, *, timeout: float | None = None, operation: str = "write") -> None:
        if len(self.writes) == 1:
            self.alive = False
            raise KeyboardInterrupt
        self.writes.append(data)


def _write_input_stub(device_bin: tuple[Path, Path, Path], body: str) -> None:
    _write_executable(device_bin[0] / "input", f'#!/bin/sh\necho "$@" >> "{device_bin[2]}"\n{body}')


def test_failed_direct_tap_release_raises_when_the_fallback_exits_nonzero(
    device_bin: tuple[Path, Path, Path],
) -> None:
    # Android <= 9 / any device without `input motionevent` rejects the release
    # command. A nonzero rc must never be reported as a successful tap.
    _write_input_stub(device_bin, "exit 1\n")
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> tuple[_FailOnReleaseWriter, bool]:
        writer = _FailOnReleaseWriter()
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)

        with pytest.raises(DeviceStateError) as excinfo:
            await session.tap(10, 20)
        assert excinfo.value.state == "disconnected"
        assert excinfo.value.serial == SERIAL
        cleaned = session._touch_writer is None and FastCapability.DIRECT_TOUCH not in session._caps
        return writer, cleaned

    writer, cleaned = asyncio.run(_with_session(executor, body))
    assert writer.closed
    assert cleaned
    assert device_bin[2].read_text().split() == ["motionevent", "UP", "0", "0"]


def test_failed_direct_swipe_release_raises_when_the_fallback_exits_nonzero(
    device_bin: tuple[Path, Path, Path],
) -> None:
    _write_input_stub(device_bin, "exit 1\n")
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> _FailOnReleaseWriter:
        writer = _FailOnReleaseWriter()
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)

        with pytest.raises(DeviceStateError):
            await session.swipe(10, 20, 30, 40, duration_ms=120)
        assert session._touch_writer is None
        assert FastCapability.DIRECT_TOUCH not in session._caps
        return writer

    writer = asyncio.run(_with_session(executor, body))
    assert writer.closed
    # The failed swipe must not fall through to a second `input swipe`.
    assert device_bin[2].read_text().split() == ["motionevent", "UP", "0", "0"]


def test_release_after_shell_death_never_respawns_a_shell_or_writer(
    device_bin: tuple[Path, Path, Path],
) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> tuple[_FailOnReleaseWriter, int]:
        shell = session._shell
        assert shell is not None

        async def kill_shell() -> None:
            await shell.write(b"exit\n", timeout=1)
            await asyncio.sleep(0.2)
            assert not shell.alive

        writer = _FailOnReleaseWriter(kill_shell)
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)

        before = len(executor.spawns)
        with pytest.raises(DeviceStateError):
            await session.tap(10, 20)
        assert session._touch_writer is None
        assert FastCapability.DIRECT_TOUCH not in session._caps
        return writer, len(executor.spawns) - before

    writer, spawned = asyncio.run(_with_session(executor, body))
    assert spawned == 0
    assert writer.closed


def test_release_after_failure_is_bounded_by_its_cap(
    device_bin: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_input_stub(device_bin, "sleep 0.5\n")
    monkeypatch.setattr("emuctl.fast._RELEASE_CAP_S", 0.1)
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> float:
        writer = _FailOnReleaseWriter()
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)

        started = time.monotonic()
        with pytest.raises(DeviceStateError):
            await session.tap(10, 20)
        return time.monotonic() - started

    elapsed = asyncio.run(_with_session(executor, body))
    # The old release path hardcoded 2.0 s after an unbounded shell reopen.
    assert elapsed < 1.0


class _CancelOnReleaseWriter(_FakeWriter):
    """Down succeeds, then the release write raises CancelledError."""

    async def write(self, data: bytes, *, timeout: float | None = None, operation: str = "write") -> None:
        if len(self.writes) == 1:
            self.alive = False
            raise asyncio.CancelledError
        self.writes.append(data)


def test_cancelled_direct_tap_releases_and_drops_the_writer(
    device_bin: tuple[Path, Path, Path],
) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> _CancelOnReleaseWriter:
        writer = _CancelOnReleaseWriter()
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)
        with pytest.raises(asyncio.CancelledError):
            await session.tap(10, 20)
        assert session._touch_writer is None
        assert FastCapability.DIRECT_TOUCH not in session._caps
        return writer

    writer = asyncio.run(_with_session(executor, body))
    assert writer.closed
    assert device_bin[2].read_text().split() == ["motionevent", "UP", "0", "0"]


def test_sync_facade_cancelled_tap_drops_the_writer(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())
    facade = FastAdbSessionSync(SERIAL, _executor=executor)
    facade.open()
    try:
        writer = _CancelOnReleaseWriter()
        facade.aio._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        facade.aio._touch_writer = writer  # ty: ignore[invalid-assignment]
        facade.aio._caps.add(FastCapability.DIRECT_TOUCH)

        with pytest.raises(FuturesCancelledError):
            facade.tap(10, 20)

        assert writer.closed
        assert facade.aio._touch_writer is None
        assert FastCapability.DIRECT_TOUCH not in facade.capabilities
    finally:
        facade.close()


def test_direct_tap_does_not_swallow_keyboard_interrupt(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> None:
        writer = _InterruptOnReleaseWriter()
        session._touch = parse_getevent(GETEVENT_MULTITOUCH)[0]
        session._touch_writer = writer  # ty: ignore[invalid-assignment]
        session._caps.add(FastCapability.DIRECT_TOUCH)
        with pytest.raises(KeyboardInterrupt):
            await session.tap(10, 20)

    asyncio.run(_with_session(executor, body))
    # The finger is still lifted on the way out, and no second tap is injected.
    assert device_bin[2].read_text().split() == ["motionevent", "UP", "0", "0"]


def test_event_struct_size_follows_the_kernel_machine(device_bin: tuple[Path, Path, Path]) -> None:
    (device_bin[0] / "uname").write_text("#!/bin/sh\necho i686\n")
    executor = _ShellExecutor(device_bin[0], _png_stub())
    session = _open(executor)
    assert session._bits == 32
    asyncio.run(session.close())


def test_swipe_falls_back_to_input_swipe(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def body(session: FastAdbSession) -> None:
        await session.swipe(1, 2, 3, 4, duration_ms=120)

    asyncio.run(_with_session(executor, body))
    assert device_bin[2].read_text().split() == ["swipe", "1", "2", "3", "4", "120"]


def test_close_is_idempotent(device_bin: tuple[Path, Path, Path]) -> None:
    executor = _ShellExecutor(device_bin[0], _png_stub())

    async def scenario() -> None:
        session = FastAdbSession(SERIAL, _executor=executor)  # ty: ignore[invalid-argument-type]
        await session.open()
        await session.close()
        await session.close()
        with pytest.raises(ControllerClosedError):
            await session.open()

    asyncio.run(scenario())


def test_getevent_fixture_multitouch_device_parses_into_touch_device() -> None:
    # Guard against the fixture drifting away from `getevent -p` output.
    device = parse_getevent(GETEVENT_MULTITOUCH)[0]
    assert isinstance(device, TouchDevice)
    assert device.path == "/dev/input/event3"
    assert device.multitouch and not device.single_touch
    assert (device.axes[0x35].minimum, device.axes[0x35].maximum) == (0, 419)
    assert (device.axes[0x36].minimum, device.axes[0x36].maximum) == (0, 633)
    assert 0x14A in device.keys
