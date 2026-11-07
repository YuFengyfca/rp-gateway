#!/bin/sh
set -eu

# Wait for exactly one authorized project phone, then run activation once per
# observed connection. This watcher never originates calls or changes the
# server live gate. Set ONCE=1 for a single check.
ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd)
ADB=${ADB:-"$ROOT_DIR/work/remote-sim-tools/platform-tools/adb"}
ACTIVATE="$ROOT_DIR/outputs/phone-gateway/voice/activate_android_gateway.sh"
INTERVAL=${INTERVAL:-5}
ONCE=${ONCE:-0}
last=''

while :; do
  devices=$($ADB -P 5038 devices | awk 'NR>1 && $2=="device" {print $1}')
  count=$(printf '%s\n' "$devices" | sed '/^$/d' | wc -l | tr -d ' ')
  if [ "$count" = 1 ]; then
    serial=$(printf '%s\n' "$devices" | sed -n '1p')
    if [ "$serial" != "$last" ]; then
      # Installation/provisioning may have partly completed when it fails.
      # Do not reinstall and stop the application every five seconds.
      last=$serial
      if ! "$ACTIVATE" "$serial"; then
        echo "activation failed for $serial; inspect the result before a manual retry" >&2
      fi
    fi
  else
    last=''
  fi
  [ "$ONCE" = 1 ] && exit 0
  sleep "$INTERVAL"
done
