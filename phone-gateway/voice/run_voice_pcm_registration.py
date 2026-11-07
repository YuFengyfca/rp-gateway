#!/usr/bin/env python3
"""Default: read-only preflight. Explicit mode registers/unregisters one PCM.

Requires separate human authorization from the read-only module probe. Never
opens PCM/control devices, places calls, changes audio settings or plays audio.
This verifies publication/lifetime only; it cannot prove lease/DMA/DSP/audio.
"""
from pathlib import Path
import argparse
import datetime
import fcntl
import hashlib
import json
import shlex
import subprocess
import uuid

from run_voice_module_probe import Phone as ProbePhone, PRIVATE, nonce, save

MODULE = "original_sim_voice"
EXPECTED_SHA256 = "43392f493ce1ab5f5bef15ad205b863f65c933eddedfdaddecb6303e8fffd506"
CALL_MODULE = "original_sim_call"
CALL_SHA256 = "7cb67b074c3db79559de6c46e1d5a573e6a3a0fb7fecea7dfa529f99b96d4049"
TINYALSA = "/system/lib/vndk-29/libtinyalsa.so"
TINYALSA_SHA256 = "d20b1873f0208444522c10b462f91459332a66d4582404142a6a3c1e83f3841a"


class Phone(ProbePhone):
    def snapshot(self):
        state = super().snapshot()
        process = self.root("pidof android.hardware.audio@2.0-service")
        if not process.isdecimal():
            raise RuntimeError("Unique audio HAL process not confirmed")
        maps = self.root("cat /proc/" + process + "/maps")
        for library in (TINYALSA, "/vendor/lib/hw/audio.primary.ud710.so"):
            inode = self.root("stat -Lc %i " + library)
            matches = [line.split(None, 5) for line in maps.splitlines()]
            if not inode.isdecimal() or not any(len(row) == 6 and row[1] == "r-xp" and
                                               row[4] == inode and row[5] == library for row in matches):
                raise RuntimeError("Reviewed HAL/tinyalsa is not mapped by audio HAL service")
        if self.root("sha256sum " + TINYALSA).split()[0] != TINYALSA_SHA256:
            raise RuntimeError("Reviewed non-append tinyalsa implementation changed")
        state.update(originalCards=self.root("cat /proc/asound/cards"), reviewedHalAndTinyalsaMapped=True,
                     halService="android.hardware.audio@2.0-service")
        if "RemoteSIMVoice" in state["originalCards"]:
            raise RuntimeError("Diagnostic card already present")
        return state


def owned_cleanup(attempt, module=MODULE):
    if module not in (MODULE,CALL_MODULE):raise ValueError('Unknown owned PCM module')
    marker = nonce(attempt)
    path = f"/sys/module/{module}/parameters/attempt_id"
    return (f'if [ -r {path} ] && [ "$(cat {path})" = {marker} ]; '
            f"then rmmod {module}; fi")


