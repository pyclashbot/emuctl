"""Contract tests for stdlib-only vendor adb resolution (no adb, no hardware).

The resolver maps a *device* serial to a vendor's bundled client binary. It
must never turn the device port into an adb server port (`-P`): MEmu's 21503 is
the guest adbd port, and BlueStacks 5's serials are not 5041. These tests run on
every host by monkeypatching the platform probe.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from emuctl import AdbTransport, Platform, resolve_vendor_adb
from emuctl import _vendor_adb as vendor_module
from emuctl.errors import InvalidArgumentError, InvalidSerialError
from emuctl.fast import FastAdbSession


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vendor_module, "current_platform", lambda: Platform.WINDOWS)
    # Direct sessions now honour ADB_SERVER_PORT; keep the host env out of tests.
    monkeypatch.delenv("ADB_SERVER_PORT", raising=False)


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
    monkeypatch.delenv("ProgramFiles" if env_var != "ProgramFiles" else "ProgramFiles(x86)", raising=False)
    return binary


def _memu_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _vendor_binary(tmp_path, monkeypatch, "ProgramFiles", ("Microvirt", "MEmu", "adb.exe"))


def _no_installed_vendor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty"))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)


@pytest.mark.parametrize("serial", ["127.0.0.1:21503", "127.0.0.1:21513", "localhost:21523"])
def test_memu_serial_resolves_the_client_without_a_server_port(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serial: str
) -> None:
    binary = _memu_binary(tmp_path, monkeypatch)

    transport = resolve_vendor_adb(serial)

    assert transport == AdbTransport(str(binary), None)


@pytest.mark.parametrize("serial", ["127.0.0.1:21503", "127.0.0.1:21513"])
def test_fast_session_never_pins_the_device_port(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serial: str
) -> None:
    binary = _memu_binary(tmp_path, monkeypatch)

    prefix = FastAdbSession(serial).adb_prefix

    assert prefix[0] == str(binary)
    assert "-P" not in prefix


def test_missing_binary_still_returns_no_server_port(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_installed_vendor(tmp_path, monkeypatch)

    assert resolve_vendor_adb("127.0.0.1:21503") == AdbTransport(None, None)


def test_explicit_path_wins_over_installed_vendor_binary(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _memu_binary(tmp_path, monkeypatch)

    assert resolve_vendor_adb("127.0.0.1:21503", path="/custom/adb") == AdbTransport("/custom/adb", None)


def test_explicit_server_port_does_not_pull_vendor_binary(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _memu_binary(tmp_path, monkeypatch)

    assert resolve_vendor_adb("127.0.0.1:21503", server_port=5037) == AdbTransport(None, 5037)
    assert resolve_vendor_adb("127.0.0.1:21503", path="/custom/adb", server_port=5037) == AdbTransport(
        "/custom/adb", 5037
    )

    prefix = FastAdbSession("127.0.0.1:21503", adb_server_port=5037).adb_prefix
    assert prefix[:3] == ("adb", "-P", "5037")


def test_bluestacks_instance_serial_is_not_keyed_on_its_server_port(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _vendor_binary(tmp_path, monkeypatch, "ProgramFiles", ("BlueStacks_nxt", "HD-Adb.exe"))

    # 127.0.0.1:5555 is a BlueStacks serial; 5041 is its server port, never a serial.
    assert resolve_vendor_adb("127.0.0.1:5555") == AdbTransport(None, None)
    assert resolve_vendor_adb("127.0.0.1:5041") == AdbTransport(None, None)


@pytest.mark.parametrize("serial", ["192.168.1.50:21503", "10.0.0.5:5041", ":21503"])
def test_non_loopback_serial_is_not_hijacked(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serial: str
) -> None:
    _memu_binary(tmp_path, monkeypatch)

    assert resolve_vendor_adb(serial) == AdbTransport(None, None)


@pytest.mark.parametrize("serial", ["127.0.0.1:50003", "127.0.0.1:22503", "localhost:65533"])
def test_memu_serial_window_does_not_hijack_ephemeral_ports(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serial: str
) -> None:
    _memu_binary(tmp_path, monkeypatch)

    # These ports fit 21503 + 10*i but are outside the plausible instance window.
    assert resolve_vendor_adb(serial) == AdbTransport(None, None)


def test_memu_serial_window_includes_the_last_plausible_instance(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    binary = _memu_binary(tmp_path, monkeypatch)

    assert resolve_vendor_adb("127.0.0.1:22493") == AdbTransport(str(binary), None)


def test_programfiles_x86_fallback(windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ProgramFiles", raising=False)
    binary = _vendor_binary(tmp_path, monkeypatch, "ProgramFiles(x86)", ("Microvirt", "MEmu", "adb.exe"))

    assert resolve_vendor_adb("127.0.0.1:21503") == AdbTransport(str(binary), None)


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


@pytest.mark.parametrize("server_port", [0, -1, 65536, True, "5037", 5037.0])
def test_invalid_server_port_rejected(server_port: object) -> None:
    with pytest.raises(InvalidArgumentError):
        resolve_vendor_adb("127.0.0.1:21503", server_port=server_port)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("path", ["", "   ", 7])
def test_invalid_path_rejected(path: object) -> None:
    with pytest.raises(InvalidArgumentError):
        resolve_vendor_adb("127.0.0.1:21503", path=path)  # ty: ignore[invalid-argument-type]
