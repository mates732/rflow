#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
if [[ "$(uname -m)" != "arm64" ]]; then
  echo "Build this DMG on an Apple Silicon Mac (arm64)." >&2
  exit 1
fi
BUILD="${RFLOW_BUILD_DIR:-$ROOT/build/macos}"
APP="$BUILD/R Flow.app"
ICONSET="$BUILD/RFlow.iconset"
DIST="${RFLOW_DIST_DIR:-$ROOT/dist}"
DMG_NAME="${RFLOW_DMG_NAME:-R-Flow-Apple-Silicon.dmg}"
DMG="$DIST/$DMG_NAME"

mkdir -p "$BUILD" "$APP/Contents/MacOS" "$APP/Contents/Resources" "$DIST"
cp "$ROOT/desktop/macos/Info.plist.in" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :SellbirdProjectRoot $ROOT" "$APP/Contents/Info.plist"

swiftc -parse-as-library -O -framework AppKit -framework SwiftUI -framework WebKit \
  "$ROOT/desktop/macos/SellbirdApp.swift" -o "$APP/Contents/MacOS/RFlow"
swift "$ROOT/desktop/macos/make_icon.swift" "$ICONSET"
iconutil --convert icns --output "$APP/Contents/Resources/RFlow.icns" "$ICONSET"
codesign --force --deep --sign - "$APP"

STAGE="$(mktemp -d "$BUILD/dmg-stage.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
ditto "$APP" "$STAGE/R Flow.app"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "R Flow" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
echo "Created $DMG"
