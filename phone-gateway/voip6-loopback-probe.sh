#!/system/bin/sh
# One explicitly requested call test, ADC2=DAC1 plus the documented codec
# backend switch. Preserve both original controls; never dials or records.
set -eu
[ "$(id -u)" = 0 ] || exit 2
CONTROL=VBC_MUX_ADC2
BACKEND='S_VOIP_P_CODEC SWITCH'
selected() {
    readback=$(/system/bin/timeout 2 /system/bin/tinymix "$CONTROL") || return 3
    printf '%s\n' "$readback" | sed -n 's/.*>\([A-Z0-9_]*\).*/\1/p'
}
backend_selected() {
    readback=$(/system/bin/timeout 2 /system/bin/tinymix "$BACKEND") || return 3
    printf '%s\n' "$readback" | sed -n 's/^S_VOIP_P_CODEC SWITCH: //p'
}
backend_allowed() { case "$1" in On|Off) return 0 ;; *) return 1 ;; esac; }
backend_value() { case "$1" in On) printf 1 ;; Off) printf 0 ;; *) return 2 ;; esac; }
allowed() {
    case "$1" in
        ADC_IN_IIS0_ADC|ADC_IN_IIS1_ADC|ADC_IN_IIS2_ADC|ADC_IN_IIS3_ADC|ADC_IN_DAC0|ADC_IN_DAC1|ADC_IN_DAC_LOOP|ADC_IN_TDM) return 0 ;;
        *) return 1 ;;
    esac
}
restore() {
    suffix=${1#/data/local/tmp/phone-voip6-test.}
    [ "$1" = "/data/local/tmp/phone-voip6-test.$suffix" ] && [ "${#suffix}" = 6 ] || return 2
    case "$suffix" in *[!A-Za-z0-9_]*) return 2 ;; esac
    [ ! -L "$1" ] || return 2
    [ -d "$1" ] || return 0
    [ -e "$1/pending" ] || return 0
    [ -f "$1/pending" ] && [ ! -L "$1/pending" ] && [ -f "$1/original" ] && [ ! -L "$1/original" ] || return 2
    original=$(cat "$1/original")
    allowed "$original" || return 2
    # Older leases only changed ADC2; they remain recoverable after an update.
    restore_ok=1
    if [ -e "$1/backend-original" ]; then
        [ -f "$1/backend-original" ] && [ ! -L "$1/backend-original" ] || return 2
        backend_original=$(cat "$1/backend-original")
        backend_allowed "$backend_original" || return 2
        /system/bin/timeout 2 /system/bin/tinymix "$BACKEND" "$(backend_value "$backend_original")" >/dev/null || restore_ok=0
        [ "$(backend_selected)" = "$backend_original" ] || restore_ok=0
    fi
    /system/bin/timeout 2 /system/bin/tinymix "$CONTROL" "$original" >/dev/null || restore_ok=0
    [ "$(selected)" = "$original" ] || restore_ok=0
    [ "$restore_ok" = 1 ] || return 3
    rm -f "$1/pending"
}
if [ "$#" -eq 2 ] && [ "$1" = --restore ]; then restore "$2"; exit $?; fi
[ "$#" -eq 1 ] && [ "$1" = --consented-3s-test ] || exit 2
JAR=/data/local/tmp/phone-vendor-voip-probe.jar
TOOL=/data/local/tmp/phone-voip-pcm-probe
SELF=/data/local/tmp/phone-voip6-loopback-probe.sh
[ -r "$JAR" ] && [ -x "$TOOL" ] && [ -r "$SELF" ] || exit 2
export CLASSPATH="$JAR"
/system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --check-active-call
lock=/data/local/tmp/phone-voip6-test-lock
mkdir "$lock" 2>/dev/null || exit 2
chmod 700 "$lock"
lease=''; watchdog=''
cleanup() {
    code=$1
    trap - EXIT HUP INT TERM
    if [ -z "$lease" ] || restore "$lease"; then
        [ -z "$watchdog" ] || kill "$watchdog" 2>/dev/null || true
        [ -z "$lease" ] || { rm -f "$lease/original" "$lease/backend-original"; rmdir "$lease" 2>/dev/null || true; }
        rmdir "$lock" 2>/dev/null || true
        printf '%s\n' '{"mixer_restored":true}'
    else
        printf '%s\n' '{"mixer_restored":false,"watchdog_retained":true}'
        code=3
    fi
    exit "$code"
}
trap 'cleanup "$?"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
lease=$(mktemp -d /data/local/tmp/phone-voip6-test.XXXXXX)
chmod 700 "$lease"
original=$(selected)
allowed "$original" || exit 2
backend_original=$(backend_selected)
backend_allowed "$backend_original" || exit 2
printf '%s\n' "$original" >"$lease/original"
printf '%s\n' "$backend_original" >"$lease/backend-original"
printf '{"backend_original":"%s","backend_connection_verified":false}\n' "$backend_original"
/system/bin/nohup /system/bin/sh -c 'sleep 12; /system/bin/sh /data/local/tmp/phone-voip6-loopback-probe.sh --restore "$1"' restore "$lease" </dev/null >/dev/null 2>&1 &
watchdog=$!
sleep 1
kill -0 "$watchdog" 2>/dev/null || exit 3
/system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --check-active-call
: >"$lease/pending"
/system/bin/timeout 2 /system/bin/tinymix "$CONTROL" ADC_IN_DAC1 >/dev/null
[ "$(selected)" = ADC_IN_DAC1 ] || exit 3
/system/bin/timeout 2 /system/bin/tinymix "$BACKEND" 1 >/dev/null
[ "$(backend_selected)" = On ] || exit 3
/system/bin/timeout 11 "$TOOL" --consented-3s-voip6-dac1-test
