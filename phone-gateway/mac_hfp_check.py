#!/usr/bin/env python3
"""Check an already evidenced, owned phone HFP port. Never calls or runs audio I/O.

The port evidence must include its phone boot ID, Bluetooth PID and start ticks.
No port scanning, Bluetooth restart, permission approval or evidence fabrication.
SCO link checks require the separate --allow-audio-link flag and human authorization.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile
import threading
import time


def private_json(path, limit):
    metadata = path.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077 or not 0 < metadata.st_size <= limit):
        raise ValueError("private_regular_file_required")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("object_required")
    return value


def parse_phone_profile(dump):
    if "  state: ON" not in dump or "Profile: HeadsetService" not in dump:
        raise ValueError("phone_headset_unavailable")
    section = dump.split("Profile: HeadsetService", 1)[1].split("Profile:", 1)[0]
    audio = re.findall(r"AudioManager\.isBluetoothScoOn\(\):\s*(true|false)", section)
    if len(audio) != 1:
        raise ValueError("unknown_phone_audio_state")
    states = re.findall(r"mConnectionState:\s*(\S+)", section)
    # Absence of a connected state is insufficient: require an explicit state
    # for every known state machine, and preserve unknown or transitional states.
    disconnected = bool(states) and all(value == "0" for value in states)
    return {"phone_idle": "Telecom.isInCall(): false" in section
            and "Telecom.isRinging(): false" in section,
            "sco_active": audio[0] == "true",
            "active_hfp_device": "mActiveDevice: null" not in section,
            "headset_started": "mStarted: true" in section,
            "profile_disconnected": disconnected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--adb", type=Path, required=True)
    parser.add_argument("--diagnostic", type=Path, required=True)
    parser.add_argument("--adb-port", type=int, default=5038)
    parser.add_argument("--mode", choices=["--sync-verified-port", "--check-protocol", "--check-native-service", "--check-audio-link", "--check-incoming-audio-link"],
                        default="--check-protocol")
    parser.add_argument("--allow-audio-link", action="store_true")
    parser.add_argument("--allow-phone-force-sco", action="store_true")
    args = parser.parse_args()
    audio_mode = args.mode in {"--check-audio-link", "--check-incoming-audio-link"}
    incoming_audio = args.mode == "--check-incoming-audio-link"
    if audio_mode and not args.allow_audio_link:
        raise ValueError("audio_link_authorization_required")
    if args.allow_phone_force_sco and not incoming_audio:
        raise ValueError("phone_force_sco_incoming_mode_required")
    if not 1 <= args.adb_port <= 65535:
        raise ValueError("invalid_adb_port")
    state = private_json(args.state, 2048)
    evidence = private_json(args.evidence, 131072)["gateway_binding"]
    serial = state["phone_adb_serial"]
    if not isinstance(serial, str) or not serial or len(serial) > 128:
        raise ValueError("invalid_owned_serial")
    pid, channel = evidence["process_id"], evidence["channel"]
    if (type(pid) is not int or not 0 < pid < 4194304 or type(channel) is not int
            or not 1 <= channel <= 30 or evidence["service_uuid"] != "111f"):
        raise ValueError("invalid_gateway_evidence")
    adb = [str(args.adb.resolve()), "-P", str(args.adb_port), "-s", serial]

    def root(command, allow_nonsuccess=False):
        result = subprocess.run(adb + ["shell", "su -c " + shlex.quote(command)],
                                capture_output=True, text=True, timeout=15)
        if result.returncode != 0 and not allow_nonsuccess:
            raise ValueError("phone_check_failed")
        return result.stdout.strip()

    # A PID alone can be reused. Bind the observed listener to this boot and start.
    if root("cat /proc/sys/kernel/random/boot_id") != evidence["boot_id"]:
        raise ValueError("gateway_boot_changed_reobserve_listener")
    if root("pidof com.android.bluetooth") != str(pid):
        raise ValueError("gateway_process_changed_reobserve_listener")
    process_stat = root(f"cat /proc/{pid}/stat").rsplit(")", 1)[1].split()
    if process_stat[19] != evidence["process_start_ticks"]:
        raise ValueError("gateway_process_reused_reobserve_listener")

    def phone_profile():
        return parse_phone_profile(root("dumpsys bluetooth_manager"))

    before = phone_profile()
    if (not before["phone_idle"] or before["sco_active"] or before["active_hfp_device"]
            or not before["headset_started"] or not before["profile_disconnected"]):
        raise ValueError("existing_phone_session_preserved")
    idle = json.loads(root("CLASSPATH=/data/local/tmp/phone-bluetooth-pair.jar "
                           "app_process /system/bin BluetoothPair --status "
                           "/data/local/tmp/phone-bt-target.txt"))
    if idle.get("call_state") != 0 or idle.get("bond_state_after") != 12:
        raise ValueError("idle_paired_phone_required")
    if incoming_audio:
        artifact = Path(__file__).with_name("bluetooth-audio-probe.jar")
        expected = hashlib.sha256(artifact.read_bytes()).hexdigest()
        actual = root("sha256sum /data/local/tmp/phone-bluetooth-audio-probe.jar").split()[0]
        if actual != expected:
            raise ValueError("phone_audio_probe_not_verified")
    now = time.time()
    target = {"target_address": state["target_address"], "phone_call_state": 0,
              "phone_idle_checked_at": now, "phone_gateway_channel": channel,
              "phone_gateway_checked_at": now}
    if audio_mode:
        target["audio_link_check_authorized"] = True
    observations = []
    phone_audio_results = []
    with tempfile.TemporaryDirectory(prefix="esim-hfp-") as name:
        path = Path(name) / "target.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(target))
        command = [str(args.diagnostic.resolve()), args.mode, str(path)]
        if incoming_audio:
            process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, text=True)
            reader_errors = []

            def read_events():
                initiated = False
                try:
                    for line in process.stdout:
                        if not line.startswith("{"):
                            continue
                        value = json.loads(line)
                        observations.append(value)
                        if value.get("event") == "incoming_audio_listener_ready" and not initiated:
                            initiated = True
                            phone_command = ("CLASSPATH=/data/local/tmp/phone-bluetooth-audio-probe.jar "
                                             "app_process /system/bin BluetoothAudioProbe --check-audio-link "
                                             "/data/local/tmp/phone-bt-target.txt --authorized-audio-link")
                            if args.allow_phone_force_sco:
                                phone_command += " --allow-forced-sco"
                            output = root(phone_command, allow_nonsuccess=True)
                            for row in output.splitlines():
                                if row.startswith("{"):
                                    phone_audio_results.append(json.loads(row))
                except Exception:
                    reader_errors.append(True)

            reader = threading.Thread(target=read_events, daemon=True)
            reader.start()
            try:
                process.wait(timeout=35)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                reader.join(timeout=18)
                process.stdout.close()
            if reader_errors or reader.is_alive():
                raise ValueError("phone_audio_coordinator_incomplete")
            result = process
        else:
            result = subprocess.run(command, capture_output=True, text=True, timeout=35)
            for line in result.stdout.splitlines():
                if line.startswith("{"):
                    observations.append(json.loads(line))
    after = phone_profile()
    success = result.returncode == 0 and bool(observations) and after["phone_idle"] \
        and not after["sco_active"] and not after["active_hfp_device"] \
        and after["profile_disconnected"] and after["headset_started"]
    report = {"status": "checked" if success else "not_verified",
              "at": datetime.datetime.now().astimezone().isoformat(),
              "invocation": "hosted_cli", "mode": args.mode,
              "gateway_binding_verified": True, "diagnostic_exit": result.returncode,
              "results": observations, "phone_after": after,
              "remote_call_verified": False}
    if incoming_audio:
        report["phone_audio_results"] = phone_audio_results
        success = success and any(value.get("audio_connected_observed") is True
                                 and value.get("cleanup_verified") is True
                                 for value in phone_audio_results)
        report["status"] = "checked" if success else "not_verified"
    # One stable private result; do not export addresses or received protocol text.
    output = args.state.parent / "mac-hfp-native-protocol.json"
    with tempfile.NamedTemporaryFile(mode="w", dir=output.parent, delete=False) as file:
        temporary = Path(file.name)
        json.dump(report, file, indent=2)
        file.write("\n")
    os.replace(temporary, output)
    print(json.dumps(report))
    return 0 if success else 3


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired) as error:
        known = {"private_regular_file_required", "object_required", "invalid_owned_serial",
                 "invalid_gateway_evidence", "invalid_adb_port", "phone_check_failed",
                 "gateway_boot_changed_reobserve_listener", "gateway_process_changed_reobserve_listener",
                 "gateway_process_reused_reobserve_listener", "phone_headset_unavailable",
                 "existing_phone_session_preserved", "idle_paired_phone_required", "unknown_phone_audio_state",
                 "audio_link_authorization_required", "phone_audio_probe_not_verified",
                 "phone_audio_coordinator_incomplete", "phone_force_sco_incoming_mode_required"}
        code = str(error) if isinstance(error, ValueError) and str(error) in known else "invalid_data_or_runtime_failure"
        print(json.dumps({"status": "check_refused_or_incomplete",
                          "error_code": code,
                          "remote_call_verified": False, "cleanup_verified": False}))
        raise SystemExit(3)
