#!/bin/bash
# Build "Duck Bridge.app": a double-clickable app that starts the bridge and shows its window.
#
#   scripts/make-mac-app.sh                 # into ~/Applications
#   scripts/make-mac-app.sh /Applications   # or anywhere else
#
# The app is a thin launcher around this checkout: it runs this checkout's Python on this checkout's
# code, with everything taken from duck-bridge.toml here. Move or delete the checkout and the app must
# be built again. Its output goes to ~/Library/Logs/duck-bridge.log.
#
# Keys are never written into the app. An app started from the Finder does not see your shell's
# variables, so the launcher reads them from ~/.duck-bridge.env if that file exists:
#
#   MODEL_API_KEY=...            # Meta Model API key, for Muse
#   DUCK_BRIDGE_MCP_TOKEN=...    # token for the MCP server (needed for public mode)
#
# Keep that file private:  chmod 600 ~/.duck-bridge.env
set -euo pipefail

# The launcher ends in `exec`: the process macOS started becomes Python itself, so the Dock icon, the
# window and the permissions all belong to one program. Start-up failures are shown by Python (--app).
# The two paths are written once with %q and the rest is a quoted heredoc, so a folder name with a
# quote, a space or a $ in it stays one plain string. The folder goes to osascript as an argument.
write_launcher() {   # repo, python, file to write
    {
        echo '#!/bin/bash'
        printf 'REPO=%q\nPY=%q\n' "$1" "$2"
        cat <<'LAUNCH'
cd "$REPO" 2>/dev/null || {
    osascript -e 'on run argv' \
        -e 'display alert "Duck Bridge cannot start" message ("Its folder is gone: " & item 1 of argv & ". Build the app again from the new place (scripts/make-mac-app.sh).")' \
        -e 'end run' "$REPO"
    exit 1
}
mkdir -p "$HOME/Library/Logs"
if [ -f "$HOME/.duck-bridge.env" ]; then set -a; . "$HOME/.duck-bridge.env"; set +a; fi
export PYTHONUNBUFFERED=1
exec "$PY" -m duck_bridge.cli --window --app >> "$HOME/Library/Logs/duck-bridge.log" 2>&1
LAUNCH
    } > "$3"
}
[ "${BASH_SOURCE[0]}" = "$0" ] || return 0   # sourced (by a test): only define write_launcher

[ "$(uname)" = "Darwin" ] || { echo "this builds a macOS app; run it on the Mac" >&2; exit 1; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"
UV="$(command -v uv || true)"
[ -n "$UV" ] || { echo "uv is not on PATH; install it first (https://docs.astral.sh/uv/)" >&2; exit 1; }
DEST="${1:-$HOME/Applications}"
APP="$DEST/Duck Bridge.app"

echo "installing dependencies…"
(cd "$REPO" && "$UV" sync --extra voice --quiet)   # now, so the first launch does not sit there downloading
PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || { echo "no Python at $PY after uv sync" >&2; exit 1; }
"$PY" -c "import webview, duck_bridge" || { echo "the environment is incomplete (pywebview or duck_bridge will not import)" >&2; exit 1; }

mkdir -p "$DEST"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

# icon: one 1024 px PNG into the sizes macOS wants
SET="$(mktemp -d)/icon.iconset"; mkdir -p "$SET"
for size in 16 32 128 256 512; do
    sips -z $size $size "$REPO/assets/icon-1024.png" --out "$SET/icon_${size}x${size}.png" >/dev/null
    sips -z $((size * 2)) $((size * 2)) "$REPO/assets/icon-1024.png" --out "$SET/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$SET" -o "$APP/Contents/Resources/icon.icns"

VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml" | head -1)"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Duck Bridge</string>
  <key>CFBundleDisplayName</key><string>Duck Bridge</string>
  <key>CFBundleIdentifier</key><string>local.duck-bridge</string>
  <key>CFBundleExecutable</key><string>duck-bridge</string>
  <key>CFBundleIconFile</key><string>icon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${VERSION:-0.1.0}</string>
  <key>CFBundleVersion</key><string>${VERSION:-0.1.0}</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSRequiresAquaSystemAppearance</key><false/>
  <key>NSMicrophoneUsageDescription</key><string>Duck Bridge sends your voice to Muse when you start a voice session.</string>
</dict></plist>
PLIST

write_launcher "$REPO" "$PY" "$APP/Contents/MacOS/duck-bridge"
chmod +x "$APP/Contents/MacOS/duck-bridge"
codesign --force --sign - "$APP" >/dev/null 2>&1 || true   # ad-hoc: lets macOS remember the permissions you grant
touch "$APP"

echo "built:  $APP"
echo "target: $(grep -A2 '^\[app\]' "$REPO/duck-bridge.toml" | grep target || echo 'sim (default)')  (change it in the app under Settings)"
echo "keys:   ~/.duck-bridge.env $([ -f "$HOME/.duck-bridge.env" ] && echo '(found)' || echo '(not there yet; see the top of this script)')"
echo "log:    ~/Library/Logs/duck-bridge.log"
