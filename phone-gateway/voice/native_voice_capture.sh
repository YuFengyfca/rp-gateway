#!/system/bin/sh
# Fixed original PCM9 voice capture; bounded statistics and digital output mute.
set -eu
[ "$#" = 2 ] || exit 2
mode=$1;attempt=$2;analog_mic=1
case "$mode" in --active-ten-second-check|--recover-now|--guard) :;; *) exit 2;; esac
[ "${#attempt}" = 32 ] || exit 2
case "$attempt" in *[!0-9a-f]*) exit 2;; esac
[ "$(id -u)" = 0 ] && [ "$(getprop ro.product.model)" = TYH211U ] && [ "$(getprop ro.build.version.sdk)" = 29 ] || exit 2
directory=/data/local/tmp/original-sim-native-voice/$attempt
[ -d "$directory" ] && [ ! -L "$directory" ] && [ "$(stat -c '%u:%a' "$directory")" = 0:700 ] || exit 2
[ "$(cat "$directory/owner")" = "$attempt" ] || exit 2
capture_device=9
if [ -f "$directory/capture-device" ];then capture_device=$(cat "$directory/capture-device");fi
case "$capture_device" in
  9) helper_sha=f046e2b89af7a91d6add710fadd2a514dadd4610cb40bd481548ecb5bf6ae132;;
  16) helper_sha=e7e3740302460069d0e08e2a6ce622ad16179fa37479ffc7fc9fda804e2ceff2;;
  *)exit 2;;
esac
dump_tap=DAC1
if [ -f "$directory/dump-tap" ];then dump_tap=$(cat "$directory/dump-tap");fi
case "$capture_device:$dump_tap" in 9:DAC1|16:DAC0|16:DAC1) :;;*)exit 2;;esac
dump_ap01=AP01_TO_DSP_ENABLE
if [ -f "$directory/dump-ap01" ];then
  [ "$capture_device" = 16 ] || exit 2
  dump_ap01=$(cat "$directory/dump-ap01")
fi
case "$dump_ap01" in AP01_TO_DSP_ENABLE|AP01_TO_DSP_DISABLE) :;;*)exit 2;;esac
capture_status_path=/proc/asound/card0/pcm${capture_device}c/sub0/status
isolation=digital-output-mute
if [ -f "$directory/input-permit" ];then isolation=analog-mixer;fi
if [ -f "$directory/gain-permit" ];then
  [ ! -f "$directory/input-permit" ] || exit 2
  isolation=analog-gain
fi
if [ -f "$directory/register-permit" ];then
  [ ! -f "$directory/input-permit" ] && [ ! -f "$directory/gain-permit" ] || exit 2
  isolation=analog-register
fi
if [ -f "$directory/stream-permit" ];then
  [ "$capture_device" = 16 ] && [ "$(cat "$directory/stream-permit")" = "$attempt" ] || exit 2
  helper_sha=0cd48e428418d149391947f12664ddbd2cca6723593234b43a07e0a0cdfb3544
fi
helper=$directory/native_voice_capture
[ "$(sha256sum "$helper" | cut -d' ' -f1)" = "$helper_sha" ] || exit 2
phase() { printf '{"phase":"%s","uptime":"%s"}\n' "$1" "$(cut -d' ' -f1 /proc/uptime)"; }
on() { case "$(/system/bin/tinymix "$1")" in *': On') return 0;; *) return 1;; esac; }
off() { case "$(/system/bin/tinymix "$1")" in *': Off') return 0;; *) return 1;; esac; }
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

