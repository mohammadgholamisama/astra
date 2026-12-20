#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
: "${APP_ID:?Set APP_ID to the registered bundle identifier}"
: "${TEAM_ID:?Set TEAM_ID to your Apple team ID}"
sdk=$(xcrun --sdk iphoneos --show-sdk-path)
export CC="$(xcrun --sdk iphoneos --find clang)"
export CGO_CFLAGS="-arch arm64 -isysroot $sdk -miphoneos-version-min=16.0"
export CGO_LDFLAGS="$CGO_CFLAGS"
(cd Core && GOOS=ios GOARCH=arm64 CGO_ENABLED=1 go build -mod=readonly -trimpath -buildmode=c-archive -o libVPlus.a .)
xcodegen generate
