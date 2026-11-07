#!/system/bin/sh
# Temporary policy trial; vendor partition contents are never written.
set -eu
[ "$#" = 1 ] || exit 2
mode=$1
case "$mode" in --check-only|--enable-trial|--check-native-only|--enable-native-trial|--restore|--watchdog) ;; *) exit 2;; esac
[ "$(id -u)" = 0 ] || exit 2
[ "$(getprop ro.product.model)" = TYH211U ] || exit 2
[ "$(getprop ro.build.version.sdk)" = 29 ] || exit 2
TARGET=/vendor/etc/primary_audio_policy_configuration.xml
SOURCE=/data/local/tmp/phone-voip-policy.xml
LEASE=/data/local/tmp/original-sim-voip-policy-trial
ORIGINAL_SHA=8fa097e8ec43459b6c40dbfcf822f2af4a7aadf49a26cbeac704c95d14415b58
CANDIDATE_SHA=4463ef5c637a21d0c34fa45c471d22ece751d4a7c9846e52ec8c034e000cbd9f
PROBE_SHA=9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42
HAL_TARGET=/vendor/lib/hw/audio.primary.ud710.so
HAL_SOURCE=/data/local/tmp/phone-voip-hal.so
HAL_ORIGINAL_SHA=e84f278411815bb9b7e7546a668cfe2ffb7a633a29768a897192c0d6ffaf4d41
HAL_CANDIDATE_SHA=d3ed748fc754493d5d7b6736fa0ed6e749196a4cd66d78f7a00127553c02250b
native_trial=0
case "$mode" in --check-native-only|--enable-native-trial) native_trial=1;; esac
[ ! -f "$LEASE/hal.so" ] || native_trial=1
sha() { sha256sum "$1" | cut -d' ' -f1; }
idle() {
  [ "$(sha /data/local/tmp/phone-vendor-voip-probe.jar)" = "$PROBE_SHA" ] || return 2
  state=$(CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar /system/bin/timeout 7 /system/bin/app_process /system/bin VendorVoipProbe --call-state) || return 2
  case "$state" in *'"current_call_state":"IDLE","aggregate_call_state":0,'*) return 0;; *) return 2;; esac
}
master_namespace() {
  [ "$(readlink /proc/self/ns/mnt)" = "$(readlink /proc/1/ns/mnt)" ] || return 2
}
stop_native_audio() {
  /system/bin/setprop ctl.stop audioserver
  /system/bin/setprop ctl.stop vendor.audio-hal-2-0
  for n in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    if [ "$(getprop init.svc.audioserver)" = stopped ] && [ "$(getprop init.svc.vendor.audio-hal-2-0)" = stopped ]; then return 0; fi
    sleep 1
  done
  /system/bin/setprop ctl.start vendor.audio-hal-2-0
  /system/bin/setprop ctl.start audioserver
  return 3
}
restart_audio() {
  if [ "$native_trial" = 1 ]; then
    hal_old=$(pidof android.hardware.audio@2.0-service || true)
    /system/bin/setprop ctl.restart vendor.audio-hal-2-0
    hal_ready=0
    for n in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
      sleep 1
      hal_new=$(pidof android.hardware.audio@2.0-service || true)
      if [ -n "$hal_new" ] && [ "$hal_new" != "$hal_old" ] && [ "$(getprop init.svc.vendor.audio-hal-2-0)" = running ]; then hal_ready=1; break; fi
    done
    [ "$hal_ready" = 1 ] || return 3
  fi
  old=$(pidof audioserver || true)
  /system/bin/setprop ctl.restart audioserver
  for n in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    sleep 1
    new=$(pidof audioserver || true)
    if [ -n "$new" ] && [ "$new" != "$old" ] && [ "$(getprop init.svc.audioserver)" = running ] &&
       /system/bin/service check media.audio_policy | /system/bin/grep -q ': found'; then return 0; fi
  done
  return 3
}
loaded_hal() {
  pid=$(pidof android.hardware.audio@2.0-service) || return 3
  case "$pid" in ''|*[!0-9]*) return 3;; esac
  inode=$(stat -c %i "$HAL_TARGET") || return 3
  awk -v inode="$inode" -v path="$HAL_TARGET" '$5 == inode && $6 == path { found=1 } END { exit !found }' "/proc/$pid/maps" || return 3
}
loaded_policy() {
  policy=$(/system/bin/timeout 5 /system/bin/dumpsys media.audio_policy) || return 3
  if [ "$1" = trial ]; then
    printf '%s\n' "$policy" | awk '
      /- name:/ { wanted = ($0 ~ /- name: original_sim_voip_rx$/) }
      wanted && /format: AUDIO_FORMAT_PCM_16_BIT/ { format=1 }
      wanted && /sampling rates:8000, 16000/ { rate=1 }
      wanted && /channel masks:0x0001$/ { mono=1 }
      wanted && /flags:.*AUDIO_OUTPUT_FLAG_DIRECT.*AUDIO_OUTPUT_FLAG_VOIP_RX/ { flags=1 }
      END { exit !(format && rate && mono && flags) }' || return 3
  else
    case "$policy" in *'- name: primary output'*) ;; *) return 3;; esac
    case "$policy" in *'- name: voice_tx'*) ;; *) return 3;; esac
    case "$policy" in *'- name: original_sim_voip_rx'*) return 3;; esac
  fi
}
stop_watchdog() {
  [ -f "$LEASE/watchdog-pid" ] || return 0
  pid=$(cat "$LEASE/watchdog-pid")
  case "$pid" in ''|*[!0-9]*) return 2;; esac
  if [ "$pid" != "$$" ] && [ -r "/proc/$pid/cmdline" ]; then
    command=$(tr '\000' ' ' <"/proc/$pid/cmdline")
    case "$command" in *"$LEASE/restore.sh --watchdog"*) kill "$pid" 2>/dev/null || true;; esac
  fi
}
restore() {
  master_namespace || return 2
  idle || return 2
  if [ ! -e "$LEASE" ]; then
    [ "$(sha "$TARGET")" = "$ORIGINAL_SHA" ] || return 2
    echo '{"policy_already_restored":true}'
    return 0
  fi
  [ -d "$LEASE" ] && [ ! -L "$LEASE" ] && [ "$(stat -c %u "$LEASE")" = 0 ] || return 2
  if [ "$native_trial" = 1 ]; then
    if [ "$(stat -c %d:%i "$HAL_TARGET")" = "$(stat -c %d:%i "$LEASE/hal.so")" ]; then
      [ "$(sha "$HAL_TARGET")" = "$HAL_CANDIDATE_SHA" ] || return 2
    else
      [ "$(sha "$HAL_TARGET")" = "$HAL_ORIGINAL_SHA" ] || return 2
    fi
  fi
  # Check policy ownership before unmounting either member of a native trial.
  if [ "$(sha "$TARGET")" != "$ORIGINAL_SHA" ]; then
    [ -f "$LEASE/policy.xml" ] && [ "$(stat -c %d:%i "$TARGET")" = "$(stat -c %d:%i "$LEASE/policy.xml")" ] && [ "$(sha "$TARGET")" = "$CANDIDATE_SHA" ] || return 2
  fi
  mounted=0
  if [ "$native_trial" = 1 ] && [ "$(stat -c %d:%i "$HAL_TARGET")" = "$(stat -c %d:%i "$LEASE/hal.so")" ]; then
    touch "$LEASE/restart-needed"
    # A mapped HAL library is busy: release its process before unmounting.
    stop_native_audio || return 3
    /system/bin/umount "$HAL_TARGET" || { restart_audio || true; return 3; }
    mounted=1
  fi
  if [ -f "$LEASE/policy.xml" ] && [ "$(stat -c %d:%i "$TARGET")" = "$(stat -c %d:%i "$LEASE/policy.xml")" ]; then
    [ "$(sha "$TARGET")" = "$CANDIDATE_SHA" ] || return 2
    touch "$LEASE/restart-needed"
    /system/bin/umount "$TARGET" || { restart_audio || true; return 3; }
    mounted=1
  fi
  [ "$(sha "$TARGET")" = "$ORIGINAL_SHA" ] || return 3
  if [ "$mounted" = 1 ] || [ -f "$LEASE/restart-needed" ]; then
    restart_audio || return 3
    loaded_policy original || return 3
    if [ "$native_trial" = 1 ]; then loaded_hal || return 3; fi
  fi
  stop_watchdog || return 3
  rm -f "$LEASE/policy.xml" "$LEASE/hal.so" "$LEASE/restore.sh" "$LEASE/watchdog-pid" "$LEASE/watchdog.log" "$LEASE/restart-needed"
  rmdir "$LEASE"
  echo '{"policy_restored":true,"original_partition_written":false}'
}
case "$mode" in
  --restore) restore; exit $?;;
  --watchdog)
    sleep 600
    # An unrelated active cellular call must not be interrupted for cleanup.
    until idle; do sleep 5; done
    restore; exit $?;;
