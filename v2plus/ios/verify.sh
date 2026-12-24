#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
(cd Core && go test -count=1 -timeout 30s -v . && go build -buildmode=c-archive -o "$tmp/bridge.a" .)
swiftc -parse App/*.swift Shared/*.swift Tunnel/*.swift
swiftc App/Subscription.swift Shared/NetworkWatch.swift Shared/Feed.swift Shared/Quality.swift Shared/RouteProbe.swift Tests/main.swift -import-objc-header Shared/Bridge.h "$tmp/bridge.a" -framework Security -framework CoreFoundation -framework SystemConfiguration -lresolv -o "$tmp/test"
"$tmp/test"
plutil -lint App/Info.plist App/App.entitlements App/PrivacyInfo.xcprivacy Tunnel/Info.plist Tunnel/Tunnel.entitlements
if [[ -f V2Plus.xcodeproj/project.pbxproj ]]; then
    plutil -lint V2Plus.xcodeproj/project.pbxproj
fi
