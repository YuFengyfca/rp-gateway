#!/system/bin/sh
# Phone-owned live call lifecycle. No dialling, recording, HAL replacement or forced unload.
set -eu
umask 077
[ "$#" = 5 ] || exit 2
mode=$1; attempt=$2; app_pid=$3; app_start=$4; assets=$5
case "$mode" in --run|--warm|--guard|--recover|--preflight|--retire-prior-boot) :;;*)exit 2;;esac
[ "${#attempt}" = 32 ] || exit 2
case "$attempt" in *[!0-9a-f]*)exit 2;;esac
case "$app_pid:$app_start" in *[!0-9:]*)exit 2;;esac
[ -n "$app_pid" ] && [ -n "$app_start" ] || exit 2
[ "$assets" = "/data/user/0/com.callagent.gateway/files/native-call-assets/$attempt" ] || exit 2
[ "$(id -u)" = 0 ] && [ "$(getprop ro.product.model)" = TYH211U ] &&
 [ "$(getprop ro.build.version.sdk)" = 29 ] && [ "$(uname -r)" = 4.14.133 ] || exit 2
directory=/data/local/tmp/original-sim-native-voice/$attempt
play_directory=/data/local/tmp/original-sim-native-pcm/$attempt
lock=/data/local/tmp/original-sim-call.lock
module=original_sim_call
parameters=/sys/module/$module/parameters
module_sha=7cb67b074c3db79559de6c46e1d5a573e6a3a0fb7fecea7dfa529f99b96d4049
play_sha=f8078948cca779bda02e1a1b67067558b98617c4a57c5a6c7633c15189edc181
capture_sha=a790f59974ee9cfbe084429f2c302b517789a77c483d5a574e4e5c8323e6a0f0
probe_sha=e9e96eb46a45c32f187af6fc7fda8d399bc93befb2e569572ffd6863e9f9d955
route_sha=d7382a7d29d42a3f8e49abdd7af0080f050583a61864ee911eb0965ae0d24973
preparing_probe_sha=3c62f6936b41b22e70e675641a1223cddd799c193ad86b59ba38091a8cc18615
phase() {
 [ "$#" = 1 ] || return 3
 case "$1" in ''|*[!a-z0-9-]*)return 3;;esac
 uptime_read || return 3
 print -r -- "{\"phase\":\"$1\",\"attempt\":\"$attempt\",\"uptimeMs\":$((uptime_cs*10))}"
}
hash_is() { [ -f "$1" ] && [ ! -L "$1" ] && [ "$(sha256sum "$1" | cut -d' ' -f1)" = "$2" ]; }
private_root_directory() { [ -d "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u:%a' "$1")" = 0:700 ]; }
private_root_file() { [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c '%u:%a' "$1")" = 0:600 ]; }
boot_read() { cat /proc/sys/kernel/random/boot_id; }
boot_valid() { printf '%s\n' "$1" | grep -Eq '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'; }
process_start() { process_start_read "$1" && echo "$process_start_value"; }
process_start_read() {
 IFS= read -r process_stat < /proc/"$1"/stat || return 3
 process_stat=${process_stat##*) };process_state_value=${process_stat%% *};process_field=1
 for process_value in $process_stat;do
  if [ "$process_field" = 20 ];then process_start_value=$process_value;return 0;fi
  process_field=$((process_field+1))
 done
 return 3
}
process_is() { [ -r /proc/"$1"/stat ] && process_start_read "$1" && [ "$process_start_value" = "$2" ]; }
pcm_is() { IFS= read -r pcm_header < "$1" || return 3;[ "$pcm_header" = "$2" ]; }
uptime_read() { read -r uptime_seconds uptime_idle < /proc/uptime;uptime_cs=${uptime_seconds%.*}${uptime_seconds#*.}; }
uid_matches() {
 uid_expected=${2:-10145}
 case "$uid_expected" in 0|10145):;;*)return 3;;esac
 uid_found=0
 while IFS= read -r uid_line;do
  case "$uid_line" in Uid:*)
   [ "$uid_found" = 0 ] || return 3
   set -- $uid_line
   [ "$#" = 5 ] && [ "$2" = "$uid_expected" ] && [ "$3" = "$uid_expected" ] && [ "$4" = "$uid_expected" ] && [ "$5" = "$uid_expected" ] || return 3
   uid_found=1;;
  esac
 done < "$1"
 [ "$uid_found" = 1 ]
}
command_matches() {
 command_seen=0
 while :;do
  command_word=
  if IFS= read -r -d '' command_word;then command_more=1;else command_more=0;fi
  if [ -n "$command_word" ];then
   [ "$command_seen" = 0 ] && [ "$command_word" = com.callagent.gateway ] || return 3
   command_seen=1
  fi
  [ "$command_more" = 1 ] || break
 done < "$1"
 [ "$command_seen" = 1 ]
}
# Builtin reads terminate on proc errors; toybox tr can spin after its
# target exits. Require the complete argv, then recheck PID/start identity.
command_line_is() {
 command_file=$1;shift
 command_words_match "$@" < "$command_file"
}
command_words_match() {
 for expected_word do
  command_word=
  IFS= read -r -d '' command_word || return 3
  [ "$command_word" = "$expected_word" ] || return 3
 done
 command_word=
 while IFS= read -r -d '' command_word;do
  [ -z "$command_word" ] || return 3
 done
 [ -z "$command_word" ]
}
app_owned() {
 process_is "$app_pid" "$app_start" && uid_matches /proc/"$app_pid"/status &&
 command_matches /proc/"$app_pid"/cmdline && process_is "$app_pid" "$app_start"
}
lock_owned() { private_root_directory "$lock" && [ "$(cat "$lock/owner")" = "$attempt" ]; }
stage_owned() { private_root_directory "$directory" && [ "$(cat "$directory/owner")" = "$attempt" ]; }
module_owned() { [ -r "$parameters/attempt_id" ] && [ "$(cat "$parameters/attempt_id")" = "$attempt" ]; }
on() { case "$(/system/bin/tinymix "$1")" in *': On')return 0;;*)return 1;;esac; }
fast_route_read() { "$directory/voice_route_control" --get "$1"; }
fast_route_set() { "$directory/voice_route_control" --set-batch "$@"; }
fast_on() { [ "$(fast_route_read "$1")" = On ]; }
route_read() {
 route_text=$(/system/bin/tinymix "$1") || return 3
 case "$route_text" in *'>'*):;;*)return 3;;esac
 route_text=${route_text##*>};route_text=${route_text%% *}
 case "$route_text" in ''|*[!A-Z0-9_]*)return 3;;esac
 printf '%s\n' "$route_text"
}
# Parse and validate the physical register in the reader process itself.
# Avoid an inner command substitution per read; keep zero distinct from failure.
codec_read() {
 case "$1" in mic) codec_row=0x0070;codec_column=5;;pa) codec_row=0x00a0;codec_column=6;;*)return 3;;esac
 awk -v row="$codec_row" -v column="$codec_column" '
 /analog part/{analog=1;next}
 analog && $1==row {
  if (NF!=6) exit 3
  value=$column
  if (length(value)!=6 || substr(value,1,2)!="0x" || substr(value,3) ~ /[^0-9a-f]/) exit 3
  number=0
  for (digit=3;digit<=6;digit++) number=number*16+index("0123456789abcdef",substr(value,digit,1))-1
  print number;found=1;exit
 }
 END{if(!found)exit 3}
 ' /proc/asound/card0/sprd-codec
}
register_read() { codec_read mic; }
register_write() {
 [ "$1" -ge 0 ] && [ "$1" -le 65535 ] || return 3
 typeset -i16 codec_write_hex=$1
 print -r -- "2078 ${codec_write_hex#16#}" > /sys/kernel/debug/asoc/sprdphone-sc2730/codec:sc27xx-audio-codec/codec_reg
 [ "$(register_read)" = "$1" ]
}
control_names='VBC_MUX_ADC0_SOURCE VBC_MUX_ADC0 VBC_MUX_AUDRCD01 VBC_MUX_AP01_DSP_RCD VBC_DUMP_POS'
# SC2730 ANA_CDC14.PA_EN (bit 6) gates the physical speaker amplifier.
# Keep DAPM pins and digital/DSP clocks untouched; only this bit is owned.
# Source: sprd-linux/ud710_bsp 4aaa077f, sc2730/sprd-codec.{c,h}.
pa_read() { codec_read pa; }
pa_write() {
 [ "$1" -ge 0 ] && [ "$1" -le 65535 ] || return 3
 typeset -i16 codec_write_hex=$1
 print -r -- "20ac ${codec_write_hex#16#}" > /sys/kernel/debug/asoc/sprdphone-sc2730/codec:sc27xx-audio-codec/codec_reg
 [ "$(pa_read)" = "$1" ]
}
quiet_enforce() {
 pa_current=$(pa_read) || return 3
 if [ ! -f "$directory/pa-original-bit" ];then
  print -r -- "$((pa_current & 64))" > "$directory/pa-original-bit" || return 3
 fi
 if [ "$((pa_current & 64))" != 0 ];then pa_write "$((pa_current & 65471))" || return 3;fi
}
quiet_restore() {
 [ -f "$directory/pa-original-bit" ] || return 0
 pa_original_bit=$(cat "$directory/pa-original-bit")
 case "$pa_original_bit" in 0|64):;;*)return 3;;esac
 pa_current=$(pa_read) || return 3
 pa_write "$(((pa_current & 65471) | pa_original_bit))"
}
route_value_valid() {
 case "$1:$2" in
 VBC_MUX_ADC0_SOURCE:ADC_SOURCE_IIS|VBC_MUX_ADC0_SOURCE:ADC_SOURCE_VBCIF|VBC_MUX_ADC0:ADC_IN_IIS0_ADC|VBC_MUX_ADC0:ADC_IN_DAC1|VBC_MUX_AUDRCD01:AUDRCD_IN_ADC0|VBC_MUX_AP01_DSP_RCD:AP01_TO_DSP_DISABLE|VBC_MUX_AP01_DSP_RCD:AP01_TO_DSP_ENABLE|VBC_DUMP_POS:DUMP_POS_DAC0_E|VBC_DUMP_POS:DUMP_POS_DAC1_E)return 0;;*)return 3;;esac
}
snapshot_routes() {
 "$directory/voice_route_control" --get-batch $control_names > "$directory/mixer-routes.tmp" || return 3
 route_index=0
 while read -r name value extra || [ -n "$name$value$extra" ];do
  route_index=$((route_index+1));case "$route_index" in 1)expected_name=VBC_MUX_ADC0_SOURCE;;2)expected_name=VBC_MUX_ADC0;;3)expected_name=VBC_MUX_AUDRCD01;;4)expected_name=VBC_MUX_AP01_DSP_RCD;;5)expected_name=VBC_DUMP_POS;;*)return 3;;esac
  [ "$name" = "$expected_name" ] && [ -z "$extra" ] && route_value_valid "$name" "$value" || return 3
  print -r -- "$value" > "$directory/original-$name" || return 3
 done < "$directory/mixer-routes.tmp"
 [ "$route_index" = 5 ]
}
active() {
 pcm_is /proc/asound/card0/pcm5c/sub0/status 'state: RUNNING' &&
 pcm_is /proc/asound/card0/pcm5p/sub0/status 'state: RUNNING'
}
hal_verified() {
 hash_is /vendor/lib/hw/audio.primary.ud710.so e84f278411815bb9b7e7546a668cfe2ffb7a633a29768a897192c0d6ffaf4d41 &&
 hash_is /vendor/etc/primary_audio_policy_configuration.xml 8fa097e8ec43459b6c40dbfcf822f2af4a7aadf49a26cbeac704c95d14415b58 &&
 hash_is /system/lib/vndk-29/libtinyalsa.so d20b1873f0208444522c10b462f91459332a66d4582404142a6a3c1e83f3841a || return 3
 hal_pid=$(pidof android.hardware.audio@2.0-service)
 case "$hal_pid" in ''|*[!0-9]*)return 3;;esac
 [ "$(readlink /proc/"$hal_pid"/exe)" = /vendor/bin/hw/android.hardware.audio@2.0-service ] &&
 [ "$(sha256sum /proc/"$hal_pid"/exe | cut -d' ' -f1)" = 37aa892fa1b24979e803e904f04e4c6cd8b9e8a164c56d2a736a94b4f8f50d31 ] || return 3
 for library in /vendor/lib/hw/audio.primary.ud710.so /system/lib/vndk-29/libtinyalsa.so;do
  inode=$(stat -Lc %i "$library")
  awk -v inode="$inode" -v path="$library" '$2=="r-xp" && $5==inode && $6==path {found=1} END {exit !found}' /proc/"$hal_pid"/maps || return 3
 done
}
# Caller holds the bootstrap flock. A reboot ended the old kernel lifetime;
# its saved DSP/microphone fields must NOT be restored into this new lifetime.
# Keep the old stage and lock as evidence instead of declaring audio restored.
retire_previous_boot() {
 [ ! -e "$lock" ] && [ ! -L "$lock" ] && return 0
 private_root_directory "$lock" && private_root_file "$lock/owner" &&
  private_root_file "$lock/boot-id" || return 3
 previous_attempt=$(cat "$lock/owner");previous_boot=$(cat "$lock/boot-id")
 [ "${#previous_attempt}" = 32 ] || return 3
 case "$previous_attempt" in *[!0-9a-f]*)return 3;;esac
 current_boot=$(boot_read);boot_valid "$previous_boot" && boot_valid "$current_boot" || return 3
 [ "$previous_boot" != "$current_boot" ] || return 3
 previous_directory=/data/local/tmp/original-sim-native-voice/$previous_attempt
 private_root_directory "$previous_directory" && private_root_file "$previous_directory/owner" &&
  private_root_file "$previous_directory/boot-id" || return 3
 [ "$(cat "$previous_directory/owner")" = "$previous_attempt" ] &&
  [ "$(cat "$previous_directory/boot-id")" = "$previous_boot" ] || return 3
 [ ! -e "$previous_directory/retired-lock" ] && [ ! -L "$previous_directory/retired-lock" ] || return 3
 for name in original_sim_call original_sim_voice original_sim_voice_probe voice_capture_direction vbc_ipc_probe;do
  [ ! -d /sys/module/"$name" ] || return 3
 done
 for node in /proc/asound/card0/pcm6c/sub0/status /proc/asound/card0/pcm6p/sub0/status /proc/asound/card0/pcm16c/sub0/status;do
  pcm_is "$node" closed || return 3
 done
 for id in /proc/asound/card[0-9]*/id;do [ "$(cat "$id")" != RemoteSIMVoice ] || return 3;done
 printf '{"previousAttempt":"%s","previousBoot":"%s","currentBoot":"%s","oldKernelLifetimeEnded":true,"audioStateRestored":false}\n' \
  "$previous_attempt" "$previous_boot" "$current_boot" > "$previous_directory/reboot-retirement.json"
 # All admissions in this version hold the kernel flock through claim. mv's
 # destination is absent under that lock, so toybox cannot nest a newer lease.
 mv "$lock" "$previous_directory/retired-lock" || return 3
 phase native-call-prior-boot-retired
}
bootstrap_lock() {
 bootstrap=/data/local/tmp/original-sim-call-state
 if [ ! -e "$bootstrap" ];then mkdir -m 700 "$bootstrap" || return 3;fi
 private_root_directory "$bootstrap" || return 3
 if [ ! -e "$bootstrap/admission.lock" ] && [ ! -L "$bootstrap/admission.lock" ];then
  (set -C;: > "$bootstrap/admission.lock") || return 3
 fi
 private_root_file "$bootstrap/admission.lock" || return 3
 exec 9<> "$bootstrap/admission.lock"
 # Android mksh closes private descriptors across exec. Dup9 to the child's
 # stdin; flock then locks the same open description retained by this shell.
 /system/bin/flock -n 0 <&9 || return 3
}
preflight() {
 app_owned && hal_verified || return 3
 for name in original_sim_call original_sim_voice original_sim_voice_probe voice_capture_direction vbc_ipc_probe;do
  [ ! -d /sys/module/"$name" ] || return 3
 done
 [ ! -e "$lock" ] && [ ! -e "$directory" ] && [ ! -e "$play_directory" ] || return 3
 for status in /proc/asound/card0/pcm*c/sub0/status;do
  case "$status" in
 */pcm5c/*) :;;
 */pcm16c/*)
  if ! pcm_is "$status" closed;then
   [ "$capture_preopened" = 1 ] && capture_owned && pcm_owner_read "$status" RUNNING && [ "$pcm_owner_value" = "$capture_pid" ] || return 3
  fi;;
 *)pcm_is "$status" closed || return 3;;esac
 done
 for file in original_sim_call.ko voice_call_play voice_call_capture vendor-voip-probe.jar preparing-call-probe.jar voice_route_control;do
  case "$file" in original_sim_call.ko)sha=$module_sha;;voice_call_play)sha=$play_sha;;voice_call_capture)sha=$capture_sha;;voice_route_control)sha=$route_sha;;preparing-call-probe.jar)sha=$preparing_probe_sha;;*)sha=$probe_sha;;esac
  hash_is "$assets/$file" "$sha" || return 3
 done
}
capture_owned() {
 [ -r "$directory/capture-process" ] || return 1
 read -r capture_pid capture_start < "$directory/capture-process"
 case "$capture_pid:$capture_start" in ''|*[!0-9:]*)return 3;;esac
 process_is "$capture_pid" "$capture_start" &&
 [ "$(readlink /proc/"$capture_pid"/exe)" = "$directory/native_voice_capture" ] &&
 command_line_is /proc/"$capture_pid"/cmdline "$directory/native_voice_capture" --call-stream "$attempt" 7200 &&
 process_is "$capture_pid" "$capture_start"
}
pcm_owner_read() {
 pcm_owner_value=;pcm_owner_seen=0;pcm_owner_lines=0
 while IFS= read -r pcm_owner_line;do
  pcm_owner_lines=$((pcm_owner_lines+1))
  if [ "$pcm_owner_lines" = 1 ];then [ "$pcm_owner_line" = "state: $2" ] || return 3;fi
  case "$pcm_owner_line" in owner_pid*)
   [ "$pcm_owner_seen" = 0 ] || return 3
   set -- $pcm_owner_line
   [ "$#" = 3 ] && [ "$1" = owner_pid ] && [ "$2" = : ] || return 3
   pcm_owner_value=$3
   case "$pcm_owner_value" in ''|*[!0-9]*|0*)return 3;;esac
   [ "${#pcm_owner_value}" -le 7 ] && [ "$pcm_owner_value" -gt 1 ] && [ "$pcm_owner_value" -le 4194304 ] || return 3
   pcm_owner_seen=1;;
  esac
 done < "$1"
 [ "$pcm_owner_lines" -gt 1 ] && [ "$pcm_owner_seen" = 1 ]
}
uplink_owned() {
 module_owned || return 3
 pcm_owner_read /proc/asound/card0/pcm6c/sub0/status OPEN || return 3
 up_pid=$pcm_owner_value
 process_start_read "$up_pid" || return 3;up_identity=$process_start_value
 pcm_owner_read /proc/asound/card0/pcm6p/sub0/status OPEN &&
 [ "$pcm_owner_value" = "$up_pid" ] &&
 [ "$(readlink /proc/"$up_pid"/exe)" = "$play_directory/voice_pcm_play" ] &&
 command_line_is /proc/"$up_pid"/cmdline "$play_directory/voice_pcm_play" --socket "$card" "$attempt" 115200000 10145 &&
 uid_matches /proc/"$up_pid"/status 0 &&
 hash_is "$play_directory/voice_pcm_play" "$play_sha" &&
 pcm_is /proc/asound/card"$card"/pcm0p/sub0/status 'state: RUNNING' &&
 process_is "$up_pid" "$up_identity"
}
reapply_source() {
 fast_route_set VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF \
  VBC_MUX_ADC0 ADC_IN_DAC1 VBC_MUX_AUDRCD01 AUDRCD_IN_ADC0
}
dial_routes_requested() {
 for dial_marker in dial-route-permit dial-route-requested;do
  dial_path=$assets/$dial_marker
  [ -f "$dial_path" ] && [ ! -L "$dial_path" ] &&
   [ "$(stat -c '%u:%a:%s' "$dial_path")" = 10145:600:33 ] || return 1
  IFS= read -r dial_value < "$dial_path" || return 1
  [ "$dial_value" = "$attempt" ] || return 1
 done
}
prepare_capture_routes() {
# A recorder could start while the call rings; verify again before routing.
for status in /proc/asound/card0/pcm*c/sub0/status;do
 case "$status" in
 */pcm5c/*) :;;
 */pcm16c/*)
  if ! pcm_is "$status" closed;then
   [ "$capture_preopened" = 1 ] && capture_owned && pcm_owner_read "$status" RUNNING && [ "$pcm_owner_value" = "$capture_pid" ] || return 3
  fi;;
 *)pcm_is "$status" closed || return 3;;esac
done
if [ "$routes_prepared" = 0 ];then
 if [ "$routes_snapshotted" = 0 ];then
  snapshot_routes || return 3
  routes_snapshotted=1
 fi
 dump_original=$(fast_route_read 'S_VBC_DUMP SWITCH') || return 3
 [ "$dump_original" = Off ] || return 3
 phase native-call-routes-snapshotted
fi
route_ready=0
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20;do
 app_owned && active && [ ! -f "$assets/stop" ] || return 3
 if fast_on 'Speaker Function' && fast_on 'SPKL Mixer DACLSPKL Switch';then route_ready=1;break;fi
 sleep 0.1
done
[ "$route_ready" = 1 ] || return 3
quiet_enforce
phase native-call-handset-quiet
touch "$directory/controls-changed"
fast_route_set VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF \
 VBC_MUX_ADC0 ADC_IN_DAC1 VBC_MUX_AUDRCD01 AUDRCD_IN_ADC0 \
 VBC_MUX_AP01_DSP_RCD AP01_TO_DSP_ENABLE VBC_DUMP_POS DUMP_POS_DAC1_E \
 'S_VBC_DUMP SWITCH' On || return 3
original=$(register_read)
if [ ! -f "$directory/register-original" ];then
 [ "$((original & 15))" = 3 ] || return 3
 print -r -- "$original" > "$directory/register-original"
else
 case "$((original & 15))" in 0|3):;;*)return 3;;esac
fi
register_write "$((original & 65520))"
# The handset uses DMIC, which bypasses the four analog mixer bits. Select
# the already isolated analog input without disabling shared DAPM clocks.
# Snapshot before changing; the root guardian restores this field too.
[ "$(fast_route_read 'Digital ADC1 In Sel')" = ADC ] || return 3
digital_original=$(fast_route_read 'Digital ADC In Sel')
case "$digital_original" in ADC|DAC|DMIC):;;*)return 3;;esac
# HAL can already select ADC for a cellular call and later restore DMIC.
# Do not replay an unchanged in-call value over HAL's later idle selection.
if [ "$digital_original" != ADC ];then
 if [ ! -f "$directory/digital-adc-original" ];then
  print -r -- "$digital_original" > "$directory/digital-adc-original"
 fi
 fast_route_set 'Digital ADC In Sel' ADC || return 3
fi
[ "$(fast_route_read 'Digital ADC In Sel')" = ADC ] || return 3
phase native-call-dsp-configured
routes_prepared=1
}
active_watcher_owned() {
 watcher_file=${1:-active-watcher-process}
 case "$watcher_file" in active-watcher-process|capture-active-watcher-process|early-probe-process|early-capture-process):;;*)return 3;;esac
 [ -f "$directory/$watcher_file" ] || return 1
 private_root_file "$directory/$watcher_file" || return 3
 read -r watcher_pid watcher_start < "$directory/$watcher_file" || return 3
 case "$watcher_pid:$watcher_start" in ''|*[!0-9:]*)return 3;;esac
 [ -n "$watcher_start" ] && [ "$watcher_pid" -gt 1 ] || return 3
 process_is "$watcher_pid" "$watcher_start" || return 1
 uid_matches /proc/"$watcher_pid"/status 0 || return 3
 process_is "$watcher_pid" "$watcher_start" || return 1
}
stop_active_watcher() {
 watcher_cleanup_error=0
 for watcher_name in active-watcher-process capture-active-watcher-process early-probe-process early-capture-process;do
  if active_watcher_owned "$watcher_name";then
   kill -TERM "$watcher_pid" 2>/dev/null || :
   for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20;do
    process_is "$watcher_pid" "$watcher_start" || break
    [ "${process_state_value:-unknown}" != Z ] || break
    sleep .05
   done
   if process_is "$watcher_pid" "$watcher_start" && [ "${process_state_value:-unknown}" != Z ];then watcher_cleanup_error=3
   else wait "$watcher_pid" 2>/dev/null || :;fi
  else watcher_result=$?;[ "$watcher_result" = 1 ] || watcher_cleanup_error=3;fi
 done
 return "$watcher_cleanup_error"
}
# Per-attempt packaged state watcher; no fixed diagnostic-directory dependency.
capture_preopened=0;dial_routes_authorized=0
early_prepare_probe() {
 private_root_file "$directory/preparing-probe.jar" && hash_is "$directory/preparing-probe.jar" "$preparing_probe_sha" || return 3
 CLASSPATH="$directory/preparing-probe.jar" /system/bin/app_process /system/bin PreparingCallProbe --await-request "$attempt" > "$directory/early-probe.log" 2> "$directory/early-probe-error.log" &
 early_pid=$!;early_start=$(process_start "$early_pid") || return 3
 print -r -- "$early_pid $early_start" > "$directory/early-probe-process"
 phase native-call-early-probe-started
}
# Read-only TYH211U/SC2730 admission checks. The controller owns `directory`
# and verifies the unchanged route helper's hash before calling these functions.
codec_isolation_ready() {
 awk '
 /analog part/ {analog=1;next}
 analog && ($1=="0x0070" || $1=="0x00a0") {
  if (NF!=6 || ++seen[$1]!=1) {bad=1;next}
  column=($1=="0x0070" ? 5:6);value=$column
  if (length(value)!=6 || substr(value,1,2)!="0x" || substr(value,3) ~ /[^0-9a-f]/) {bad=1;next}
  number=0
  for (digit=3;digit<=6;digit++)number=number*16+index("0123456789abcdef",substr(value,digit,1))-1
  if ($1=="0x0070")mic=number;else pa=number
 }
 END {
  if (bad || seen["0x0070"]!=1 || seen["0x00a0"]!=1)exit 3
  # These are physical enable bits, not volume gains. Preserve all other bits.
  if (mic%16!=0 || int(pa/64)%2!=0)exit 3
 }' /proc/asound/card0/sprd-codec
}
adc_inputs_ready() {
 adc_inputs=$("$directory/voice_route_control" --get-batch 'Digital ADC In Sel' 'Digital ADC1 In Sel') || return 3
 [ "$adc_inputs" = 'Digital ADC In Sel ADC
Digital ADC1 In Sel ADC' ]
}
prepared_hardware_ready() {
 codec_isolation_ready && adc_inputs_ready
}

early_capture_dialing() {
 phase native-call-early-eligibility-start
 # Set only after the immutable App permit and target-bound DIALING request
 # pass in this same root process. Stop/PID/endpoints remain live checks.
 [ "$dial_routes_authorized" = 1 ] && app_owned && active && [ ! -f "$assets/stop" ] || return 3
 phase native-call-early-eligibility-verified
 # The six-item preparation batch already read back ADC0/DAC1 and AUDRCD01.
 # Verify the same physical fields before requesting a fresh Telecom snapshot.
 quiet_enforce || return 3
 phase native-call-early-quiet-verified
 prepared_hardware_ready || return 3
 phase native-call-early-hardware-verified
 "$directory/native_voice_capture" --publish-markers "$attempt" early-capture-configured early-capture-permit early-check-request || return 3
 phase native-call-early-markers-published
 phase native-call-early-snapshot-requested
 early_ready=0
 for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20;do
  app_owned && active && [ ! -f "$assets/stop" ] || return 3
  if [ -s "$directory/early-call-state.json" ];then early_ready=1;break;fi
  if ! active_watcher_owned early-probe-process;then
   [ -s "$directory/early-call-state.json" ] && early_ready=1
   break
  fi
  sleep .05
 done
 if [ "$early_ready" != 1 ];then phase native-call-early-window-unavailable;return 0;fi
 private_root_file "$directory/early-call-state.json" || return 3
 IFS= read -r early_state < "$directory/early-call-state.json" || return 3
 case "$early_state" in
  *'"preparing_call_verified":true,"phase":"DIALING",'*) :;;
  *'"preparing_call_verified":false,"phase":"ACTIVE",'*)
   # Only select a candidate here. C independently checks the original ACTIVE
   # cache and its normal freshness before opening PCM; this hint grants none.
   phase native-call-warm-active-candidate;;
  *)phase native-call-early-window-missed;return 0;;
 esac
 "$directory/native_voice_capture" --publish-markers "$attempt" warm-capture-permit || return 3
 print -r -- "attempt=$attempt
profile=CALL_DUMP16_IRQ" > "$directory/permit"
 print -r -- "$attempt" > "$directory/stream-permit"
 "$directory/native_voice_capture" --call-stream "$attempt" 7200 > "$directory/statistics.jsonl" 2> "$directory/capture-error.log" &
 capture_pid=$!;capture_start=$(process_start "$capture_pid") || return 3
 print -r -- "$capture_pid $capture_start" > "$directory/capture-process"
 for i in 1 2 3 4 5 6 7 8 9 10;do
  if grep -q '"phase":"native-dump-started"' "$directory/statistics.jsonl";then capture_preopened=1;break;fi
  app_owned && capture_owned && [ ! -f "$assets/stop" ] || return 3
  sleep .02
 done
 if [ "$capture_preopened" != 1 ];then
  # Retry only an already-terminal admission failure; never retry a live
  # or started hardware instance. Preserve the consumed warm claim.
  if capture_owned && [ "$process_state_value" != Z ];then return 3;fi
  early_exit=0;wait "$capture_pid" || early_exit=$?
  [ "$early_exit" = 3 ] && pcm_is /proc/asound/card0/pcm16c/sub0/status closed || return 3
  ! grep -q '"phase":"native-dump-started"' "$directory/statistics.jsonl" || return 3
  grep -q '"stage":"admission","frames":0,' "$directory/statistics.jsonl" || return 3
  grep -q '"cleanupError":0,' "$directory/statistics.jsonl" || return 3
  grep -q '"socketConnected":false,' "$directory/statistics.jsonl" || return 3
  mv "$directory/warm-capture-permit" "$directory/warm-capture-permit.retired" || return 3
  mv "$directory/statistics.jsonl" "$directory/warm-admission-rejected.jsonl" || return 3
  phase native-call-continuous-admission-fallback
  return 0
 fi
 phase native-call-continuous-capture-started
 return 0
}

speaker_routes_ready() {
 speaker_routes=$("$directory/voice_route_control" --get-batch 'Speaker Function' 'SPKL Mixer DACLSPKL Switch') || return 3
 [ "$speaker_routes" = 'Speaker Function On
SPKL Mixer DACLSPKL Switch On' ]
}
read_active_snapshot() {
 [ -s "$directory/active-state.json" ] || return 1
 IFS= read -r state < "$directory/active-state.json" || return 1
 case "$state" in *'"call_active_verified":true,'*'"active_wait_completed":true,"verified_elapsed_ms":'*'}') :;;*)return 3;;esac
 active_verified_ms=${state##*\"verified_elapsed_ms\":};active_verified_ms=${active_verified_ms%\}}
 case "$active_verified_ms" in ''|*[!0-9]*)return 3;;esac
 case "$active_verified_ms" in 0[0-9]*)return 3;;esac
 [ "${#active_verified_ms}" -le 15 ] || return 3
}
active_snapshot_fresh() {
 uptime_read
 snapshot_age_ms=$((uptime_cs*10-active_verified_ms))
 # /proc/uptime rounds down to centiseconds, elapsedRealtime to milliseconds.
 [ "$snapshot_age_ms" -ge -10 ] && [ "$snapshot_age_ms" -le 1000 ]
}
active_wait_running_or_completed() {
 # The reader may publish its final line and exit between the first empty
 # read and this lifetime check. Re-read after observed completion before
 # declaring failure; the outer loop still checks freshness and PCM state.
 if active_watcher_owned;then
  [ "${process_state_value:-unknown}" = Z ] || return 0
 else
  watcher_result=$?;[ "$watcher_result" = 1 ] || return 3
 fi
 read_active_snapshot || return 3
}
recover() {
 # An old guard or manual retry cannot replay controls after a reboot.
 stage_owned && private_root_file "$directory/boot-id" &&
  [ "$(cat "$directory/boot-id")" = "$(boot_read)" ] || return 3
 if [ -f "$directory/restored" ];then
  if lock_owned;then
   private_root_file "$lock/boot-id" && [ "$(cat "$lock/boot-id")" = "$(boot_read)" ] || return 3
   rm "$lock/owner" "$lock/boot-id" && rmdir "$lock" || return 3
  fi
  phase native-call-restored;return 0
 fi
 lock_owned && stage_owned && private_root_file "$lock/boot-id" &&
  [ "$(cat "$lock/boot-id")" = "$(boot_read)" ] || return 3
 # Only one restorer writes controls. A dead restorer leaves ownership intact
 # for inspection instead of another process guessing that cleanup completed.
 if ! mkdir "$directory/restoring" 2>/dev/null;then
  private_root_directory "$directory/restoring" || return 3
  read -r restore_pid restore_start < "$directory/restoring/owner" || return 3
  case "$restore_pid:$restore_start" in ''|*[!0-9:]*)return 3;;esac
  process_is "$restore_pid" "$restore_start" && return 3
  rm "$directory/restoring/owner" && rmdir "$directory/restoring" || return 3
  mkdir "$directory/restoring" || return 3
 fi
 print -r -- "$$ $(process_start $$)" > "$directory/restoring/owner" || return 3
 rm -f "$directory/forwarding-ready" || return 3
 capture_was_owned=0
 if capture_owned;then capture_was_owned=1;kill -TERM "$capture_pid" 2>/dev/null || :;fi
 recovery_error=0
 stop_active_watcher || recovery_error=3
 if [ "$capture_was_owned" = 1 ];then
  for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30;do
   process_is "$capture_pid" "$capture_start" || break
   [ "${process_state_value:-unknown}" != Z ] || break
   sleep .1
  done
  if process_is "$capture_pid" "$capture_start" && [ "${process_state_value:-unknown}" != Z ];then recovery_error=3
  else wait "$capture_pid" 2>/dev/null || :;fi
 fi
 for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20;do
  [ "$(head -n 1 /proc/asound/card0/pcm16c/sub0/status)" != closed ] || break
  sleep 0.1
 done
 [ "$(head -n 1 /proc/asound/card0/pcm16c/sub0/status)" = closed ] || recovery_error=3
 if [ -f "$directory/register-original" ];then
  old=$(cat "$directory/register-original");case "$old" in ''|*[!0-9]*)return 3;;esac
  [ "$old" -le 65535 ] || return 3
  state=unknown
  # Telecom can remain DISCONNECTING briefly after BYE. Wait for a real
  # ACTIVE/IDLE snapshot before choosing the matching microphone restoration.
  for i in 1 2 3 4 5 6 7 8 9 10;do
   state=$(CLASSPATH="$directory/probe.jar" /system/bin/app_process /system/bin VendorVoipProbe --call-state) || state=unknown
   case "$state" in *'"current_call_state":"IDLE"'*|*'"call_active_verified":true'*)break;;esac
   sleep 0.2
  done
  case "$state" in *'"current_call_state":"IDLE"'*)bits=0;;*'"call_active_verified":true'*)bits=$((old & 15));;*)bits=$((old & 15));recovery_error=3;;esac
  current=$(register_read) || return 3
  register_write "$(((current & 65520) | bits))" || recovery_error=3
 fi
 # Never unload an unknown or referenced module. Uplink closes on its App
 # socket; do not kill a possibly blocked DMA owner to make a test pass.
 for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20;do
  [ ! -d "$parameters" ] && break
  module_owned || return 3
  [ "$(cat /sys/module/$module/refcnt)" != 0 ] || break
  sleep 0.1
 done
 if [ -d "$parameters" ];then
  module_owned && [ "$(cat /sys/module/$module/refcnt)" = 0 ] && /system/bin/rmmod "$module" || recovery_error=3
 fi
 # Both native endpoints must be gone before the final DSP selections are
 # restored; their shutdown transactions can otherwise overwrite restoration.
 if [ -f "$directory/controls-changed" ] && [ "$recovery_error" = 0 ];then
  /system/bin/tinymix 'S_VBC_DUMP SWITCH' 0 >/dev/null || recovery_error=3
  for name in $control_names;do
   value=$(cat "$directory/original-$name")
   route_value_valid "$name" "$value" || return 3
   /system/bin/tinymix "$name" "$value" >/dev/null || recovery_error=3
   [ "$(route_read "$name")" = "$value" ] || recovery_error=3
  done
 fi
 if [ -f "$directory/digital-adc-original" ] && [ "$recovery_error" = 0 ];then
  original_digital=$(cat "$directory/digital-adc-original")
  case "$original_digital" in ADC|DAC|DMIC):;;*)return 3;;esac
  /system/bin/tinymix 'Digital ADC In Sel' "$original_digital" >/dev/null || recovery_error=3
  [ "$(route_read 'Digital ADC In Sel')" = "$original_digital" ] || recovery_error=3
 fi
 quiet_restore || recovery_error=3
 if [ "$recovery_error" = 0 ];then
  print -r -- "$attempt" > "$directory/restored" || return 3
  rm "$lock/owner" "$lock/boot-id" && rmdir "$lock" || return 3
  phase native-call-restored
 else phase native-call-recovery-incomplete;fi
 return "$recovery_error"
}
if [ "$mode" = --preflight ];then preflight;phase native-call-preflight-passed;exit 0;fi
if [ "$mode" = --retire-prior-boot ];then
 app_owned && hal_verified || exit 3
 bootstrap_lock
 retire_previous_boot
 exit $?
fi
if [ "$mode" = --recover ];then recover;exit $?;fi
if [ "$mode" = --guard ];then
 lock_owned && stage_owned || exit 3
 read -r controller_pid controller_start < "$directory/controller-process"
 while process_is "$controller_pid" "$controller_start" && app_owned && [ ! -f "$directory/restored" ];do sleep 1;done
 # Give the live controller time to finish its own teardown after App death.
 for i in 1 2 3 4 5 6 7 8 9 10;do
  [ -f "$directory/restored" ] && exit 0
  process_is "$controller_pid" "$controller_start" || break
  sleep 0.5
 done
 [ -f "$directory/restored" ] || recover
 exit $?
fi
app_owned || exit 3
bootstrap_lock
retire_previous_boot
phase native-call-preflight-start
preflight
phase native-call-preflight-done
[ "$mode" = --warm ] || active || exit 3
mkdir -m 700 "$lock"
print -r -- "$attempt" > "$lock/owner"
current_boot=$(boot_read);boot_valid "$current_boot"
print -r -- "$current_boot" > "$lock/boot-id"
cleanup() {
 result=$?;trap - EXIT HUP INT TERM
 phase native-call-stopping
 if stage_owned;then recover || result=3
 elif lock_owned;then rm "$lock/owner" "$lock/boot-id";rmdir "$lock"
 fi
 exit "$result"
}
trap cleanup EXIT;trap 'exit 129' HUP;trap 'exit 130' INT;trap 'exit 143' TERM
for parent in /data/local/tmp/original-sim-native-voice /data/local/tmp/original-sim-native-pcm;do
 if [ ! -e "$parent" ];then mkdir -m 700 "$parent";fi
 private_root_directory "$parent" || exit 3
done
mkdir -m 700 "$directory" "$play_directory"
print -r -- "$attempt" > "$directory/owner"
print -r -- "$current_boot" > "$directory/boot-id"
print -r -- "$$ $(process_start $$)" > "$directory/controller-process"
/system/bin/flock -u 0 <&9
exec 9>&-
cp "$assets/native_call_audio.sh" "$directory/controller.sh"
cp "$assets/voice_call_capture" "$directory/native_voice_capture"
cp "$assets/voice_call_play" "$play_directory/voice_pcm_play"
cp "$assets/original_sim_call.ko" "$directory/voice.ko"
cp "$assets/vendor-voip-probe.jar" "$directory/probe.jar"
cp "$assets/preparing-call-probe.jar" "$directory/preparing-probe.jar"
cp "$assets/voice_route_control" "$directory/voice_route_control"
chmod 700 "$directory/controller.sh" "$directory/native_voice_capture" "$play_directory/voice_pcm_play" "$directory/voice_route_control"
chmod 600 "$directory/voice.ko" "$directory/probe.jar" "$directory/preparing-probe.jar"
hash_is "$directory/voice.ko" "$module_sha" && hash_is "$directory/native_voice_capture" "$capture_sha" &&
 hash_is "$play_directory/voice_pcm_play" "$play_sha" && hash_is "$directory/probe.jar" "$probe_sha" &&
 hash_is "$directory/voice_route_control" "$route_sha" && hash_is "$directory/preparing-probe.jar" "$preparing_probe_sha"
/system/bin/nohup /system/bin/sh "$directory/controller.sh" --guard "$attempt" "$app_pid" "$app_start" "$assets" </dev/null >"$directory/guard.log" 2>&1 &
for id in /proc/asound/card[0-9]*/id;do [ "$(cat "$id")" != RemoteSIMVoice ] || exit 3;done
/system/bin/insmod "$directory/voice.ko" register_pcm=1 hal_verified=1 duration_s=7380 attempt_id="$attempt"
module_owned
count=0;card=0
for id in /proc/asound/card[0-9]*/id;do
 if [ "$(cat "$id")" = RemoteSIMVoice ];then count=$((count+1));card=${id#/proc/asound/card};card=${card%/id};fi
done
[ "$count" = 1 ] && [ "$card" -ge 1 ] && [ "$card" -le 31 ] || exit 3
print -r -- "$card" > "$directory/card"
routes_prepared=0;routes_snapshotted=0
if [ "$mode" = --warm ];then
 # Only read before cellular dial; mutations still need the owned DIALING permit.
 snapshot_routes || exit 3
 routes_snapshotted=1
 phase native-call-routes-snapshotted-before-dial
 early_prepare_probe || exit 3
 CLASSPATH="$directory/probe.jar" /system/bin/app_process /system/bin VendorVoipProbe --await-active 65000 >"$directory/active-state.json" 2>"$directory/active-state-error.log" &
 watcher_pid=$!
 print -r -- "$watcher_pid $(process_start "$watcher_pid")" > "$directory/active-watcher-process"
 phase native-call-active-watcher-started
 # A second original-HAL-only reader prepares the capture helper's independent
 # check. The helper validates its own fresh result or retains the cold check;
 # it never substitutes the controller's separate active-state.json result.
 CLASSPATH="$directory/probe.jar" /system/bin/app_process /system/bin VendorVoipProbe --await-active-checked 65000 "$attempt" >"$directory/capture-active-state.json" 2>"$directory/capture-active-error.log" &
 watcher_pid=$!
 print -r -- "$watcher_pid $(process_start "$watcher_pid")" > "$directory/capture-active-watcher-process"
 phase native-call-capture-active-watcher-started
 phase native-call-warm-ready
 read warm_start rest </proc/uptime;warm_deadline=$((${warm_start%%.*}+65))
 while :;do
  app_owned && [ ! -f "$assets/stop" ] || exit 0
  read now rest </proc/uptime;[ "${now%%.*}" -lt "$warm_deadline" ] || exit 3
  if read_active_snapshot;then
   if active;then
    if ! active_snapshot_fresh;then
     phase native-call-active-snapshot-expired
     state=$(CLASSPATH="$directory/probe.jar" /system/bin/app_process /system/bin VendorVoipProbe --call-state)
     case "$state" in *'"call_active_verified":true'*) :;;*)exit 3;;esac
    fi
    phase native-call-cellular-active;break
   fi
  else
   watcher_result=$?;[ "$watcher_result" = 1 ] || exit 3
   active_wait_running_or_completed || exit 3
  fi
  if [ "$routes_prepared" = 0 ] && dial_routes_requested && active &&
      speaker_routes_ready;then
   dial_routes_authorized=1
   phase native-call-dial-routes-started
   print -r -- "$attempt" > "$directory/dial-routes-started.tmp"
   mv "$directory/dial-routes-started.tmp" "$directory/dial-routes-started"
   prepare_capture_routes || exit 3
   phase native-call-dial-routes-prepared
   early_capture_dialing || exit 3
  fi
  sleep .05
 done
