#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
test -s Core/libVPlus.a || { echo "Run prepare.sh first"; exit 1; }
xcodebuild -project V2Plus.xcodeproj -scheme V2Plus -configuration Release -destination 'generic/platform=iOS' -archivePath "$PWD/V2Plus.xcarchive" -allowProvisioningUpdates archive
open -a Xcode "$PWD/V2Plus.xcarchive"
