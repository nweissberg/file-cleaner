<<<<<<< HEAD
# file-cleaner
Desktop file explorer, disk usage scanner and previewer with Imaginy 3D integration.
=======
# File Cleaner

A fast, cross-platform desktop storage browser, rich file previewer, embedded web browser, AI assistant, and 3D model viewer built with Python and PySide6 — available for **macOS**, **Windows**, and **Linux**.

---

## Highlights

- **Fast Storage Browser & Duplicate Finder** — Multi-tab folder navigation, background size scanning with persistent cache, visual storage bar, and duplicate file detection.
- **Rich Inline Preview Panel** — Zoomable images & GIFs, multi-page PDFs, syntax-highlighted code & structured data, archives, EXR textures, audio/video playback, EXIF metadata, and interactive **Imaginy 3D** model/scene previews (`.glb`, `.gltf`, `.obj`, `.fbx`, `.stl`, `.3mf`, `.ply`, `.spz`, `.splat`, `.gcode`).
- **Embedded Terminal Drawer** — Full interactive VT100/xterm-256color terminal tabs using POSIX PTY on macOS & Linux and native **ConPTY** (`PowerShell`) on Windows.
- **Built-in Chromium Browser & Chrome Sync** — Tabbed Qt WebEngine browser with PiP video/audio, TOTP authenticator, MCP bridge, and local Chrome cookie import (Keychain on macOS, DPAPI on Windows, Secret Service on Linux).
- **AI Chat & Project Editor** — Integrated AI chat panel, live code/project editor, and notification center.
- **Per-User PIN Gate & Folder Access** — Optional launch PIN lock and remembered folder permissions across sessions.

---

## Installation

Download the latest installer for your operating system from the [GitHub Releases](../../releases) page:

| Platform | Architecture | Installer | Notes |
| --- | --- | --- | --- |
| **macOS** | Apple Silicon (`arm64`) | `File-Cleaner-Apple-Silicon.dmg` | Drag **File Cleaner** (and optional **Imaginy 3D Preview**) to Applications. Ad-hoc signed; if Gatekeeper blocks first launch, use **System Settings → Privacy & Security → Open Anyway**. |
| **Windows** | x64 | `File Cleaner Setup.exe` | Inno Setup installer with Start Menu shortcut, uninstaller, ConPTY terminal, and Imaginy 3D Preview. |
| **Linux** | x64 (`amd64`) | `file-cleaner_<ver>_amd64.deb` | Installs to `/opt/file-cleaner`, adds a desktop entry, and links `/usr/bin/file-cleaner`. |
| **Linux (Universal)** | x64 | `File Cleaner.AppImage` | `chmod +x "File Cleaner.AppImage"` and run directly. |

---

## Project Layout

```text
File Cleaner/
├── File Cleaner.app/
│   └── Contents/
│       ├── Resources/          # PySide6 application modules & assets
│       ├── Helpers/            # Embedded Imaginy 3D Preview helper
│       └── MacOS/              # Native macOS launcher & preview binaries
├── native/                     # C++ Assimp Model Import helper (CMake + macOS build)
├── packaging/                  # PyInstaller specs, Windows Inno Setup, Linux .deb/AppImage scripts
├── release/                    # macOS Apple Silicon DMG builder & signing scripts
├── store/                      # App Store entitlements & helper shims
├── .github/workflows/          # GitHub Actions release pipeline (Windows & Linux)
└── Publish File Cleaner to GitHub.command
```

---

## Building from Source

### macOS (Apple Silicon DMG)

Requires Xcode Command Line Tools, Python.org Python 3.13, PySide6 (with Qt WebEngine & Qt PDF), PyObjC, and the Imaginy static web export:

```sh
/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
  release/build_dmg.py --output release/File-Cleaner-Apple-Silicon.dmg
```

### Windows & Linux (Local or GitHub Actions)

1. Install Python 3.13 and the platform requirements:
   - Windows: `pip install -r packaging/requirements-windows.txt`
   - Linux: `pip install -r packaging/requirements-linux.txt`
2. Build the native `Model Import` binary with CMake:
   ```sh
   tar -xzf native/vendor/assimp-6.0.6-source.tar.gz -C build/assimp-src
   cmake -S native -B build/model-import -DCMAKE_BUILD_TYPE=Release -DASSIMP_SOURCE_DIR="$PWD/build/assimp-src/assimp-6.0.6"
   cmake --build build/model-import --parallel
   ```
3. Build the frozen bundles with PyInstaller:
   ```sh
   IMAGINY_STATIC_DIR=/path/to/imaginy-static pyinstaller --noconfirm packaging/file_cleaner.spec
   IMAGINY_STATIC_DIR=/path/to/imaginy-static pyinstaller --noconfirm packaging/imaginy_preview.spec
   ```
4. Package:
   - Windows: `iscc /DAppVersion=1.1.0 packaging/windows/file_cleaner.iss`
   - Linux: `./packaging/linux/build_linux_packages.sh 1.1.0`

### Automated GitHub Release

Double-click **`Publish File Cleaner to GitHub.command`** on macOS. It will:
1. Authenticate `gh` if needed.
2. Create the private `nweissberg/file-cleaner` repository and push `main`.
3. Archive and upload `imaginy-static.tar.gz` and the macOS DMG to release `v1.1.0`.
4. Push tag `v1.1.0` to trigger `.github/workflows/release.yml`, which automatically builds and attaches the Windows `.exe` and Linux `.deb` / `.AppImage` installers.

---

## Third-Party Notices

Bundled third-party licenses (Assimp, Draco, Three.js, fflate, Leaflet, Pygments, Qt/PySide6, Python) are included in `File Cleaner.app/Contents/Resources/Third-Party Notices/`.
>>>>>>> 4b64c47 (Update File Cleaner release files and documentation)
