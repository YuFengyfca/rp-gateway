#!/usr/bin/env python3
"""Read-only preflight by default; one probe load only with explicit execution.

The caller must obtain new human authorization before --execute-readonly.
This runner cannot load the playback artifact, pass playback parameters, dial,
record, write DSP commands, force unload, reboot or change the system audio.
"""
from pathlib import Path
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
import uuid

BASE = Path(__file__).resolve().parents[3]
PRIVATE = BASE / "work/phone-gateway/private-dashboard-state"
MODULE = "original_sim_voice_probe"
EXPECTED_SHA256 = "8b3b333f9b8b92586b594160b522a81ef1d920ce50847a1fd9679264ab95c730"
ORIGINAL_HAL = "e84f278411815bb9b7e7546a668cfe2ffb7a633a29768a897192c0d6ffaf4d41"
ORIGINAL_POLICY = "8fa097e8ec43459b6c40dbfcf822f2af4a7aadf49a26cbeac704c95d14415b58"
ORIGINAL_APP = "4f36017248ef1401950959bb2b92efd29189984db8d9c65d4e3134fda39c739a"


def nonce(attempt):
    return uuid.UUID(attempt).hex


def owned_cleanup(attempt):
    marker = nonce(attempt)
    path = f"/sys/module/{MODULE}/parameters/probe_id"
    return (f'if [ -r {path} ] && [ "$(cat {path})" = {marker} ]; '
            f"then rmmod {MODULE}; fi")


def transaction(attempt):
    marker = nonce(attempt)
    directory = "/data/local/tmp/original-sim-voice-probe-" + marker
    module = directory + "/probe.ko"
    cleanup = owned_cleanup(attempt)
    guardian = "sleep 30\n" + cleanup
    return f'''set -eu
cleanup() {{
{cleanup}
}}
trap cleanup EXIT HUP INT TERM
[ ! -d /sys/module/{MODULE} ]
[ "$(uname -r)" = 4.14.133 ]
[ "$(sha256sum {module} | cut -d ' ' -f 1)" = {EXPECTED_SHA256} ]
nohup sh -c {shlex.quote(guardian)} </dev/null >/dev/null 2>&1 &
guardian=$!
load_status=0
insmod {module} probe_id={marker} || load_status=$?
echo "probe_load_exit=$load_status"
if [ "$load_status" = 0 ]; then
    [ "$(cat /sys/module/{MODULE}/parameters/probe_id)" = {marker} ]
    rmmod {MODULE}
    echo probe_unloaded=1
fi
[ ! -d /sys/module/{MODULE} ]
kill "$guardian" 2>/dev/null || true
trap - EXIT HUP INT TERM
exit "$load_status"
'''


class Phone:
    def __init__(self, serial):
        self.adb = [str(BASE / "work/remote-sim-tools/platform-tools/adb"), "-P", "5037", "-s", serial]

    def run(self, arguments, timeout=15):
        return subprocess.run(self.adb + arguments, capture_output=True, text=True, timeout=timeout, check=True).stdout.strip()

    def root(self, command, timeout=15):
        return self.run(["shell", "su", "--mount-master", "-c", shlex.quote(command)], timeout)

    def idle(self):
        state = json.loads(self.root("CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar app_process /system/bin VendorVoipProbe --call-state"))
        if state.get("current_call_state") != "IDLE":
            raise RuntimeError("Phone is not explicitly IDLE; no load permitted")

    def snapshot(self):
        self.idle()
        if self.root("uname -r") != "4.14.133":
            raise RuntimeError("Kernel changed")
        sums = self.root("sha256sum /vendor/lib/hw/audio.primary.ud710.so /vendor/etc/primary_audio_policy_configuration.xml").splitlines()
        if [row.split()[0] for row in sums] != [ORIGINAL_HAL, ORIGINAL_POLICY]:
            raise RuntimeError("Original audio files not confirmed")
        installed = self.root("pm path com.callagent.gateway")
        if not installed.startswith("package:") or "\n" in installed:
            raise RuntimeError("Gateway package identity unclear")
        if self.root("sha256sum " + shlex.quote(installed[8:])).split()[0] != ORIGINAL_APP:
            raise RuntimeError("Ordinary gateway App not confirmed")
        for module in (MODULE, "original_sim_voice", "original_sim_call", "vbc_ipc_probe"):
            if self.root(f"if [ -d /sys/module/{module} ]; then echo present; else echo absent; fi") != "absent":
                raise RuntimeError("A voice module already exists; do not unload it")
        return {"callState": "IDLE", "bootId": self.root("cat /proc/sys/kernel/random/boot_id"),
                "originalHal": True, "originalPolicy": True, "ordinaryApp": True, "modulesAbsent": True}


