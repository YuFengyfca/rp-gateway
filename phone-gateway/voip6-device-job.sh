#!/system/bin/sh
# Durable, detached device jobs. Never dials or records; no automatic replay.
set -eu
umask 077
[ "$(id -u)" = 0 ] || exit 2
[ "$#" -ge 2 ] || exit 2
action=$1; request=$2
printf '%s\n' "$request" | /system/bin/grep -Eq '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' || exit 2
job=/data/local/tmp/phone-voip6-job.$request
SELF=/data/local/tmp/phone-voip6-device-job.sh
export CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar
if [ "$action" = --launch ] && [ "$#" -eq 3 ]; then
    mode=$3
    case "$mode" in
        --dry-check) guard=--inspect ;;
        --consented-3s-test) guard=--check-active-call ;;
        *) exit 2 ;;
    esac
    [ -r "$SELF" ] || exit 2
    if [ -e "$job" ]; then
        [ -d "$job" ] && [ ! -L "$job" ] && [ -f "$job/mode" ] && [ ! -L "$job/mode" ] || exit 3
        if [ "$(cat "$job/mode")" != "$mode" ]; then
            printf '{"request_id":"%s","status":"request_conflict","replayed":false}\n' "$request"
            exit 2
        fi
        printf '{"request_id":"%s","status":"already_claimed","replayed":false}\n' "$request"
        exit 0
    fi
    /system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe "$guard" >/dev/null
    # Exclusive creation claims the request before any possible audio operation.
    mkdir "$job" || exit 2
    chmod 700 "$job"
    printf '%s\n' "$mode" >"$job/mode"
    printf '{"request_id":"%s","stage":"claimed"}\n' "$request" >"$job/journal.jsonl"
    /system/bin/nohup /system/bin/sh "$SELF" --run "$request" </dev/null >/dev/null 2>&1 &
    printf '{"request_id":"%s","status":"launched","replayed":false}\n' "$request"
    exit 0
fi
[ -d "$job" ] && [ ! -L "$job" ] || exit 2
if [ "$action" = --read ] && [ "$#" -eq 2 ]; then
    [ -f "$job/journal.jsonl" ] && [ ! -L "$job/journal.jsonl" ] || exit 2
    cat "$job/journal.jsonl"
    exit 0
fi
[ "$action" = --run ] && [ "$#" -eq 2 ] || exit 2
[ -f "$job/mode" ] && [ ! -L "$job/mode" ] || exit 2
mkdir "$job/running" 2>/dev/null || exit 2
exec >>"$job/journal.jsonl" 2>/dev/null
printf '{"request_id":"%s","stage":"running"}\n' "$request"
mode=$(cat "$job/mode")
set +e
case "$mode" in
    --dry-check)
        sleep 3
        /system/bin/timeout 6 /system/bin/app_process /system/bin VendorVoipProbe --inspect
        code=$?
        ;;
    --consented-3s-test)
        /system/bin/timeout 16 /system/bin/sh /data/local/tmp/phone-voip6-loopback-probe.sh --consented-3s-test
        code=$?
        ;;
    *) code=2 ;;
esac
printf '{"request_id":"%s","stage":"completed","exit_code":%s}\n' "$request" "$code"
printf '%s\n' "$code" >"$job/exit.tmp"
mv "$job/exit.tmp" "$job/exit"
exit "$code"
