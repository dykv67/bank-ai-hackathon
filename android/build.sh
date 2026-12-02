#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
sdk="${ANDROID_HOME:?Укажите ANDROID_HOME}"
bt="${ANDROID_BUILD_TOOLS:-$(ls -d "$sdk"/build-tools/* 2>/dev/null | sort -V | tail -n 1)}"
platform="${ANDROID_PLATFORM:-$sdk/platforms/android-35/android.jar}"
[[ -n "$bt" && -f "$platform" ]] || { echo "Android build-tools или android.jar не найдены" >&2; exit 1; }
mkdir -p build
work=$(mktemp -d "$PWD/build/compile.XXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work/classes" "$work/dex"
java -m jdk.compiler/com.sun.tools.javac.Main -encoding UTF-8 -source 8 -target 8 -classpath "$platform" -d "$work/classes" src/*.java
(cd "$work/classes" && zip -q -r "$work/classes.jar" .)
java -cp "$bt/lib/d8.jar" com.android.tools.r8.D8 --min-api 26 --lib "$platform" --output "$work/dex" "$work/classes.jar"
manifest=AndroidManifest.xml
apk=bank-beta.apk
key="$PWD/build/beta-debug.p12"
if [[ "${FORMA_TEST_APK:-0}" == 1 ]]; then
    manifest="$work/AndroidManifest.xml"
    sed -e 's/package="by.vadarod.demobank"/package="by.vadarod.demobank.v120test"/' \
        -e 's/android:name=".BankActivity"/android:name="by.vadarod.demobank.BankActivity"/' \
        -e 's/android:versionName="1.2.1"/android:versionName="1.2.1-test"/' AndroidManifest.xml > "$manifest"
    apk=Forma-v1.2.1-test.apk
    key="$PWD/build/v120-test.p12"
fi
"$bt/aapt" package -f -M "$manifest" -S res -A ../static -I "$platform" -F "$work/base.apk"
(cd "$work/dex" && zip -q "$work/base.apk" classes.dex)
"$bt/zipalign" -f 4 "$work/base.apk" "$work/aligned.apk"
if [[ ! -f "$key" ]]; then
    keytool -genkeypair -storetype PKCS12 -keystore "$key" -storepass android -alias beta -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=Vadarod Local Demo"
fi
java -jar "$bt/lib/apksigner.jar" sign --ks "$key" --ks-pass pass:android --out "$work/bank-beta.apk" "$work/aligned.apk"
java -jar "$bt/lib/apksigner.jar" verify --verbose "$work/bank-beta.apk"
mv "$work/bank-beta.apk" "build/$apk"
sha256sum "build/$apk"
