#!/usr/bin/env python3
"""Registration executor fault checks; fake phone only, never ADB/insmod."""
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

DIRECTORY = Path(__file__).resolve().parent
sys.path.insert(0, str(DIRECTORY))
spec = importlib.util.spec_from_file_location("pcm_registration_fixture", DIRECTORY / "run_voice_pcm_registration.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
ATTEMPT = "a1b2c3d4-1111-2222-3333-0123456789ab"


class FakePhone:
    def __init__(self, failure=None):
        self.failure = failure
        self.loads = self.snapshots = self.cleanups = 0
        self.writes = []

    def snapshot(self):
        self.snapshots += 1
        if self.failure == "preflight":
            raise RuntimeError("Not idle")
        return {"callState": "IDLE", "bootId": "changed" if self.failure == "reboot" and self.snapshots > 1 else "original",
                "originalCards": "changed" if self.failure == "cards" and self.snapshots > 1 else "card0",
                "originalHal": True, "originalPolicy": True, "ordinaryApp": True, "modulesAbsent": True}

    def idle(self):
        if self.failure == "incoming":
            raise RuntimeError("Phone no longer idle")

    def run(self, args, timeout=15):
        self.writes.append(args)
        if self.failure == "push" and args[0] == "push":
            raise RuntimeError("Offline")
        return ""

    def root(self, command, timeout=15):
        if command.startswith("set -eu"):
            self.loads += 1
            if self.failure == "load":
                raise subprocess.CalledProcessError(1, ["fake"])
            if self.failure == "timeout":
                raise subprocess.TimeoutExpired(["fake"], timeout)
            return "registered_card=1\npcm_device=116:15\nmodule_refcount=0\n" + ("" if self.failure == "incomplete" else "pcm_registration_unloaded=1")
        if command.startswith("if [ -r /sys/module/"):
            self.cleanups += 1
            if self.failure == "cleanup":
                raise RuntimeError("Offline")
            return ""
        if command.startswith("rm -f "):
            if self.failure == "remove":
                raise RuntimeError("Offline")
            self.writes.append(["remove", command])
            return ""
        raise AssertionError(command)


class RegistrationChecks(unittest.TestCase):
    def invoke(self, phone, directory, execute=True):
        argv = [str(DIRECTORY / "run_voice_pcm_registration.py")]
        if execute:
            argv += ["--execute-registration-only", "--attempt", ATTEMPT]
        with patch.object(runner, "PRIVATE", directory), patch.object(runner, "Phone", return_value=phone), patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            runner.main()

    def test_default_is_readonly(self):
        with tempfile.TemporaryDirectory() as folder:
            phone = FakePhone()
            self.invoke(phone, Path(folder), execute=False)
            self.assertEqual((phone.loads, phone.writes, phone.snapshots), (0, [], 1))

    def test_one_registration_and_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            phone = FakePhone()
            self.invoke(phone, Path(folder))
            self.assertEqual((phone.loads, phone.cleanups, phone.snapshots), (1, 1, 2))
            path = Path(folder) / "voice-pcm-registration-result.json"
            rows = json.loads(path.read_text())
            self.assertEqual(rows[-1]["phase"], "registration-only-passed")
            self.assertFalse(rows[-1]["pcmOpened"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(RuntimeError):
                self.invoke(phone, Path(folder))
            self.assertEqual(phone.loads, 1)

    def test_no_load_before_preflight_or_upload(self):
        for failure in ("preflight", "push", "incoming"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                phone = FakePhone(failure)
                with self.assertRaises(RuntimeError):
                    self.invoke(phone, Path(folder))
                self.assertEqual(phone.loads, 0)

    def test_failures_never_repeat_or_claim_pass(self):
        for failure in ("load", "timeout", "incomplete", "cleanup", "remove", "reboot", "cards"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                phone = FakePhone(failure)
                with self.assertRaises((RuntimeError, subprocess.SubprocessError)):
                    self.invoke(phone, Path(folder))
                self.assertEqual(phone.loads, 1)
                self.assertEqual(phone.cleanups, 1)
                rows = json.loads((Path(folder) / "voice-pcm-registration-result.json").read_text())
                self.assertNotIn("registration-only-passed", [row["phase"] for row in rows])

    def test_transaction_scope_and_syntax(self):
        script = runner.transaction(ATTEMPT)
        subprocess.run(["/bin/sh", "-n"], input=script, text=True, check=True)
        self.assertEqual(script.count("\ninsmod "), 1)
        self.assertIn("sleep 30", script)
        self.assertIn("duration_s=10", script)
        self.assertIn("parameters/attempt_id", script)
        for forbidden in ("rmmod -f", "reboot", "voice_pcm_play", "tinyplay", "dd ", "am start", "> /dev/snd"):
            self.assertNotIn(forbidden, script)

    def test_attempt_is_not_shell_input(self):
        with self.assertRaises(ValueError):
            runner.transaction(ATTEMPT + ";false")

    def test_loaded_library_validation(self):
        # Exercise the real extra preflight, simulating only root transport.
        for failure in (None, "multiple", "missing_hal", "deleted", "changed_tinyalsa", "inode", "not_executable"):
            with self.subTest(failure=failure):
                def root(command):
                    if command == "pidof android.hardware.audio@2.0-service":
                        return "12 13" if failure == "multiple" else "12"
                    if command.startswith("cat /proc/12/maps"):
                        rows = ["1000-2000 r-xp 0 fd:00 123 " + runner.TINYALSA]
                        if failure != "missing_hal":
                            rows.append("2000-3000 " + ("r--p" if failure == "not_executable" else "r-xp") +
                                        " 0 fd:01 123 /vendor/lib/hw/audio.primary.ud710.so" + (" (deleted)" if failure == "deleted" else ""))
                        return "\n".join(rows)
                    if command.startswith("stat -Lc %i "):
                        return "456" if failure == "inode" else "123"
                    if command.startswith("sha256sum "):
                        return ("0" * 64 if failure == "changed_tinyalsa" else runner.TINYALSA_SHA256) + " file"
                    if command == "cat /proc/asound/cards":
                        return "card0"
                    raise AssertionError(command)
                with patch.object(runner.ProbePhone, "snapshot", return_value={}), patch.object(runner.Phone, "root", side_effect=root):
                    phone = runner.Phone("unused")
                    if failure:
                        with self.assertRaises(RuntimeError):
                            phone.snapshot()
                    else:
                        self.assertTrue(phone.snapshot()["reviewedHalAndTinyalsaMapped"])


if __name__ == "__main__":
    unittest.main()
