#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
sdk="${ANDROID_HOME:?Укажите ANDROID_HOME}"
bt="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
mkdir -p build
work=$(mktemp -d "$PWD/build/compile.XXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work/classes" "$work/dex"
java -m jdk.compiler/com.sun.tools.javac.Main -encoding UTF-8 -source 8 -target 8 -classpath "$platform" -d "$work/classes" src/*.java
(cd "$work/classes" && zip -q -r "$work/classes.jar" .)
"$bt/d8" --min-api 26 --lib "$platform" --output "$work/dex" "$work/classes.jar"
"$bt/aapt" package -f -M AndroidManifest.xml -S res -A ../static -I "$platform" -F "$work/base.apk"
(cd "$work/dex" && zip -q "$work/base.apk" classes.dex)
"$bt/zipalign" -f 4 "$work/base.apk" "$work/aligned.apk"
key="$PWD/build/beta-debug.p12"
if [[ ! -f "$key" ]]; then
    keytool -genkeypair -storetype PKCS12 -keystore "$key" -storepass android -alias beta -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=Vadarod Local Demo"
fi
"$bt/apksigner" sign --ks "$key" --ks-pass pass:android --out "$work/bank-beta.apk" "$work/aligned.apk"
"$bt/apksigner" verify --verbose "$work/bank-beta.apk"
mv "$work/bank-beta.apk" build/bank-beta.apk
sha256sum build/bank-beta.apk
