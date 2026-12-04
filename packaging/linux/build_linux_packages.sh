#!/usr/bin/env bash
set -euo pipefail

VERSION="${1:-1.1.0}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DIST_DIR="$ROOT/dist"
OUT_DIR="$ROOT/dist"

if [[ ! -d "$DIST_DIR/File Cleaner" ]]; then
    echo "Missing PyInstaller output: $DIST_DIR/File Cleaner" >&2
    exit 1
fi

# --- 1. Build .deb package ---
DEB_STAGE="$(mktemp -d)"
trap 'rm -rf "$DEB_STAGE"' EXIT

mkdir -p "$DEB_STAGE/DEBIAN"
mkdir -p "$DEB_STAGE/opt/file-cleaner"
mkdir -p "$DEB_STAGE/usr/bin"
mkdir -p "$DEB_STAGE/usr/share/applications"

cp -a "$DIST_DIR/File Cleaner/." "$DEB_STAGE/opt/file-cleaner/"
if [[ -d "$DIST_DIR/Imaginy 3D Preview" ]]; then
    mkdir -p "$DEB_STAGE/opt/file-cleaner/imaginy-3d-preview"
    cp -a "$DIST_DIR/Imaginy 3D Preview/." "$DEB_STAGE/opt/file-cleaner/imaginy-3d-preview/"
fi

ln -sf "/opt/file-cleaner/File Cleaner" "$DEB_STAGE/usr/bin/file-cleaner"

cat > "$DEB_STAGE/usr/share/applications/file-cleaner.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=File Cleaner
Comment=Cross-platform storage browser and file previewer
Exec=/usr/bin/file-cleaner %F
Terminal=false
Categories=Utility;FileManager;
EOF

cat > "$DEB_STAGE/DEBIAN/control" <<EOF
Package: file-cleaner
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: amd64
Maintainer: nyco3d
Description: File Cleaner storage browser, file previewer, and 3D viewer
EOF

DEB_OUT="$OUT_DIR/file-cleaner_${VERSION}_amd64.deb"
dpkg-deb --build --root-owner-group "$DEB_STAGE" "$DEB_OUT"
echo "Built $DEB_OUT"

# --- 2. Build AppImage ---
APPDIR="$DEB_STAGE/AppDir"
mkdir -p "$APPDIR/usr/bin"
cp -a "$DIST_DIR/File Cleaner/." "$APPDIR/usr/bin/"
if [[ -d "$DIST_DIR/Imaginy 3D Preview" ]]; then
    mkdir -p "$APPDIR/usr/bin/imaginy-3d-preview"
    cp -a "$DIST_DIR/Imaginy 3D Preview/." "$APPDIR/usr/bin/imaginy-3d-preview/"
fi

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "${0}")")"
exec "$HERE/usr/bin/File Cleaner" "$@"
EOF
chmod +x "$APPDIR/AppRun"

cat > "$APPDIR/file-cleaner.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=File Cleaner
Exec=File Cleaner
Icon=file-cleaner
Categories=Utility;FileManager;
EOF

# Minimal 1x1 PNG placeholder icon if none provided
python3 -c '
import base64
from pathlib import Path
Path("'"$APPDIR"'/file-cleaner.png").write_bytes(
    base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
)
'

APPIMAGETOOL="${APPIMAGETOOL:-appimagetool}"
if ! command -v "$APPIMAGETOOL" >/dev/null 2>&1; then
    APPIMAGETOOL="$DEB_STAGE/appimagetool.AppImage"
    curl -fsSL -o "$APPIMAGETOOL" \
        "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"
    chmod +x "$APPIMAGETOOL"
fi

ARCH=x86_64 "$APPIMAGETOOL" --appimage-extract-and-run "$APPDIR" "$OUT_DIR/File Cleaner.AppImage"
echo "Built $OUT_DIR/File Cleaner.AppImage"