esac
idle
[ "$(sha "$TARGET")" = "$ORIGINAL_SHA" ] || exit 2
[ -f "$SOURCE" ] && [ ! -L "$SOURCE" ] && [ "$(sha "$SOURCE")" = "$CANDIDATE_SHA" ] || exit 2
[ "$(getprop init.svc.audioserver)" = running ] || exit 2
if [ "$native_trial" = 1 ]; then
  [ "$(sha "$HAL_TARGET")" = "$HAL_ORIGINAL_SHA" ] || exit 2
  [ -f "$HAL_SOURCE" ] && [ ! -L "$HAL_SOURCE" ] && [ "$(sha "$HAL_SOURCE")" = "$HAL_CANDIDATE_SHA" ] || exit 2
  [ "$(getprop init.svc.vendor.audio-hal-2-0)" = running ] || exit 2
  loaded_hal
fi
if [ "$mode" = --check-only ] || [ "$mode" = --check-native-only ]; then
  echo '{"trial_ready":true,"settings_written":false,"services_restarted":false}'
  exit 0
fi
master_namespace
mkdir "$LEASE"
chmod 700 "$LEASE"
cleanup() {
  code=$?
  trap - EXIT HUP INT TERM
  restore || { echo '{"policy_restore_unconfirmed":true,"watchdog_retained":true}'; code=3; }
  exit "$code"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
cp "$SOURCE" "$LEASE/policy.xml"
chmod 444 "$LEASE/policy.xml"
cp "$0" "$LEASE/restore.sh"
chmod 700 "$LEASE/restore.sh"
label=$(ls -Z "$TARGET" | cut -d' ' -f1)
case "$label" in u:object_r:*:s0) ;; *) exit 2;; esac
chcon "$label" "$LEASE/policy.xml"
[ "$(sha "$LEASE/policy.xml")" = "$CANDIDATE_SHA" ] || exit 2
if [ "$native_trial" = 1 ]; then
  cp "$HAL_SOURCE" "$LEASE/hal.so"
  chmod 444 "$LEASE/hal.so"
  hal_label=$(ls -Z "$HAL_TARGET" | cut -d' ' -f1)
  [ "$hal_label" = u:object_r:vendor_file:s0 ] || exit 2
  chcon "$hal_label" "$LEASE/hal.so"
  [ "$(sha "$LEASE/hal.so")" = "$HAL_CANDIDATE_SHA" ] || exit 2
fi
/system/bin/nohup /system/bin/sh "$LEASE/restore.sh" --watchdog </dev/null >"$LEASE/watchdog.log" 2>&1 &
watchdog=$!
echo "$watchdog" >"$LEASE/watchdog-pid"
kill -0 "$watchdog" 2>/dev/null || exit 3
idle
/system/bin/mount -o bind "$LEASE/policy.xml" "$TARGET"
[ "$(stat -c %d:%i "$TARGET")" = "$(stat -c %d:%i "$LEASE/policy.xml")" ] || exit 3
if [ "$native_trial" = 1 ]; then
  /system/bin/mount -o bind "$LEASE/hal.so" "$HAL_TARGET"
  [ "$(stat -c %d:%i "$HAL_TARGET")" = "$(stat -c %d:%i "$LEASE/hal.so")" ] || exit 3
fi
restart_audio
loaded_policy trial
if [ "$native_trial" = 1 ]; then loaded_hal; fi
[ "$(sha "$TARGET")" = "$CANDIDATE_SHA" ] || exit 3
trap - EXIT HUP INT TERM
echo '{"trial_enabled":true,"watchdog_seconds":600,"original_partition_written":false}'
