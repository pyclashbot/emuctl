"""Contract tests for stdlib-only vendor adb resolution (no adb, no hardware)."""

from __future__ import annotations

from pathlib import Path

import pytest

from emuctl import AdbTransport, Platform, resolve_vendor_adb
from emuctl import _vendor_adb as vendor_module
from emuctl.errors import InvalidSerialError
from emuctl.fast import FastAdbSession


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vendor_module, "current_platform", lambda: Platform.WINDOWS)


def _vendor_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    relative: tuple[str, ...],
) -> Path:
    root = tmp_path / "ProgramFiles"
    binary = root.joinpath(*relative)
    binary.parent.mkdir(parents=True)
    binary.write_text("", encoding="utf-8")
    monkeypatch.setenv(env_var, str(root))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    return binary


@pytest.mark.parametrize(
    ("serial", "env_var", "relative", "server_port"),
    [
        ("127.0.0.1:21503", "ProgramFiles", ("Microvirt", "MEmu", "adb.exe"), 21503),
        ("127.0.0.1:5041", "ProgramFiles", ("BlueStacks_nxt", "HD-Adb.exe"), 5041),
    ],
)
def test_known_vendor_serial_pins_binary_and_server_port(
    windows: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    serial: str,
    env_var: str,
    relative: tuple[str, ...],
    server_port: int,
) -> None:
    binary = _vendor_binary(tmp_path, monkeypatch, env_var, relative)

    assert resolve_vendor_adb(serial) == AdbTransport(str(binary), server_port)


def test_missing_binary_still_pins_the_vendor_server_port(
    windows: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty"))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)

    assert resolve_vendor_adb("127.0.0.1:21503") == AdbTransport(None, 21503)


def test_explicit_values_win_independently(
    windows: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty"))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)

    assert resolve_vendor_adb("127.0.0.1:21503", path="/custom/adb") == AdbTransport("/custom/adb", 21503)
    assert resolve_vendor_adb("127.0.0.1:21503", server_port=5037) == AdbTransport(None, 5037)
    assert resolve_vendor_adb("127.0.0.1:21503", path="/custom/adb", server_port=5037) == AdbTransport(
        "/custom/adb", 5037
    )


@pytest.mark.parametrize("serial", ["emulator-5554", "127.0.0.1:5582", "localhost:5555"])
def test_unknown_serials_are_returned_unchanged(windows: None, serial: str) -> None:
    assert resolve_vendor_adb(serial) == AdbTransport(None, None)


def test_malformed_port_is_not_an_error(windows: None) -> None:
    assert resolve_vendor_adb("127.0.0.1:not-a-port") == AdbTransport(None, None)


def test_non_windows_hosts_are_returned_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vendor_module, "current_platform", lambda: Platform.MACOS)
    monkeypatch.setenv("ProgramFiles", "/somewhere")

    assert resolve_vendor_adb("127.0.0.1:21503") == AdbTransport(None, None)


def test_serial_is_validated() -> None:
    with pytest.raises(InvalidSerialError):
        resolve_vendor_adb("not a serial")


def test_fast_session_uses_the_resolved_transport(
    windows: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    binary = _vendor_binary(tmp_path, monkeypatch, "ProgramFiles", ("Microvirt", "MEmu", "adb.exe"))

    session = FastAdbSession("127.0.0.1:21503")

    prefix = session.adb_prefix
    assert prefix[0] == str(binary)
    assert prefix[prefix.index("-P") : prefix.index("-P") + 2] == ("-P", "21503")
