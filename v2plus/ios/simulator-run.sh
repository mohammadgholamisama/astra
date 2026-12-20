#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
app="$PWD/DerivedData/Build/Products/Debug-iphonesimulator/V2Plus.app"
test -d "$app" || { echo "Build simulator first"; exit 1; }
identifier=$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$app/Info.plist")
runtime=$(xcrun simctl list runtimes -j | python3 -c 'import json,sys; items=[x for x in json.load(sys.stdin)["runtimes"] if x.get("isAvailable") and ".iOS-" in x["identifier"]]; print(items[-1]["identifier"] if items else "")')
test -n "$runtime" || { echo "Install the iOS simulator runtime first"; exit 1; }
device=$(xcrun simctl list devices -j | python3 -c 'import json,sys; items=json.load(sys.stdin)["devices"].get(sys.argv[1],[]); print(next((x["udid"] for x in items if x.get("isAvailable") and x["name"]=="v2Plus Test"),""))' "$runtime")
if [[ -z "$device" ]]; then
  type=$(xcrun simctl list devicetypes -j | python3 -c 'import json,sys; items=[x for x in json.load(sys.stdin)["devicetypes"] if x["name"].startswith("iPhone")]; print(next((x["identifier"] for x in items if x["name"]=="iPhone 17"),items[0]["identifier"]))')
  device=$(xcrun simctl create "v2Plus Test" "$type" "$runtime")
fi
xcrun simctl bootstatus "$device" -b
xcrun simctl install "$device" "$app"
xcrun simctl launch "$device" "$identifier"
if [[ -d "$DEVELOPER_DIR/../Applications/DeviceHub.app" ]]; then
  open "$DEVELOPER_DIR/../Applications/DeviceHub.app"
else
  open -a Simulator
fi
