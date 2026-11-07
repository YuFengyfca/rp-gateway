#!/system/bin/sh
# One bounded registration refresh. Never dials or changes SIM/network profiles.
set -eu
[ "$#" = 1 ] || exit 2
mode=$1
case "$mode" in --check-only|--refresh-once|--restore|--watchdog) ;; *) exit 2;; esac
[ "$(id -u)" = 0 ] || exit 2
[ "$(getprop ro.product.model)" = TYH211U ] || exit 2
[ "$(getprop ro.build.version.sdk)" = 29 ] || exit 2
LEASE=/data/local/tmp/original-sim-radio-refresh
PROBE=/data/local/tmp/phone-vendor-voip-probe.jar
PROBE_SHA=9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42
restore() {
  [ -e "$LEASE" ] || { echo '{"radio_already_restored":true}'; return 0; }
  [ -d "$LEASE" ] && [ ! -L "$LEASE" ] && [ "$(stat -c %u "$LEASE")" = 0 ] || return 2
  [ "$(cat "$LEASE/baseline")" = 0 ] || return 2
  # Restore normal radio operation even if a service/state probe is unavailable.
  /system/bin/cmd connectivity airplane-mode disable || return 3
  [ "$(/system/bin/settings get global airplane_mode_on)" = 0 ] || return 3
  [ "$(/system/bin/cmd connectivity airplane-mode)" = disabled ] || return 3
  w=$(cat "$LEASE/watchdog-pid")
  case "$w" in ''|*[!0-9]*) return 2;; esac
  if [ "$w" != "$$" ] && [ -r "/proc/$w/cmdline" ]; then
    command=$(tr '\000' ' ' <"/proc/$w/cmdline")
    case "$command" in *"$LEASE/restore.sh --watchdog"*) kill "$w" 2>/dev/null || true;; *) return 2;; esac
  fi
  rm -f "$LEASE/baseline" "$LEASE/watchdog-pid" "$LEASE/watchdog.log" "$LEASE/restore.sh"
  rmdir "$LEASE"
  echo '{"airplane_mode_restored":true,"voice_registration_verified":false}'
}
case "$mode" in
  --restore) restore; exit $?;;
  --watchdog) sleep 30; restore; exit $?;;
esac
[ ! -e "$LEASE" ] || exit 2
[ "$(/system/bin/settings get global airplane_mode_on)" = 0 ] || exit 2
[ "$(/system/bin/cmd connectivity airplane-mode)" = disabled ] || exit 2
[ "$(sha256sum "$PROBE" | cut -d' ' -f1)" = "$PROBE_SHA" ] || exit 2
state=$(CLASSPATH="$PROBE" /system/bin/timeout 7 /system/bin/app_process /system/bin VendorVoipProbe --call-state)
case "$state" in *'"current_call_state":"IDLE","aggregate_call_state":0,'*) ;; *) exit 2;; esac
if [ "$mode" = --check-only ]; then
  echo '{"radio_refresh_ready":true,"settings_written":false,"calls_placed":0}'
  exit 0
fi
mkdir "$LEASE"
chmod 700 "$LEASE"
echo 0 >"$LEASE/baseline"
cp "$0" "$LEASE/restore.sh"
chmod 700 "$LEASE/restore.sh"
/system/bin/nohup /system/bin/sh "$LEASE/restore.sh" --watchdog </dev/null >"$LEASE/watchdog.log" 2>&1 &
watchdog=$!
echo "$watchdog" >"$LEASE/watchdog-pid"
cleanup() {
  code=$?
  trap - EXIT HUP INT TERM
  restore || { echo '{"radio_restore_unconfirmed":true,"watchdog_retained":true}'; code=3; }
  exit "$code"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
kill -0 "$watchdog" 2>/dev/null
/system/bin/cmd connectivity airplane-mode enable
[ "$(/system/bin/settings get global airplane_mode_on)" = 1 ]
sleep 10
restore
trap - EXIT HUP INT TERM
echo '{"radio_refresh_completed":true,"calls_placed":0,"voice_registration_verified":false}'
