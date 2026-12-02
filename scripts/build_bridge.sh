#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
build="$root/.build"
app="$build/TimePlannerBridge.app"
mkdir -p "$build/module-cache"
stage="$(mktemp -d "$build/bridge.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
bundle="$stage/TimePlannerBridge.app"
mkdir -p "$bundle/Contents/MacOS"
cp "$root/native/Info.plist" "$bundle/Contents/Info.plist"
xcrun swiftc -O -warnings-as-errors -target "$(uname -m)-apple-macosx14.0" \
    -module-cache-path "$build/module-cache" "$root"/native/*.swift \
    -o "$bundle/Contents/MacOS/TimePlannerBridge"
/usr/bin/codesign --force --sign - \
    -r '=designated => identifier "local.timeplanner.bridge"' "$bundle"
/usr/bin/codesign --verify --strict "$bundle"
if [[ -e "$app" ]]; then
    mv "$app" "$stage/previous.app"
fi
if ! mv "$bundle" "$app"; then
    if [[ -e "$stage/previous.app" ]]; then mv "$stage/previous.app" "$app"; fi
    exit 1
fi
printf '%s\n' "$app"