duplex_reservation_owned() {
  [ -f "$directory/duplex-permit" ] && [ "$(cat "$directory/duplex-permit")" = "$attempt" ] || return 3
  [ "$(cat /sys/module/original_sim_voice/parameters/attempt_id)" = "$attempt" ] || return 3
  [ "$(head -n 1 /proc/asound/card0/pcm6c/sub0/status)" = 'state: OPEN' ] &&
    [ "$(head -n 1 /proc/asound/card0/pcm6p/sub0/status)" = 'state: OPEN' ] || return 3
  grep -q '^id: FE_ST_VOIP (\*)$' /proc/asound/card0/pcm6c/info || return 3
  legacy_pid=$(sed -n 's/^owner_pid[[:space:]]*:[[:space:]]*//p' /proc/asound/card0/pcm6c/sub0/status)
  case "$legacy_pid" in ''|*[!0-9]*)return 3;;esac
  [ "$(sed -n 's/^owner_pid[[:space:]]*:[[:space:]]*//p' /proc/asound/card0/pcm6p/sub0/status)" = "$legacy_pid" ] || return 3
  legacy_helper=/data/local/tmp/original-sim-native-pcm/$attempt/voice_pcm_play
  [ "$(readlink /proc/"$legacy_pid"/exe)" = "$legacy_helper" ] || return 3
  [ "$(sha256sum /proc/"$legacy_pid"/exe | cut -d' ' -f1)" = 89c819f59d890258b4fa565b660d7f1b44f1233198a00322b99cf15fbb2f1e1a ] || return 3
  [ "$(sed -n 's/^Uid:[[:space:]]*//p' /proc/"$legacy_pid"/status)" = "$(printf '0\t0\t0\t0')" ] || return 3
  command=$(tr '\000' ' ' < /proc/"$legacy_pid"/cmdline)
  prefix="$legacy_helper --socket "
  case "$command" in "$prefix"*)arguments=${command#"$prefix"};;*)return 3;;esac
  set -- $arguments
  [ "$#" = 4 ] && [ "$2" = "$attempt" ] && [ "$3" = 80000 ] && [ "$4" = 10145 ] || return 3
  case "$1" in ''|*[!0-9]*)return 3;;esac
  [ "$1" -ge 1 ] && [ "$1" -le 31 ] && [ "$(cat /proc/asound/card"$1"/id)" = RemoteSIMVoice ] || return 3
  legacy_start=$(sed 's/.*) //' /proc/"$legacy_pid"/stat | cut -d' ' -f20)
  case "$legacy_start" in ''|*[!0-9]*)return 3;;esac
  if [ -f "$directory/duplex-owner" ];then
    [ "$(cat "$directory/duplex-owner")" = "$legacy_pid:$legacy_start" ] || return 3
  else
    printf '%s:%s\n' "$legacy_pid" "$legacy_start" > "$directory/duplex-owner"
  fi
  printf '{"phase":"native-duplex-reservation-verified","pid":%s,"card":%s,"legacyState":"OPEN"}\n' "$legacy_pid" "$1"
}

