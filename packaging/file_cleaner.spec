# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller one-folder spec for File Cleaner (Windows & Linux)."""

import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
APP_RES = ROOT / "File Cleaner.app" / "Contents" / "Resources"
IMAGINY_RES = ROOT / "File Cleaner.app" / "Contents" / "Helpers" / "Imaginy 3D Preview.app" / "Contents" / "Resources"

datas = []

# Bundle all Python modules and data directories under resources/
for item in APP_RES.iterdir():
    if item.name in ("__pycache__", ".DS_Store", "launcher.m", "glass_views.m"):
        continue
    if item.is_file() and item.suffix in (".py", ".icns", ".png", ".ico"):
        datas.append((str(item), "resources"))
    elif item.is_dir() and item.name in ("exr", "location_map", "Third-Party Notices"):
        datas.append((str(item), f"resources/{item.name}"))

# Bundle Imaginy 3D helper scripts
for name in ("server.py", "imaginy_preview.py", "supported_formats.py"):
    src = IMAGINY_RES / name
    if src.is_file():
        datas.append((str(src), "helpers/imaginy"))

# Bundle Imaginy static web export (required for 3D preview)
imaginy_static = os.environ.get("IMAGINY_STATIC_DIR", "").strip()
if imaginy_static:
    static_path = Path(imaginy_static).resolve()
    if (static_path / "3dworld" / "embed" / "preview.html").is_file():
        datas.append((str(static_path / "3dworld" / "embed" / "preview.html"), "helpers/imaginy/imaginy-static/3dworld/embed"))
        for rel in ("_next/static", "hdri", "matcaps", "workers", "image/engine", "image/icon"):
            src_dir = static_path / rel
            if src_dir.is_dir():
                datas.append((str(src_dir), f"helpers/imaginy/imaginy-static/{rel}"))

binaries = []
model_import_bin = os.environ.get("MODEL_IMPORT_BIN", "").strip()
if model_import_bin and Path(model_import_bin).is_file():
    binaries.append((model_import_bin, "helpers"))

hiddenimports = [
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    "PySide6.QtNetwork",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtPrintSupport",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "pygments",
    "pygments.lexers",
    "pygments.styles",
    "cryptography.hazmat.primitives.ciphers",
    "cryptography.hazmat.primitives.ciphers.aead",
]

if os.name == "nt":
    hiddenimports.append("winpty")

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(APP_RES), str(IMAGINY_RES)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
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
    name="File Cleaner",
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
    name="File Cleaner",
)
