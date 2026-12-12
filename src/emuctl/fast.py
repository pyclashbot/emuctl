"""Optional fast ADB session: one persistent shell, raw frames, direct touch.

`FastAdbSession` is an opt-in companion to the `AdbController` port. It owns one
long-lived `adb shell` per device, captures raw framebuffer bytes (no PNG encode),
and can inject touch through the guest's `/dev/input/eventN` when the shell is
allowed to write it. Nothing here replaces the port's `screenshot()`/`click()`
surface; consumers choose the session when they need lower latency and keep the
port as the portable fallback.

Capabilities are negotiated at `open()` and never assumed:

* `RAW_SCREENSHOT` — `screencap` raw output parsed (12- or 16-byte header),
  converted to BGR(A). Falls back to `exec-out screencap -p` per capture.
* `DIRECT_TOUCH` — a multitouch event device was discovered with `getevent -p`
  and the shell (or `su`) can write it. Falls back to `input tap`/`input swipe`.

The session holds no global state and never issues server-wide verbs such as
`kill-server`. On Windows, a loopback MEmu serial resolves MEmu's bundled adb
*client*; the adb *server* port always comes from the caller (`adb_server_port=`
or `ADB_SERVER_PORT`) and is never derived from a device serial. BlueStacks'
private server port is supplied explicitly the same way. Explicit
`adb_path=`/`adb_server_port=` values always win.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import os
import re
import struct
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from emuctl._adb import _server_host_args
from emuctl._proc import InteractiveProcess, ProcessExecutor
from emuctl._serials import validate_serial
from emuctl._vendor_adb import resolve_vendor_adb
from emuctl.errors import (
    ControllerClosedError,
    DeviceStateError,
    ExecutableNotFoundError,
    InvalidArgumentError,
    OperationTimeoutError,
    VendorCommandError,
)
from emuctl.log import sanitize
from emuctl.png import png_dimensions
from emuctl.timing import (
    DEFAULT,
    INTERACTION_TIMEOUT,
    QUERY_TIMEOUT,
    SNAPSHOT_TIMEOUT,
    TimeoutParam,
    resolve_timeout,
)

if TYPE_CHECKING:
    from emuctl._sync import FastAdbSessionSync

__all__ = [
    "FastAdbSession",
    "FastCapability",
    "Frame",
    "FrameFormat",
    "build_swipe_events",
    "build_tap_events",
    "open_session_sync",
    "parse_getevent",
    "parse_raw_probe",
    "rgba_to_bgra",
]

logger = logging.getLogger(__name__)

_NONCE: Final[str] = "emuctl"
_MAX_DIMENSION: Final[int] = 16384
_MAX_FRAME_BYTES: Final[int] = 256 * 1024 * 1024
_DEFAULT_HOLD_MS: Final[int] = 30
_RELEASE_CAP_S: Final[float] = 2.0
_RAW_PROBE_TIMEOUT_S: Final[float] = 5.0
_RAW_HEADER_TIMEOUT_S: Final[float] = 3.0
_TOUCH_DEVICE_RE: Final[re.Pattern[str]] = re.compile(r"/dev/input/event\d+")
_WM_SIZE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?P<label>Physical|Override) size:\s*(?P<w>\d+)x(?P<h>\d+)\s*$",
    re.IGNORECASE,
)
_DEVICE_RE: Final[re.Pattern[str]] = re.compile(r"^add device \d+: (?P<path>/dev/input/event\d+)\s*$")
_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^\s*name:\s*\"(?P<name>.*)\"\s*$")
_ABS_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:ABS \(0003\):\s*)?(?P<code>[0-9a-f]{4})(?:\s+[0-9a-f]{4})?\s*:\s*"
    r"value -?\d+, min (?P<min>-?\d+), max (?P<max>-?\d+)",
    re.IGNORECASE,
)
_KEY_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*KEY \(0001\):\s*(?P<codes>[0-9a-f ]+)$", re.IGNORECASE)

# Linux input-event codes used by the protocol-B touch sequence.
_EV_SYN: Final[int] = 0x00
_EV_KEY: Final[int] = 0x01
_EV_ABS: Final[int] = 0x03
_SYN_REPORT: Final[int] = 0x00
_ABS_X: Final[int] = 0x00
_ABS_Y: Final[int] = 0x01
_ABS_PRESSURE: Final[int] = 0x18
_ABS_MT_SLOT: Final[int] = 0x2F
_ABS_MT_TOUCH_MAJOR: Final[int] = 0x30
_ABS_MT_POSITION_X: Final[int] = 0x35
_ABS_MT_POSITION_Y: Final[int] = 0x36
_ABS_MT_TRACKING_ID: Final[int] = 0x39
_ABS_MT_PRESSURE: Final[int] = 0x3A
_BTN_TOUCH: Final[int] = 0x14A

# screencap PixelFormat values that we can convert without a decoder.
_RAW_FORMATS: Final[dict[int, tuple[str, int, bool]]] = {
    1: ("RGBA_8888", 4, True),  # RGBA in memory order: R, G, B, A
    2: ("RGBX_8888", 4, True),  # RGBX in memory order: R, G, B, X
    3: ("RGB_888", 3, True),  # R, G, B
    5: ("BGRA_8888", 4, False),  # B, G, R, A
}


class FastCapability(enum.StrEnum):
    """Additive-only; values are pinned and never renamed."""

    RAW_SCREENSHOT = "raw_screenshot"
    DIRECT_TOUCH = "direct_touch"


class FrameFormat(enum.StrEnum):
    BGRA = "bgra"  # 4 bytes per pixel, B, G, R, A
    BGR = "bgr"  # 3 bytes per pixel, B, G, R
    PNG = "png"  # encoded fallback; decode with the consumer's image stack


@dataclass(frozen=True, slots=True)
class Frame:
    """One captured frame; `data` is tightly packed in `format` channel order."""

    data: bytes
    width: int
    height: int
    format: FrameFormat

    @property
    def channels(self) -> int:
        if self.format is FrameFormat.BGRA:
            return 4
        if self.format is FrameFormat.BGR:
            return 3
        return 0

    def __post_init__(self) -> None:
        if self.width < 1 or self.height < 1:
            raise InvalidArgumentError(parameter="width", constraint="must be >= 1")
        if self.format is FrameFormat.PNG:
            return
        expected = self.width * self.height * self.channels
        if len(self.data) != expected:
            raise InvalidArgumentError(
                parameter="data",
                constraint=(
                    f"len(data) must be {expected} bytes for {self.width}x{self.height} "
                    f"{self.format.value}, got {len(self.data)}"
                ),
            )


@dataclass(frozen=True, slots=True)
class RawProbe:
    width: int
    height: int
    pixel_format: int
    colorspace: int | None
    header_size: int

    @property
    def bytes_per_pixel(self) -> int:
        entry = _RAW_FORMATS.get(self.pixel_format)
        if entry is None:
            raise InvalidArgumentError(
                parameter="pixel_format",
                constraint=f"unsupported screencap PixelFormat {self.pixel_format}",
            )
        return entry[1]


@dataclass(frozen=True, slots=True)
class TouchAxis:
    minimum: int
    maximum: int


@dataclass(frozen=True, slots=True)
class TouchDevice:
    path: str
    name: str
    axes: Mapping[int, TouchAxis]
    keys: frozenset[int]

    @property
    def multitouch(self) -> bool:
        return _ABS_MT_POSITION_X in self.axes and _ABS_MT_POSITION_Y in self.axes

    @property
    def single_touch(self) -> bool:
        return _ABS_X in self.axes and _ABS_Y in self.axes


def _parse_int_list(text: str) -> list[int]:
    values: list[int] = []
    for token in text.split():
        try:
            values.append(int(token))
        except ValueError:
            return []
    return values


def parse_raw_probe(text: str, *, sdk: int | None = None) -> RawProbe:
    """Parse `screencap | od -An -tu4 -N 16` output into a header description.

    Android 11 (API 30) appended a colorspace word, making the header 16 bytes;
    older releases use 12. The fourth word is small for a colorspace and huge for
    a pixel's alpha byte, so it disambiguates a mislabelled SDK.
    """
    values = _parse_int_list(text)
    if len(values) < 3:
        raise InvalidArgumentError(parameter="probe", constraint="expected at least 3 little-endian ints")
    width, height, pixel_format = values[0], values[1], values[2]
    if not (1 <= width <= _MAX_DIMENSION and 1 <= height <= _MAX_DIMENSION):
        raise InvalidArgumentError(parameter="probe", constraint="screencap header has implausible dimensions")
    if width * height * 4 > _MAX_FRAME_BYTES:
        raise InvalidArgumentError(parameter="probe", constraint="screencap frame exceeds the byte ceiling")
    colorspace: int | None = None
    header_size = 12
    if sdk is not None:
        header_size = 16 if sdk >= 30 else 12
    elif len(values) >= 4 and 0 <= values[3] <= 8:
        colorspace = values[3]
        header_size = 16
    if len(values) >= 4 and 0 <= values[3] <= 8:
        colorspace = values[3]
    return RawProbe(
        width=width,
        height=height,
        pixel_format=pixel_format,
        colorspace=colorspace,
        header_size=header_size,
    )


def rgba_to_bgra(data: bytes) -> bytes:
    """Swap the R and B channels of packed 4-byte pixels (R,G,B,A -> B,G,R,A)."""
    if len(data) % 4 != 0:
        raise InvalidArgumentError(parameter="data", constraint="must be a multiple of 4 bytes")
    output = bytearray(data)
    output[0::4], output[2::4] = data[2::4], data[0::4]
    return bytes(output)


def _convert_raw(payload: bytes, probe: RawProbe) -> bytes:
    entry = _RAW_FORMATS.get(probe.pixel_format)
    if entry is None:
        raise ValueError(f"unsupported screencap PixelFormat {probe.pixel_format}")
    _, bpp, swap_red_blue = entry
    expected = probe.width * probe.height * bpp
    if len(payload) != expected:
        raise ValueError(f"expected {expected} pixel bytes, got {len(payload)}")
    if bpp == 4 and swap_red_blue:
        return rgba_to_bgra(payload)
    if bpp == 3 and swap_red_blue:
        output = bytearray(payload)
        output[0::3], output[2::3] = payload[2::3], payload[0::3]
        return bytes(output)
    return payload


def parse_getevent(text: str) -> tuple[TouchDevice, ...]:
    """Parse `getevent -p` into touch-capable devices, most specific first."""
    devices: list[TouchDevice] = []
    path: str | None = None
    name = ""
    axes: dict[int, TouchAxis] = {}
    keys: set[int] = set()

    def flush() -> None:
        nonlocal path, name, axes, keys
        if path is not None and (axes.get(_ABS_MT_POSITION_X) or axes.get(_ABS_X)):
            devices.append(TouchDevice(path=path, name=name, axes=dict(axes), keys=frozenset(keys)))
        path, name, axes, keys = None, "", {}, set()

    for line in text.splitlines():
        device_match = _DEVICE_RE.match(line)
        if device_match:
            flush()
            path = device_match.group("path")
            continue
        if path is None:
            continue
        name_match = _NAME_RE.match(line)
        if name_match:
            name = name_match.group("name")
            continue
        key_match = _KEY_LINE_RE.match(line)
        if key_match:
            keys.update(int(code, 16) for code in key_match.group("codes").split() if code)
            continue
        abs_match = _ABS_LINE_RE.match(line)
        if abs_match:
            axes[int(abs_match.group("code"), 16)] = TouchAxis(
                minimum=int(abs_match.group("min")),
                maximum=int(abs_match.group("max")),
            )
    flush()

    def rank(device: TouchDevice) -> tuple[int, int]:
        return (1 if device.multitouch else 0, 1 if _BTN_TOUCH in device.keys else 0)

    return tuple(sorted(devices, key=rank, reverse=True))


def _can_release(device: TouchDevice) -> bool:
    """A touch device is usable only if we can express a finger lift."""
    return (device.multitouch and _ABS_MT_TRACKING_ID in device.axes) or _BTN_TOUCH in device.keys


_32BIT_MACHINES: Final[frozenset[str]] = frozenset({"i386", "i486", "i586", "i686", "x86", "armv7l", "armv8l"})


def _detect_bits(abi: str, machine: str) -> int:
    """Event struct size follows the kernel word size, not the userspace ABI.

    `uname -m` runs inside the same shell that writes the events, so it reports
    the compatibility personality of the writing process (i686/armv8l for a
    32-bit personality on a 64-bit kernel), which is what `in_compat_syscall()`
    uses to pick 16- or 24-byte records. Fall back to the ABI only when the
    machine string is empty.
    """
    if machine:
        return 32 if machine.lower() in _32BIT_MACHINES else 64
    return 32 if abi in ("x86", "armeabi-v7a") else 64


def _event_struct(bits: int) -> struct.Struct:
    return struct.Struct("<qqHHi" if bits == 64 else "<llHHi")


def _event(struct_format: struct.Struct, event_type: int, code: int, value: int) -> bytes:
    return struct_format.pack(0, 0, event_type, code, value)


def _axis_value(value: int, extent: int, axis: TouchAxis) -> int:
    if extent <= 0 or axis.maximum <= axis.minimum:
        return axis.minimum
    scaled = axis.minimum + round(value * (axis.maximum - axis.minimum) / extent)
    return min(axis.maximum, max(axis.minimum, scaled))


def _pressure(device: TouchDevice, axis_code: int) -> int | None:
    axis = device.axes.get(axis_code)
    if axis is None:
        return None
    if axis.maximum <= axis.minimum:
        return axis.minimum
    return axis.minimum + (axis.maximum - axis.minimum) // 2


def _position_events(
    device: TouchDevice,
    struct_format: struct.Struct,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    tracking_id: int | None,
) -> list[bytes]:
    events: list[bytes] = []
    if device.multitouch:
        if _ABS_MT_SLOT in device.axes:
            events.append(_event(struct_format, _EV_ABS, _ABS_MT_SLOT, 0))
        if tracking_id is not None and _ABS_MT_TRACKING_ID in device.axes:
            events.append(_event(struct_format, _EV_ABS, _ABS_MT_TRACKING_ID, tracking_id))
        x_axis = device.axes[_ABS_MT_POSITION_X]
        y_axis = device.axes[_ABS_MT_POSITION_Y]
        events.append(_event(struct_format, _EV_ABS, _ABS_MT_POSITION_X, _axis_value(x, screen_width, x_axis)))
        events.append(_event(struct_format, _EV_ABS, _ABS_MT_POSITION_Y, _axis_value(y, screen_height, y_axis)))
        mt_pressure = _pressure(device, _ABS_MT_PRESSURE)
        if mt_pressure is not None:
            events.append(_event(struct_format, _EV_ABS, _ABS_MT_PRESSURE, mt_pressure))
        touch_major = _pressure(device, _ABS_MT_TOUCH_MAJOR)
        if touch_major is not None:
            events.append(_event(struct_format, _EV_ABS, _ABS_MT_TOUCH_MAJOR, touch_major))
    elif device.single_touch:
        x_axis = device.axes[_ABS_X]
        y_axis = device.axes[_ABS_Y]
        events.append(_event(struct_format, _EV_ABS, _ABS_X, _axis_value(x, screen_width, x_axis)))
        events.append(_event(struct_format, _EV_ABS, _ABS_Y, _axis_value(y, screen_height, y_axis)))
        pressure = _pressure(device, _ABS_PRESSURE)
        if pressure is not None:
            events.append(_event(struct_format, _EV_ABS, _ABS_PRESSURE, pressure))
    else:
        raise InvalidArgumentError(parameter="device", constraint="has no usable touch axes")
    if _BTN_TOUCH in device.keys:
        events.append(_event(struct_format, _EV_KEY, _BTN_TOUCH, 1))
    events.append(_event(struct_format, _EV_SYN, _SYN_REPORT, 0))
    return events


def build_tap_events(
    device: TouchDevice,
    *,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    tracking_id: int = 1,
    bits: int = 64,
) -> tuple[bytes, bytes]:
    """Return `(down, up)` event byte strings for a protocol-B tap."""
    struct_format = _event_struct(bits)
    down = b"".join(_position_events(device, struct_format, x, y, screen_width, screen_height, tracking_id))
    release: list[bytes] = []
    if device.multitouch and _ABS_MT_TRACKING_ID in device.axes:
        if _ABS_MT_SLOT in device.axes:
            release.append(_event(struct_format, _EV_ABS, _ABS_MT_SLOT, 0))
        release.append(_event(struct_format, _EV_ABS, _ABS_MT_TRACKING_ID, -1))
    if _BTN_TOUCH in device.keys:
        release.append(_event(struct_format, _EV_KEY, _BTN_TOUCH, 0))
    if not release:
        raise InvalidArgumentError(parameter="device", constraint="cannot express a release")
    release.append(_event(struct_format, _EV_SYN, _SYN_REPORT, 0))
    return down, b"".join(release)


def build_swipe_events(
    device: TouchDevice,
    *,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    screen_width: int,
    screen_height: int,
    steps: int = 8,
    tracking_id: int = 1,
    bits: int = 64,
) -> tuple[bytes, tuple[bytes, ...], bytes]:
    """Return `(down, moves, up)`; the caller paces `moves` over the duration."""
    if steps < 1:
        raise InvalidArgumentError(parameter="steps", constraint="must be >= 1")
    if not _can_release(device):
        raise InvalidArgumentError(parameter="device", constraint="cannot express a release")
    struct_format = _event_struct(bits)
    down = b"".join(_position_events(device, struct_format, x1, y1, screen_width, screen_height, tracking_id))
    moves: list[bytes] = []
    for index in range(1, steps + 1):
        x = round(x1 + (x2 - x1) * index / steps)
        y = round(y1 + (y2 - y1) * index / steps)
        events = _position_events(device, struct_format, x, y, screen_width, screen_height, None)
        moves.append(b"".join(events))
    release: list[bytes] = []
    if device.multitouch and _ABS_MT_TRACKING_ID in device.axes:
        if _ABS_MT_SLOT in device.axes:
            release.append(_event(struct_format, _EV_ABS, _ABS_MT_SLOT, 0))
        release.append(_event(struct_format, _EV_ABS, _ABS_MT_TRACKING_ID, -1))
    if _BTN_TOUCH in device.keys:
        release.append(_event(struct_format, _EV_KEY, _BTN_TOUCH, 0))
    release.append(_event(struct_format, _EV_SYN, _SYN_REPORT, 0))
    return down, tuple(moves), b"".join(release)


def _parse_wm_size(text: str) -> tuple[int, int] | None:
    physical: tuple[int, int] | None = None
    override: tuple[int, int] | None = None
    for line in text.splitlines():
        match = _WM_SIZE_RE.match(line)
        if not match:
            continue
        size = (int(match.group("w")), int(match.group("h")))
        if match.group("label").lower() == "override":
            override = size
        else:
            physical = size
    return override if override is not None else physical


def _require_coord(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(parameter=name, constraint="must be an int device pixel")
    if value < 0:
        raise InvalidArgumentError(parameter=name, constraint="must be >= 0 (absolute device pixels)")
    return value


def _server_port_from_env(env: Mapping[str, str] | None) -> int | None:
    """Effective `ADB_SERVER_PORT` for a direct session, matching adb's own lookup.

    A caller-supplied ``env`` overlay wins; otherwise the process environment is
    read, because the child inherits it when the overlay omits the variable.
    """
    raw = env.get("ADB_SERVER_PORT") if env is not None else None
    if raw is None:
        raw = os.environ.get("ADB_SERVER_PORT")
    if raw is None or not raw.strip():
        return None
    try:
        port = int(raw.strip())
    except ValueError as exc:
        raise InvalidArgumentError(
            parameter="ADB_SERVER_PORT", constraint="must be an integer in 1..65535"
        ) from exc
    if not 1 <= port <= 65535:
        raise InvalidArgumentError(parameter="ADB_SERVER_PORT", constraint="must be an integer in 1..65535")
    return port


class FastAdbSession:
    """One persistent adb shell per device, with raw capture and direct touch.

    Construction is cheap; `await open()` performs the capability negotiation.
    `close()` is idempotent and permanently closes the session; if the transport
    dies mid-run the next operation repairs the shell once (reconnect) or raises
    `DeviceStateError(serial, "disconnected")`.

    `screenshot`/`tap`/`swipe` serialize on an internal lock; `open()` and
    `close()` are not re-entrant with a running operation.
    """

    def __init__(
        self,
        serial: str,
        *,
        adb_path: str | None = None,
        adb_server_port: int | None = None,
        adb_host: str = "127.0.0.1",
        prefer_raw_screenshot: bool = True,
        prefer_direct_touch: bool = True,
        touch_device: str | None = None,
        hold_ms: int = _DEFAULT_HOLD_MS,
        env: Mapping[str, str] | None = None,
        _executor: ProcessExecutor | None = None,
    ) -> None:
        validate_serial(serial)
        if adb_server_port is not None:
            if isinstance(adb_server_port, bool) or not isinstance(adb_server_port, int):
                raise InvalidArgumentError(parameter="adb_server_port", constraint="must be an int 1..65535")
            if not 1 <= adb_server_port <= 65535:
                raise InvalidArgumentError(parameter="adb_server_port", constraint="must be in 1..65535")
        if not isinstance(adb_host, str) or not adb_host:
            raise InvalidArgumentError(parameter="adb_host", constraint="must be a non-empty host string")
        if adb_server_port is None:
            adb_server_port = _server_port_from_env(env)
        if touch_device is not None and _TOUCH_DEVICE_RE.fullmatch(touch_device) is None:
            raise InvalidArgumentError(parameter="touch_device", constraint="must be /dev/input/eventN")
        if isinstance(hold_ms, bool) or not isinstance(hold_ms, int) or not 0 <= hold_ms <= 2000:
            raise InvalidArgumentError(parameter="hold_ms", constraint="must be an int 0..2000")

        transport = resolve_vendor_adb(serial, path=adb_path, server_port=adb_server_port)
        self.serial = serial
        self._adb_path = transport.path if transport.path else "adb"
        self._adb_server_port = transport.server_port
        self._adb_host = adb_host
        self._prefer_raw = bool(prefer_raw_screenshot)
        self._prefer_touch = bool(prefer_direct_touch)
        self._forced_touch_device = touch_device
        self._hold_ms = hold_ms
        self._executor = _executor if _executor is not None else ProcessExecutor(env=env)

        self._shell: InteractiveProcess | None = None
        self._touch_writer: InteractiveProcess | None = None
        self._touch: TouchDevice | None = None
        self._touch_command: str | None = None
        self._caps: set[FastCapability] = set()
        self._screen_size: tuple[int, int] | None = None
        self._raw_header_size = 16
        self._sdk: int | None = None
        self._uid: int | None = None
        self._bits: int = 64
        self._tracking_id = 0
        self._seq = 0
        self._nonce = f"{_NONCE}{os.urandom(4).hex()}"
        self._opened = False
        self._closed = False
        self._lock = asyncio.Lock()

    # ── lifecycle ───────────────────────────────────────────────────────────

    @property
    def capabilities(self) -> frozenset[FastCapability]:
        return frozenset(self._caps)

    def has(self, capability: FastCapability) -> bool:
        return capability in self._caps

    @property
    def screen_size(self) -> tuple[int, int] | None:
        return self._screen_size

    @property
    def adb_prefix(self) -> tuple[str, ...]:
        return tuple(self._prefix())

    def _prefix(self) -> list[str]:
        prefix = [self._adb_path, *_server_host_args(self._adb_host)]
        if self._adb_server_port is not None:
            prefix += ["-P", str(self._adb_server_port)]
        return prefix

    def _ensure_not_closed(self) -> None:
        if self._closed:
            raise ControllerClosedError()

    async def open(self, *, timeout: TimeoutParam = DEFAULT) -> None:
        budget = resolve_timeout(timeout, QUERY_TIMEOUT, operation="open")
        self._ensure_not_closed()
        if self._opened:
            return
        start = time.monotonic()
        deadline = None if budget is None else start + budget
        await self._open_shell(deadline, start)
        try:
            await self._probe(deadline, start)
        except BaseException:
            await self._close_handles()
            raise
        self._opened = True
        logger.debug(
            "fast session open serial=%s caps=%s size=%s",
            sanitize(self.serial),
            sorted(cap.value for cap in self._caps),
            self._screen_size,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._close_handles()
        await self._executor.close()
        logger.debug("fast session closed serial=%s", sanitize(self.serial))

    async def _close_handles(self) -> None:
        if self._touch_writer is not None:
            writer, self._touch_writer = self._touch_writer, None
            await writer.close()
        if self._shell is not None:
            shell, self._shell = self._shell, None
            await shell.close()

    # ── shell transport ─────────────────────────────────────────────────────

    def _remaining(self, deadline: float | None, start: float, operation: str) -> float | None:
        if deadline is None:
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            raise OperationTimeoutError(
                operation=operation,
                deadline=deadline,
                elapsed=time.monotonic() - start,
            )
        return left

    def _remaining_capped(
        self, deadline: float | None, start: float, operation: str, cap: float
    ) -> float | None:
        left = self._remaining(deadline, start, operation)
        return cap if left is None else min(left, cap)

    async def _spawn_shell(self, *, timeout: float | None) -> InteractiveProcess:
        argv = [*self._prefix(), "-s", self.serial, "shell", "-T"]
        logger.debug("fast shell spawn argv=%s", [sanitize(part) for part in argv])
        try:
            shell = await self._executor.spawn_interactive(argv, operation="fast_shell")
        except OSError as exc:
            raise ExecutableNotFoundError(
                tool=argv[0],
                searched=[argv[0]],
                detail=f"could not execute the adb binary: {type(exc).__name__}",
            ) from exc
        try:
            await shell.write(b"id -u\n", timeout=timeout, operation="fast_shell")
            payload = await shell.read_until(b"\n", timeout=timeout, operation="fast_shell")
        except BaseException:
            await asyncio.shield(shell.close())
            raise
        text = payload.decode("utf-8", errors="replace").strip()
        if not text.isdigit():
            await shell.close()
            raise DeviceStateError(serial=self.serial, state="disconnected")
        self._uid = int(text)
        return shell

    async def _open_shell(self, deadline: float | None, start: float) -> None:
        if self._shell is not None and self._shell.alive:
            return
        if self._shell is not None:
            stale, self._shell = self._shell, None
            await stale.close()
        self._ensure_not_closed()
        timeout = self._remaining(deadline, start, "open")
        try:
            shell = await self._spawn_shell(timeout=timeout)
        except (EOFError, OSError) as exc:
            raise DeviceStateError(serial=self.serial, state="disconnected") from exc
        self._shell = shell

    async def _raw_command(self, command: str, *, timeout: float | None, operation: str) -> tuple[bytes, int]:
        shell = self._shell
        if shell is None or not shell.alive:
            raise EOFError("fast shell is not running")
        self._seq += 1
        token = f"__EMUCTL_{self._nonce}_{self._seq}__".encode()
        line = command.encode() + b"; printf '\\n" + token + b' %s\\n\' "$?"\n'
        await shell.write(line, timeout=timeout, operation=operation)
        payload = await shell.read_until(token, timeout=timeout, operation=operation)
        rc_text = await shell.read_until(b"\n", timeout=timeout, operation=operation)
        text = rc_text.strip()
        if text.isdigit() or (text.startswith(b"-") and text[1:].isdigit()):
            return payload, int(text)
        return payload, -1

    async def _ensure_shell(self, deadline: float | None, start: float, operation: str) -> None:
        if self._shell is not None and self._shell.alive:
            return
        await self._open_shell(deadline, start)
        if FastCapability.DIRECT_TOUCH in self._caps:
            await self._restore_touch_writer(deadline, start, operation)

    async def _run(
        self,
        command: str,
        *,
        deadline: float | None,
        start: float,
        operation: str,
        cap: float | None = None,
    ) -> tuple[str, int]:
        await self._ensure_shell(deadline, start, operation)
        timeout = self._remaining(deadline, start, operation)
        if cap is not None and (timeout is None or timeout > cap):
            timeout = cap
        try:
            payload, rc = await self._raw_command(command, timeout=timeout, operation=operation)
        except (EOFError, OSError) as exc:
            await asyncio.shield(self._close_handles())
            raise DeviceStateError(serial=self.serial, state="disconnected") from exc
        except OperationTimeoutError:
            # A timed-out command leaves its response in the pipe; the next
            # framed read would start mid-stream. Reconnect on the next op.
            await asyncio.shield(self._close_handles())
            raise
        return payload.decode("utf-8", errors="replace"), rc

    async def _run_ok(
        self,
        command: str,
        *,
        deadline: float | None,
        start: float,
        operation: str,
        cap: float | None = None,
    ) -> str:
        text, rc = await self._run(command, deadline=deadline, start=start, operation=operation, cap=cap)
        if rc != 0:
            shell = self._shell
            excerpt = "" if shell is None else sanitize(shell.stderr_tail.decode("utf-8", errors="replace"))
            raise VendorCommandError(
                command=[*self._prefix(), "-s", self.serial, "shell", command],
                returncode=rc,
                output_reason="exit",
                stderr_excerpt=excerpt,
            )
        return text

    # ── capability negotiation ──────────────────────────────────────────────

    async def _probe(self, deadline: float | None, start: float) -> None:
        try:
            sdk_text = await self._run_ok(
                "getprop ro.build.version.sdk", deadline=deadline, start=start, operation="open"
            )
        except VendorCommandError:
            sdk_text = ""
        self._sdk = int(sdk_text.strip()) if sdk_text.strip().isdigit() else None

        try:
            abi = await self._run_ok(
                "getprop ro.product.cpu.abi", deadline=deadline, start=start, operation="open"
            )
        except VendorCommandError:
            abi = ""
        try:
            machine = await self._run_ok("uname -m", deadline=deadline, start=start, operation="open")
        except VendorCommandError:
            machine = ""
        self._bits = _detect_bits(abi.strip(), machine.strip())

        try:
            size_text = await self._run_ok("wm size", deadline=deadline, start=start, operation="open")
        except VendorCommandError:
            size_text = ""
        self._screen_size = _parse_wm_size(size_text)

        if self._prefer_raw:
            await self._probe_raw(deadline, start)
        if self._prefer_touch:
            await self._probe_touch(deadline, start)

    async def _probe_raw(self, deadline: float | None, start: float) -> None:
        try:
            text = await self._run_ok(
                "screencap | od -An -tu4 -N 16",
                deadline=deadline,
                start=start,
                operation="open",
                cap=_RAW_PROBE_TIMEOUT_S,
            )
            probe = parse_raw_probe(text, sdk=self._sdk)
            if probe.pixel_format not in _RAW_FORMATS:
                logger.debug("fast raw unsupported pixel_format=%s", probe.pixel_format)
                return
        except OperationTimeoutError as exc:
            # The response is still in the pipe; reconnect before the next probe.
            await self._close_handles()
            logger.debug("fast raw probe timed out: %s", sanitize(str(exc)))
            return
        except (VendorCommandError, InvalidArgumentError) as exc:
            logger.debug("fast raw probe failed: %s", sanitize(str(exc)))
            return
        self._raw_header_size = probe.header_size
        self._screen_size = (probe.width, probe.height)
        self._caps.add(FastCapability.RAW_SCREENSHOT)
        logger.debug(
            "fast raw negotiated size=%sx%s header=%s format=%s",
            probe.width,
            probe.height,
            probe.header_size,
            probe.pixel_format,
        )

    async def _probe_touch(self, deadline: float | None, start: float) -> None:
        try:
            text = await self._run_ok("getevent -p", deadline=deadline, start=start, operation="open")
            devices = parse_getevent(text)
        except OperationTimeoutError as exc:
            await self._close_handles()
            logger.debug("fast getevent probe timed out: %s", sanitize(str(exc)))
            return
        except VendorCommandError as exc:
            logger.debug("fast getevent probe failed: %s", sanitize(str(exc)))
            return
        if self._forced_touch_device is not None:
            devices = tuple(device for device in devices if device.path == self._forced_touch_device)
        device = next(
            (item for item in devices if (item.multitouch or item.single_touch) and _can_release(item)),
            None,
        )
        if device is None:
            logger.debug("fast direct touch unavailable: no releasable touch device")
            return
        command = await self._touch_writer_command(device.path, deadline, start)
        if command is None:
            logger.debug("fast direct touch unavailable: device not writable")
            return
        self._touch = device
        self._touch_command = command
        writer = await self._spawn_touch_writer(command, deadline, start)
        if writer is None:
            self._touch = None
            self._touch_command = None
            logger.debug("fast direct touch unavailable: writer did not stay open")
            return
        self._touch_writer = writer
        self._caps.add(FastCapability.DIRECT_TOUCH)
        logger.debug("fast direct touch negotiated path=%s name=%s", device.path, sanitize(device.name))

    async def _touch_writer_command(self, path: str, deadline: float | None, start: float) -> str | None:
        if self._uid == 0:
            return f"exec cat > {path}"
        text, rc = await self._run(
            f"test -w {path} && echo yes", deadline=deadline, start=start, operation="open"
        )
        if rc == 0 and "yes" in text:
            return f"exec cat > {path}"
        text, rc = await self._run(
            f"su -c 'test -w {path} && echo yes'", deadline=deadline, start=start, operation="open"
        )
        if rc == 0 and "yes" in text:
            return f"su -c 'exec cat > {path}'"
        return None

    async def _spawn_touch_writer(
        self, command: str, deadline: float | None, start: float
    ) -> InteractiveProcess | None:
        timeout = self._remaining(deadline, start, "open")
        argv = [*self._prefix(), "-s", self.serial, "shell", "-T", command]
        writer: InteractiveProcess | None = None
        try:
            writer = await self._executor.spawn_interactive(argv, operation="fast_touch")
            probe = _event(_event_struct(self._bits), _EV_SYN, _SYN_REPORT, 0)
            await writer.write(probe, timeout=timeout, operation="fast_touch")
            await asyncio.sleep(0.08)
        except (EOFError, BrokenPipeError, OSError, OperationTimeoutError):
            if writer is not None:
                await writer.close()
            return None
        if not writer.alive:
            await writer.close()
            return None
        return writer

    async def _restore_touch_writer(self, deadline: float | None, start: float, operation: str) -> None:
        if self._touch_writer is not None and self._touch_writer.alive:
            return
        if self._touch is None or self._touch_command is None:
            self._caps.discard(FastCapability.DIRECT_TOUCH)
            return
        if self._touch_writer is not None:
            stale, self._touch_writer = self._touch_writer, None
            await stale.close()
        writer = await self._spawn_touch_writer(self._touch_command, deadline, start)
        if writer is None:
            self._drop_direct_touch("writer did not reconnect")
            return
        self._touch_writer = writer

    def _drop_direct_touch(self, reason: str) -> None:
        self._caps.discard(FastCapability.DIRECT_TOUCH)
        self._touch = None
        logger.debug("fast direct touch disabled: %s", sanitize(reason))

    # ── capture ─────────────────────────────────────────────────────────────

    async def screenshot(self, *, timeout: TimeoutParam = DEFAULT) -> Frame:
        async with self._lock:
            return await self._screenshot(timeout=timeout)

    async def _screenshot(self, *, timeout: TimeoutParam = DEFAULT) -> Frame:
        budget = resolve_timeout(timeout, SNAPSHOT_TIMEOUT, operation="screenshot")
        self._ensure_not_closed()
        if not self._opened:
            raise InvalidArgumentError(parameter="session", constraint="call open() before screenshot()")
        start = time.monotonic()
        deadline = None if budget is None else start + budget
        await self._ensure_shell(deadline, start, "screenshot")
        if FastCapability.RAW_SCREENSHOT in self._caps:
            try:
                return await self._capture_raw(deadline, start)
            except (EOFError, OSError) as exc:
                await asyncio.shield(self._close_handles())
                raise DeviceStateError(serial=self.serial, state="disconnected") from exc
            except OperationTimeoutError as exc:
                # The header read is capped, so a dead/blocked screencap still
                # leaves budget for the PNG fallback. Keep RAW for later calls;
                # close the wedged shell to discard a partially-written frame.
                await self._close_handles()
                logger.debug("fast raw capture timed out; falling back to PNG: %s", sanitize(str(exc)))
            except (VendorCommandError, ValueError, InvalidArgumentError) as exc:
                logger.debug("fast raw capture failed; falling back to PNG: %s", sanitize(str(exc)))
                self._caps.discard(FastCapability.RAW_SCREENSHOT)
                await self._close_handles()
        return await self._capture_png(deadline, start)

    async def _capture_raw(self, deadline: float | None, start: float) -> Frame:
        shell = self._shell
        if shell is None or not shell.alive:
            raise EOFError("fast shell is not running")
        self._seq += 1
        token = f"__EMUCTL_{self._nonce}_{self._seq}__".encode()
        line = b"screencap; printf '\\n" + token + b' %s\\n\' "$?"\n'
        timeout = self._remaining(deadline, start, "screenshot")
        await shell.write(line, timeout=timeout, operation="screenshot")
        header = await shell.read_exactly(
            self._raw_header_size,
            timeout=self._remaining_capped(deadline, start, "screenshot", _RAW_HEADER_TIMEOUT_S),
            operation="screenshot",
        )
        header_words = [
            int.from_bytes(header[index : index + 4], "little") for index in range(0, len(header), 4)
        ]
        probe = parse_raw_probe(" ".join(str(word) for word in header_words), sdk=self._sdk)
        if probe.pixel_format not in _RAW_FORMATS:
            raise ValueError(f"unsupported screencap PixelFormat {probe.pixel_format}")
        expected = probe.width * probe.height * probe.bytes_per_pixel
        if expected > _MAX_FRAME_BYTES:
            raise ValueError("screencap frame exceeds the byte ceiling")
        payload = await shell.read_exactly(
            expected, timeout=self._remaining(deadline, start, "screenshot"), operation="screenshot"
        )
        tail = await shell.read_exactly(
            1 + len(token),
            timeout=self._remaining(deadline, start, "screenshot"),
            operation="screenshot",
        )
        if tail != b"\n" + token:
            await asyncio.shield(self._close_handles())
            raise ValueError("screencap frame did not end at the expected token")
        rc_text = await shell.read_until(
            b"\n", timeout=self._remaining(deadline, start, "screenshot"), operation="screenshot"
        )
        rc = int(rc_text.strip()) if rc_text.strip().isdigit() else -1
        if rc != 0:
            raise VendorCommandError(
                command=[*self._prefix(), "-s", self.serial, "shell", "screencap"],
                returncode=rc,
                output_reason="exit",
                stderr_excerpt=sanitize(rc_text.decode("utf-8", errors="replace")[-200:]),
            )
        data = _convert_raw(payload, probe)
        frame_format = FrameFormat.BGR if probe.bytes_per_pixel == 3 else FrameFormat.BGRA
        self._screen_size = (probe.width, probe.height)
        return Frame(data=data, width=probe.width, height=probe.height, format=frame_format)

    async def _capture_png(self, deadline: float | None, start: float) -> Frame:
        timeout = self._remaining(deadline, start, "screenshot")
        argv = [*self._prefix(), "-s", self.serial, "exec-out", "screencap", "-p"]
        try:
            result = await self._executor.run(argv, operation="screenshot", timeout=timeout)
        except OSError as exc:
            raise ExecutableNotFoundError(
                tool=argv[0],
                searched=[argv[0]],
                detail=f"could not execute the adb binary: {type(exc).__name__}",
            ) from exc
        if result.returncode != 0:
            raise VendorCommandError(
                command=argv,
                returncode=result.returncode,
                output_reason="exit",
                stderr_excerpt=sanitize(result.stderr.decode("utf-8", errors="replace")[-200:]),
            )
        try:
            width, height = png_dimensions(result.stdout)
        except (ValueError, TypeError) as exc:
            raise VendorCommandError(
                command=argv,
                returncode=0,
                output_reason="unusable_output",
                stderr_excerpt="",
                detail=f"screencap -p returned {len(result.stdout)} bytes that do not decode as PNG",
            ) from exc
        self._screen_size = (width, height)
        return Frame(data=result.stdout, width=width, height=height, format=FrameFormat.PNG)

    # ── input ───────────────────────────────────────────────────────────────

    async def tap(self, x: int, y: int, *, timeout: TimeoutParam = DEFAULT) -> None:
        async with self._lock:
            await self._tap(x, y, timeout=timeout)

    async def _tap(self, x: int, y: int, *, timeout: TimeoutParam = DEFAULT) -> None:
        budget = resolve_timeout(timeout, INTERACTION_TIMEOUT, operation="tap")
        _require_coord("x", x)
        _require_coord("y", y)
        self._ensure_not_closed()
        if not self._opened:
            raise InvalidArgumentError(parameter="session", constraint="call open() before tap()")
        start = time.monotonic()
        deadline = None if budget is None else start + budget
        await self._ensure_shell(deadline, start, "tap")
        if FastCapability.DIRECT_TOUCH in self._caps:
            try:
                await self._direct_tap(x, y, deadline, start)
                return
            except (EOFError, BrokenPipeError, OSError, OperationTimeoutError) as exc:
                await self._drop_touch_writer()
                logger.debug("fast direct touch writer failed: %s", sanitize(str(exc)))
        await self._input_tap(x, y, deadline, start)

    async def _sleep_with_deadline(
        self, seconds: float, deadline: float | None, start: float, operation: str
    ) -> None:
        if seconds <= 0:
            return
        if deadline is None:
            await asyncio.sleep(seconds)
            return
        left = deadline - time.monotonic()
        if left <= 0:
            raise OperationTimeoutError(
                operation=operation, deadline=deadline, elapsed=time.monotonic() - start
            )
        await asyncio.sleep(min(seconds, left))

    async def _release_after_failure(
        self,
        device: TouchDevice,
        x: int,
        y: int,
        size: tuple[int, int],
        *,
        cap: float | None = None,
    ) -> bool:
        """Best-effort finger lift after a direct-touch write failed mid-gesture.

        Bounded by ``cap``: the release never spawns a shell or a touch writer,
        so a channel that died alongside the gesture cannot turn this into an
        unbounded wait, and a fresh writer here would be dropped by the caller
        anyway. Returns ``True`` only when the device acknowledged the lift; a
        ``False`` means a finger may still be down and callers must surface
        that, never report success.
        """
        if cap is None:
            cap = _RELEASE_CAP_S
        start = time.monotonic()
        deadline = start + cap
        writer = self._touch_writer
        if writer is not None and writer.alive:
            try:
                _, up = build_tap_events(
                    device,
                    x=x,
                    y=y,
                    screen_width=size[0],
                    screen_height=size[1],
                    tracking_id=self._tracking_id,
                    bits=self._bits,
                )
                await writer.write(up, timeout=self._remaining(deadline, start, "tap"), operation="tap")
                return True
            except Exception as exc:
                logger.debug("fast direct release via event writer failed: %s", sanitize(str(exc)))
        # The remaining release path is a plain `input` command over the shell
        # we already have. A dead shell cannot be repaired here: reopening it
        # (and its writer) during failure handling is how taps hung forever.
        shell = self._shell
        if shell is None or not shell.alive:
            return False
        try:
            _, rc = await self._raw_command(
                "input motionevent UP 0 0",
                timeout=self._remaining(deadline, start, "tap"),
                operation="tap",
            )
        except OperationTimeoutError:
            # The framed response is still in the pipe. Detach the wedged shell
            # instead of waiting for its reap: the next operation reconnects,
            # and the release stays bounded by its cap. The executor still owns
            # the process, so session close reaps it.
            await asyncio.shield(self._drop_touch_writer())
            self._shell = None
            logger.debug("fast pointer release timed out serial=%s", sanitize(self.serial))
            return False
        except (EOFError, OSError):
            await asyncio.shield(self._close_handles())
            logger.debug("fast pointer release channel died serial=%s", sanitize(self.serial))
            return False
        except Exception as exc:
            logger.debug("fast pointer release failed serial=%s: %s", sanitize(self.serial), sanitize(str(exc)))
            return False
        if rc != 0:
            logger.debug("fast pointer release rejected serial=%s rc=%d", sanitize(self.serial), rc)
            return False
        return True

    async def _direct_tap(self, x: int, y: int, deadline: float | None, start: float) -> None:
        writer = self._touch_writer
        device = self._touch
        size = self._screen_size
        if writer is None or device is None or size is None:
            raise EOFError("direct touch is not negotiated")
        self._tracking_id = (self._tracking_id + 1) % 0x7FFFFFFF or 1
        down, up = build_tap_events(
            device,
            x=x,
            y=y,
            screen_width=size[0],
            screen_height=size[1],
            tracking_id=self._tracking_id,
            bits=self._bits,
        )
        pressed = False
        completed = False
        try:
            await writer.write(down, timeout=self._remaining(deadline, start, "tap"), operation="tap")
            pressed = True
            await self._sleep_with_deadline(self._hold_ms / 1000, deadline, start, "tap")
            await writer.write(up, timeout=self._remaining(deadline, start, "tap"), operation="tap")
            completed = True
        except asyncio.CancelledError:
            if pressed:
                await asyncio.shield(self._release_after_failure(device, x, y, size))
            raise
        except (KeyboardInterrupt, SystemExit):
            if pressed:
                await asyncio.shield(self._release_after_failure(device, x, y, size))
            raise
        except Exception as exc:
            if not pressed:
                raise
            # The release completes the tap; retrying through `input tap` would
            # inject a second one. If the release also failed the finger may still
            # be down, so the session is dead and the caller must see it.
            released = await self._release_after_failure(device, x, y, size)
            if released:
                logger.debug("fast direct tap completed via best-effort release: %s", sanitize(str(exc)))
                return
            raise DeviceStateError(serial=self.serial, state="disconnected") from exc
        finally:
            # Never leave a dead or half-used writer (and DIRECT_TOUCH) attached
            # to a session that will be reused, including on cancellation.
            if not completed or not writer.alive:
                await asyncio.shield(self._drop_touch_writer())

    async def _drop_touch_writer(self) -> None:
        if self._touch_writer is not None:
            writer, self._touch_writer = self._touch_writer, None
            await writer.close()
        self._drop_direct_touch("event writer closed")

    async def _input_tap(self, x: int, y: int, deadline: float | None, start: float) -> None:
        await self._run_ok(f"input tap {x} {y}", deadline=deadline, start=start, operation="tap")

    async def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 300,
        timeout: TimeoutParam = DEFAULT,
    ) -> None:
        async with self._lock:
            await self._swipe(x1, y1, x2, y2, duration_ms=duration_ms, timeout=timeout)

    async def _swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 300,
        timeout: TimeoutParam = DEFAULT,
    ) -> None:
        budget = resolve_timeout(timeout, INTERACTION_TIMEOUT, operation="swipe")
        for name, value in (("x1", x1), ("y1", y1), ("x2", x2), ("y2", y2)):
            _require_coord(name, value)
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int):
            raise InvalidArgumentError(parameter="duration_ms", constraint="must be an int >= 0")
        if duration_ms < 0:
            raise InvalidArgumentError(parameter="duration_ms", constraint="must be >= 0")
        self._ensure_not_closed()
        if not self._opened:
            raise InvalidArgumentError(parameter="session", constraint="call open() before swipe()")
        start = time.monotonic()
        deadline = None if budget is None else start + budget
        await self._ensure_shell(deadline, start, "swipe")
        if FastCapability.DIRECT_TOUCH in self._caps:
            try:
                await self._direct_swipe(x1, y1, x2, y2, duration_ms, deadline, start)
                return
            except (EOFError, BrokenPipeError, OSError, OperationTimeoutError) as exc:
                await self._drop_touch_writer()
                logger.debug("fast direct touch writer failed: %s", sanitize(str(exc)))
        await self._run_ok(
            f"input swipe {x1} {y1} {x2} {y2} {duration_ms}",
            deadline=deadline,
            start=start,
            operation="swipe",
        )

    async def _direct_swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int,
        deadline: float | None,
        start: float,
    ) -> None:
        writer = self._touch_writer
        device = self._touch
        size = self._screen_size
        if writer is None or device is None or size is None:
            raise EOFError("direct touch is not negotiated")
        self._tracking_id = (self._tracking_id + 1) % 0x7FFFFFFF or 1
        down, moves, up = build_swipe_events(
            device,
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            screen_width=size[0],
            screen_height=size[1],
            tracking_id=self._tracking_id,
            bits=self._bits,
        )
        pressed = False
        completed = False
        try:
            await writer.write(down, timeout=self._remaining(deadline, start, "swipe"), operation="swipe")
            pressed = True
            await self._sleep_with_deadline(max(self._hold_ms, 10) / 1000, deadline, start, "swipe")
            segment = max(duration_ms, 0) / 1000 / len(moves)
            for move in moves:
                await self._sleep_with_deadline(segment, deadline, start, "swipe")
                await writer.write(move, timeout=self._remaining(deadline, start, "swipe"), operation="swipe")
            await writer.write(up, timeout=self._remaining(deadline, start, "swipe"), operation="swipe")
            completed = True
        except asyncio.CancelledError:
            if pressed:
                await asyncio.shield(self._release_after_failure(device, x2, y2, size))
            raise
        except (KeyboardInterrupt, SystemExit):
            if pressed:
                await asyncio.shield(self._release_after_failure(device, x2, y2, size))
            raise
        except Exception as exc:
            if not pressed:
                raise
            released = await self._release_after_failure(device, x2, y2, size)
            if released:
                logger.debug("fast direct swipe completed via best-effort release: %s", sanitize(str(exc)))
                return
            raise DeviceStateError(serial=self.serial, state="disconnected") from exc
        finally:
            if not completed or not writer.alive:
                await asyncio.shield(self._drop_touch_writer())

    # ── diagnostics ─────────────────────────────────────────────────────────

    @property
    def touch_device(self) -> TouchDevice | None:
        return self._touch

    @property
    def sdk(self) -> int | None:
        return self._sdk

    @property
    def shell_pid(self) -> int | None:
        return None if self._shell is None else self._shell.pid


def open_session_sync(serial: str, **kwargs: Any) -> FastAdbSessionSync:
    """Return a sync facade over `FastAdbSession` (one AnyIO portal per session).

    AnyIO stays confined to `emuctl._sync`; this factory is the public door for
    synchronous consumers such as a bot worker process.
    """
    from emuctl._sync import FastAdbSessionSync

    return FastAdbSessionSync(serial, **kwargs)