other_captures_closed() {
  for status in /proc/asound/card0/pcm*c/sub0/status; do
    # Read the kernel state header with shell builtins. Forking cat/head/grep
    # for every endpoint consumed the finite isolation/control window.
    IFS= read -r capture_state < "$status" || return 3
    case "$status" in */pcm"$capture_device"c/*)
        if [ "$capture_state" != closed ]; then
          [ "${1:-}" = allow-owned ] && helper_owned || return 3
          grep -E "^owner_pid[[:space:]]*:[[:space:]]*$pid$" "$status" >/dev/null || return 3
        fi;;
      */pcm6c/*)
        if [ "$capture_state" != closed ] && ! duplex_reservation_owned;then
          # A valid finite lease may have closed during its attestation.
          if [ "$(head -n 1 /proc/asound/card0/pcm6c/sub0/status)" != closed ] ||
             [ "$(head -n 1 /proc/asound/card0/pcm6p/sub0/status)" != closed ];then
            phase native-duplex-reservation-refused;return 3
          fi
          phase native-legacy-pcm-closed
        fi;;
      */pcm5c/*)
        case "$capture_state" in closed|'state: SETUP') :;;
          'state: RUNNING') original_voice_capture "${1:-}" || return 3;;
          *) return 3;; esac;;
      *) [ "$capture_state" = closed ] || return 3;; esac
  done
}


helper_owned() {
  [ -f "$directory/helper.pid" ] || return 1
  pid=$(cat "$directory/helper.pid")
  case "$pid" in ''|*[!0-9]*) return 1;; esac
  [ -r /proc/"$pid"/cmdline ] || return 1
  [ "$(tr '\000' ' ' < /proc/"$pid"/cmdline)" = "$helper --authorized-ten-seconds $attempt " ]
}
mdg_name() { case "$1" in 0)echo 'VBC DAC0 DSP MDG Set';;1)echo 'VBC DAC1 DSP MDG Set';;2)echo 'VBC DAC0 AUD MDG Set';;*)return 2;;esac; }
mdg_read() {
  value=$(/system/bin/tinymix "$(mdg_name "$1")");value=${value#*: };value=${value%% \(*}
  set -- $value
  [ "$#" = 2 ] || return 3
  case "$1" in 0|1):;;*)return 3;;esac
  case "$2" in ''|*[!0-9]*)return 3;;esac
  [ "${#2}" -le 4 ] && [ "$2" -le 8191 ] || return 3
  printf '%s %s\n' "$1" "$2"
}
mdg_apply() {
  errors=0
  for i in 0 1 2;do
    value=$(cat "$directory/$1-$i");set -- "$1" $value
    [ "$#" = 3 ] || return 3
    case "$2" in 0|1):;;*)return 3;;esac
    case "$3" in ''|*[!0-9]*)return 3;;esac
    [ "${#3}" -le 4 ] && [ "$3" -le 8191 ] || return 3
    /system/bin/tinymix "$(mdg_name "$i")" "$2" "$3" >/dev/null || errors=3
    [ "$(mdg_read "$i")" = "$2 $3" ] || errors=3
  done
  return "$errors"
}
mdg_restore() {
  [ -f "$directory/mdg-changed" ] || return 0
  states=$(/system/bin/timeout 1 /system/bin/dumpsys telephony.registry | sed -n 's/^[[:space:]]*mCallState=//p') || states=unknown
  case "$states" in '0
0') prefix=mdg-idle;;'2
0'|'0
2') prefix=mdg-active;;*)mdg_apply mdg-active || :;return 3;;esac
  mdg_apply "$prefix"
}
input_name() {
  case "$1" in 0)echo 'ADCL Mixer MainMICADCL Switch';;1)echo 'ADCR Mixer AuxMICADCR Switch';;2)echo 'ADCL Mixer HPMICADCL Switch';;3)echo 'ADCR Mixer HPMICADCR Switch';;*)return 2;;esac
}
input_read() {
  case "$(/system/bin/tinymix "$(input_name "$1")")" in *': On')echo 1;;*': Off')echo 0;;*)return 3;;esac
}
input_apply() {
  input_error=0
  for i in 0 1 2 3;do
    value=$(cat "$directory/$1-$i")
    case "$value" in 0|1):;;*)input_error=3;continue;;esac
    /system/bin/tinymix "$(input_name "$i")" "$value" >/dev/null || input_error=3
    [ "$(input_read "$i")" = "$value" ] || input_error=3
  done
  return "$input_error"
}
input_restore() {
  [ -f "$directory/input-changed" ] || return 0
  states=$(/system/bin/timeout 1 /system/bin/dumpsys telephony.registry | sed -n 's/^[[:space:]]*mCallState=//p') || states=unknown
  case "$states" in '0
0') prefix=input-idle;;'2
0'|'0
2') prefix=input-active;;*)input_apply input-active || :;return 3;;esac
  input_apply "$prefix"
}
gain_name() { case "$1" in 0)echo 'ADCL Gain ADCL Capture Volume';;1)echo 'ADCR Gain ADCR Capture Volume';;*)return 2;;esac; }
gain_read() {
  value=$(/system/bin/tinymix "$(gain_name "$1")");value=${value#*: };value=${value%% *}
  case "$value" in [0-7])printf '%s\n' "$value";;*)return 3;;esac
}
gain_apply() {
  gain_error=0
  for i in 0 1;do
    value=$(cat "$directory/$1-$i")
    case "$value" in [0-7]):;;*)gain_error=3;continue;;esac
    /system/bin/tinymix "$(gain_name "$i")" "$value" >/dev/null || gain_error=3
    [ "$(gain_read "$i")" = "$value" ] || gain_error=3
  done
  return "$gain_error"
}
gain_restore() {
  [ -f "$directory/gain-changed" ] || return 0
  states=$(/system/bin/timeout 1 /system/bin/dumpsys telephony.registry | sed -n 's/^[[:space:]]*mCallState=//p') || states=unknown
  case "$states" in '0
0') prefix=gain-idle;;'2
0'|'0
2') prefix=gain-active;;*)gain_apply gain-active || :;return 3;;esac
  gain_apply "$prefix"
}
# SC2730 ANA_CDC1 bits0..3 are the four analog microphone inputs.
# Direct codec writes preserve the DAPM graph and therefore its clock demand.
# Readback comes from the driver's independent analog register dump.
register_read() {
  value=$(awk '/analog part/{a=1;next} a && $1=="0x0070"{print $5;exit}' /proc/asound/card0/sprd-codec)
  case "$value" in 0x????) :;;*)return 3;;esac
  case "$value" in *[!0-9a-fx]*)return 3;;esac
  printf '%s\n' "$((value))"
}
register_write() {
  [ "$1" -ge 0 ] && [ "$1" -le 65535 ] || return 3
  printf '2078 %x\n' "$1" > /sys/kernel/debug/asoc/sprdphone-sc2730/codec:sc27xx-audio-codec/codec_reg || return 3
  [ "$(register_read)" = "$1" ]
}
register_restore() {
  [ -f "$directory/register-changed" ] || return 0
  old=$(cat "$directory/register-active");case "$old" in ''|*[!0-9]*)return 3;;esac
  [ "$old" -le 65535 ] || return 3
  states=$(/system/bin/timeout 1 /system/bin/dumpsys telephony.registry | sed -n 's/^[[:space:]]*mCallState=//p') || states=unknown
  restore_error=0
  case "$states" in '0
0') bits=0;;'2
0'|'0
2') bits=$((old & 15));;*)bits=$((old & 15));restore_error=3;;esac
  current=$(register_read) || return 3
  register_write "$(((current & 65520) | bits))" || return 3
  return "$restore_error"
}
route_read() {
  /system/bin/tinymix "$1" | sed -n 's/.*>\([A-Z0-9_]*\).*/\1/p'
}
route_restore() {
  [ -f "$directory/route-changed" ] || return 0
  route_error=0
  for key in source adc;do
    case "$key" in source)name=VBC_MUX_ADC0_SOURCE;;adc)name=VBC_MUX_ADC0;;esac
    value=$(cat "$directory/route-active-$key")
    case "$key:$value" in source:ADC_SOURCE_IIS|source:ADC_SOURCE_VBCIF|adc:ADC_IN_IIS0_ADC|adc:ADC_IN_DAC1) :;;*)route_error=3;continue;;esac
    /system/bin/tinymix "$name" "$value" >/dev/null || route_error=3
    [ "$(route_read "$name")" = "$value" ] || route_error=3
  done
  return "$route_error"
}
dump_restore() {
  [ -f "$directory/dump-changed" ] || return 0
  dump_error=0
  /system/bin/tinymix 'S_VBC_DUMP SWITCH' 0 >/dev/null || dump_error=3
  /system/bin/tinymix VBC_MUX_AP01_DSP_RCD AP01_TO_DSP_DISABLE >/dev/null || dump_error=3
  /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_IIS >/dev/null || dump_error=3
  /system/bin/tinymix VBC_MUX_ADC0 ADC_IN_IIS0_ADC >/dev/null || dump_error=3
  /system/bin/tinymix VBC_MUX_AUDRCD01 AUDRCD_IN_ADC0 >/dev/null || dump_error=3
  /system/bin/tinymix VBC_DUMP_POS DUMP_POS_DAC0_E >/dev/null || dump_error=3
  off 'S_VBC_DUMP SWITCH' && [ "$(route_read VBC_MUX_AP01_DSP_RCD)" = AP01_TO_DSP_DISABLE ] &&
    [ "$(route_read VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_IIS ] && [ "$(route_read VBC_MUX_ADC0)" = ADC_IN_IIS0_ADC ] &&
    [ "$(route_read VBC_MUX_AUDRCD01)" = AUDRCD_IN_ADC0 ] && [ "$(route_read VBC_DUMP_POS)" = DUMP_POS_DAC0_E ] || dump_error=3
  return "$dump_error"
}
direction_restore() {
  [ -f "$directory/direction-requested" ] || return 0
  parameters=/sys/module/voice_capture_direction/parameters
  [ -d "$parameters" ] || return 0
  [ "$(cat "$parameters/attempt_id")" = "$attempt" ] || return 3
  bytes=$(cat "$parameters/captured_bytes");status=$(cat "$parameters/capture_status")
  record_type=$(cat "$parameters/record_type");initial_tail=$(cat "$parameters/initial_tail")
  case "$bytes:$status:$initial_tail" in *[!0-9:-]*)return 3;;esac
  case "$record_type" in 1|2):;;*)return 3;;esac
  printf 1 > "$parameters/disarm" || return 3
  [ "$(cat "$parameters/hook_active")" = N ] || return 3
  [ "$(cat "$parameters/tail_restored")" = Y ] || return 3
  /system/bin/rmmod voice_capture_direction || return 3
  [ ! -d "$parameters" ] || return 3
  printf '{"phase":"native-voice-direction","bytes":%s,"transportResult":%s,"recordType":%s,"initialTail":%s,"tailRestored":true,"restored":true,"firmwareSupportVerified":false}\n' "$bytes" "$status" "$record_type" "$initial_tail" > "$directory/direction-result.json"
  cat "$directory/direction-result.json"
}
snapshot() {
  printf '{"phase":"native-voice-controls","point":"%s","kind":"%s","uptime":"%s","digitalMutes":[' "$1" "$isolation" "$(cut -d' ' -f1 /proc/uptime)"
  separator=''
  for i in 0 1 2;do value=$(mdg_read "$i");printf '%s' "$separator";separator=,;case "$value" in '1 '*)printf true;;*)printf false;;esac;done
  printf '],"inputs":[';separator=''
  for name in 'ADCL Mixer MainMICADCL Switch' 'ADCR Mixer AuxMICADCR Switch' 'ADCL Mixer HPMICADCL Switch' 'ADCR Mixer HPMICADCR Switch';do printf '%s' "$separator";separator=,;if on "$name";then printf true;else printf false;fi;done
  printf '],"functions":[';separator=''
  for name in 'Mic Function' 'Aux Mic Function' 'HP Mic Function' 'DMic Function';do printf '%s' "$separator";separator=,;if on "$name";then printf true;else printf false;fi;done
  printf ']'
  if [ "$isolation" = analog-register ];then printf ',"analogRegister":%s' "$(register_read)";fi
  if [ "$isolation" = analog-gain ];then printf ',"gains":[%s,%s]' "$(gain_read 0)" "$(gain_read 1)";fi
  if [ "$capture_device" = 16 ];then
    printf ',"dumpPoint":"%s","adc0":"%s","adc0Source":"%s","ap01":"%s","dumpEnabled":' "$(route_read VBC_DUMP_POS)" "$(route_read VBC_MUX_ADC0)" "$(route_read VBC_MUX_ADC0_SOURCE)" "$(route_read VBC_MUX_AP01_DSP_RCD)"
    if on 'S_VBC_DUMP SWITCH';then printf true;else printf false;fi
  fi
  printf '}\n'
}
restore() {
  if helper_owned; then kill -TERM "$pid" 2>/dev/null || :;fi
  recovery_error=0
  mdg_restore || recovery_error=3
  input_restore || recovery_error=3
  register_restore || recovery_error=3
  gain_restore || recovery_error=3
  for i in 1 2 3 4 5 6 7 8 9 10;do
    [ "$(cat "$capture_status_path")" != closed ] || break
    sleep 0.2
  done
  [ "$(cat "$capture_status_path")" = closed ] || { phase native-voice-recovery-deferred-pcm-open;return 3; }
  route_restore || recovery_error=3
  dump_restore || recovery_error=3
  direction_restore || recovery_error=3
  phase native-voice-restored
  return "$recovery_error"
}
if [ "$mode" = --recover-now ];then restore;exit $?;fi
if [ "$mode" = --guard ];then
  touch "$directory/guardian-started";sleep 20
  if [ ! -e "$directory/guardian-cancelled" ];then restore;fi
  touch "$directory/guardian-done";exit 0