def transaction(attempt, module=MODULE, expected_sha=EXPECTED_SHA256):
    if (module,expected_sha) not in ((MODULE,EXPECTED_SHA256),(CALL_MODULE,CALL_SHA256)):raise ValueError('Unknown PCM build profile')
    marker = nonce(attempt)
    directory = "/data/local/tmp/original-sim-pcm-registration-" + marker
    cleanup = owned_cleanup(attempt,module)
    guardian = "sleep 30\n" + cleanup
    return f'''set -eu
cleanup() {{
{cleanup}
}}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
[ ! -d /sys/module/{module} ]
[ "$(sha256sum {directory}/voice.ko | cut -d ' ' -f 1)" = {expected_sha} ]
nohup sh -c {shlex.quote(guardian)} </dev/null >/dev/null 2>&1 &
guardian=$!
insmod {directory}/voice.ko register_pcm=1 hal_verified=1 duration_s=10 attempt_id={marker}
[ "$(cat /sys/module/{module}/parameters/attempt_id)" = {marker} ]
[ "$(cat /sys/module/{module}/initstate)" = live ]
count=0
for id in /proc/asound/card[0-9]*/id; do
    [ -r "$id" ] || continue
    if [ "$(cat "$id")" = RemoteSIMVoice ]; then
        count=$((count+1))
        card=${{id#/proc/asound/card}}
        card=${{card%/id}}
        case "$card" in ''|*[!0-9]*) exit 1;; esac
        [ "$card" -gt 0 ] && [ "$card" -le 31 ]
        [ -r /sys/class/sound/pcmC${{card}}D0p/dev ]
        [ -c /dev/snd/pcmC${{card}}D0p ]
        [ ! -e /sys/class/sound/pcmC${{card}}D0c ]
        echo "registered_card=$card"
        echo "pcm_device=$(cat /sys/class/sound/pcmC${{card}}D0p/dev)"
    fi
done
[ "$count" = 1 ]
echo "module_refcount=$(cat /sys/module/{module}/refcnt)"
rmmod {module}
[ ! -d /sys/module/{module} ]
for id in /proc/asound/card[0-9]*/id; do
    [ ! -r "$id" ] || [ "$(cat "$id")" != RemoteSIMVoice ]
done
echo pcm_registration_unloaded=1
kill "$guardian" 2>/dev/null || true
trap - EXIT HUP INT TERM
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="S8090S00402142011746")
    parser.add_argument("--execute-registration-only", action="store_true")
    parser.add_argument("--call-session", action="store_true", help="Use the separately pinned sustained-call module")
    parser.add_argument("--attempt", help="Unique UUID, bound to fresh authorization")
    args = parser.parse_args()
    module,expected_sha=(CALL_MODULE,CALL_SHA256) if args.call_session else (MODULE,EXPECTED_SHA256)
    binary = Path(__file__).with_name(module + ".ko")
    if hashlib.sha256(binary.read_bytes()).hexdigest() != expected_sha:
        raise RuntimeError("Pinned full module changed")
    if args.execute_registration_only and not args.attempt:
        parser.error("Execution needs a fresh UUID and registration-only authorization")
    attempt = str(uuid.UUID(args.attempt)) if args.attempt else None
    PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (PRIVATE / "native-voip-trial.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        phone = Phone(args.serial)
        before = phone.snapshot()
        if not args.execute_registration_only:
            print(json.dumps({"preflight": before, "module":module, "moduleSha256": expected_sha, "executed": False}))
            return
        path = PRIVATE / "voice-pcm-registration-result.json"
        history = json.loads(path.read_text()) if path.exists() else []
        if any(row.get("attempt") == attempt for row in history):
            raise RuntimeError("Attempt already recorded; no automatic repeat")
        rows = []

        def record(phase, **fields):
            row = {"attempt": attempt, "phase": phase,
                   "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), **fields}
            rows.append(row)
            save(path, history + rows)
            print(json.dumps(row, ensure_ascii=False), flush=True)

        directory = "/data/local/tmp/original-sim-pcm-registration-" + nonce(attempt)
        created = attempted = ready = False
        record("preflight", module=module,moduleSha256=expected_sha, **before)
        try:
            phone.run(["shell", "mkdir", "-m", "700", directory])
            created = True
            phone.run(["push", str(binary), directory + "/voice.ko"], 20)
            phone.idle()
            record("load-attempt-start", authorizationConsumed=True)
            attempted = True
            output = phone.root(transaction(attempt,module,expected_sha), 40)
            record("transaction-result", output=output)
            if "pcm_registration_unloaded=1" not in output.splitlines():
                raise RuntimeError("Registration/unload completion not confirmed")
            ready = True
        except Exception as error:
            fields = {"returnCode": error.returncode, "stdout": str(error.stdout or "")[-2000:],
                      "stderr": str(error.stderr or "")[-1000:]} if isinstance(error, subprocess.CalledProcessError) else {}
            record("error", error=type(error).__name__, authorizationConsumed=attempted, **fields)
            raise
        finally:
            clean = True
            if attempted:
                try:
                    phone.root(owned_cleanup(attempt,module))
                except Exception as error:
                    clean = False
                    record("owned-cleanup-failed", error=type(error).__name__)
            if created:
                try:
                    phone.root("rm -f " + directory + "/voice.ko\nrmdir " + directory)
                except Exception as error:
                    clean = False
                    record("artifact-cleanup-failed", error=type(error).__name__)
            try:
                after = phone.snapshot()
            except Exception as error:
                record("final-state-unconfirmed", error=type(error).__name__)
                raise
            if after["bootId"] != before["bootId"] or after["originalCards"] != before["originalCards"]:
                record("final-state-changed", **after)
                raise RuntimeError("Boot or original sound cards changed")
            record("final-state", **after, pcmOpened=False, callsPlaced=0, audioIo=0)
            if ready and clean:
                record("registration-only-passed", voiceProven=False, pcmOpened=False, callsPlaced=0, audioIo=0)
            elif ready:
                raise RuntimeError("Cleanup incomplete")


if __name__ == "__main__":
    main()
