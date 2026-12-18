#!/bin/sh
set -eu
cd "$(dirname "$0")"
export GOOS=android GOARCH=arm64 CGO_ENABLED=1
export CC="$HOME/Library/Android/sdk/ndk/27.1.12297006/toolchains/llvm/prebuilt/darwin-x86_64/bin/aarch64-linux-android24-clang"
mkdir -p ../app/src/main/jniLibs/arm64-v8a
go build -mod=readonly -trimpath -ldflags="-s -w -extldflags=-Wl,-z,max-page-size=16384" -o ../app/src/main/jniLibs/arm64-v8a/libvpluscore.so .