fi
apk=$(pm path com.callagent.gateway);case "$apk" in package:*) apk=${apk#package:};;*)exit 2;;esac
expected_app=023607dcb02cb8a777c6479140710ed43116fd7274ada579dcfd82705645b5b4
if [ -f "$directory/stream-permit" ];then expected_app=1cf0fbb97c839b950a9df156c36ba5e64d35504c149720dace7df6115e0af773;fi
if [ -f "$directory/duplex-permit" ];then
  [ -f "$directory/stream-permit" ] && [ "$(cat "$directory/duplex-permit")" = "$attempt" ] || exit 2
  expected_app=606d3930dea8221ca7d2193821c2b516e5e449c176eafbb0a374022b7eee4a74
fi
[ "$(sha256sum "$apk" | cut -d' ' -f1)" = "$expected_app" ] || exit 2
[ "$(sha256sum /data/local/tmp/phone-vendor-voip-probe.jar | cut -d' ' -f1)" = 9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42 ] || exit 2
[ "$(cat "$directory/digital-mute-permit")" = "$attempt" ] || exit 2
state=$(CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar /system/bin/app_process /system/bin VendorVoipProbe --call-state)
case "$state" in *'"call_active_verified":true'*) :;; *)exit 2;;esac
other_captures_closed admission || exit 2
on 'Mic Function' && on 'Aux Mic Function' && off 'HP Mic Function' && off 'DMic Function' || exit 2
for i in 0 1 2;do mdg_read "$i" > "$directory/mdg-active-$i" || exit 2;[ -f "$directory/mdg-idle-$i" ] || exit 2;done
if [ "$isolation" = analog-mixer ];then
  [ "$(cat "$directory/input-permit")" = "$attempt:ANALOG" ] && [ -f "$directory/direction-permit" ] || exit 2
  for i in 0 1 2 3;do input_read "$i" > "$directory/input-active-$i";[ -f "$directory/input-idle-$i" ] || exit 2;done
