#!/system/bin/sh
# Device-side, explicit three-second candidate test. Never dials or records.
# Use only with this project's reviewed AudioInject JAR and a connected call.
set -eu
[ "$#" -eq 1 ] && [ "$1" = '--consented-3s-test' ] || exit 2
[ "$(id -u)" = 0 ] || exit 2
[ "$(getprop ro.build.version.sdk)" = 29 ] || exit 2
JAR=/data/local/tmp/phone-audio-inject.jar
[ -r "$JAR" ] || exit 2
export CLASSPATH="$JAR"
guard=$(/system/bin/app_process /system/bin AudioInject --check-call)
case "$guard" in
  *'"status":"call_offhook"'*) ;;
  *) printf '%s\n' "$guard"; exit 0 ;;
esac

# Only this one enumerated control is changed; no gain, firmware or global mode.
CONTROL=VBC_MUX_ADC2
selected() {
  /system/bin/tinymix "$CONTROL" | sed -n 's/.*>\([A-Z0-9_]*\).*/\1/p'
}
original=$(selected)
case "$original" in
  ADC_IN_IIS0_ADC|ADC_IN_IIS1_ADC|ADC_IN_IIS2_ADC|ADC_IN_IIS3_ADC|ADC_IN_DAC0|ADC_IN_DAC1|ADC_IN_DAC_LOOP|ADC_IN_TDM) ;;
  *) printf '%s\n' '{"status":"unknown_mixer_value","audio_injected":false}'; exit 2 ;;
esac

watchdog=''
cleanup() {
  code=$1
  trap - EXIT HUP INT TERM
  if /system/bin/tinymix "$CONTROL" "$original" >/dev/null 2>&1 && [ "$(selected)" = "$original" ]; then
    [ -z "$watchdog" ] || kill "$watchdog" 2>/dev/null || true
    printf '%s\n' '{"mixer_restored":true}'
  else
    # Leave the independent watchdog alive if immediate restoration fails.
    printf '%s\n' '{"mixer_restored":false,"watchdog_retained":true}'
    code=3
  fi
  exit "$code"
}
trap 'cleanup "$?"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# This detached device-side process survives loss of the Mac/ADB connection.
# It must exist before the mixer write. It never writes a different snapshot.
/system/bin/nohup /system/bin/sh -c 'sleep 12; /system/bin/tinymix "$1" "$2" >/dev/null 2>&1' restore "$CONTROL" "$original" </dev/null >/dev/null 2>&1 &
watchdog=$!
sleep 1
kill -0 "$watchdog" 2>/dev/null || exit 3
/system/bin/tinymix "$CONTROL" ADC_IN_DAC0 >/dev/null
[ "$(selected)" = ADC_IN_DAC0 ] || exit 3
/system/bin/timeout 8 /system/bin/app_process /system/bin AudioInject --consented-3s-dac0-test
