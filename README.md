# emuctl

A small, typed controller for Android devices over ADB. One async API, one sync facade,
explicit capabilities, and typed errors.

**Status:** v0.1, pre-release. The plain ADB backend ships on all platforms, alongside
Google Play Games on PC (Windows), BlueStacks Air (macOS Apple Silicon), BlueStacks 5
(Windows), and MEmu (Windows, legacy — not the default). The optional Click CLI and
`emuctl.fast` live in the same release line.

## Install

Not on PyPI yet. Install from git:

```bash
pip install "emuctl @ git+https://github.com/pyclashbot/emuctl"
```

or with uv:

```bash
uv add "emuctl @ git+https://github.com/pyclashbot/emuctl"
```

Python 3.12+.

Optional extras: `emuctl[cli]` (Click CLI), `emuctl[bluestacks]` (BlueStacks 5 / Air),
`emuctl[memu]` (MEmu legacy), and `emuctl[all]` for everything.

## Quick start

```python
import emuctl

with emuctl.connect_sync("adb:127.0.0.1:5555") as emu:
    emu.configure({"display.width": 419, "display.height": 633, "display.dpi": 160})
    emu.start_app("com.example.app")

    png = emu.screenshot()
    emu.click(120, 300)
```

Async works the same way:

```python
import asyncio
import emuctl


async def main() -> None:
    emu = await emuctl.connect("adb:127.0.0.1:5555")
    try:
        await emu.configure({"display.width": 419, "display.height": 633})
    finally:
        await emu.close()


asyncio.run(main())
```

`connect()` and `connect_sync()` take a canonical `backend:key` target or an
`emuctl.InstanceRef`. See what exists first:

```python
report = asyncio.run(emuctl.discover())
emu = emuctl.connect_sync("adb:emulator-5554")
```

## What v0.1 covers

- ADB transport (`adb:<serial>`) on every platform: device discovery, screenshots, taps,
  swipes, keys, text, app start and APK install.
- Google Play Games on PC (`google-play:<serial>`, Windows): discovery, screenshots,
  input, app launch and install checks, and display `CONFIGURE` against the bundled ADB.
  Boot and APK install stay gated: the launcher owns lifecycle and the vendor adapter has
  no install path.
- BlueStacks Air (`bluestacks-air:<instance>`, macOS Apple Silicon): discovery through
  `bluestacks.conf`, `start`/`stop`/`restart`, screenshots, input, apps, APK install, and
  `CONFIGURE` (renderer, geometry, fps, CPU/RAM, vsync/high-FPS) through the conf store.
- BlueStacks 5 (`bluestacks:<instance>`, Windows): discovery from the BlueStacks conf store,
  scoped `start`/`stop`/`restart`, screenshots and input over the bundled `HD-Adb.exe`
  private server, apps, APK install, and `CONFIGURE` through the conf store. `CREATE` is
  gated: there is no unattended provisioning verb.
- MEmu legacy (`memu:<vm-name>`, Windows): memuc lifecycle, creation, configuration, and
  discovery, with capture/input over the derived ADB transport
  `127.0.0.1:21503 + 10 * index` (raw ADB screencap, never memuc base64). MEmu is legacy
  and not offered as the default backend; prefer ADB or BlueStacks 5 for new setups.
- Optional Click CLI (`emuctl[cli]`): `emuctl list`, `probe`, `screenshot`, `click`,
  `swipe`, `key`, `text`, `app start|installed`, `start`, `stop`, `restart`, `configure`,
  and `version`. Without the extra the `emuctl` console script exits 3 with an install
  hint; the library itself never imports Click.
- Optional `emuctl.fast.FastAdbSession`: persistent `adb shell`, raw `screencap` capture,
  and direct-touch input with PNG/`input tap` fallback for lower-latency consumers.
- Display `CONFIGURE`: set width, height, and DPI through the public surface, with the
  previous `DisplayState` returned for an explicit restore.
- Capability probes (`features`, `has_feature`) so unsupported operations fail with
  `FeatureNotSupportedError`, not a vendor surprise.
- Typed errors, one deadline per call, and a required `close()` exit path. There is no
  `atexit` hook; keep `close()` (or the context manager) on every exit.

## Backends

| Backend | Target | Platforms | Lifecycle | Notes |
| --- | --- | --- | --- | --- |
| ADB | `adb:<serial>` | Windows, macOS, Linux | boot gated | Core backend; display `CONFIGURE` supported |
| Google Play Games | `google-play:<serial>` | Windows | boot gated | Bundled ADB; no APK install |
| BlueStacks Air | `bluestacks-air:<instance>` | macOS (Apple Silicon) | boot | Conf-store instance |
| BlueStacks 5 | `bluestacks:<instance>` | Windows | boot | Conf-store instance; `CREATE` gated |
| MEmu (legacy) | `memu:<vm-name>` | Windows | boot, create | Not default; use an Android 13 guest |
| AVD | `avd:<name>` | — | — | Reserved id; not implemented |

## CLI

```bash
pip install "emuctl[cli]"
emuctl list
emuctl probe adb:127.0.0.1:5555
emuctl screenshot adb:127.0.0.1:5555 -o frame.png
emuctl click adb:127.0.0.1:5555 120 300
```

`--json` is accepted on the group and on `version`; stdout carries results only and errors
are JSON objects on stderr. `screenshot` requires exactly one of `-o FILE` or `--stdout`.

## Troubleshooting

- **MEmu legacy:** MEmu is not the default backend. It is supported on Windows with an
  Android 13 (API 33) guest; guests below API 32 are unsupported and should be recreated
  or replaced with ADB/BlueStacks 5. Capture and input use raw ADB at
  `127.0.0.1:21503 + 10 * index`, so the ADB server must be able to reach that loopback
  port. Set `memu.memuc_path` if `memuc.exe` is not found through the Windows uninstall
  registry.
- **BlueStacks 5:** set `bluestacks.install_dir` (or rely on the `BlueStacks_nxt`
  registry key) and `bluestacks.conf_path` (or `DataDir`); the private ADB server defaults
  to port `5041` (`bluestacks.adb_server_port`).
- **BlueStacks Air:** set `bluestacks.conf_path` if the conf store is not under the default
  app data location. Air rewrites its ADB port on app launches; reconnect after a restart.
- **CLI:** `emuctl` without the extra exits 3 with `pip install 'emuctl[cli]'`. Run inside
  an event loop? Use `await emuctl.cli.amain(argv)` instead of the sync entry.
- **Errors:** stderr always carries `{"error": {"code", "exit", "message", "suggestion"}}`;
  key retries on `error.code`, not the exit number.

## Design

The behavioral contract is [CONTRACT.md](CONTRACT.md). The short version: selection is
static and refusal-before-import; adapters stay behind one port; the sync facade owns a
portal thread and must be closed.

## License

MIT. See [LICENSE](LICENSE).
