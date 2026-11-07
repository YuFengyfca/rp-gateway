#!/system/bin/sh
# Exact vendor state toggle only; no call or audio I/O. Device-owned watchdog.
set -eu
[ "$#" -eq 1 ] && [ "$1" = '--state-only-check' ] || exit 2
[ "$(id -u)" = 0 ] || exit 2
JAR=/data/local/tmp/phone-vendor-voip-probe.jar
[ -r "$JAR" ] || exit 2
export CLASSPATH="$JAR"
/system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --inspect
lease=$(mktemp -d /data/local/tmp/phone-voip-check.XXXXXX)
chmod 700 "$lease"
watchdog=''
cleanup() {
    code=$1
    trap - EXIT HUP INT TERM
    if /system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --restore-if-pending "$lease"; then
        [ -z "$watchdog" ] || kill "$watchdog" 2>/dev/null || true
        rmdir "$lease" 2>/dev/null || true
    else
        printf '%s\n' '{"cleanup_verified":false,"watchdog_retained":true}'
        code=3
    fi
    exit "$code"
}
trap 'cleanup "$?"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
# A pending marker is saved before enabling; a later watchdog cannot reset a
# completed attempt or a different lease, even after the USB connection drops.
/system/bin/nohup /system/bin/sh -c 'sleep 10; CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar /system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --restore-if-pending "$1"; rmdir "$1" 2>/dev/null' restore "$lease" </dev/null >/dev/null 2>&1 &
watchdog=$!
sleep 1
kill -0 "$watchdog" 2>/dev/null || exit 3
/system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --switch-check "$lease"