fi
if [ "$isolation" = analog-gain ];then
  [ "$(cat "$directory/gain-permit")" = "$attempt:GAIN0" ] || exit 2
  for i in 0 1;do gain_read "$i" > "$directory/gain-active-$i";[ -f "$directory/gain-idle-$i" ] || exit 2;done
fi
cleanup() { result=$?;trap - EXIT HUP INT TERM;if restore;then touch "$directory/guardian-cancelled";else result=3;fi;exit "$result"; }
trap cleanup EXIT;trap 'exit 129' HUP;trap 'exit 130' INT;trap 'exit 143' TERM
/system/bin/nohup /system/bin/sh "$0" --guard "$attempt" </dev/null >"$directory/guardian.log" 2>&1 &
for i in 1 2 3 4 5 6 7 8 9 10;do [ ! -f "$directory/guardian-started" ] || break;sleep 0.1;done
[ -f "$directory/guardian-started" ] || exit 3
if [ "$capture_device" = 16 ];then
  case "$isolation" in analog-gain|analog-register) :;;*)exit 3;;esac
  [ ! -f "$directory/direction-permit" ] && [ ! -f "$directory/loopback-permit" ] || exit 3
  [ "$(route_read VBC_DUMP_POS)" = DUMP_POS_DAC0_E ] && off 'S_VBC_DUMP SWITCH' &&
    [ "$(route_read VBC_MUX_ADC0)" = ADC_IN_IIS0_ADC ] && [ "$(route_read VBC_MUX_AUDRCD01)" = AUDRCD_IN_ADC0 ] &&
    [ "$(route_read VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_IIS ] && [ "$(route_read VBC_MUX_AP01_DSP_RCD)" = AP01_TO_DSP_DISABLE ] || exit 3
  on 'Speaker Function' && on 'SPKL Mixer DACLSPKL Switch' || exit 3
  touch "$directory/dump-changed"
  /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF >/dev/null
  /system/bin/tinymix VBC_MUX_AP01_DSP_RCD "$dump_ap01" >/dev/null
  /system/bin/tinymix VBC_DUMP_POS "DUMP_POS_${dump_tap}_E" >/dev/null
  /system/bin/tinymix 'S_VBC_DUMP SWITCH' 1 >/dev/null
fi
if [ -f "$directory/direction-permit" ];then
  [ "$(cat "$directory/direction-permit")" = "$attempt:CAPTURE620" ] || exit 3
  record_type=$(cat "$directory/direction-type");case "$record_type" in 1|2):;;*)exit 3;;esac
  [ ! -d /sys/module/voice_capture_direction ] || exit 3
  [ "$(sha256sum "$directory/direction.ko" | cut -d' ' -f1)" = d1c3a8668106e9433981fc692c2a896e619207073cf2ebc3641e3f5329dc5360 ] || exit 3
  touch "$directory/direction-requested"
  /system/bin/insmod "$directory/direction.ko" activate=1 attempt_id="$attempt" record_type="$record_type" || exit 3
  [ "$(cat /sys/module/voice_capture_direction/parameters/hook_active)" = Y ] || exit 3