else
 state=$(CLASSPATH="$directory/probe.jar" /system/bin/app_process /system/bin VendorVoipProbe --call-state)
 case "$state" in *'"call_active_verified":true'*) :;;*)exit 3;;esac
fi
if [ "$capture_preopened" = 0 ];then
 print -r -- "attempt=$attempt
profile=CALL_DUMP16_IRQ" > "$directory/permit"
 print -r -- "$attempt" > "$directory/stream-permit"
 "$directory/native_voice_capture" --call-stream "$attempt" 7200 >"$directory/statistics.jsonl" 2>"$directory/capture-error.log" &
 capture_pid=$!
 print -r -- "$capture_pid $(process_start "$capture_pid")" > "$directory/capture-process"
 phase native-call-capture-verification-started
else
 capture_owned || exit 3
 phase native-call-continuous-capture-reused
fi
if [ "$capture_preopened" = 1 ];then
 app_owned && active && capture_owned && [ ! -f "$assets/stop" ] || exit 3
 retained_routes=$("$directory/voice_route_control" --get-batch VBC_MUX_ADC0_SOURCE VBC_MUX_ADC0 VBC_MUX_AUDRCD01 VBC_MUX_AP01_DSP_RCD VBC_DUMP_POS 'S_VBC_DUMP SWITCH' 'Digital ADC In Sel' 'Digital ADC1 In Sel') || exit 3
 print -r -- "$retained_routes" > "$directory/retained-routes-readback"
 [ "$retained_routes" = 'VBC_MUX_ADC0_SOURCE ADC_SOURCE_VBCIF
VBC_MUX_ADC0 ADC_IN_DAC1
VBC_MUX_AUDRCD01 AUDRCD_IN_ADC0
VBC_MUX_AP01_DSP_RCD AP01_TO_DSP_ENABLE
VBC_DUMP_POS DUMP_POS_DAC1_E
S_VBC_DUMP SWITCH On
Digital ADC In Sel ADC
Digital ADC1 In Sel ADC' ] && codec_isolation_ready && speaker_routes_ready || exit 3
 # Cached route values are only a diagnostic selection criterion. Actual
 # post-ACTIVE DMA progress/media is required to assess this no-replay trial.
 phase native-call-warm-routes-retained
else
 prepare_capture_routes || exit 3
fi
# The helper has independently checked ACTIVE in parallel. Its PCM admission
# also requires this root-owned nonce marker and still-running call endpoints.
print -r -- "$attempt" > "$directory/capture-configured.tmp"
mv "$directory/capture-configured.tmp" "$directory/capture-configured"
phase native-call-capture-configured
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20;do
 grep -q '"phase":"native-dump-started"' "$directory/statistics.jsonl" && break
 capture_owned || exit 3;sleep 0.1
done
grep -q '"phase":"native-dump-started"' "$directory/statistics.jsonl" || exit 3
phase native-call-before-prepared-source-replay
reapply_source
phase native-call-after-prepared-source-replay
quiet_enforce
uptime_read
printf '{"phase":"native-call-prepared","attempt":"%s","card":%s,"uptimeMs":%s}\n' "$attempt" "$card" "$((uptime_cs*10))"
ready=0
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30;do
 app_owned && active && capture_owned && [ ! -f "$assets/stop" ] || exit 3
 if uplink_owned;then ready=1;break;fi
 sleep 0.1
done
[ "$ready" = 1 ] || exit 3
phase native-call-before-forwarding-source-replay
reapply_source
phase native-call-after-forwarding-source-replay
quiet_enforce
[ "$(( $(register_read) & 15 ))" = 0 ] || exit 3
# Fresh data is distinct from RUNNING, an open socket and a prepared uplink.
# Only the warm path waits for a post-independent-ACTIVE PCM period.
if [ "$capture_preopened" = 1 ];then
 uptime_read;fresh_deadline_ms=$((uptime_cs*10+750))
 while ! grep -q '"phase":"native-capture-warm-fresh-after-active"' "$directory/statistics.jsonl";do
  app_owned && active && capture_owned && [ ! -f "$assets/stop" ] || exit 3
  uptime_read;[ "$((uptime_cs*10))" -lt "$fresh_deadline_ms" ] || exit 3
  sleep .02
 done
 app_owned && active && capture_owned && [ ! -f "$assets/stop" ] || exit 3
 phase native-call-warm-fresh-data-confirmed
fi
up_start=$(process_start "$up_pid")
print -r -- "$attempt" > "$directory/forwarding-ready.tmp"
mv "$directory/forwarding-ready.tmp" "$directory/forwarding-ready"
phase native-call-forwarding-ready
uptime_read;isolation_start=$uptime_seconds;previous_check=$uptime_cs;maximum_gap_cs=0;isolation_checks=0
print -r -- "$isolation_start" > "$directory/isolation-start.tmp"
mv "$directory/isolation-start.tmp" "$directory/isolation-start"
# Admission above verifies executable hashes, UID, command, module nonce and
# both PCM owners. These reviewed helpers do not exec after admission. Pin
# their PID/start lifetime here rather than rehashing binaries every half second.
while process_is "$app_pid" "$app_start" && process_is "$capture_pid" "$capture_start" &&
 pcm_is /proc/asound/card0/pcm5c/sub0/status 'state: RUNNING' &&
 pcm_is /proc/asound/card0/pcm5p/sub0/status 'state: RUNNING' && [ ! -f "$assets/stop" ];do
 [ "$(( $(register_read) & 15 ))" = 0 ] || exit 3
 [ "$(route_read 'Digital ADC In Sel')" = ADC ] || exit 3
 quiet_enforce || exit 3
 uptime_read;gap_cs=$((uptime_cs-previous_check));previous_check=$uptime_cs
 [ "$gap_cs" -le "$maximum_gap_cs" ] || maximum_gap_cs=$gap_cs
 isolation_checks=$((isolation_checks+1))
 if ! process_is "$up_pid" "$up_start" || ! pcm_is /proc/asound/card"$card"/pcm0p/sub0/status 'state: RUNNING';then
  [ -f "$assets/stop" ] && break;exit 3
 fi
 sleep 0.5
done
uptime_read
printf '{"phase":"native-call-isolation","attempt":"%s","startedUptimeSeconds":%s,"endedUptimeSeconds":%s,"checks":%s,"maximumCheckGapMs":%s,"analogInputBits":0}\n' "$attempt" "$isolation_start" "$uptime_seconds" "$isolation_checks" "$((maximum_gap_cs*10))" > "$directory/isolation.json"
phase native-call-ending
exit 0
