#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
K="$HOME/.android/v2plus-signing"
export JAVA_HOME="${JAVA_HOME:-/Applications/Android Studio.app/Contents/jbr/Contents/Home}"
export PATH="${ANDROID_HOME:-$HOME/Library/Android/sdk}/build-tools/36.1.0:$JAVA_HOME/bin:$PATH"
for f in legacy.p12 v2plus.p12 rotation.bin release.pass; do
  test -s "$K/$f" || { echo "Missing signing material: $f" >&2; exit 1; }
done
if [[ ! -s app/src/main/jniLibs/arm64-v8a/libvpluscore.so ]]; then
  sh core/build.sh
fi
gradle=("$HOME"/.gradle/wrapper/dists/gradle-9.3.1-bin/*/gradle-9.3.1/bin/gradle)
"${gradle[0]}" :app:testDebugUnitTest :app:assembleRelease -PapkAbi=arm64-v8a "$@"
dir=app/build/outputs/apk/release
input="$dir/app-release-unsigned.apk"
version=$(aapt dump badging "$input" | sed -n "s/^package: .*versionName='\([^']*\)'.*/\1/p")
test -n "$version"
tmp=$(mktemp -d "$dir/sign.XXXXXX")
trap 'rm -f "$tmp/out.apk"; rmdir "$tmp"' EXIT
apksigner sign --v4-signing-enabled false --rotation-min-sdk-version 28 --lineage "$K/rotation.bin" \
  --ks "$K/legacy.p12" --ks-pass pass:android --next-signer \
  --ks "$K/v2plus.p12" --ks-pass "file:$K/release.pass" --out "$tmp/out.apk" "$input"
apksigner verify --verbose "$tmp/out.apk"
for api in 24 27 28 32 33 36; do
  expected=477c2c782187602891f1571e4db67a5841413116d2dcd8f591b2c4fbc49e86ba
  if (( api < 28 )); then expected=5bf8b44b649133a5dc46b898a95a11b28e3d6626b12b49cbb518a2295768a3f1; fi
  actual=$(apksigner verify --min-sdk-version "$api" --max-sdk-version "$api" --print-certs "$tmp/out.apk" | sed -n 's/^Signer #1 certificate SHA-256 digest: //p')
  test "$expected" = "$actual" || { echo "Unexpected signer API $api: $actual"; exit 1; }
done
output="v2Plus-$version-arm64.apk"
mv "$tmp/out.apk" "$output"
shasum -a 256 "$output"