def save(path, value):
    if path.is_symlink():
        raise RuntimeError("Refuse a symlink result file")
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
        temporary = Path(stream.name)
    temporary.chmod(0o600)
    os.replace(temporary, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="S8090S00402142011746")
    parser.add_argument("--execute-readonly", action="store_true", help="Requires fresh human authorization")
    parser.add_argument("--attempt", help="Fresh UUID; required for execution, never automatically retried")
    args = parser.parse_args()
    binary = Path(__file__).resolve().parent / (MODULE + ".ko")
    if hashlib.sha256(binary.read_bytes()).hexdigest() != EXPECTED_SHA256:
        raise RuntimeError("Pinned probe artifact changed; review before execution")
    if args.execute_readonly and not args.attempt:
        parser.error("Execution needs a fresh --attempt UUID and human authorization")
    attempt = str(uuid.UUID(args.attempt)) if args.attempt else None
    PRIVATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (PRIVATE / "native-voip-trial.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        phone = Phone(args.serial)
        before = phone.snapshot()
        if not args.execute_readonly:
            print(json.dumps({"preflight": before, "moduleSha256": EXPECTED_SHA256, "executed": False}))
            return
        path = PRIVATE / "voice-module-probe-result.json"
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

        directory = "/data/local/tmp/original-sim-voice-probe-" + nonce(attempt)
        created = attempted = verification_ready = False
        record("preflight", scope="One read-only probe load/unload; external human authorization required",
               moduleSha256=EXPECTED_SHA256, **before)
        try:
            phone.run(["shell", "mkdir", "-m", "700", directory])
            created = True
            phone.run(["push", str(binary), directory + "/probe.ko"], 20)
            phone.idle()
            record("load-attempt-start", authorizationConsumed=True)
            attempted = True
            output = phone.root(transaction(attempt), 40)
            record("transaction-result", output=output)
            logs = phone.root("dmesg | grep -F 'original_sim_voice:' | tail -80")
            own = [line for line in logs.splitlines() if "run_id=" + nonce(attempt) in line]
            record("kernel-result", lines=own)
            if not any("identity=matched metadata=verified pcm_registered=0 dsp_commands=0 audio_io=0" in line for line in own):
                raise RuntimeError("Matching identity/metadata evidence missing; no retry")
            if not any("unloaded local_cleanup_error=0" in line for line in own):
                raise RuntimeError("Matching unload evidence missing")
            verification_ready = True
        except Exception as error:
            fields = {"returnCode": error.returncode, "stdout": str(error.stdout or "")[-1000:],
                      "stderr": str(error.stderr or "")[-800:]} if isinstance(error, subprocess.CalledProcessError) else {}
            record("error", error=type(error).__name__, authorizationConsumed=attempted, **fields)
            if attempted:
                try:
                    logs = phone.root("dmesg | grep -F 'original_sim_voice:' | tail -80")
                    record("failure-kernel-result", lines=[line for line in logs.splitlines()
                           if "run_id=" + nonce(attempt) in line])
                except Exception as diagnostic_error:
                    record("failure-diagnostics-unavailable", error=type(diagnostic_error).__name__)
            raise
        finally:
            if attempted:
                try:
                    phone.root(owned_cleanup(attempt))
                except Exception as error:
                    record("owned-cleanup-failed", error=type(error).__name__)
            if created:
                try:
                    phone.root("rm -f " + directory + "/probe.ko\nrmdir " + directory)
                except Exception as error:
                    record("artifact-cleanup-failed", error=type(error).__name__)
            try:
                after = phone.snapshot()
                if after["bootId"] != before["bootId"]:
                    raise RuntimeError("Phone rebooted")
                if verification_ready:
                    record("readonly-verification-passed", voiceProven=False, callsPlaced=0, dspCommands=0, audioIo=0)
                record("final-state", **after, callsPlaced=0, dspCommands=0, audioIo=0)
            except Exception as error:
                record("final-state-unconfirmed", error=type(error).__name__)
                raise


if __name__ == "__main__":
    main()
