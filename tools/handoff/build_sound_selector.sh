#!/bin/sh
# Build an optional, separately permissioned Sound selector from repository source.
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 '/absolute/path/AirPods Handoff Sound.app'" >&2
    exit 2
fi

app=$1
case "$app" in
    /*.app) ;;
    *) echo "Specify an absolute destination ending in .app" >&2; exit 2 ;;
esac
if [ -e "$app" ] || [ -L "$app" ]; then
    echo "Destination already exists" >&2
    exit 2
fi

source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
parent=$(dirname -- "$app")
mkdir -p "$parent"
stage=$(mktemp -d "$parent/.handoff-sound.XXXXXX")
trap 'rm -rf -- "$stage"' EXIT
bundle="$stage/AirPods Handoff Sound.app"
mkdir -p "$bundle/Contents/MacOS"
executable="$bundle/Contents/MacOS/AirPods Handoff Sound"
cat > "$bundle/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key>
  <string>org.usbpods.handoff.sound-selector</string>
  <key>CFBundleExecutable</key>
  <string>AirPods Handoff Sound</string>
  <key>CFBundleName</key>
  <string>AirPods Handoff Sound</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSUIElement</key>
  <true/>
</dict>
</plist>
PLIST
swiftc -D HANDOFF_SOUND_SELECTOR -warnings-as-errors "$source_dir/mac_host.swift" \
    -framework CoreAudio -framework IOBluetooth -framework AppKit \
    -framework ApplicationServices -o "$executable"
codesign --force --sign "${HANDOFF_SIGNING_IDENTITY:--}" "$bundle"
codesign --verify --strict "$bundle"
"$executable" self-test
mv -n "$bundle" "$app"
if [ -e "$bundle" ]; then
    echo "Destination appeared during build" >&2
    exit 2
fi
printf '%s\n' "$app/Contents/MacOS/AirPods Handoff Sound"
