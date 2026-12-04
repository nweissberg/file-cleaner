"""Cross-platform entry point for frozen (PyInstaller) File Cleaner builds."""

from __future__ import annotations

import os
from pathlib import Path
import runpy
import sys


def _setup_paths() -> None:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        resources = base / "resources"
        if resources.is_dir():
            sys.path.insert(0, str(resources))
        sys.path.insert(0, str(base))
    else:
        repo_root = Path(__file__).resolve().parent.parent
        resources = repo_root / "File Cleaner.app" / "Contents" / "Resources"
        if resources.is_dir():
            sys.path.insert(0, str(resources))


def main() -> None:
    _setup_paths()
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    runpy.run_module("file_cleaner", run_name="__main__")


if __name__ == "__main__":
    main()
