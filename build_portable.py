"""Builds the portable, double-click-to-run distribution.

Produces dist/PolinaPolyBot/:
    - PolinaPolyBot.exe   tiny launcher (see packaging/launcher.py) --
                          the only thing PyInstaller-frozen
    - python_portable/    a full copy of the base CPython install this
                          project's .venv was created from, with its
                          Lib/site-packages replaced by .venv's own (i.e.
                          every pip dependency this app needs, already
                          installed -- nothing to `pip install` on the
                          receiving machine), minus dev-only tooling
                          (pytest, PyInstaller itself, etc.) and the
                          large parts of a normal CPython install that
                          are never touched at runtime (Doc/, Lib/test/)
    - app/                the real project source, verbatim, as plain
                          .py files -- NOT frozen/bundled. configs/*.py
                          stay user-editable exactly like a dev checkout
                          (see ui/config_writer.py), because nothing
                          about how they're imported changes: this is a
                          real interpreter running real files, just like
                          `python ui_main.py` in dev, only self-contained.
                          Excludes .env, logs/ contents, tests/, and this
                          repo's own dev/build files.

Then zips dist/PolinaPolyBot/ as PolinaPolyBot_portable.zip in the
project root.

Run from the project root: `python build_portable.py`
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist" / "PolinaPolyBot"
BUILD = ROOT / "build_pyinstaller"
ZIP_BASENAME = ROOT / "PolinaPolyBot_portable"

# Large parts of a normal CPython install never touched at runtime.
_BASE_PYTHON_EXCLUDE = shutil.ignore_patterns("Doc", "test", "__pycache__", "*.pyc")

# Dev-only tooling in .venv's site-packages that the shipped app never
# imports -- PyInstaller/pytest and their own dependency trees.
_SITE_PACKAGES_EXCLUDE_PREFIXES = (
    "pyinstaller",
    "_pyinstaller_hooks_contrib",
    "pytest",
    "_pytest",
    "pluggy",
    "iniconfig",
    "altgraph",
    "pefile",
    "pywin32_ctypes",
    "win32ctypes",
)

# This repo's own dev/build files -- not part of the shipped app.
# data_analysis is the standalone offline Telonex dataset pipeline (see
# CLAUDE.md: "not part of the live trading path") -- its telonex_data/
# raw dataset alone is ~1.2GB, which was silently bloating every portable
# build to ~1GB before this was added.
# "*PolinaPolyBot_portable.zip" (wildcard, not an exact name) also catches
# manually renamed/versioned copies of a previous build (e.g. "18.1
# PolinaPolyBot_portable.zip") sitting in the project root -- an exact-name
# match previously missed these and shipped a full nested copy of the last
# build inside the new one.
_APP_EXCLUDE = shutil.ignore_patterns(
    ".venv", ".git", ".gitignore", ".env", "tests", "logs",
    ".idea", ".claude", ".pytest_cache",
    "packaging", "build_pyinstaller", "dist", "data_analysis",
    "build_portable.py", "trade_history_debug.txt",
    "*PolinaPolyBot_portable.zip", "PolinaPolyBot_portable",
    "__pycache__", "*.pyc",
)


def base_python_dir() -> Path:
    """The real CPython install .venv was created from (pyvenv.cfg's
    `home`) -- .venv itself only holds pip-installed packages plus a
    shim, not the full stdlib/tcl/DLLs a standalone interpreter needs.
    """
    cfg_text = (ROOT / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8")
    for line in cfg_text.splitlines():
        if line.strip().startswith("home"):
            return Path(line.split("=", 1)[1].strip())
    raise RuntimeError("Could not find 'home' in .venv/pyvenv.cfg")


def build_python_portable() -> None:
    target = DIST / "python_portable"
    shutil.copytree(base_python_dir(), target, ignore=_BASE_PYTHON_EXCLUDE)

    site_packages = target / "Lib" / "site-packages"
    shutil.rmtree(site_packages, ignore_errors=True)
    shutil.copytree(
        ROOT / ".venv" / "Lib" / "site-packages",
        site_packages,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    for entry in list(site_packages.iterdir()):
        if entry.name.lower().startswith(_SITE_PACKAGES_EXCLUDE_PREFIXES):
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()


def build_app_source() -> None:
    shutil.copytree(ROOT, DIST / "app", ignore=_APP_EXCLUDE)
    (DIST / "app" / "logs").mkdir(exist_ok=True)


def build_launcher_exe() -> None:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",
        "--windowed",
        "--name", "PolinaPolyBot",
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(BUILD),
        "--noconfirm",
        str(ROOT / "packaging" / "launcher.py"),
    ]
    subprocess.run(cmd, cwd=ROOT, check=True)


def main() -> None:
    if DIST.exists():
        shutil.rmtree(DIST)
    if BUILD.exists():
        shutil.rmtree(BUILD)
    DIST.mkdir(parents=True)

    build_python_portable()
    build_app_source()
    build_launcher_exe()

    zip_file = ZIP_BASENAME.with_suffix(".zip")
    if zip_file.exists():
        zip_file.unlink()
    shutil.make_archive(str(ZIP_BASENAME), "zip", root_dir=DIST.parent, base_dir=DIST.name)

    print(f"Built: {zip_file}")


if __name__ == "__main__":
    main()
