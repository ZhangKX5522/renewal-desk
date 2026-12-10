#!/bin/bash
set -eu
cd "$(dirname "$0")"
mkdir -p build
stage=$(mktemp -d "$PWD/build/.build-XXXXXX")
trap 'rm -rf -- "$stage"' EXIT
app="$stage/续签台.app"
resources="$app/Contents/Resources"
mkdir -p "$app/Contents/MacOS" "$resources"
cp Resources/Info.plist "$app/Contents/"
cp Resources/AppIcon.icns Tools/install_runtime.py "$resources/"
/usr/bin/ditto Backend "$resources/Backend"
/usr/bin/find "$resources/Backend" -type d -name __pycache__ -prune -exec rm -rf {} +
/usr/bin/xcrun swiftc -O -parse-as-library -target "$(uname -m)-apple-macos14.0" Sources/*.swift -o "$app/Contents/MacOS/SignWatch"
/usr/bin/codesign --force --sign - --timestamp=none "$app"
/usr/bin/codesign --verify --deep --strict "$app"
if [[ -d build/续签台.app ]]; then
    mv build/续签台.app "$stage/previous.app"
fi
mv "$app" build/续签台.app
echo "$PWD/build/续签台.app"
