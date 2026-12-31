from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "src" / "emuctl"

# §6 module layout, plus the package __init__ files and shipped data.
EXPECTED: tuple[str, ...] = (
    "__init__.py",
    "port.py",
    "errors.py",
    "timing.py",
    "waits.py",
    "png.py",
    "log.py",
    "_proc.py",
    "_serials.py",
    "_identification.py",
    "_discovery.py",
    "_platforms.py",
    "_adb.py",
    "_sync.py",
    "_vendor_adb.py",
    "fast.py",
    "py.typed",
    "resources/.gitkeep",
    "config/__init__.py",
    "config/model.py",
    # §5's CLI lives in-tree behind the [cli] extra; `_exitmap.py` is named by §2/§5 itself.
    "cli/__init__.py",
    "cli/_exitmap.py",
    "cli/_options.py",
    "cli/_render.py",
    "cli/_commands.py",
    "cli/_device.py",
    "backends/__init__.py",
    "backends/_registry.py",
    "backends/adb.py",
    "backends/memu.py",
    "backends/google_play.py",
    "backends/bluestacks/__init__.py",
    "backends/bluestacks/air.py",
    "backends/bluestacks/bs5.py",
    "backends/bluestacks/_conf.py",
    "backends/bluestacks/_meta.py",
    "backends/bluestacks/_paths.py",
)


def _actual_files() -> set[str]:
    return {
        path.relative_to(ROOT).as_posix()
        for path in ROOT.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


def test_layout_tree_matches_contract() -> None:
    missing = [name for name in EXPECTED if not (ROOT / name).exists()]
    assert missing == [], f"layout drifted from CONTRACT §6; missing: {missing}"


def test_layout_has_no_unlisted_files() -> None:
    extra = sorted(_actual_files() - set(EXPECTED))
    assert extra == [], f"layout has unlisted files: {extra}"
