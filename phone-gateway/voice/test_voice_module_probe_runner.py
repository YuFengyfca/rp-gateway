#!/usr/bin/env python3
"""Exercise the probe runner with a fake phone; never invokes ADB or insmod."""
from pathlib import Path
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PATH = Path(__file__).resolve().parent / "run_voice_module_probe.py"
spec = importlib.util.spec_from_file_location("voice_probe_fixture", PATH)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
ATTEMPT = "a1b2c3d4-1111-2222-3333-0123456789ab"


class FakePhone:
    def __init__(self, failure=None):
        self.failure = failure
        self.writes = []
        self.loads = self.snapshots = self.cleanups = 0

    def idle(self):
        if self.failure == "incoming_before_load":
            raise RuntimeError("Incoming call")

    def snapshot(self):
        self.snapshots += 1
        if self.failure == "preflight":
            raise RuntimeError("Not idle")
        return {"callState": "IDLE", "bootId": "second" if self.failure == "reboot" and self.snapshots > 1 else "first",
                "originalHal": True, "originalPolicy": True, "ordinaryApp": True, "modulesAbsent": True}

    def run(self, arguments, timeout=15):
        self.writes.append(arguments)
        if self.failure == "push" and arguments[0] == "push":
            raise RuntimeError("USB disconnected before load")
        return ""

    def root(self, command, timeout=15):
        if command.startswith("set -eu"):
            self.loads += 1
            if self.failure == "load":
                raise subprocess.CalledProcessError(1, ["fake-transaction"])
            if self.failure == "timeout":
                raise subprocess.TimeoutExpired(["fake-transaction"], 40)
            return "probe_load_exit=0\nprobe_unloaded=1"
        if command.startswith("dmesg"):
            marker = runner.nonce(ATTEMPT)
            if self.failure == "stale_logs":
                marker = "0" * 32
            lines = ["original_sim_voice: run_id=" + marker + " identity=matched metadata=verified pcm_registered=0 dsp_commands=0 audio_io=0"]
            if self.failure != "missing_unload_log":
                lines.append("original_sim_voice: run_id=" + marker + " unloaded local_cleanup_error=0")
            return "\n".join(lines)
        if command.startswith("if [ -r /sys/module/"):
            self.cleanups += 1
            if self.failure == "cleanup":
                raise RuntimeError("Unavailable")
            return ""
        if command.startswith("rm -f "):
            self.writes.append(["remove-owned-directory", command])
            return ""
        raise AssertionError(command)


class ProbeRunnerTests(unittest.TestCase):
    def invoke(self, phone, directory, execute=True, attempt=ATTEMPT):
        argv = [str(PATH)] + (["--execute-readonly", "--attempt", attempt] if execute else [])
        with patch.object(runner, "PRIVATE", directory), patch.object(runner, "Phone", return_value=phone), patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            runner.main()

    def test_default_preflight_never_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            phone = FakePhone()
            self.invoke(phone, Path(folder), execute=False)
            self.assertEqual((phone.loads, phone.writes, phone.snapshots), (0, [], 1))

    def test_one_load_and_owned_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            phone = FakePhone()
            self.invoke(phone, Path(folder))
            self.assertEqual((phone.loads, phone.cleanups, phone.snapshots), (1, 1, 2))
            rows = json.loads((Path(folder) / "voice-module-probe-result.json").read_text())
            self.assertIn("readonly-verification-passed", [row["phase"] for row in rows])
            self.assertEqual(rows[-1]["phase"], "final-state")
            self.assertEqual((Path(folder) / "voice-module-probe-result.json").stat().st_mode & 0o777, 0o600)

    def test_preflight_refusal_has_no_device_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            phone = FakePhone("preflight")
            with self.assertRaises(RuntimeError):
                self.invoke(phone, Path(folder))
            self.assertEqual((phone.loads, phone.writes), (0, []))

    def test_interruption_before_load_does_not_consume_a_load(self):
        for failure in ("push", "incoming_before_load"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                phone = FakePhone(failure)
                with self.assertRaises(RuntimeError):
                    self.invoke(phone, Path(folder))
                self.assertEqual(phone.loads, 0)
                rows = json.loads((Path(folder) / "voice-module-probe-result.json").read_text())
                self.assertFalse(next(row for row in rows if row["phase"] == "error")["authorizationConsumed"])

    def test_consumed_failure_never_reloads(self):
        for failure in ("load", "timeout", "stale_logs", "missing_unload_log", "reboot"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                phone = FakePhone(failure)
                with self.assertRaises((RuntimeError, subprocess.SubprocessError)):
                    self.invoke(phone, Path(folder))
                self.assertEqual(phone.loads, 1)
                self.assertEqual(phone.cleanups, 1)
                rows = json.loads((Path(folder) / "voice-module-probe-result.json").read_text())
                self.assertNotIn("readonly-verification-passed", [row["phase"] for row in rows])

    def test_cleanup_failure_remains_visible(self):
        with tempfile.TemporaryDirectory() as folder:
            phone = FakePhone("cleanup")
            self.invoke(phone, Path(folder))
            rows = json.loads((Path(folder) / "voice-module-probe-result.json").read_text())
            self.assertIn("owned-cleanup-failed", [row["phase"] for row in rows])
            self.assertEqual(phone.loads, 1)

    def test_attempt_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as folder:
            phone = FakePhone()
            self.invoke(phone, Path(folder))
            with self.assertRaises(RuntimeError):
                self.invoke(phone, Path(folder))
            self.assertEqual(phone.loads, 1)

    def test_untrusted_attempt_cannot_enter_shell(self):
        with self.assertRaises(ValueError):
            runner.transaction(ATTEMPT + ";touch /tmp/no")

    def test_guardian_and_transaction_are_syntax_checked(self):
        script = runner.transaction(ATTEMPT)
        subprocess.run(["/bin/sh", "-n"], input=script, text=True, check=True)
        self.assertEqual(script.count("\ninsmod "), 1)
        self.assertIn("sleep 30", script)
        self.assertIn("parameters/probe_id", script)
        self.assertNotIn("rmmod -f", script)
        self.assertNotIn("register_pcm", script)
        self.assertNotIn("reboot", script)


if __name__ == "__main__":
    unittest.main()
