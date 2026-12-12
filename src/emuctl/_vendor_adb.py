"""Vendor-bundled adb client/server resolution (stdlib-only, Windows gated)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final, NamedTuple
from urllib.parse import urlsplit

from emuctl._platforms import Platform, current_platform
from emuctl._serials import validate_serial

__all__ = ["AdbTransport", "resolve_vendor_adb"]


class AdbTransport(NamedTuple):
    """Resolved adb client binary and server port for one device serial."""

    path: str | None
    server_port: int | None


# Vendor-bundled adb clients, keyed by the adb server port they expose. MEmu
# guests listen on 21503 and BlueStacks 5 on 5041; reusing that vendor's own
# client/server avoids starting a second adb server that never sees the guest.
_VENDOR_ADB_BY_PORT: Final[dict[int, tuple[tuple[str, tuple[str, ...]], ...]]] = {
    21503: (
        ("ProgramFiles", ("Microvirt", "MEmu", "adb.exe")),
        ("ProgramFiles(x86)", ("Microvirt", "MEmu", "adb.exe")),
    ),
    5041: (
        ("ProgramFiles", ("BlueStacks_nxt", "HD-Adb.exe")),
        ("ProgramFiles(x86)", ("BlueStacks_nxt", "HD-Adb.exe")),
    ),
}


def resolve_vendor_adb(
    serial: str,
    *,
    path: str | None = None,
    server_port: int | None = None,
) -> AdbTransport:
    """Resolve the emulator vendor's own adb client/server for ``serial``.

    On Windows, a serial whose port belongs to a known vendor (MEmu 21503,
    BlueStacks 5041) reuses that vendor's already-running adb server, and its
    bundled client when one exists under ``ProgramFiles``/``ProgramFiles(x86)``.
    Explicit ``path``/``server_port`` values always win, each independently. A
    stock adb client can still drive the vendor server, so the port is pinned
    even when no bundled binary is found. Non-Windows hosts and unknown serial
    ports are returned unchanged.

    ``serial`` is the device serial (``host:port``), without the ``adb:``
    target prefix.
    """
    validate_serial(serial)
    if current_platform() is not Platform.WINDOWS:
        return AdbTransport(path, server_port)
    try:
        port = urlsplit(f"//{serial}").port
    except ValueError:
        port = None
    candidates = _VENDOR_ADB_BY_PORT.get(port) if port is not None else None
    if candidates is None:
        return AdbTransport(path, server_port)
    resolved_path = path
    if resolved_path is None:
        for env_var, relative in candidates:
            root = os.environ.get(env_var)
            if not root:
                continue
            candidate = Path(root).joinpath(*relative)
            if candidate.is_file():
                resolved_path = str(candidate)
                break
    resolved_port = server_port if server_port is not None else port
    return AdbTransport(resolved_path, resolved_port)