fi
if [ -f "$directory/loopback-permit" ];then
  [ "$(cat "$directory/loopback-permit")" = "$attempt:ADC0_DAC1_VBCIF" ] || exit 3
  [ "$(route_read VBC_MUX_ADC0)" = ADC_IN_IIS0_ADC ] && [ "$(route_read VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_IIS ] || exit 3
  route_read VBC_MUX_ADC0 > "$directory/route-active-adc"
  route_read VBC_MUX_ADC0_SOURCE > "$directory/route-active-source"
  touch "$directory/route-changed"
  /system/bin/tinymix VBC_MUX_ADC0 ADC_IN_DAC1 >/dev/null
  /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF >/dev/null
  [ "$(route_read VBC_MUX_ADC0)" = ADC_IN_DAC1 ] && [ "$(route_read VBC_MUX_ADC0_SOURCE)" = ADC_SOURCE_VBCIF ] || exit 3
  phase native-voice-adc0-dac1-vbcif
fi
"$helper" --authorized-ten-seconds "$attempt" >"$directory/statistics.jsonl" 2>"$directory/helper-error.log" &
helper_pid=$!;printf '%s\n' "$helper_pid" > "$directory/helper.pid"
ready=0
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25;do
  if grep -q '"phase":"native-dump-started"' "$directory/statistics.jsonl";then ready=1;break;fi
  kill -0 "$helper_pid" 2>/dev/null || break;sleep 0.1
 done
[ "$ready" = 1 ] || { wait "$helper_pid" || :;cat "$directory/statistics.jsonl";exit 3; }
if [ "$capture_device" = 16 ];then
  if [ -f "$directory/source-reapply-permit" ];then
    [ "$(cat "$directory/source-reapply-permit")" = "$attempt" ] || exit 3
    # Startup reloads the cached ADC source array. Cached mixer readback
    # cannot establish the DSP value after that separate transaction.
    /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF >/dev/null
    phase native-voice-post-start-source
  fi
  /system/bin/tinymix VBC_MUX_ADC0 "ADC_IN_$dump_tap" >/dev/null
  /system/bin/tinymix VBC_MUX_AUDRCD01 AUDRCD_IN_ADC0 >/dev/null
  phase native-voice-dump-irq-route
fi
if [ "$isolation" = analog-register ];then
  [ "$capture_device" = 16 ] && [ "$(cat "$directory/register-permit")" = "$attempt:ANA2078" ] || exit 3
  original=$(register_read);[ "$((original & 15))" = 3 ] || exit 3
  printf '%s\n' "$original" > "$directory/register-active"
fi
snapshot baseline
if [ -f "$directory/duplex-permit" ];then sleep 1;else sleep 2;fi
other_captures_closed allow-owned || exit 3
helper_owned || exit 3
if [ -f "$directory/source-reapply-permit" ];then
  [ "$capture_device" = 16 ] && [ "$(cat "$directory/source-reapply-permit")" = "$attempt" ] || exit 3
  # A concurrent native uplink has its own DSP startup transaction. Reapply
  # after its ownership check as well, before using microphone isolation.
  /system/bin/tinymix VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF >/dev/null
  /system/bin/tinymix VBC_MUX_ADC0 "ADC_IN_$dump_tap" >/dev/null
  /system/bin/tinymix VBC_MUX_AUDRCD01 AUDRCD_IN_ADC0 >/dev/null
  phase native-voice-pre-isolation-source
fi
if [ "$isolation" = analog-gain ];then
  touch "$directory/gain-changed"
  for i in 0 1;do /system/bin/tinymix "$(gain_name "$i")" 0 >/dev/null;[ "$(gain_read "$i")" = 0 ] || exit 3;done
  phase native-voice-gain-reduced
elif [ "$isolation" = analog-register ];then
  touch "$directory/register-changed"
  current=$(register_read)
  [ "$current" = "$(cat "$directory/register-active")" ] || exit 3
  register_write "$((current & 65520))" || exit 3
  phase native-voice-inputs-disabled
elif [ "$isolation" = analog-mixer ];then
  touch "$directory/input-changed"
  for i in 0 1 2 3;do /system/bin/tinymix "$(input_name "$i")" 0 >/dev/null;[ "$(input_read "$i")" = 0 ] || exit 3;done
  phase native-voice-inputs-disabled
else
  touch "$directory/mdg-changed"
  for i in 0 1 2;do
    value=$(mdg_read "$i");set -- $value
    /system/bin/tinymix "$(mdg_name "$i")" 1 "$2" >/dev/null || exit 3
    case "$(mdg_read "$i")" in '1 '*) :;;*)exit 3;;esac
  done
  phase native-voice-output-muted
fi
snapshot isolated
sleep 2
phase native-voice-isolation-end
case "$isolation" in analog-register)register_restore;phase native-voice-inputs-restored;;analog-gain)gain_restore;phase native-voice-gain-restored;;analog-mixer)input_restore;phase native-voice-inputs-restored;;*)mdg_restore;phase native-voice-output-restored;;esac
snapshot restored
result=0;wait "$helper_pid" || result=$?
cat "$directory/statistics.jsonl"
exit "$result"
