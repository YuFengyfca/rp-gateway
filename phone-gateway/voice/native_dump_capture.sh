#!/system/bin/sh
# Fixed existing PCM16/DUMP diagnostic. Requires separate native-capture consent.
set -eu
[ "$#" -eq 2 ] || exit 2
mode=$1; attempt=$2
case "$mode" in --active-six-second-check|--active-six-second-mic-check|--active-six-second-mic-v1-check|--active-six-second-mic-vbcif-check|--active-six-second-mic-ap01-check|--active-six-second-mic-vbcif-ap01-check|--active-six-second-analog-mic-vbcif-ap01-check|--recover-now|--guard) :;; *) exit 2;; esac
upstream=0;source_vbcif=0;ap01=0;analog_mic=0
if [ "$mode" = --active-six-second-analog-mic-vbcif-ap01-check ]; then analog_mic=1;mode=--active-six-second-mic-vbcif-ap01-check; fi
if [ "$mode" = --active-six-second-mic-v1-check ]; then upstream=1;mode=--active-six-second-mic-check; fi
if [ "$mode" = --active-six-second-mic-vbcif-check ]; then source_vbcif=1;mode=--active-six-second-mic-check; fi
if [ "$mode" = --active-six-second-mic-ap01-check ]; then ap01=1;mode=--active-six-second-mic-check; fi
if [ "$mode" = --active-six-second-mic-vbcif-ap01-check ]; then ap01=1;source_vbcif=1;mode=--active-six-second-mic-check; fi
[ "${#attempt}" -eq 32 ] || exit 2
case "$attempt" in *[!0-9a-f]*) exit 2;; esac
[ "$(id -u)" = 0 ] || exit 2
[ "$(getprop ro.product.model)" = TYH211U ] || exit 2
[ "$(getprop ro.build.version.sdk)" = 29 ] || exit 2
directory=/data/local/tmp/original-sim-native-dump/$attempt
[ -d "$directory" ] && [ ! -L "$directory" ] && [ "$(stat -c '%u:%a' "$directory")" = 0:700 ] || exit 2
[ "$(cat "$directory/owner")" = "$attempt" ] || exit 2
helper=$directory/native_dump_capture
[ "$(sha256sum "$helper" | cut -d' ' -f1)" = a55e43d40636112bf935b3748ce3bb183a6c7e10cf9ceece7f47dab3a69cd0cb ] || exit 2
# Recovery selects the same control family from its independently gated marker.
if [ -f "$directory/analog-mic-permit" ]; then
  [ "$(cat "$directory/analog-mic-permit")" = "$attempt" ] || exit 2
  if [ "$mode" != --recover-now ] && [ "$mode" != --guard ] && [ "$analog_mic" != 1 ]; then exit 2; fi
  analog_mic=1
