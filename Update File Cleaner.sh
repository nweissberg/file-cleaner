#!/bin/bash
set -euo pipefail

export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_APP="$SCRIPT_DIR/File Cleaner.app"
DEST_APP="/Applications/File Cleaner.app"
SIGN_SCRIPT="$SCRIPT_DIR/release/sign_app.sh"

if [[ ! -d "$SRC_APP" ]]; then
    printf 'App bundle not found: %s\n' "$SRC_APP" >&2
    exit 1
fi

# Close any running File Cleaner instance cleanly before replacing /Applications/File Cleaner.app
if pgrep -x "File Cleaner" >/dev/null 2>&1; then
    printf 'Closing running File Cleaner...\n'
    osascript -e 'tell application "File Cleaner" to quit' 2>/dev/null || true
    i=0
    while (( i < 60 )) && pgrep -x "File Cleaner" >/dev/null 2>&1; do
        sleep 0.1
        i=$((i + 1))
    done
    sleep 0.25
fi

# Recompile native launcher if Objective-C sources changed
LAUNCHER_BIN="$SRC_APP/Contents/MacOS/File Cleaner"
LAUNCHER_M="$SRC_APP/Contents/Resources/launcher.m"
GLASS_M="$SRC_APP/Contents/Resources/glass_views.m"
if [[ -f "$LAUNCHER_M" && -f "$GLASS_M" ]] && command -v clang >/dev/null 2>&1; then
    if [[ ! -f "$LAUNCHER_BIN" || "$LAUNCHER_M" -nt "$LAUNCHER_BIN" || "$GLASS_M" -nt "$LAUNCHER_BIN" ]]; then
        printf 'Rebuilding native launcher...\n'
        clang -fobjc-arc -O2 \
            -framework AppKit -framework QuickLookThumbnailing \
            -framework UniformTypeIdentifiers -framework QuartzCore \
            "$LAUNCHER_M" "$GLASS_M" -o "$LAUNCHER_BIN"
    fi
fi

# Sign workspace bundle and install into /Applications/File Cleaner.app
printf 'Signing and installing File Cleaner into /Applications...\n'
/bin/bash "$SIGN_SCRIPT" --install "$SRC_APP"

# Launch the updated app with a clean Chromium environment
unset QTWEBENGINE_CHROMIUM_FLAGS QTWEBENGINE_REMOTE_DEBUGGING
printf 'Opening %s...\n' "$DEST_APP"
/usr/bin/open "$DEST_APP"
printf 'Done!\n'
