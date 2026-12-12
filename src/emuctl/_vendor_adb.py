"""Vendor-bundled adb client resolution (stdlib-only, Windows gated).

This module resolves a vendor's bundled **client binary** only. It never derives
an adb **server** port from a device serial: a serial port such as MEmu's 21503
is the guest's ``adbd`` port, and pointing ``-P`` at it sends host smartsocket
commands to a device protocol endpoint. The server port is always the caller's
value, unchanged, or ``None`` (which lets adb use its default / ``ADB_SERVER_PORT``).

BlueStacks 5's private server port (5041) is not inferable from a device serial
either; its serials are ``127.0.0.1:<instance_port>``. Pass the server port (and,
if needed, the path) explicitly, or configure the backend.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final, NamedTuple
from urllib.parse import urlsplit

from emuctl._platforms import Platform, current_platform
from emuctl._serials import validate_serial
from emuctl.errors import InvalidArgumentError

__all__ = ["AdbTransport", "resolve_vendor_adb"]

# Only loopback serials can name a local vendor transport. A remote serial that
# happens to end in 21503 must never pull a local emulator's adb client.
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost"})

# MEmu exposes each instance's guest adbd on 21503 + 10*i. The port identifies
# the vendor for binary lookup; it is never used as the adb server port. Multi-
# instance installs stay far below the ephemeral range, so cap the window at a
# plausible 100 instances (21503..22493) instead of matching every port that
# happens to fit the stride.
_MEMU_BASE_PORT: Final[int] = 21503
_MEMU_PORT_STRIDE: Final[int] = 10
_MEMU_MAX_INSTANCES: Final[int] = 100
_MEMU_MAX_PORT: Final[int] = _MEMU_BASE_PORT + _MEMU_PORT_STRIDE * (_MEMU_MAX_INSTANCES - 1)

_MEMU_ADB: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("ProgramFiles", ("Microvirt", "MEmu", "adb.exe")),
    ("ProgramFiles(x86)", ("Microvirt", "MEmu", "adb.exe")),
)


class AdbTransport(NamedTuple):
    """Resolved adb client binary and the caller-supplied server port."""

    path: str | None
    server_port: int | None


def _validate_server_port(server_port: object) -> int | None:
    if server_port is None:
        return None
    if isinstance(server_port, bool) or not isinstance(server_port, int):
        raise InvalidArgumentError(
            parameter="server_port",
            constraint="must be an int in 1..65535 or None",
        )
    if not 1 <= server_port <= 65535:
        raise InvalidArgumentError(
            parameter="server_port",
            constraint="must be an int in 1..65535 or None",
        )
    return server_port


def _validate_path(path: object) -> str | None:
    if path is None:
        return None
    if not isinstance(path, str) or not path.strip():
        raise InvalidArgumentError(
            parameter="path",
            constraint="must be a non-empty string or None",
        )
    return path


def _memu_serial(serial: str) -> bool:
    """True when ``serial`` is a loopback MEmu guest serial (21503 + 10*i)."""
    try:
        parts = urlsplit(f"//{serial}")
        host = parts.hostname
        port = parts.port
    except ValueError:
        return False
    if host is None or host not in _LOOPBACK_HOSTS or port is None:
        return False
    return _MEMU_BASE_PORT <= port <= _MEMU_MAX_PORT and (port - _MEMU_BASE_PORT) % _MEMU_PORT_STRIDE == 0


def _memu_binary() -> str | None:
    for env_var, relative in _MEMU_ADB:
        root = os.environ.get(env_var)
        if not root:
            continue
        candidate = Path(root).joinpath(*relative)
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_vendor_adb(
    serial: str,
    *,
    path: str | None = None,
    server_port: int | None = None,
) -> AdbTransport:
    """Resolve the emulator vendor's own adb *client* for ``serial``.

    On Windows, a loopback MEmu serial (``127.0.0.1:21503``, ``21513``, ...)
    selects MEmu's bundled ``adb.exe`` when it exists under ``ProgramFiles`` /
    ``ProgramFiles(x86)``. The returned ``server_port`` is always the caller's
    ``server_port`` (or ``None``); the device port is never promoted to ``-P``.

    Limitation: only the ``ProgramFiles`` / ``ProgramFiles(x86)`` roots are
    searched. A custom MEmu install recorded only under ``Uninstall\\MEmu``
    ``InstallLocation`` is not discovered here; pass ``path=`` explicitly for
    those hosts.

    An explicit ``path`` wins. An explicit ``server_port`` disables vendor-binary
    lookup entirely, so an older bundled client is never paired with a caller's
    server. Non-Windows hosts, remote serials, and unknown vendors pass through.

    ``serial`` is the device serial (``host:port``), without the ``adb:`` prefix.
    """
    validate_serial(serial)
    path = _validate_path(path)
    server_port = _validate_server_port(server_port)
    if path is not None or server_port is not None:
        return AdbTransport(path, server_port)
    if current_platform() is not Platform.WINDOWS or not _memu_serial(serial):
        return AdbTransport(None, None)
    return AdbTransport(_memu_binary(), None)