elif [ "$analog_mic" = 1 ]; then exit 2; fi
phase() { printf '{"phase":"%s","uptime":"%s"}\n' "$1" "$(cut -d' ' -f1 /proc/uptime)"; }
snapshot() {
  printf '{"phase":"native-dump-route","point":"%s","uptime":"%s","position":"%s","adc0":"%s","record":"%s","adc0Source":"%s","ap01RecordRoute":"%s","speakerEnabled":%s,"mixerEnabled":%s}\n' \
    "$1" "$(cut -d' ' -f1 /proc/uptime)" "$(selected VBC_DUMP_POS)" "$(selected VBC_MUX_ADC0)" "$(selected VBC_MUX_AUDRCD01)" "$(selected VBC_MUX_ADC0_SOURCE)" "$(selected VBC_MUX_AP01_DSP_RCD)" \
    "$(if on 'Speaker Function'; then echo true; else echo false; fi)" "$(if on 'SPKL Mixer DACLSPKL Switch'; then echo true; else echo false; fi)"
  if [ -f "$directory/mic-permit" ]; then
    printf '{"phase":"native-dump-microphone-state","point":"%s","enabled":[' "$1"
    separator=''
    for mic in 0 1 2 3; do
      printf '%s' "$separator";separator=,
      if on "$(mic_name "$mic")"; then printf true; else printf false; fi
    done
    if [ "$analog_mic" = 1 ]; then
      printf '],"kind":"analog-mixer","functionEnabled":['
      separator=''
      for function in 'Mic Function' 'Aux Mic Function' 'HP Mic Function' 'DMic Function'; do
        printf '%s' "$separator";separator=,
        if on "$function"; then printf true; else printf false; fi
      done
    fi
    printf ']}\n'
  fi
}
selected() { /system/bin/tinymix "$1" | sed -n 's/.*>\([^ ]*\).*/\1/p'; }
on() { case "$(/system/bin/tinymix "$1")" in *': On') return 0;; *) return 1;; esac; }
off() { case "$(/system/bin/tinymix "$1")" in *': Off') return 0;; *) return 1;; esac; }
loop_baseline() {
  [ "$(selected VBC_MUX_LOOP_DAC1)" = DAC1_MIXER_OUT ] &&
    [ "$(selected VBC_MUX_LOOP_DAC0_DAC1)" = DAC0_DAC1_SEL_DAC1 ] || return 3
  for adc in 1 2; do [ "$(selected VBC_MUX_ADC$adc)" = ADC_IN_IIS0_ADC ] || return 3; done
  [ "$(selected VBC_MUX_ADC3)" = ADC_IN_DAC0 ] || return 3
}
original_voice_capture() {
  # PCM5 is the cellular call itself, not an additional AP01 capture task.
  # A RUNNING exception is bound to both directions and the original HAL,
  # then pinned to this thread's lifetime. No arbitrary capture is admitted.
  voice_pid=$(sed -n 's/^owner_pid[[:space:]]*:[[:space:]]*//p' /proc/asound/card0/pcm5c/sub0/status)
  case "$voice_pid" in ''|*[!0-9]*) return 3;; esac
  [ "$(sed -n 's/^owner_pid[[:space:]]*:[[:space:]]*//p' /proc/asound/card0/pcm5p/sub0/status)" = "$voice_pid" ] || return 3
  [ "$(head -n 1 /proc/asound/card0/pcm5p/sub0/status)" = 'state: RUNNING' ] || return 3
  [ "$(readlink /proc/"$voice_pid"/exe)" = /vendor/bin/hw/android.hardware.audio@2.0-service ] || return 3
  [ "$(tr '\000' ' ' < /proc/"$voice_pid"/cmdline)" = '/vendor/bin/hw/android.hardware.audio@2.0-service ' ] || return 3
  [ "$(sed -n 's/^Uid:[[:space:]]*//p' /proc/"$voice_pid"/status)" = "$(printf '1041\t1041\t1041\t1041')" ] || return 3
  [ "$(sha256sum /proc/"$voice_pid"/exe | cut -d' ' -f1)" = 37aa892fa1b24979e803e904f04e4c6cd8b9e8a164c56d2a736a94b4f8f50d31 ] || return 3
  voice_start=$(sed 's/.*) //' /proc/"$voice_pid"/stat | cut -d' ' -f20)
  case "$voice_start" in ''|*[!0-9]*) return 3;; esac
  if [ -f "$directory/voice-owner" ]; then
    [ "$(cat "$directory/voice-owner")" = "$voice_pid:$voice_start" ] || return 3
  else
    [ "${1:-}" = admission ] || return 3
    printf '%s:%s\n' "$voice_pid" "$voice_start" > "$directory/voice-owner"
  fi
}
other_captures_closed() {
  for status in /proc/asound/card0/pcm*c/sub0/status; do
    # Read the kernel state header with shell builtins. Forking cat/head/grep
    # for every endpoint consumed the finite isolation/control window.
    IFS= read -r capture_state < "$status" || return 3
    case "$status" in */pcm16c/*)
        if [ "$capture_state" != closed ]; then
          [ "${1:-}" = allow-owned ] && helper_owned || return 3
          grep -E "^owner_pid[[:space:]]*:[[:space:]]*$pid$" "$status" >/dev/null || return 3
        fi;;
      */pcm5c/*)
        case "$capture_state" in closed|'state: SETUP') :;;
          'state: RUNNING') original_voice_capture "${1:-}" || return 3;;
          *) return 3;; esac;;
      *) [ "$capture_state" = closed ] || return 3;; esac
  done
}

mic_name() {
  if [ "$analog_mic" = 1 ]; then
    case "$1" in 0) echo 'ADCL Mixer MainMICADCL Switch';; 1) echo 'ADCR Mixer AuxMICADCR Switch';;
      2) echo 'ADCL Mixer HPMICADCL Switch';; 3) echo 'ADCR Mixer HPMICADCR Switch';; *) return 2;; esac
    return
  fi
  case "$1" in 0) echo 'Mic Function';; 1) echo 'Aux Mic Function';;
    2) echo 'HP Mic Function';; 3) echo 'DMic Function';; *) return 2;; esac
}
mic_save() {
  for mic in 0 1 2 3; do
    name=$(mic_name "$mic")
    if on "$name"; then echo 1; elif off "$name"; then echo 0; else return 3; fi > "$directory/mic-active-$mic"
  done
}
mic_apply() {
  mic_error=0
  for mic in 0 1 2 3; do
    value=$(cat "$directory/$1-$mic")
    case "$value" in 0|1) :;; *) mic_error=3; continue;; esac
    /system/bin/tinymix "$(mic_name "$mic")" "$value" >/dev/null || mic_error=3
  done
  return "$mic_error"
}
mic_verify() {
  for mic in 0 1 2 3; do
    value=$(cat "$directory/$1-$mic")
    case "$value" in 1) on "$(mic_name "$mic")" || return 3;;
      0) off "$(mic_name "$mic")" || return 3;; *) return 3;; esac
  done
}
mic_restore() {
  [ -e "$directory/mic-changed" ] || return 0
  # This only selects restoration values. OFFHOOK includes dialing/holding;
  # it must never replace the independent ACTIVE admission probe.
  states=$(/system/bin/timeout 1 /system/bin/dumpsys telephony.registry | sed -n 's/^[[:space:]]*mCallState=//p') || states=unknown
  case "$states" in
    '0
0') current=idle;;
    '2
0'|'0
2') current=offhook;;
    *) current=$(CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar /system/bin/timeout 3 /system/bin/app_process /system/bin VendorVoipProbe --call-state) || current=unknown;;
  esac
  case "$current" in idle|*'"current_call_state":"IDLE"'*|*'"current_call_state": "IDLE"'*) mic_baseline=mic-idle;;
    offhook|*'"call_active_verified":true'*) mic_baseline=mic-active;;
    *)
      # Restore the admitted active values to avoid leaving microphones muted,
      # but retain evidence and fail if call identity cannot be determined.
      mic_apply mic-active || :
      phase native-dump-microphone-state-unknown
      return 3;;
  esac
  mic_apply "$mic_baseline" || return 3
  mic_verify "$mic_baseline"
}
helper_owned() {
  [ -f "$directory/helper.pid" ] || return 1
  pid=$(cat "$directory/helper.pid")
  case "$pid" in ''|*[!0-9]*) return 1;; esac
  [ -r /proc/"$pid"/cmdline ] || return 1
  [ "$(tr '\000' ' ' < /proc/"$pid"/cmdline)" = "$helper --authorized-six-seconds $attempt " ]
}
restore() {
  # TERM only a still-matching helper command, never a remembered PID alone.
  if helper_owned; then kill -TERM "$pid" 2>/dev/null || :; fi
  restore_error=0
  /system/bin/tinymix 'SPKL Mixer DACLSPKL Switch' 1 >/dev/null || restore_error=3
  /system/bin/tinymix 'Speaker Function' 1 >/dev/null || restore_error=3
  mic_restore || restore_error=3
  for count in 1 2 3 4 5 6 7 8 9 10; do
    [ "$(cat /proc/asound/card0/pcm16c/sub0/status)" != closed ] || break
    sleep 0.2
  done
  if [ "$(cat /proc/asound/card0/pcm16c/sub0/status)" != closed ]; then
    phase native-dump-recovery-deferred-pcm16-open
    return 3
  fi
  [ "$(cat /proc/asound/card0/pcm0c/sub0/status)" = closed ] || { phase native-dump-recovery-deferred-pcm0-open; return 3; }
  # These values were required at admission. Closing PCM16 must precede the
  # route shutdown; do not change a backend still held by an unknown process.
  if [ -e "$directory/ap01-changed" ]; then
    other_captures_closed || { phase native-dump-recovery-deferred-other-capture; return 3; }
    if [ "$(cat "$directory/ap01-permit")" = "$attempt" ]; then
      /system/bin/tinymix VBC_MUX_AP01_DSP_RCD AP01_TO_DSP_DISABLE >/dev/null || restore_error=3
      [ "$(selected VBC_MUX_AP01_DSP_RCD)" = AP01_TO_DSP_DISABLE ] || restore_error=3
    else restore_error=3; fi
  fi
  if [ -e "$directory/source-changed" ]; then
    if [ "$(cat "$directory/vbcif-permit")" = "$attempt" ]; then
      /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_IIS >/dev/null || restore_error=3
      [ "$(selected VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_IIS ] || restore_error=3
    else restore_error=3; fi
  fi
  /system/bin/tinymix 'S_VBC_DUMP SWITCH' 0 >/dev/null || restore_error=3
  /system/bin/tinymix VBC_DUMP_POS DUMP_POS_DAC0_E >/dev/null || restore_error=3
  /system/bin/tinymix VBC_MUX_ADC0 ADC_IN_IIS0_ADC >/dev/null || restore_error=3
  /system/bin/tinymix VBC_MUX_AUDRCD01 AUDRCD_IN_ADC0 >/dev/null || restore_error=3
  if [ -f "$directory/dac1-v1-permit" ]; then loop_baseline || restore_error=3; fi
  on 'Speaker Function' && on 'SPKL Mixer DACLSPKL Switch' && off 'S_VBC_DUMP SWITCH' &&
    [ "$(selected VBC_DUMP_POS)" = DUMP_POS_DAC0_E ] &&
    [ "$(selected VBC_MUX_ADC0)" = ADC_IN_IIS0_ADC ] &&
    [ "$(selected VBC_MUX_AUDRCD01)" = AUDRCD_IN_ADC0 ] && [ "$restore_error" = 0 ] || return 3
  phase native-dump-routes-restored
}
if [ "$mode" = --recover-now ]; then restore; exit $?; fi
if [ "$mode" = --guard ]; then
  touch "$directory/guardian-started"
  sleep 10
  if [ ! -e "$directory/guardian-cancelled" ]; then restore; fi
  touch "$directory/guardian-done"
  exit 0
fi
# Admission metadata contains only control/status text, never PCM samples.
# Keep it in the owned stage so refusals remain diagnosable on nonzero exit.
admission_step() { printf '%s\n' "$1" >> "$directory/admission.log"; }
admission_step app-identity
apk=$(pm path com.callagent.gateway)
case "$apk" in package:*) apk=${apk#package:};; *) exit 2;; esac
[ "$(sha256sum "$apk" | cut -d' ' -f1)" = 023607dcb02cb8a777c6479140710ed43116fd7274ada579dcfd82705645b5b4 ] || exit 2
[ "$(sha256sum /data/local/tmp/phone-vendor-voip-probe.jar | cut -d' ' -f1)" = 9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42 ] || exit 2
admission_step active-call
state=$(CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar /system/bin/app_process /system/bin VendorVoipProbe --call-state)
case "$state" in *'"call_active_verified":true'*) :;; *) exit 2;; esac
admission_step original-pcm-and-mixer
[ "$(cat /proc/asound/card0/pcm0c/sub0/status)" = closed ] || exit 2
[ "$(cat /proc/asound/card0/pcm16c/sub0/status)" = closed ] || exit 2
[ "$(selected VBC_DUMP_POS)" = DUMP_POS_DAC0_E ] && off 'S_VBC_DUMP SWITCH' || exit 2
[ "$(selected VBC_MUX_ADC0)" = ADC_IN_IIS0_ADC ] && [ "$(selected VBC_MUX_AUDRCD01)" = AUDRCD_IN_ADC0 ] || exit 2
on 'Speaker Function' && on 'SPKL Mixer DACLSPKL Switch' || exit 2
[ ! -e "$directory/capture.claimed" ] && [ -f "$directory/permit" ] || exit 2
admission_step isolation-permits
if [ "$analog_mic" = 1 ]; then
  # Isolate only the analog inputs; preserve the admitted Function switches.
  on 'Mic Function' && on 'Aux Mic Function' && off 'HP Mic Function' && off 'DMic Function' || exit 2
fi
if [ "$mode" = --active-six-second-mic-check ]; then
  [ "$(cat "$directory/mic-permit")" = "$attempt" ] || exit 2
  for mic in 0 1 2 3; do
    case "$(cat "$directory/mic-idle-$mic")" in 0|1) :;; *) exit 2;; esac
  done
  mic_save || exit 2
fi
if [ "$source_vbcif" = 1 ]; then
  [ "$(cat "$directory/vbcif-permit")" = "$attempt" ] || exit 2
  [ "$(selected VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_IIS ] || exit 2
fi
if [ "$ap01" = 1 ]; then
  admission_step ap01-permit-and-original-controls
  [ "$(cat "$directory/ap01-permit")" = "$attempt" ] || exit 2
  [ "$(selected VBC_MUX_AP01_DSP_RCD)" = AP01_TO_DSP_DISABLE ] || exit 2
  [ "$(selected VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_IIS ] || exit 2
  # Refuse any other host capture consumer before routing the shared AP01.
  admission_step other-capture-admission
  for status in /proc/asound/card0/pcm*c/sub0/status; do
    printf '%s\n' "$status"
    head -n 8 "$status"
  done > "$directory/capture-admission.log"
  other_captures_closed admission || exit 2
  admission_step all-admission-checks-passed
fi
dump_position=DUMP_POS_DAC1_E
adc_tap=ADC_IN_DAC1
if [ "$upstream" = 1 ]; then
  [ "$(cat "$directory/dac1-v1-permit")" = "$attempt" ] || exit 2
  loop_baseline || exit 2
  dump_position=DUMP_POS_V1
  adc_tap=ADC_IN_DAC_LOOP
fi
cleanup() {
  result=$1
  trap - EXIT HUP INT TERM
  if restore; then touch "$directory/guardian-cancelled"; else result=3; fi
  exit "$result"
}
trap 'cleanup "$?"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
/system/bin/nohup /system/bin/sh "$0" --guard "$attempt" </dev/null >"$directory/guardian.log" 2>&1 &
for count in 1 2 3 4 5 6 7 8 9 10; do
  [ ! -f "$directory/guardian-started" ] || break
  sleep 0.1
done
[ -f "$directory/guardian-started" ] || exit 3
if [ "$source_vbcif" = 1 ]; then
  touch "$directory/source-changed"
  /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF >/dev/null || exit 3
  [ "$(selected VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_VBCIF ] || exit 3
  phase native-dump-vbcif-source-requested
fi
if [ "$ap01" = 1 ]; then
  touch "$directory/ap01-changed"
  /system/bin/tinymix VBC_MUX_AP01_DSP_RCD AP01_TO_DSP_ENABLE >/dev/null || exit 3
  phase native-dump-ap01-record-requested
fi
/system/bin/tinymix VBC_DUMP_POS "$dump_position" >/dev/null || exit 3
/system/bin/tinymix 'S_VBC_DUMP SWITCH' 1 >/dev/null || exit 3
phase native-dump-admitted
"$helper" --authorized-six-seconds "$attempt" >"$directory/statistics.jsonl" 2>"$directory/helper-error.log" &
helper_pid=$!
printf '%s\n' "$helper_pid" > "$directory/helper.pid"
ready=0
for count in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do
  if grep -q '"phase":"native-dump-started"' "$directory/statistics.jsonl"; then ready=1; break; fi
  kill -0 "$helper_pid" 2>/dev/null || break
  sleep 0.1
done
if [ "$ready" != 1 ]; then wait "$helper_pid" || :; cat "$directory/statistics.jsonl"; exit 3; fi
if [ "$mode" != --active-six-second-mic-check ]; then snapshot capture-started; fi
# DUMP startup sends the tap directly without updating the mixer cache.
# Reassert the same DAC1 tap after startup and after the speaker transition;
# getters alone cannot establish the DSP route. No new endpoint or tap.
if [ "$ap01" = 1 ]; then other_captures_closed allow-owned || exit 3; fi
/system/bin/tinymix VBC_MUX_ADC0 "$adc_tap" >/dev/null || exit 3
if [ "$source_vbcif" = 1 ]; then
  /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF >/dev/null || exit 3
  phase native-dump-vbcif-source-reasserted
fi
# AP01 was enabled before PCM16 startup. A same-value put still sends a
# DSP command; do not resend the connection command during active DMA.
if [ "$mode" != --active-six-second-mic-check ]; then snapshot tap-reasserted; fi
sleep 1
if [ "$mode" = --active-six-second-mic-check ]; then
  touch "$directory/mic-changed"
  for mic in 0 1 2 3; do /system/bin/tinymix "$(mic_name "$mic")" 0 >/dev/null || exit 3; done
  phase native-dump-microphones-disabled
else
  # Keep the endpoint enabled: disable only its existing analog mixer feed.
  /system/bin/tinymix 'SPKL Mixer DACLSPKL Switch' 0 >/dev/null || exit 3
  phase native-dump-speaker-disabled
fi
if [ "$ap01" = 1 ]; then other_captures_closed allow-owned || exit 3; fi
/system/bin/tinymix VBC_MUX_ADC0 "$adc_tap" >/dev/null || exit 3
if [ "$source_vbcif" = 1 ]; then
  /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF >/dev/null || exit 3
  phase native-dump-vbcif-source-reasserted
fi
# AP01 was enabled before PCM16 startup. A same-value put still sends a
# DSP command; do not resend the connection command during active DMA.
snapshot isolation-disabled
# Read-only snapshots and restore verification consume part of the isolation
# interval.1.0s here plus route checks/snapshots/restore yields about3s,
# leaving the final full capture bin after restoration inside the6s limit.
if [ "$mode" = --active-six-second-mic-check ]; then sleep 1.0; else sleep 3; fi
if [ "$mode" = --active-six-second-mic-check ]; then
  mic_restore || exit 3
  phase native-dump-microphones-restored
else
  /system/bin/tinymix 'SPKL Mixer DACLSPKL Switch' 1 >/dev/null || exit 3
  /system/bin/tinymix 'Speaker Function' 1 >/dev/null || exit 3
  phase native-dump-speaker-restored
fi
snapshot isolation-restored
result=0
wait "$helper_pid" || result=$?
cat "$directory/statistics.jsonl"
exit "$result"
