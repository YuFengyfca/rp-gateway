#!/system/bin/sh
# One explicitly consented call, durable results, no automatic retry.
set -eu
umask 077
[ "$(id -u)" = 0 ] && [ "$#" -ge 2 ] || exit 2
action=$1; request=$2
printf '%s\n' "$request" | /system/bin/grep -Eq '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' || exit 2
SELF=/data/local/tmp/phone-voip6-call-test.sh
job=/data/local/tmp/phone-voip6-call.$request
export CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar
if [ "$action" = --consented-once ] && [ "$#" -eq 3 ]; then
    number=$3
    printf '%s\n' "$number" | /system/bin/grep -Eq '^1[3-9][0-9]{9}$' || exit 2
    [ -r "$SELF" ] || exit 2
    if [ -e "$job" ]; then
        [ -d "$job" ] && [ ! -L "$job" ] && [ -f "$job/number" ] && [ ! -L "$job/number" ] || exit 2
        [ "$(cat "$job/number")" = "$number" ] || { printf '{"status":"request_conflict","replayed":false}\n'; exit 2; }
        printf '{"status":"already_claimed","replayed":false}\n'; exit 0
    fi
    mkdir "$job" || exit 2
    chmod 700 "$job"
    printf '%s\n' "$number" >"$job/number"
    printf '{"stage":"claimed","request_id":"%s"}\n' "$request" >"$job/journal.jsonl"
    /system/bin/nohup /system/bin/sh "$SELF" --run "$request" </dev/null >/dev/null 2>&1 &
    printf '{"status":"launched","replayed":false}\n'; exit 0
fi
[ -d "$job" ] && [ ! -L "$job" ] || exit 2
[ -f "$job/journal.jsonl" ] && [ ! -L "$job/journal.jsonl" ] || exit 2
if [ "$action" = --read ] && [ "$#" -eq 2 ]; then cat "$job/journal.jsonl"; exit 0; fi
call_ids() {
    dump=$(/system/bin/timeout 2 /system/bin/dumpsys telecom) || return 3
    printf '%s\n' "$dump" | /system/bin/grep -q '^CallsManager:[[:space:]]*$' || return 3
    printf '%s\n' "$dump" | /system/bin/grep -q '^  mCalls:[[:space:]]*$' || return 3
    printf '%s\n' "$dump" | /system/bin/grep -q '^  mCallAudioManager:' || return 3
    records=$(printf '%s\n' "$dump" | sed -n '/^CallsManager:/,/^  mCallAudioManager:/p' | /system/bin/grep '^    \[' || true)
    [ -n "$records" ] || return 0
    # Any unfamiliar or additional call is an unknown cleanup state.
    [ "$(printf '%s\n' "$records" | wc -l | tr -d ' ')" = 1 ] || return 3
    printf '%s\n' "$records" | /system/bin/grep -Eq '^    \[TC@[A-Za-z0-9_]+, [A-Z_]+, com[.]android[.]phone/(com[.]android[.]services[.]telephony[.]|[.])?TelephonyConnectionService,' || return 3
    if [ "${1:-}" = dialing ]; then
        printf '%s\n' "$records" | /system/bin/grep -Eq '^    \[TC@[A-Za-z0-9_]+, DIALING,' || return 3
    fi
    printf '%s\n' "$records" | sed -n 's/^    \[\(TC@[A-Za-z0-9_]*\), .*/\1/p'
}
finish() {
    [ -f "$job/token" ] && [ ! -L "$job/token" ] || return 0
    token=$(cat "$job/token")
    case "$token" in *[!A-Za-z0-9_@]*|'') return 3 ;; TC@*) ;; *) return 3 ;; esac
    current=$(call_ids) || return 3
    [ "$current" = "$token" ] || return 0
    /system/bin/timeout 2 /system/bin/input keyevent 6
}
if [ "$action" = --watchdog ] && [ "$#" -eq 2 ]; then
    sleep 45
    [ -f "$job/pending" ] || exit 0
    finish || exit 3
    exit 0
fi
[ "$action" = --run ] && [ "$#" -eq 2 ] || exit 2
[ -f "$job/number" ] && [ ! -L "$job/number" ] || exit 2
mkdir "$job/running" 2>/dev/null || exit 2
exec >>"$job/journal.jsonl" 2>/dev/null
watchdog=''
cleanup() {
    code=$?
    trap - EXIT HUP INT TERM
    finish || true
    verified=false
    for attempt in 1 2 3; do
        if current=$(call_ids) && [ -z "$current" ]; then verified=true; break; fi
        sleep 1
    done
    if [ "$verified" = true ]; then
        rm -f "$job/pending"
        [ -z "$watchdog" ] || kill "$watchdog" 2>/dev/null || true
    fi
    printf '{"call_cleanup_verified":%s}\n' "$verified"
    printf '{"stage":"completed","exit_code":%s}\n' "$code"
    printf '%s\n' "$code" >"$job/exit.tmp"
    mv "$job/exit.tmp" "$job/exit"
    exit "$code"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
printf '{"stage":"running"}\n'
/system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --inspect
: >"$job/pending"
/system/bin/nohup /system/bin/sh "$SELF" --watchdog "$request" </dev/null >/dev/null 2>&1 &
watchdog=$!
sleep 1
kill -0 "$watchdog" 2>/dev/null || exit 3
printf '{"dial_attempted":true}\n'
/system/bin/timeout 5 /system/bin/am start -a android.intent.action.CALL -d "tel:$(cat "$job/number")" >/dev/null
for step in 1 2 3 4 5; do
    token=$(call_ids dialing) || exit 3
    if [ -n "$token" ]; then printf '%s\n' "$token" >"$job/token"; break; fi
    sleep 1
done
[ -s "$job/token" ] || exit 3
printf '{"call_started":true,"calls_placed":1}\n'
for step in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if /system/bin/timeout 1 /system/bin/app_process /system/bin VendorVoipProbe --check-active-call >/dev/null; then
        printf '{"call_active":true,"audio_executor_invoked":true}\n'
        /system/bin/timeout 15 /system/bin/sh /data/local/tmp/phone-voip6-loopback-probe.sh --consented-3s-test
        exit $?
    fi
    current=$(call_ids) || exit 3
    [ "$current" = "$(cat "$job/token")" ] || exit 3
    sleep 1
done
printf '{"call_active":false,"audio_executor_invoked":false}\n'
exit 3
