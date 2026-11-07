"""Run the actual recovery shell against fake controls, never on a phone."""
from pathlib import Path
import os
import shlex
import subprocess
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
ATTEMPT = "a1b2c3d41111422283330123456789ab"
SHA = "4f811c74331ef584df3c772b7f83f1326bd0de193336318a9d8d9a731ee5a6b8"


class Fixture:
    def __init__(self, root, mode="--active-6s-check"):
        self.mode = mode
        self.root = Path(root)
        self.bin = self.root / "system/bin"
        self.bin.mkdir(parents=True)
        self.guard = self.root / "data/local/tmp" / ("phone-capture-loopback-" + ATTEMPT)
        self.guard.parent.mkdir(parents=True)
        self.actions = self.root / "actions"
        self.put("data/app/base.apk", SHA)
        self.put("proc/uptime", "100.0 200.0")
        self.put("proc/asound/card0/pcm0c/sub0/status", "state: RUNNING\nowner_pid   : 200\nhw_ptr : 1234\nappl_ptr : 1254\ntrigger_time: 99.50")
        self.put("proc/asound/card0/pcm9c/sub0/status", "closed")
        self.put("proc/200/status", "Tgid:\t100")
        for key, value in [("adc", "ADC_IN_IIS0_ADC"), ("speaker", "1"), ("mix", "1")]:
            self.put(key, value)
        q = shlex.quote
        self.command("sh", 'exec /bin/sh "$@"')
        self.command("getprop", 'case "$1" in ro.product.model) echo TYH211U;; *) echo 29;; esac')
        self.command("id", "echo 0")
        self.command("pidof", "echo 100")
        self.command("pm", "echo package:" + q(str(self.root / "data/app/base.apk")))
        self.command("sha256sum", 'printf "%s  %s\\n" "$(cat "$1")" "$1"')
        self.command("sleep", 'case "$1" in 10) exec /bin/sleep 1.2;; 0.1) exec /bin/sleep .01;; *) :;; esac')
        self.command("nohup", '[ "${GUARD_FAIL:-0}" = 0 ] || exit 1\nexec "$@"')
        self.command("app_process", 'printf \'{"call_active_verified":true}\\n\'')
        self.command("tinymix", f'''
case "$1" in VBC_MUX_ADC0) key=adc;; 'Speaker Function') key=speaker;; 'SPKL Mixer DACLSPKL Switch') key=mix;; *) exit 2;; esac
path={q(str(self.root))}/$key
if [ "$#" = 2 ]; then
  printf '%s=%s\\n' "$key" "$2" >> {q(str(self.actions))}
  if [ "$key" = adc ] && [ "${{2#ADC_IN_DAC}}" != "$2" ] && [ "${{SET_FAIL:-0}}" = 1 ]; then exit 1; fi
  if [ "$key" = speaker ] && [ "$2" = 1 ] && [ "$(cat "$path")" = 0 ] && [ "${{RESTORE_FAIL_ONCE:-0}}" = 1 ] && [ ! -e {q(str(self.root / 'restore-failed'))} ]; then
    touch {q(str(self.root / 'restore-failed'))}; exit 1
  fi
  printf '%s\\n' "$2" > "$path"; exit 0
fi
value=$(cat "$path")
if [ "$key" = adc ]; then printf 'VBC_MUX_ADC0: >%s Other\\n' "$value";
elif [ "$value" = 1 ]; then printf '%s: On\\n' "$1"; else printf '%s: Off\\n' "$1"; fi
''')
        # Use isolated shell functions for fake Android commands. Launching a
        # fresh macOS interpreter for every mixer read would change the timing
        # being tested and let the shortened host-only guard expire early.
        helpers = self.root / "helpers.sh"
        functions = []
        for command in self.bin.iterdir():
            if command.name in ("sh", "nohup"):
                continue
            functions.append(command.name + "() (\n" + "\n".join(command.read_text().splitlines()[1:]) + "\n)\n")
        functions.append('nohup() ( [ "${GUARD_FAIL:-0}" = 0 ] || exit 1; /bin/sh -c ". ' +
                         q(str(helpers)) + '\\n$3" "$4" "$5" )\n')
        # Literal newline inside the -c program, not a backslash-n argument.
        functions[-1] = functions[-1].replace('\\n$3', '\n$3')
        helpers.write_text("\n".join(functions))
        text = (HERE / "capture_loopback.sh").read_text()
        for command in ["tinymix", "app_process", "nohup"]:
            text = text.replace("/system/bin/" + command, command)
        text = text.replace("/system/bin/sh", "/bin/sh")
        for prefix in ["/system/", "/data/", "/proc/"]:
            text = text.replace(prefix, str(self.root) + prefix)
        self.script = self.root / "check.sh"
        self.script.write_text(". " + q(str(helpers)) + "\n" + text)

    def put(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        path.chmod(0o700)

    def run(self, **env):
        result = subprocess.run(["/bin/sh", str(self.script), self.mode, ATTEMPT],
            env={**os.environ, "PATH": str(self.bin) + ":" + os.environ["PATH"], **env},
            capture_output=True, text=True, timeout=8)
        if (self.guard / "guardian-started").exists():
            until = time.monotonic() + 3
            while not (self.guard / "guardian-done").exists() and time.monotonic() < until:
                time.sleep(.02)
            if not (self.guard / "guardian-done").exists():
                raise AssertionError("Owned guard did not finish")
        actions = self.actions.read_text().splitlines() if self.actions.exists() else []
        return result, actions


class CaptureLoopbackChecks(unittest.TestCase):
    mode = "--active-6s-check"
    target = "ADC_IN_DAC0"
    def test_complete_attempt_restores_every_control_and_finishes_guard(self):
        with tempfile.TemporaryDirectory() as root:
            f = Fixture(root, self.mode)
            result, actions = f.run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(actions.count("adc=" + self.target), 1)
            self.assertIn('"phase":"capture-loopback-restored"', result.stdout)
            progress = [line for line in result.stdout.splitlines() if '"phase":"capture-pcm-progress"' in line]
            self.assertEqual(len(progress), 7)
            self.assertIn('"state":"RUNNING","owner":200,"hwPtr":1234,"applPtr":1254', progress[0])
            self.assertIn('"phase":"capture-before-speaker-disable"', result.stdout)
            self.assertIn('"phase":"capture-after-speaker-disable"', result.stdout)
            self.assertIn('"phase":"capture-before-mux"', result.stdout)
            self.assertIn('"triggerTime":99.50', progress[0])
            self.assertLess(len(result.stdout), 4096)
            self.assertEqual((f.root / "adc").read_text().strip(), "ADC_IN_IIS0_ADC")
            for key in ["speaker", "mix"]: self.assertEqual((f.root / key).read_text().strip(), "1")

    def test_wrong_identity_old_pcm9_or_wrong_baseline_never_changes_controls(self):
        for name, value in [("data/app/base.apk", "foreign"),
                            ("proc/asound/card0/pcm9c/sub0/status", "state: RUNNING"),
                            ("proc/200/status", "Tgid: 999"), ("adc", "ADC_IN_DAC1")]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                f = Fixture(root, self.mode); f.put(name, value)
                result, actions = f.run()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(actions, [])

    def test_unstarted_guard_refuses_loopback_and_restores_baseline(self):
        with tempfile.TemporaryDirectory() as root:
            f = Fixture(root, self.mode); result, actions = f.run(GUARD_FAIL="1")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("adc=" + self.target, actions)
            self.assertIn('"phase":"speaker-restored"', result.stdout)

    def test_partial_switch_failure_is_restored(self):
        with tempfile.TemporaryDirectory() as root:
            f = Fixture(root, self.mode); result, actions = f.run(SET_FAIL="1")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('"phase":"speaker-restored"', result.stdout)
            self.assertEqual((f.root / "adc").read_text().strip(), "ADC_IN_IIS0_ADC")

    def test_failed_primary_restore_keeps_guard_and_does_not_report_success(self):
        with tempfile.TemporaryDirectory() as root:
            f = Fixture(root, self.mode); result, actions = f.run(RESTORE_FAIL_ONCE="1")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("restore-unconfirmed-watchdog-retained", result.stdout)
            self.assertNotIn('"phase":"speaker-restored"', result.stdout)
            self.assertEqual((f.root / "speaker").read_text().strip(), "1")


class Dac1CaptureLoopbackChecks(CaptureLoopbackChecks):
    mode = "--active-6s-dac1-check"
    target = "ADC_IN_DAC1"


if __name__ == "__main__":
    unittest.main()
