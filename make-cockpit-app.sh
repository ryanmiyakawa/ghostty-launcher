#!/usr/bin/env bash
# Build "Agent Cockpit.app" into ~/Applications: a small native Cocoa app
# (macos/AgentCockpit.swift, WKWebView) that shows the dashboard at
# http://127.0.0.1:8457 in its own window. Being a real long-lived process, it
# gets a Dock running indicator, Dock clicks / re-launches focus (or reopen) the
# one window instead of spawning another, and Cmd-Q quits. External links and
# window.open() to non-localhost URLs go to the default browser.
#
# Idempotent: safe to re-run. Requires the Xcode command line tools (swiftc).
# No sudo, never touches /Applications. If the app is running it is quit,
# rebuilt in place (same path + bundle id, so Dock/Finder references keep
# working) and relaunched.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ASSETS_DIR="$REPO_DIR/assets"
SWIFT_SRC="$REPO_DIR/macos/AgentCockpit.swift"
APP_DIR="$HOME/Applications/Agent Cockpit.app"
BUNDLE_ID="com.rhmiyakawa.agent-cockpit"
EXE_NAME="AgentCockpit"
CONTENTS="$APP_DIR/Contents"
MACOS="$CONTENTS/MacOS"
RESOURCES="$CONTENTS/Resources"

echo "Building $APP_DIR"

# --- 0. Compile first, so a failed build never leaves a broken bundle --------
if ! xcrun --find swiftc >/dev/null 2>&1; then
  echo "ERROR: swiftc not found — install the Xcode command line tools (xcode-select --install)." >&2
  exit 1
fi
BUILD_TMP="$(mktemp -d)"
trap 'rm -rf "$BUILD_TMP"' EXIT
xcrun swiftc -O -target "$(uname -m)-apple-macos11.0" \
  -framework Cocoa -framework WebKit \
  "$SWIFT_SRC" -o "$BUILD_TMP/$EXE_NAME"

# Quit a running copy before replacing its bundle; relaunch it at the end.
WAS_RUNNING=0
if pgrep -f "$APP_DIR/Contents/MacOS/" >/dev/null 2>&1; then
  WAS_RUNNING=1
  osascript -e "tell application id \"$BUNDLE_ID\" to quit" >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do
    pgrep -f "$APP_DIR/Contents/MacOS/" >/dev/null 2>&1 || break
    sleep 0.25
  done
fi

# --- 1. Clean rebuild of the bundle skeleton ---------------------------------
rm -rf "$APP_DIR"
mkdir -p "$MACOS" "$RESOURCES"
cp "$BUILD_TMP/$EXE_NAME" "$MACOS/$EXE_NAME"

# --- 2. Info.plist ------------------------------------------------------------
cat > "$CONTENTS/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>            <string>Agent Cockpit</string>
    <key>CFBundleDisplayName</key>     <string>Agent Cockpit</string>
    <key>CFBundleIdentifier</key>      <string>$BUNDLE_ID</string>
    <key>CFBundleVersion</key>         <string>1.0</string>
    <key>CFBundleShortVersionString</key><string>2.0</string>
    <key>CFBundlePackageType</key>     <string>APPL</string>
    <key>CFBundleExecutable</key>      <string>$EXE_NAME</string>
    <key>CFBundleIconFile</key>        <string>AppIcon</string>
    <key>NSPrincipalClass</key>        <string>NSApplication</string>
    <key>LSMinimumSystemVersion</key>  <string>11.0</string>
    <key>LSUIElement</key>             <false/>
    <key>LSApplicationCategoryType</key><string>public.app-category.developer-tools</string>
    <key>NSHighResolutionCapable</key> <true/>
    <key>NSSupportsAutomaticTermination</key><false/>
    <key>NSSupportsSuddenTermination</key><false/>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key><true/>
        <key>NSAllowsArbitraryLoadsInWebContent</key><true/>
    </dict>
</dict>
</plist>
PLIST

# --- 3. App icon (.icns) from the 1024 (or 512) PNG ------------------------------------
if [ ! -f "$ASSETS_DIR/icon-512.png" ]; then
  echo "ERROR: $ASSETS_DIR/icon-512.png not found — run the icon generator first." >&2
  exit 1
fi

# Prefer the 1024 squircle master when present (crisper retina/@2x slots);
# fall back to the 512 for older asset sets.
MASTER="$ASSETS_DIR/icon-1024.png"
[ -f "$MASTER" ] || MASTER="$ASSETS_DIR/icon-512.png"

ICONSET="$(mktemp -d)/AppIcon.iconset"
mkdir -p "$ICONSET"
# Required iconset members, downscaled from the rounded master with sips.
sips -z 16 16     "$MASTER" --out "$ICONSET/icon_16x16.png"       >/dev/null
sips -z 32 32     "$MASTER" --out "$ICONSET/icon_16x16@2x.png"    >/dev/null
sips -z 32 32     "$MASTER" --out "$ICONSET/icon_32x32.png"       >/dev/null
sips -z 64 64     "$MASTER" --out "$ICONSET/icon_32x32@2x.png"    >/dev/null
sips -z 128 128   "$MASTER" --out "$ICONSET/icon_128x128.png"     >/dev/null
sips -z 256 256   "$MASTER" --out "$ICONSET/icon_128x128@2x.png"  >/dev/null
sips -z 256 256   "$MASTER" --out "$ICONSET/icon_256x256.png"     >/dev/null
sips -z 512 512   "$MASTER" --out "$ICONSET/icon_256x256@2x.png"  >/dev/null
sips -z 512 512   "$MASTER" --out "$ICONSET/icon_512x512.png"     >/dev/null
sips -z 1024 1024 "$MASTER" --out "$ICONSET/icon_512x512@2x.png"  >/dev/null
iconutil -c icns "$ICONSET" -o "$RESOURCES/AppIcon.icns"
rm -rf "$(dirname "$ICONSET")"

# Bump CFBundleVersion to a fresh timestamp so LaunchServices/IconServices see a
# NEW bundle version and drop their cached icon — otherwise a rebuilt .icns at
# the same version keeps serving the stale (old) dock/Finder icon.
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $(date +%Y%m%d%H%M%S)" \
  "$CONTENTS/Info.plist" >/dev/null 2>&1 || true

# --- 4. Ad-hoc code signature (keeps Gatekeeper/TCC happy for a local build) --
codesign -s - --force --deep "$APP_DIR"

# Nudge Finder/LaunchServices to pick up the new bundle + icon.
touch "$APP_DIR"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister \
  -f "$APP_DIR" >/dev/null 2>&1 || true

echo "✓ Built $APP_DIR"
if [ "$WAS_RUNNING" = 1 ]; then
  open "$APP_DIR"
  echo "  Relaunched (it was running)."
else
  echo "  Launch:  open \"$APP_DIR\""
fi
