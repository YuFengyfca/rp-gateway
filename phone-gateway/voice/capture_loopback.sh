#!/system/bin/sh
# One fixed-device diagnostic. No dialing, audio reads, modules or HAL changes.
set -eu
[ "$#" -eq 2 ] || exit 2
# DAC1 is a separate, prepared diagnostic requiring explicit tap approval.
# Ordinary invocation retains the previously approved DAC0 experiment.
case "$1" in
  --active-6s-check) target=ADC_IN_DAC0;;
  --active-6s-dac1-check) target=ADC_IN_DAC1;;
  *) exit 2;;
esac
attempt=$2
[ "${#attempt}" -eq 32 ] || exit 2
case "$attempt" in *[!0-9a-f]*) exit 2;; esac
[ "$(id -u)" = 0 ] || exit 2
[ "$(getprop ro.product.model)" = TYH211U ] || exit 2
[ "$(getprop ro.build.version.sdk)" = 29 ] || exit 2
apk=$(pm path com.callagent.gateway)
case "$apk" in package:*) apk=${apk#package:};; *) exit 2;; esac
[ "$(sha256sum "$apk" | cut -d' ' -f1)" = 4f811c74331ef584df3c772b7f83f1326bd0de193336318a9d8d9a731ee5a6b8 ] || exit 2
export CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar
active() {
  state=$(/system/bin/app_process /system/bin VendorVoipProbe --call-state)
  case "$state" in *'"call_active_verified":true'*) return 0;; *) return 1;; esac
}
value() {
  result=$(/system/bin/tinymix "$1")
  case "$result" in *': On') echo 1;; *': Off') echo 0;; *) exit 2;; esac
}
adc0() { /system/bin/tinymix VBC_MUX_ADC0 | sed -n 's/.*>\([^ ]*\).*/\1/p'; }
phase() { printf '{"phase":"%s","uptime":"%s"}\n' "$1" "$(cut -d' ' -f1 /proc/uptime)"; }
# Read kernel counters only. No sound node is opened and no samples are read.
# A moving DMA pointer can establish capture progress, never signal origin.
capture_progress() (
  pcm_state=unknown; pcm_owner=null; pcm_hw=null; pcm_app=null; pcm_trigger=null
  while IFS=' :' read -r key number rest; do
    case "$key" in
      closed) pcm_state=closed;;
      state) case "$number" in RUNNING|PREPARED|XRUN|SETUP|DRAINING|SUSPENDED|DISCONNECTED) pcm_state=$number;; esac;;
      trigger_time) case "$number" in ''|*[!0-9.]*) :;; *) pcm_trigger=$number;; esac;;
      owner_pid|hw_ptr|appl_ptr)
        case "$number" in ''|*[!0-9]*) number=null;; esac
        case "$key" in owner_pid) pcm_owner=$number;; hw_ptr) pcm_hw=$number;; appl_ptr) pcm_app=$number;; esac;;
    esac
  done < /proc/asound/card0/pcm0c/sub0/status
  printf '{"phase":"%s","uptime":"%s","state":"%s","owner":%s,"hwPtr":%s,"applPtr":%s,"triggerTime":%s}\n' \
    "${1:-capture-pcm-progress}" "$(cut -d' ' -f1 /proc/uptime)" "$pcm_state" "$pcm_owner" "$pcm_hw" "$pcm_app" "$pcm_trigger"
)
active || exit 2
# The controller also verifies App-owned source6/HAL type18. Independently
# refuse the old PCM9 path, a missing PCM0 stream, or an unexpected HAL owner.
status=$(cat /proc/asound/card0/pcm0c/sub0/status)
case "$status" in *'state: RUNNING'*) :;; *) exit 2;; esac
[ "$(cat /proc/asound/card0/pcm9c/sub0/status)" = closed ] || exit 2
owner=$(printf '%s\n' "$status" | sed -n 's/^owner_pid[[:space:]]*:[[:space:]]*//p')
case "$owner" in ''|*[!0-9]*) exit 2;; esac
hal=$(pidof android.hardware.audio@2.0-service)
case "$hal" in ''|*[!0-9]*) exit 2;; esac
[ "$(sed -n 's/^Tgid:[[:space:]]*//p' /proc/"$owner"/status | tr -d '[:space:]')" = "$hal" ] || exit 2
[ "$(adc0)" = ADC_IN_IIS0_ADC ] || exit 2
[ "$(value 'Speaker Function')" = 1 ] || exit 2
[ "$(value 'SPKL Mixer DACLSPKL Switch')" = 1 ] || exit 2
directory=/data/local/tmp/phone-capture-loopback-$attempt
mkdir -m 700 "$directory"
cleanup() {
  code=$1
  trap - EXIT HUP INT TERM
  /system/bin/tinymix VBC_MUX_ADC0 ADC_IN_IIS0_ADC >/dev/null 2>&1 || code=3
  /system/bin/tinymix 'SPKL Mixer DACLSPKL Switch' 1 >/dev/null 2>&1 || code=3
  /system/bin/tinymix 'Speaker Function' 1 >/dev/null 2>&1 || code=3
  if [ "$(adc0)" = ADC_IN_IIS0_ADC ] && [ "$(value 'SPKL Mixer DACLSPKL Switch')" = 1 ] && [ "$(value 'Speaker Function')" = 1 ]; then
    touch "$directory/cancelled"
    phase capture-loopback-restored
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
/system/bin/nohup /system/bin/sh -c '
  touch "$1/guardian-started"
  sleep 10
  if [ ! -e "$1/cancelled" ]; then
    /system/bin/tinymix VBC_MUX_ADC0 ADC_IN_IIS0_ADC >/dev/null 2>&1
    /system/bin/tinymix "SPKL Mixer DACLSPKL Switch" 1 >/dev/null 2>&1
    /system/bin/tinymix "Speaker Function" 1 >/dev/null 2>&1
  fi
  touch "$1/guardian-done"
' restore "$directory" </dev/null >/dev/null 2>&1 &
watchdog=$!
kill -0 "$watchdog" 2>/dev/null || exit 3
for check in 1 2 3 4 5 6 7 8 9 10; do
  [ ! -e "$directory/guardian-started" ] || break
  sleep 0.1
done
[ -f "$directory/guardian-started" ] || exit 3
capture_progress capture-before-speaker-disable
/system/bin/tinymix 'Speaker Function' 0 >/dev/null || exit 3
/system/bin/tinymix 'SPKL Mixer DACLSPKL Switch' 0 >/dev/null || exit 3
capture_progress capture-after-speaker-disable
# The shared codec route may restart capture when its speaker is disabled.
# Apply the same approved mux after that transition, with the10s guard intact.
sleep 0.3
capture_progress capture-before-mux
/system/bin/tinymix VBC_MUX_ADC0 "$target" >/dev/null || exit 3
phase capture-loopback-enabled
phase speaker-disabled
capture_progress
for step in 1 2 3 4 5 6; do
  [ "$(adc0)" = "$target" ] && [ "$(value 'Speaker Function')" = 0 ] && [ "$(value 'SPKL Mixer DACLSPKL Switch')" = 0 ] || exit 3
  sleep 1
  capture_progress
done
