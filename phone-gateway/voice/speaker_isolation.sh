#!/system/bin/sh
# Fixed TYH211U diagnostic. No audio capture, playback or call control.
set -eu
[ "$#" -eq 1 ] && [ "$1" = '--active-6s-check' ] || exit 2
[ "$(id -u)" = 0 ] || exit 2
[ "$(getprop ro.product.model)" = TYH211U ] || exit 2
[ "$(getprop ro.build.version.sdk)" = 29 ] || exit 2
export CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar
active() {
  state=$(/system/bin/app_process /system/bin VendorVoipProbe --call-state)
  case "$state" in *'"call_active_verified":true'*) return 0;; *) return 1;; esac
}
value() {
  result=$(/system/bin/tinymix "$1")
  case "$result" in *': On') echo 1;; *': Off') echo 0;; *) exit 2;; esac
}
phase() { printf '{"phase":"%s","uptime":"%s"}\n' "$1" "$(cut -d' ' -f1 /proc/uptime)"; }
active || exit 2
mix=$(value 'SPKL Mixer DACLSPKL Switch')
func=$(value 'Speaker Function')
# This experiment requires the known, enabled speaker path from audio_route.xml.
[ "$mix" = 1 ] && [ "$func" = 1 ] || exit 2
watchdog=''
cleanup() {
  code=$1
  trap - EXIT HUP INT TERM
  /system/bin/tinymix 'SPKL Mixer DACLSPKL Switch' "$mix" >/dev/null 2>&1 || code=3
  /system/bin/tinymix 'Speaker Function' "$func" >/dev/null 2>&1 || code=3
  if [ "$(value 'SPKL Mixer DACLSPKL Switch')" = "$mix" ] && [ "$(value 'Speaker Function')" = "$func" ]; then
    [ -z "$watchdog" ] || kill "$watchdog" 2>/dev/null || true
    phase speaker-restored
  else
    phase restore-unconfirmed-watchdog-retained
    code=3
  fi
  exit "$code"
}
trap 'cleanup "$?"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
phase speaker-baseline
sleep 3
active || exit 2
/system/bin/nohup /system/bin/sh -c 'sleep 10; /system/bin/tinymix "SPKL Mixer DACLSPKL Switch" "$1" >/dev/null 2>&1; /system/bin/tinymix "Speaker Function" "$2" >/dev/null 2>&1' restore "$mix" "$func" </dev/null >/dev/null 2>&1 &
watchdog=$!
kill -0 "$watchdog" 2>/dev/null || exit 3
/system/bin/tinymix 'Speaker Function' 0 >/dev/null
/system/bin/tinymix 'SPKL Mixer DACLSPKL Switch' 0 >/dev/null
[ "$(value 'Speaker Function')" = 0 ] && [ "$(value 'SPKL Mixer DACLSPKL Switch')" = 0 ] || exit 3
phase speaker-disabled
# Verify the HAL has not silently re-enabled either control while measuring.
for step in 1 2 3 4 5 6; do
  sleep 1
  [ "$(value 'Speaker Function')" = 0 ] && [ "$(value 'SPKL Mixer DACLSPKL Switch')" = 0 ] || exit 3
done
