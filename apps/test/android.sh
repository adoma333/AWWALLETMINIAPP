#!/usr/bin/env bash
# Installs the APK in $1 on the running emulator and uses it like a person: open, read the screen, rotate through back,
# offline, online again, reinstall over itself. Pictures and logs go to $2.
set -euo pipefail
APK="$1"; OUT="$2"; PKG=app.zohra.wallet; mkdir -p "$OUT"
shot() { adb exec-out screencap -p > "$OUT/$1.png"; }
texts() { adb shell uiautomator dump /sdcard/u.xml >/dev/null 2>&1 || true; adb exec-out cat /sdcard/u.xml 2>/dev/null | grep -oE 'text="[^"]+"' | cut -d'"' -f2 | tr '\n' '|' || true; }
alive() { adb shell pidof $PKG >/dev/null || { echo "::error::the app is not running ($1)"; exit 1; }; }
wait_for() { for _ in $(seq 1 "$2"); do T="$(texts)"; later; echo "$T" | grep -qE "$1" && { echo "screen: ${T:0:300}"; return 0; }; sleep 3; done; echo "::error::never saw: $1 — screen: ${T:0:300}"; shot failed; exit 1; }
trap 'adb logcat -d > "$OUT/logcat.txt" 2>/dev/null || true' EXIT
adb logcat -G 16M || true; adb logcat -c || true
adb shell dumpsys webviewupdate | grep -i "current webview" || true
# an old emulator has an old WebView: the app must say so, and "Later" closes the message
later() { echo "$T" | grep -q 'System WebView' || return 0; echo "the app offers the WebView update"; shot webview-notice; adb shell input keyevent KEYCODE_BACK; sleep 2; }
# a "<system app> isn't responding" window of a busy emulator would cover ours (our own crashes are read from the log)
adb shell settings put global hide_error_dialogs 1; adb shell am force-stop com.google.android.apps.nexuslauncher || true
adb install -r "$APK"
adb shell am start -W -n $PKG/.MainActivity
wait_for 'Continue with Telegram' 60; alive open; sleep 3; shot online
adb shell input keyevent KEYCODE_BACK; sleep 1; alive "back once"
adb shell am force-stop $PKG
adb shell svc wifi disable; adb shell svc data disable; sleep 4
adb shell am start -W -n $PKG/.MainActivity
wait_for 'No connection|لا يوجد اتصال' 15; shot offline
adb shell svc wifi enable; adb shell svc data enable; sleep 10
B="$(adb exec-out cat /sdcard/u.xml | grep -oE 'text="(Try again|إعادة المحاولة)"[^>]*bounds="[^"]+"' | grep -oE '[0-9]+' | tail -4 | tr '\n' ' ')"
read -r X1 Y1 X2 Y2 <<< "$B"
for _ in 1 2 3 4 5 6; do adb shell input tap $(((X1 + X2) / 2)) $(((Y1 + Y2) / 2)); sleep 5; texts | grep -qE 'Continue with Telegram' && break; done
wait_for 'Continue with Telegram' 10; shot back-online
adb install -r "$APK"; adb shell am start -W -n $PKG/.MainActivity; sleep 5; alive "after an update"
# turned off by Android in the background and opened again: the wallet must come back, never a black screen
adb shell input keyevent KEYCODE_HOME; sleep 2; adb shell am kill $PKG; adb shell am start -W -n $PKG/.MainActivity; wait_for 'Continue with Telegram' 20; shot after-kill
if adb logcat -d | grep -E "FATAL EXCEPTION|ANR in" -A8 | grep -q "$PKG"; then echo "::error::crash in the log"; exit 1; fi
echo "ok  android"
