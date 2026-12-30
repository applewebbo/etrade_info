#!/bin/bash
# Build Etrade Portfolio.app and EtradePortfolio-macOS.zip for macOS distribution.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT_DIR="${1:-$PROJECT_ROOT/dist}"

cd "$PROJECT_ROOT"

APP_VERSION=$(uv run python -c "from releases import RELEASES; print(RELEASES[0]['version'])")

APP_DIR="$OUT_DIR/Etrade Portfolio.app"
CONTENTS_DIR="$APP_DIR/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RESOURCES_DIR="$CONTENTS_DIR/Resources"
BUNDLED_APP_DIR="$RESOURCES_DIR/app"
ZIP_PATH="$OUT_DIR/EtradePortfolio-macOS.zip"

rm -rf "$APP_DIR" "$ZIP_PATH"
mkdir -p "$MACOS_DIR" "$BUNDLED_APP_DIR"

# 1. Generate AppIcon.icns from static/images/app-icon.png
TMP_ICON_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_ICON_DIR"' EXIT

BASE_PNG="$PROJECT_ROOT/static/images/app-icon.png"
ICONSET_DIR="$TMP_ICON_DIR/AppIcon.iconset"
mkdir -p "$ICONSET_DIR"

for sz in 16 32 128 256 512; do
    sips -z "$sz" "$sz" "$BASE_PNG" --out "$ICONSET_DIR/icon_${sz}x${sz}.png" >/dev/null
    dbl=$((sz * 2))
    sips -z "$dbl" "$dbl" "$BASE_PNG" --out "$ICONSET_DIR/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET_DIR" -o "$RESOURCES_DIR/AppIcon.icns"

# 2. Write Info.plist
cat > "$CONTENTS_DIR/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>Etrade Portfolio</string>
    <key>CFBundleDisplayName</key>
    <string>Etrade Portfolio</string>
    <key>CFBundleIdentifier</key>
    <string>com.webbo.etrade-info</string>
    <key>CFBundleVersion</key>
    <string>${APP_VERSION}</string>
    <key>CFBundleShortVersionString</key>
    <string>${APP_VERSION}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleExecutable</key>
    <string>Etrade Portfolio</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>LSMinimumSystemVersion</key>
    <string>13.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
PLIST

# 3. Pre-build Tailwind CSS and copy runtime files into Contents/Resources/app
uv run python app.py tailwind build

rsync -a \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    templates static migrations "$BUNDLED_APP_DIR/"

for f in *.py; do
    [ "$f" = "conftest.py" ] && continue
    cp "$f" "$BUNDLED_APP_DIR/"
done

cp pyproject.toml uv.lock .python-version "$BUNDLED_APP_DIR/"

# 4. Write setup helper script and compile universal Mach-O launcher
cat > "$RESOURCES_DIR/launch_setup.sh" <<'SETUP'
#!/bin/bash
set -euo pipefail

APP_BUNDLE="${ETRADE_APP_BUNDLE:?}"
APP_DIR="$APP_BUNDLE/Contents/Resources/app"
DATA_DIR="${ETRADE_DATA_DIR:-$HOME/.etrade_info}"
VENV_DIR="${UV_PROJECT_ENVIRONMENT:-$DATA_DIR/.venv}"
LOG_FILE="$DATA_DIR/etrade_info.log"
HASH_FILE="$DATA_DIR/.uv_lock_hash"
RUNTIME_FILE="$DATA_DIR/.python_runtime"

DIALOG_PID=""
cleanup_dialog() {
    if [ -n "$DIALOG_PID" ]; then
        kill "$DIALOG_PID" 2>/dev/null || true
    fi
}
trap cleanup_dialog EXIT

mkdir -p "$DATA_DIR"
cd "$APP_DIR"

if ! command -v uv &>/dev/null; then
    osascript -e 'display notification "Installazione di uv in corso. Etrade Portfolio si aprirà automaticamente al termine." with title "Etrade Portfolio"' || true
    curl -LsSf https://astral.sh/uv/install.sh | sh >> "$LOG_FILE" 2>&1
fi

LOCK_HASH="$(cat uv.lock .python-version | shasum -a 256 | awk '{print $1}')"
PREV_HASH=""
if [ -f "$HASH_FILE" ]; then
    PREV_HASH="$(cat "$HASH_FILE")"
fi

NEED_SYNC=0
if [ ! -d "$VENV_DIR" ] || [ "$LOCK_HASH" != "$PREV_HASH" ]; then
    NEED_SYNC=1
fi

if [ "$NEED_SYNC" -eq 1 ]; then
    osascript -e 'display dialog "Configurazione o aggiornamento dipendenze in corso.\nEtrade Portfolio si aprirà automaticamente al termine del processo." with title "Etrade Portfolio" buttons {"Nascondi"} default button "Nascondi" with icon note' >/dev/null 2>&1 &
    DIALOG_PID=$!
    uv sync --no-dev --quiet >> "$LOG_FILE" 2>&1
    uv run --no-dev python app.py migrate --run-syncdb >> "$LOG_FILE" 2>&1
    echo "$LOCK_HASH" > "$HASH_FILE"
    cleanup_dialog
    DIALOG_PID=""
fi

LIBPYTHON=""
VENV_PYTHON=""
if [ -f "$RUNTIME_FILE" ]; then
    LIBPYTHON="$(sed -n '1p' "$RUNTIME_FILE")"
    VENV_PYTHON="$(sed -n '2p' "$RUNTIME_FILE")"
fi

if [ "$NEED_SYNC" -eq 1 ] || [ -z "$LIBPYTHON" ] || [ ! -f "$LIBPYTHON" ] || [ -z "$VENV_PYTHON" ] || [ ! -x "$VENV_PYTHON" ]; then
    uv run --no-dev python -c '
import os, sys, sysconfig
libdir = sysconfig.get_config_var("LIBDIR") or ""
ldlib = sysconfig.get_config_var("LDLIBRARY") or ""
print(os.path.join(libdir, ldlib))
print(sys.executable)
' > "$RUNTIME_FILE" 2>> "$LOG_FILE"
fi
SETUP

chmod +x "$RESOURCES_DIR/launch_setup.sh"

clang -arch arm64 -arch x86_64 -Wall -Wextra -Werror -O2 \
    "$SCRIPT_DIR/macos_launcher.c" -o "$MACOS_DIR/Etrade Portfolio"
chmod +x "$MACOS_DIR/Etrade Portfolio"
codesign --force --deep --sign - "$APP_DIR"

# 5. Create distributable zip for GitHub Releases
mkdir -p "$OUT_DIR"
ditto -c -k --sequesterRsrc --keepParent "$APP_DIR" "$ZIP_PATH"

echo "Built: $APP_DIR"
echo "Archive: $ZIP_PATH"
