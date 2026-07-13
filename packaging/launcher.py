"""Tiny double-click launcher for the portable distribution.

Compiled by build_portable.py into PolinaPolyBot.exe, sitting at the root
of the portable folder next to python_portable/ (a full bundled Python
interpreter + all pip dependencies) and app/ (the real, unfrozen project
source -- ui_main.py, main.py, configs/, etc., completely unmodified).

This is the ONLY thing frozen. It does nothing but find the bundled
pythonw.exe and hand it off to run app/ui_main.py with the right working
directory, then exit immediately -- the actual app runs as plain .py
files under a real interpreter, exactly like `python ui_main.py` in dev,
so none of the app's own code needs to know or care it's "packaged" at
all (no frozen-import/hidden-import concerns, no special-casing for
configs/ being user-editable -- it already is, since nothing bundles it).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(sys.executable).resolve().parent
PYTHONW = BASE_DIR / "python_portable" / "pythonw.exe"
APP_DIR = BASE_DIR / "app"


def main() -> None:
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    subprocess.Popen(
        [str(PYTHONW), str(APP_DIR / "ui_main.py")],
        cwd=str(APP_DIR),
        creationflags=creationflags,
    )


if __name__ == "__main__":
    main()
