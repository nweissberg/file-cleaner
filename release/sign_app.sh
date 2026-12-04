#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL=0
if [[ "${1:-}" == "--install" ]]; then
    INSTALL=1
    shift
fi
APP_PATH="${1:-$SCRIPT_DIR/../File Cleaner.app}"
IDENTITY="${SIGN_IDENTITY:-File Cleaner Local Signing}"
KEYCHAIN="${SIGN_KEYCHAIN:-$HOME/Library/Keychains/FileCleanerSigning.keychain-db}"
CODESIGN_ARGS=(--force --sign "$IDENTITY")

if [[ ! -d "$APP_PATH" ]]; then
    printf 'App bundle not found: %s\n' "$APP_PATH" >&2
    exit 1
fi

if [[ -f "$KEYCHAIN" ]]; then
    security unlock-keychain -p fc-local-sign "$KEYCHAIN" 2>/dev/null || true
    CODESIGN_ARGS+=(--keychain "$KEYCHAIN")
fi

if ! security find-identity -v -p codesigning ${KEYCHAIN:+"$KEYCHAIN"} | grep -Fq "\"$IDENTITY\""; then
    printf 'Code signing identity not found: %s\n' "$IDENTITY" >&2
    exit 1
fi

# Stage in /tmp so iCloud Drive / synced-folder extended attributes cannot interfere with codesign.
STAGE_DIR="$(mktemp -d /tmp/file-cleaner-sign.XXXXXX)"
trap 'rm -rf "$STAGE_DIR"' EXIT
STAGED_APP="$STAGE_DIR/$(basename "$APP_PATH")"

ditto --norsrc "$APP_PATH" "$STAGED_APP"

# Strip bytecode caches, Finder metadata, and extended attributes so sealed resources stay valid.
find "$STAGED_APP" \( -name "__pycache__" -o -name "*.pyc" -o -name ".DS_Store" \) -exec rm -rf {} +
/usr/bin/xattr -cr "$STAGED_APP" 2>/dev/null || true

# Sign nested native libraries and helper bundles inside-out.
while IFS= read -r -d '' bin; do
    /usr/bin/codesign "${CODESIGN_ARGS[@]}" "$bin"
done < <(find "$STAGED_APP/Contents/Helpers" -type f \( -name "*.so" -o -name "*.dylib" \) -print0 2>/dev/null)

while IFS= read -r -d '' helper_app; do
    /usr/bin/codesign "${CODESIGN_ARGS[@]}" "$helper_app"
done < <(find "$STAGED_APP/Contents/Helpers" -maxdepth 2 -type d -name "*.app" -print0 2>/dev/null)

for helper in "File Preview" "Model Import"; do
    if [[ -f "$STAGED_APP/Contents/MacOS/$helper" ]]; then
        /usr/bin/codesign "${CODESIGN_ARGS[@]}" "$STAGED_APP/Contents/MacOS/$helper"
    fi
done

/usr/bin/codesign "${CODESIGN_ARGS[@]}" "$STAGED_APP"
/usr/bin/codesign --verify --deep --strict --verbose=2 "$STAGED_APP"

if [[ "$INSTALL" -eq 1 ]]; then
    DEST="/Applications/$(basename "$APP_PATH")"
    rm -rf "$DEST"
    ditto --norsrc "$STAGED_APP" "$DEST"
    /usr/bin/xattr -cr "$DEST" 2>/dev/null || true
    /usr/bin/codesign --verify --deep --strict "$DEST"
    /System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/LaunchServices.framework/Versions/A/Support/lsregister -f "$DEST"
else
    rm -rf "$APP_PATH"
    ditto --norsrc "$STAGED_APP" "$APP_PATH"
    /System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/LaunchServices.framework/Versions/A/Support/lsregister -f "$APP_PATH"
fi
