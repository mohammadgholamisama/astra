#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
export APP_ID="${APP_ID:-com.example.v2plus}"
export TEAM_ID="${TEAM_ID:-}"
sdk=$(xcrun --sdk iphonesimulator --show-sdk-path)
export CC="$(xcrun --sdk iphonesimulator --find clang)"
export CGO_CFLAGS="-target arm64-apple-ios16.0-simulator -isysroot $sdk"
export CGO_LDFLAGS="$CGO_CFLAGS"
(cd Core && GOOS=ios GOARCH=arm64 CGO_ENABLED=1 go build -mod=readonly -trimpath -buildmode=c-archive -o libVPlusSimulator.a .)
xcodegen generate
xcodebuild -project V2Plus.xcodeproj -scheme V2Plus -configuration Debug -sdk iphonesimulator -destination 'generic/platform=iOS Simulator' -derivedDataPath DerivedData CODE_SIGN_IDENTITY=- CODE_SIGNING_REQUIRED=YES CODE_SIGNING_ALLOWED=YES ARCHS=arm64 build
