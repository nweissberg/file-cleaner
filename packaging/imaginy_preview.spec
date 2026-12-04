# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller one-folder spec for standalone Imaginy 3D Preview (Windows & Linux)."""

import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
IMAGINY_RES = ROOT / "File Cleaner.app" / "Contents" / "Helpers" / "Imaginy 3D Preview.app" / "Contents" / "Resources"

datas = []
imaginy_static = os.environ.get("IMAGINY_STATIC_DIR", "").strip()
if imaginy_static:
    static_path = Path(imaginy_static).resolve()
    if (static_path / "3dworld" / "embed" / "preview.html").is_file():
        datas.append((str(static_path / "3dworld" / "embed" / "preview.html"), "imaginy-static/3dworld/embed"))
        for rel in ("_next/static", "hdri", "matcaps", "workers", "image/engine", "image/icon"):
            src_dir = static_path / rel
            if src_dir.is_dir():
                datas.append((str(src_dir), f"imaginy-static/{rel}"))

a = Analysis(
    [str(IMAGINY_RES / "imaginy_preview.py")],
    pathex=[str(IMAGINY_RES)],
    binaries=[],
    datas=datas,
    hiddenimports=["webview"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "test"],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Imaginy 3D Preview",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="Imaginy 3D Preview",
)
