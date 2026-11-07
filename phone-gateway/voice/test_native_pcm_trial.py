#!/usr/bin/env python3
"""Execute the actual recovery shell in a fake filesystem, never on a phone."""
from pathlib import Path
import importlib.util
import contextlib
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("native_pcm_trial_fixture", HERE / "run_native_pcm_trial.py")
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)
ATTEMPT = "a1b2c3d4-1111-4222-8333-0123456789ab"


class RecoveryFixture:
    def __init__(self, directory, candidate_sha=trial.CANDIDATE_SHA):
        self.root = Path(directory)
        self.stage = self.root / trial.remote_directory(ATTEMPT).lstrip("/")
        self.module = self.root / "sys/module/original_sim_voice"
        self.app = self.root / "data/app/base.apk"
        self.files = self.root / trial.FILES.lstrip("/")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.actions = self.root / "actions"
        self.state = self.root / "state"
        self.put(self.state, "IDLE")
        for path, text in [(self.stage / "normal.apk", trial.ORIGINAL_APP), (self.app, candidate_sha),
            (self.root / "data/local/tmp/phone-vendor-voip-probe.jar", trial.PROBE_SHA),
            (self.root / "vendor/lib/hw/audio.primary.ud710.so", trial.ORIGINAL_HAL),
            (self.root / "vendor/etc/primary_audio_policy_configuration.xml", trial.ORIGINAL_POLICY),
            (self.module / "parameters/attempt_id", trial.marker(ATTEMPT)), (self.module / "refcnt", "0")]:
            self.put(path, text)
        for name in ["native-pcm-route.properties", "native-pcm-route.claimed", "native-pcm-result.properties"]:
            self.put(self.files / name, "attempt=" + trial.marker(ATTEMPT))
        q = shlex.quote
        self.command("sha256sum", 'printf "%s  %s\\n" "$(cat "$1")" "$1"')
        self.command("sleep", ":")
        self.command("app_process", 'printf \'{"current_call_state":"%s"}\\n\' "$(cat ' + q(str(self.state)) + ')"')
        self.command("rmmod", f'''echo unload >> {q(str(self.actions))}
[ "${{FIXTURE_UNLOAD_FAIL:-0}}" = 0 ] || exit 1
rm -r {q(str(self.module))}''')
        self.command("pm", f'''if [ "$1" = path ]; then printf 'package:%s\\n' {q(str(self.app))}; exit 0; fi
[ "$#" = 4 ] && [ "$1" = install ] && [ "$2" = -r ] && [ "$3" = -S ]
# Android 10's option parser rejects a trailing standalone '-'. With a
# supplied size and no pathname, runInstall reads the APK from stdin.
[ "$4" = "$(wc -c < {q(str(self.stage / 'normal.apk'))} | tr -d '[:space:]')" ]
[ "$(cat)" = {trial.ORIGINAL_APP} ]
echo install >> {q(str(self.actions))}
[ "${{FIXTURE_INSTALL_FAIL:-0}}" = 0 ] || exit 1
if [ "${{FIXTURE_INSTALL_WRONG:-0}}" = 1 ]; then echo unknown > {q(str(self.app))}; else echo {trial.ORIGINAL_APP} > {q(str(self.app))}; fi''')
        self.command("am", f"echo start >> {q(str(self.actions))}")
        script = trial.recovery_script(ATTEMPT, candidate_sha)
        for prefix in ["/data/", "/vendor/", "/sys/"]:
            script = script.replace(prefix, str(self.root) + prefix)
        self.script = self.root / "recover.sh"
        self.script.write_text(script)

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        path.chmod(0o700)

    def run(self, **changes):
        result = subprocess.run(["/bin/sh", str(self.script), "--recover-now"],
            env={**os.environ, "PATH": str(self.bin) + ":" + os.environ["PATH"], **changes},
            capture_output=True, text=True, timeout=15)
        phase = self.stage / "recovery.properties"
        return result.returncode, phase.read_text() if phase.exists() else "", self.actions.read_text().splitlines() if self.actions.exists() else []


class NativeTrialChecks(unittest.TestCase):
    def test_separate_capture_candidate_uses_its_own_restore_identity(self):
        candidate="32c3fdfc3ac174735b857d690730a1ebca8bf9e510f04e2b5a4345285ecf7212"
        with tempfile.TemporaryDirectory() as directory:
            fixture=RecoveryFixture(directory,candidate)
            code,phase,actions=fixture.run()
            self.assertEqual(code,0);self.assertIn('ordinary-app-restored',phase)
            self.assertIn('install',actions)
        for bad in ['', 'not-a-digest', candidate+';command', None]:
            with self.assertRaises(ValueError):trial.recovery_script(ATTEMPT,bad)

    def test_browser_contact_must_match_exactly_before_hardware(self):
        server=trial.Server()
        good='  Contact:  remote/sip:mca1b2c3d4@127.0.0.1:10000;transport=ws hash NonQual nan'
        with patch.object(server,'root',return_value=good):
            self.assertTrue(server.verify_browser_contact('mca1b2c3d4')['serverContactMatched'])
        for text in ['',good.replace('mca1b2c3d4','mc11111111'),good+'\n'+good]:
            with patch.object(server,'root',return_value=text),self.assertRaises(RuntimeError):
                server.verify_browser_contact('mca1b2c3d4')
        with patch.object(server,'root') as root,self.assertRaises(ValueError):
            server.verify_browser_contact('foreign;command')
        root.assert_not_called()

    def test_generated_incoming_window_adds_short_guard_and_closes_on_guard_failure(self):
        server = trial.Server()
        with patch.object(server, "root") as root:
            server.arm_incoming(ATTEMPT)
        command = root.call_args.args[0]
        script = command.split("\n", 1)[1].rsplit("\n", 1)[0]
        compile(script, "incoming-window", "exec")
        for state in ["active", "inactive"]:
            events = []
            fake = SimpleNamespace(arm=lambda attempt, **kw: events.append(("arm", attempt, kw)),
                close=lambda attempt: events.append(("close", attempt)),
                cli=lambda value: events.append(("cli", value)))
            spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda module: None))
            with patch.object(importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(importlib.util, "module_from_spec", return_value=fake), \
                 patch.object(trial.subprocess, "run") as run, \
                 patch.object(trial.subprocess, "check_output", return_value=state + "\n"), \
                 patch.object(trial.time, "time", return_value=100):
                if state == "active": exec(script, {})
                else:
                    with self.assertRaises(AssertionError): exec(script, {})
            self.assertEqual(events[0], ("arm", ATTEMPT, {"direction":"incoming"}))
            self.assertIn("--on-active=30s", run.call_args.args[0])
            if state == "active": self.assertEqual(events[-1], ("cli", "database put original-sim test-until-ms 129000"))
            else: self.assertEqual(events[-1], ("close", ATTEMPT))

    def test_status_wait_retries_only_readonly_queries_after_app_replacement(self):
        server = trial.Server()
        good = trial.json.dumps(dict(state="IDLE", defaultDialer="true", captureGranted="true", preflightAgeMs=100))
        with patch.object(server, "root", side_effect=[RuntimeError("contact replacing"), "invalid", good]) as root, patch.object(trial.time, "sleep"):
            server.wait_gateway()
        self.assertEqual(root.call_count, 3)
        self.assertTrue(all(call.args == ("python3 /opt/original-sim-voice/read_gateway_status.py",) for call in root.call_args_list))
        with patch.object(server, "root", side_effect=RuntimeError("offline")) as root, patch.object(trial.time, "monotonic", side_effect=[0, 26]), patch.object(trial.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "freshly reachable"):
                server.wait_gateway()
        self.assertEqual(root.call_count, 1)

    def test_actual_recovery_unloads_owned_idle_module_and_restores_exact_app(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = RecoveryFixture(directory)
            code, state, actions = fixture.run()
            self.assertEqual(code, 0)
            self.assertIn("phase=ordinary-app-restored", state)
            self.assertEqual(actions, ["unload", "install", "start"])
            self.assertFalse(fixture.module.exists())
            self.assertEqual(list(fixture.files.iterdir()), [])
            self.assertFalse((fixture.stage / "recovery.lock").exists())

    def test_busy_foreign_and_retained_modules_do_not_restore_or_unload(self):
        for kind, expected in [("busy", "deferred-busy"), ("foreign", "foreign-module"), ("retained", "retained-module-reference")]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                fixture = RecoveryFixture(directory)
                if kind == "busy": fixture.put(fixture.state, "ACTIVE")
                if kind == "foreign": fixture.put(fixture.module / "parameters/attempt_id", "0" * 32)
                if kind == "retained": fixture.put(fixture.module / "refcnt", "1")
                code, state, actions = fixture.run()
                self.assertNotEqual(code, 0)
                self.assertIn("phase=" + expected, state)
                self.assertEqual(actions, [])
                self.assertTrue(fixture.module.exists())

    def test_identity_failures_do_not_start_cleanup(self):
        for name in ["normal", "probe", "hal", "policy"]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = RecoveryFixture(directory)
                path = {"normal":fixture.stage / "normal.apk", "probe":fixture.root / "data/local/tmp/phone-vendor-voip-probe.jar",
                    "hal":fixture.root / "vendor/lib/hw/audio.primary.ud710.so", "policy":fixture.root / "vendor/etc/primary_audio_policy_configuration.xml"}[name]
                fixture.put(path, "unknown")
                code, state, actions = fixture.run()
                self.assertNotEqual(code, 0); self.assertIn("phase=identity-mismatch", state); self.assertEqual(actions, [])

    def test_unload_and_install_failures_never_claim_restore(self):
        for option, phase, expected in [("FIXTURE_UNLOAD_FAIL", "normal-unload-failed", ["unload"]),
            ("FIXTURE_INSTALL_FAIL", "app-restore-failed", ["unload", "install"]),
            ("FIXTURE_INSTALL_WRONG", "identity-mismatch", ["unload", "install"])]:
            with self.subTest(option=option), tempfile.TemporaryDirectory() as directory:
                fixture = RecoveryFixture(directory)
                code, state, actions = fixture.run(**{option:"1"})
                self.assertNotEqual(code, 0); self.assertIn("phase=" + phase, state); self.assertEqual(actions, expected)

    def test_foreign_app_and_metadata_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = RecoveryFixture(directory)
            fixture.put(fixture.app, "foreign")
            code, state, actions = fixture.run()
            self.assertNotEqual(code, 0); self.assertIn("foreign-app", state); self.assertNotIn("install", actions)
        with tempfile.TemporaryDirectory() as directory:
            fixture = RecoveryFixture(directory)
            foreign = fixture.files / "native-pcm-result.properties"
            fixture.put(foreign, "attempt=" + "0" * 32)
            code, state, actions = fixture.run()
            self.assertEqual(code, 0); self.assertIn("ordinary-app-restored", state)
            self.assertTrue(foreign.exists())

    def test_existing_recovery_lock_and_cancel_marker_prevent_duplicates(self):
        for kind, expected in [("lock",75),("cancel",0)]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                fixture = RecoveryFixture(directory)
                if kind == "lock": (fixture.stage / "recovery.lock").mkdir()
                else: fixture.put(fixture.stage / "guardian-cancelled", "1")
                code, state, actions = fixture.run()
                self.assertEqual(code, expected); self.assertEqual(actions, []); self.assertEqual(state, "")

    def test_guard_syntax_scope_and_uuid_are_fixed(self):
        script = trial.recovery_script(ATTEMPT)
        subprocess.run(["/bin/sh", "-n"], input=script, text=True, check=True)
        self.assertIn("sleep 90", script)
        for forbidden in ["insmod", "rmmod -f", "reboot", "kill ", "voice_pcm_play", "tinymix", "am force-stop", "CALL"]:
            self.assertNotIn(forbidden, script)
        for invalid in [ATTEMPT + ";id", ATTEMPT.upper(), "a1b2c3d4-1111-2222-8333-0123456789ab"]:
            with self.assertRaises(ValueError): trial.recovery_script(invalid)


def successful_media():
    return {"nativePcmDiagnostic":True,"remoteVoiceVerified":False,"cellularActiveVerified":True,"realSimCalls":1,"dialActions":1,
            "nativePcm":{"attempt":ATTEMPT,"localExecutionPassed":True,"rtpInputVerified":True,"voiceProven":False},
            "hangupVerification":{"cellularIdleVerified":True,"sipTerminationConfirmed":True}}


class FakeDevice:
    def __init__(self, events, failure=None):
        self.events, self.failure = events, failure
        self.snapshots = self.loads = 0

    def action(self, name):
        self.events.append(name)
        if self.failure == name:
            raise RuntimeError(name)
        if self.failure == name + "-timeout":
            raise subprocess.TimeoutExpired(["fixture"],10)

    def snapshot(self):
        self.snapshots += 1
        self.action("snapshot")
        return {"bootId":"changed" if self.failure == "reboot" and self.snapshots>1 else "original",
                "originalCards":"changed" if self.failure == "cards" and self.snapshots>1 else "card0"}

    def assert_available(self): self.action("available")
    def stage(self, attempt): self.action("stage")
    def install_candidate(self): self.action("install")
    def register(self, attempt):
        self.loads += 1
        self.action("load")
        return 0 if self.failure == "invalid-card" else 1
    def provision(self, attempt, card, incoming=False): self.action("provision-incoming" if incoming else "provision")
    def collect(self): self.action("collect"); return {"metadataOnly":True}
    def recover(self): self.action("recover")
    def cleanup(self): self.action("clean")


class FakeServer:
    def __init__(self, events, failure=None): self.events,self.failure=events,failure
    def action(self, name):
        self.events.append(name)
        if self.failure == name: raise RuntimeError(name)
        if self.failure == name + "-timeout": raise subprocess.TimeoutExpired(["fixture"],10)
    def inspect(self): self.action("inspect")
    def patch_header(self, attempt): self.action("patch")
    def restore_header(self, attempt): self.action("restore-header")
    def wait_gateway(self): self.action("gateway")
    def verify_browser_contact(self, contact):
        self.action("browser-contact")
        return {"ownedBrowserContact":contact,"serverContactMatched":True}
    def arm(self, attempt): self.action("arm")
    def arm_incoming(self, attempt): self.action("arm-incoming")
    def close_window(self, attempt): self.action("close")


class IncomingProcessChecks(unittest.TestCase):
    """Real owned child processes, fake browser text, zero phone/network I/O."""
    def fixture(self, directory, body):
        path = Path(directory) / "check_voice_media.mjs"
        path.write_text("import json,os,signal,sys,time\nfrom pathlib import Path\n" + body)

    def test_registers_before_gate_and_reports_a_fixed_deadline_once(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(trial,"PRIVATE",Path(directory)), \
             patch.object(trial,"HERE",Path(directory)),patch.object(trial,"NODE",sys.executable):
            gate=Path(directory)/"gate"
            result=successful_media();result["phase"]="native-pcm-local-execution-result"
            self.fixture(directory, "print(json.dumps(dict(phase='incoming-client-registered')),flush=True)\n" +
                f"while not Path({str(gate)!r}).exists():time.sleep(.01)\n" +
                "stamp=int(time.time()*1000)\nprint(json.dumps(dict(phase='server-window-confirmed',synchronizedAtMs=stamp,safeDeadlineMs=stamp+29000)),flush=True)\ntime.sleep(.3)\n" +
                "print("+repr(trial.json.dumps(result))+",flush=True)\n")
            session=trial.IncomingMediaSession()
            try:
                session.prepare(ATTEMPT)
                self.assertIsNone(session.process.poll());self.assertFalse(gate.exists())
                with self.assertRaises(RuntimeError):session.prepare(ATTEMPT)
                gate.touch()
                with contextlib.redirect_stdout(io.StringIO()) as output:observed=session(ATTEMPT)
                self.assertEqual(observed["phase"],"native-pcm-local-execution-result")
                notices=[trial.json.loads(line) for line in output.getvalue().splitlines()]
                self.assertEqual(len(notices),1)
                self.assertEqual(notices[0]["safeDeadlineMs"]-notices[0]["synchronizedAtMs"],29000)
            finally:session.close()
            self.assertIsNone(session.output);self.assertIsNotNone(session.process.poll())

    def test_previous_registration_text_cannot_hide_a_dead_new_process(self):
        with tempfile.TemporaryDirectory() as directory,patch.object(trial,"PRIVATE",Path(directory)), \
             patch.object(trial,"HERE",Path(directory)),patch.object(trial,"NODE",sys.executable):
            (Path(directory)/"native-pcm-media.jsonl").write_text('{"phase":"incoming-client-registered"}\n')
            self.fixture(directory,"sys.exit(3)\n")
            session=trial.IncomingMediaSession()
            try:
                with self.assertRaisesRegex(RuntimeError,"stopped before registration"):session.prepare(ATTEMPT)
            finally:session.close()
            self.assertEqual(session.process.returncode,3)

    def test_cancel_requests_graceful_owned_process_exit(self):
        with tempfile.TemporaryDirectory() as directory,patch.object(trial,"PRIVATE",Path(directory)), \
             patch.object(trial,"HERE",Path(directory)),patch.object(trial,"NODE",sys.executable):
            self.fixture(directory,"signal.signal(signal.SIGTERM,lambda *args:sys.exit(0))\nprint(json.dumps(dict(phase='incoming-client-registered')),flush=True)\nwhile True:time.sleep(.02)\n")
            session=trial.IncomingMediaSession()
            try:session.prepare(ATTEMPT)
            finally:session.close()
            self.assertEqual(session.process.returncode,0)

    def test_old_ready_record_cannot_rebase_or_announce_an_expired_window(self):
        with tempfile.TemporaryDirectory() as directory,patch.object(trial,"PRIVATE",Path(directory)), \
             patch.object(trial,"HERE",Path(directory)),patch.object(trial,"NODE",sys.executable):
            self.fixture(directory,"print(json.dumps(dict(phase='incoming-client-registered')),flush=True)\nprint(json.dumps(dict(phase='server-window-confirmed',synchronizedAtMs=1,safeDeadlineMs=2)),flush=True)\nwhile True:time.sleep(.02)\n")
            session=trial.IncomingMediaSession()
            try:
                session.prepare(ATTEMPT)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    with self.assertRaisesRegex(RuntimeError,"stale"):session(ATTEMPT)
                self.assertEqual(output.getvalue(),"")
            finally:session.close()

    def test_retained_lock_requires_terminal_owned_process_and_matching_attempt(self):
        with tempfile.TemporaryDirectory() as directory,patch.object(trial,"PRIVATE",Path(directory)):
            session=trial.IncomingMediaSession();session.attempt=ATTEMPT
            lock=Path(directory)/"voice-call.lock";lock.write_text(ATTEMPT)
            session.process=SimpleNamespace(poll=lambda:None)
            with self.assertRaises(RuntimeError):session.release_lock_after_idle()
            self.assertTrue(lock.exists())
            session.process=SimpleNamespace(poll=lambda:1)
            lock.write_text('foreign')
            with self.assertRaises(RuntimeError):session.release_lock_after_idle()
            self.assertEqual(lock.read_text(),'foreign')
            lock.write_text(ATTEMPT);session.release_lock_after_idle()
            self.assertFalse(lock.exists());session.release_lock_after_idle()


class CoordinatorChecks(unittest.TestCase):
    def run_fixture(self, device_failure=None, server_failure=None, result=None, record_failure=None, incoming=False):
        events=[];rows=[];device=FakeDevice(events,device_failure);server=FakeServer(events,server_failure)
        def record(phase,**fields):
            if phase == record_failure: raise OSError("Simulated journal failure")
            rows.append({"phase":phase,**fields})
        def media(attempt):
            events.append("media")
            if device_failure == "media-timeout": raise subprocess.TimeoutExpired(["fixture"],10)
            if result is not None: return result
            value = successful_media()
            if incoming: value.update(dialActions=0,direction="incoming",receivedCalls=1,clientGeneratedTone=True)
            return value
        def prepare(attempt):
            events.append("prepare-media")
            if device_failure == "prepare-media-timeout": raise subprocess.TimeoutExpired(["fixture"],20)
        media.prepare = prepare
        media.contact = "mca1b2c3d4"
        media.close = lambda: events.append("close-media")
        media.release_lock_after_idle = lambda: events.append("release-media-lock")
        error=None
        try: trial.coordinate(device,server,ATTEMPT,media,record,incoming=incoming)
        except (RuntimeError,subprocess.SubprocessError) as failure: error=failure
        return events,rows,device,error

    def test_incoming_never_arms_an_outgoing_call_or_changes_the_dialplan(self):
        events,rows,device,error=self.run_fixture(incoming=True)
        self.assertIsNone(error);self.assertEqual(device.loads,1)
        self.assertIn("provision-incoming",events);self.assertIn("arm-incoming",events)
        self.assertLess(events.index("prepare-media"),events.index("load"))
        self.assertLess(events.index("browser-contact"),events.index("load"))
        self.assertLess(events.index("prepare-media"),events.index("arm-incoming"))
        self.assertLess(events.index("close-media"),events.index("recover"))
        self.assertLess(events.index("recover"),events.index("release-media-lock"))
        for forbidden in ["arm","patch","restore-header"]:self.assertNotIn(forbidden,events)
        self.assertEqual(events.count("close"),1);self.assertEqual(events.count("recover"),1)
        self.assertEqual(rows[-1]["phase"],"trial-finished");self.assertFalse(rows[-1]["remoteVoiceVerified"])

    def test_incoming_rejects_wrong_direction_or_call_count_and_recovers_partial_arm(self):
        for change in [{"dialActions":1},{"receivedCalls":2},{"receivedCalls":True},{"direction":"outgoing"},{"clientGeneratedTone":False}]:
            value=successful_media();value.update(dialActions=0,direction="incoming",receivedCalls=1,clientGeneratedTone=True);value.update(change)
            events,rows,device,error=self.run_fixture(incoming=True,result=value)
            self.assertIsNotNone(error);self.assertIn("close",events);self.assertIn("recover",events)
        events,rows,device,error=self.run_fixture(incoming=True,server_failure="arm-incoming-timeout")
        self.assertIsNotNone(error);self.assertEqual(events.count("arm-incoming"),1)
        self.assertIn("close",events);self.assertIn("recover",events)

    def test_incoming_browser_prepare_failure_never_loads_hardware_or_opens_a_gate(self):
        events,rows,device,error=self.run_fixture(incoming=True,device_failure="prepare-media-timeout")
        self.assertIsNotNone(error);self.assertEqual(device.loads,0)
        self.assertNotIn("arm-incoming",events);self.assertNotIn("media",events)
        self.assertIn("close-media",events);self.assertIn("recover",events)
        events,rows,device,error=self.run_fixture(incoming=True,server_failure="browser-contact")
        self.assertIsNotNone(error);self.assertEqual(device.loads,0)
        self.assertNotIn("arm-incoming",events);self.assertIn("recover",events)

    def test_one_call_one_load_and_all_owners_restored_without_voice_claim(self):
        events,rows,device,error=self.run_fixture()
        self.assertIsNone(error);self.assertEqual(device.loads,1);self.assertEqual(events.count("media"),1)
        self.assertEqual(events.count("close"),1);self.assertEqual(events.count("recover"),1);self.assertEqual(events.count("restore-header"),1)
        self.assertLess(events.index("close"),events.index("recover"))
        self.assertLess(events.index("recover"),events.index("clean"))
        self.assertEqual(rows[-1]["phase"],"trial-finished");self.assertFalse(rows[-1]["fullDuplexVerified"])

    def test_failed_preflight_or_journal_never_starts_hardware(self):
        for device_failure,server_failure,journal in [("snapshot",None,None),("available",None,None),(None,"inspect",None),
            (None,None,"trial-start"),(None,None,"native-module-load-attempt")]:
            with self.subTest(device=device_failure,server=server_failure,journal=journal):
                events,rows,device,error=self.run_fixture(device_failure,server_failure,record_failure=journal)
                self.assertIsNotNone(error);self.assertEqual(device.loads,0);self.assertNotIn("media",events)

    def test_mutation_timeouts_do_not_repeat_and_still_recover_every_started_owner(self):
        for failure in ["stage","stage-timeout","install","load","load-timeout","invalid-card","provision","media-timeout"]:
            with self.subTest(failure=failure):
                events,rows,device,error=self.run_fixture(device_failure=failure)
                self.assertIsNotNone(error);self.assertLessEqual(device.loads,1);self.assertLessEqual(events.count("media"),1)
                self.assertIn("recover",events);self.assertIn("restore-header",events)
                self.assertNotIn("trial-finished",[row["phase"] for row in rows])
        for failure in ["patch","patch-timeout","gateway","arm","arm-timeout"]:
            with self.subTest(failure=failure):
                events,rows,device,error=self.run_fixture(server_failure=failure)
                self.assertIsNotNone(error);self.assertLessEqual(device.loads,1);self.assertIn("restore-header",events)
                if failure.startswith("arm"): self.assertIn("close",events)

    def test_failed_recovery_keeps_copies_and_other_cleanup_still_runs(self):
        events,rows,device,error=self.run_fixture(device_failure="recover")
        self.assertIsNotNone(error);self.assertNotIn("clean",events);self.assertIn("restore-header",events)
        events,rows,device,error=self.run_fixture(server_failure="close")
        self.assertIsNotNone(error);self.assertIn("recover",events);self.assertIn("restore-header",events)
        events,rows,device,error=self.run_fixture(record_failure="ordinary-device-restored")
        self.assertIsNotNone(error);self.assertIn("restore-header",events)

    def test_stale_incomplete_or_voice_overclaim_results_cannot_pass(self):
        changes=[{"nativePcmDiagnostic":False},{"remoteVoiceVerified":True},{"realSimCalls":True},{"dialActions":2},{"cellularActiveVerified":False},
            {"nativePcm":{"attempt":"other","localExecutionPassed":True}}, {"nativePcm":{"attempt":ATTEMPT,"localExecutionPassed":False}},
            {"hangupVerification":{"cellularIdleVerified":True,"sipTerminationConfirmed":False}}]
        for change in changes:
            with self.subTest(change=change):
                result=successful_media();result.update(change)
                events,rows,device,error=self.run_fixture(result=result)
                self.assertIsNotNone(error);self.assertIn("close",events);self.assertIn("recover",events)
        for failure in ["reboot","cards"]:
            with self.subTest(failure=failure):
                events,rows,device,error=self.run_fixture(device_failure=failure)
                self.assertIsNotNone(error);self.assertNotIn("trial-finished",[row["phase"] for row in rows])

    def test_cli_requires_explicit_human_approval_assertion_before_any_io(self):
        for arguments in [["--execute-native-output"],["--execute-native-output","--attempt",ATTEMPT],
                          ["--execute-native-incoming"],["--execute-native-incoming","--attempt",ATTEMPT]]:
            with self.subTest(arguments=arguments), patch.dict(os.environ,{"ORIGINAL_SIM_NATIVE_PCM_AUTHORIZED":"","ORIGINAL_SIM_NATIVE_PCM_INCOMING_AUTHORIZED":""}), \
                 patch.object(sys,"argv",["fixture"]+arguments), patch.object(trial,"Phone") as phone, \
                 contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit): trial.main()
                phone.assert_not_called()

        with patch.dict(os.environ,{"ORIGINAL_SIM_NATIVE_PCM_AUTHORIZED":"yes","ORIGINAL_SIM_NATIVE_PCM_INCOMING_AUTHORIZED":""}), \
             patch.object(sys,"argv",["fixture","--execute-native-incoming","--attempt",ATTEMPT]), \
             patch.object(trial,"Phone") as phone,contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):trial.main()
            phone.assert_not_called()

    def test_default_preflight_never_constructs_a_mutating_executor(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(trial,"PRIVATE",Path(directory)), \
             patch.object(trial,"artifact_preflight",return_value={}), patch.object(trial,"Phone") as phone, \
             patch.object(trial,"Server") as server, patch.object(trial,"Device") as device, \
             patch.object(sys,"argv",["fixture"]), contextlib.redirect_stdout(io.StringIO()):
            phone.return_value.snapshot.return_value={"bootId":"original"}
            trial.main()
            server.assert_not_called();device.assert_not_called()
            result=__import__('json').loads((Path(directory)/'native-pcm-trial-preflight.json').read_text())
            self.assertFalse(result['executed']);self.assertEqual(result['callsPlaced'],0)

    def test_incoming_cli_uses_the_owned_prepared_client_without_a_duplicate_registration(self):
        result=successful_media();result.update(dialActions=0,direction="incoming",receivedCalls=1,clientGeneratedTone=True)
        with tempfile.TemporaryDirectory() as directory,patch.object(trial,"PRIVATE",Path(directory)), \
             patch.object(trial,"artifact_preflight",return_value={}),patch.object(trial,"Phone") as phone, \
             patch.object(trial,"Server",return_value=contextlib.nullcontext(FakeServer([]))), \
             patch.object(trial,"Device"),patch.object(trial,"IncomingMediaSession") as client, \
             patch.object(trial,"coordinate",return_value=result) as coordinate,patch.object(trial.subprocess,"run") as run, \
             patch.object(sys,"argv",["fixture","--execute-native-incoming","--attempt",ATTEMPT]), \
             patch.dict(os.environ,{"ORIGINAL_SIM_NATIVE_PCM_INCOMING_AUTHORIZED":"yes","ORIGINAL_SIM_TRIAL_PASSWORD":"fixture"}), \
             contextlib.redirect_stdout(io.StringIO()):
            phone.return_value.snapshot.return_value={"bootId":"original"}
            client.return_value.registered=True
            trial.main()
            run.assert_not_called();self.assertIs(coordinate.call_args.args[3],client.return_value)
            self.assertTrue(coordinate.call_args.kwargs["incoming"])
            proof=trial.json.loads((Path(directory)/"native-pcm-trial-preflight.json").read_text())
            self.assertTrue(proof["browserRegistered"]);self.assertEqual(proof["callsPlaced"],1)

    def test_cli_records_reservation_and_refuses_the_same_attempt_before_another_server_session(self):
        events=[];context=contextlib.nullcontext(FakeServer(events))
        with tempfile.TemporaryDirectory() as directory, patch.object(trial,"PRIVATE",Path(directory)), \
             patch.object(trial,"artifact_preflight",return_value={}), patch.object(trial,"Phone") as phone, \
             patch.object(trial,"Server",return_value=context) as server, patch.object(trial,"Device"), \
             patch.object(trial,"coordinate",return_value=successful_media()) as coordinator, \
             patch.object(trial.subprocess,"run"), patch.object(sys,"argv",["fixture","--execute-native-output","--attempt",ATTEMPT]), \
             patch.dict(os.environ,{"ORIGINAL_SIM_NATIVE_PCM_AUTHORIZED":"yes","ORIGINAL_SIM_TRIAL_PASSWORD":"fixture"}), \
             contextlib.redirect_stdout(io.StringIO()):
            phone.return_value.snapshot.return_value={"bootId":"original"}
            trial.main()
            with self.assertRaises(RuntimeError):trial.main()
            self.assertEqual(server.call_count,1);self.assertEqual(coordinator.call_count,1)
            rows=__import__('json').loads((Path(directory)/'native-pcm-trial-result.json').read_text())
            self.assertEqual(rows[0]['phase'],'authorization-reserved')


class SandboxServer(trial.Server):
    def __init__(self, directory):
        super().__init__()
        self.sandbox=Path(directory)
        self.active=False
        self.config=self.sandbox/'etc/asterisk/extensions.conf'
        self.config.parent.mkdir(parents=True)
        self.original=('[gsm-header]\n'+trial.HEADER_ANCHOR+' same => n,Return()\n').encode()
        self.config.write_bytes(self.original)
        self.patch_timeout=False
        self.extended_metadata=False
        self.source_programs=[]
        proc=self.sandbox/'proc'
        (proc/'self').mkdir(parents=True)
        (proc/'sys/kernel/random').mkdir(parents=True)
        (proc/'self/stat').write_text('1 (python3) '+' '.join(['0']*20))
        (proc/'sys/kernel/random/boot_id').write_text('fixture-boot')

    def root(self, command):
        if command.startswith('python3 - '):
            code=command.split('\n',1)[1].rsplit('\nNATIVE_PCM_PY',1)[0]
            for prefix in ['/etc/asterisk/','/opt/original-sim-voice/','/proc/']:
                code=code.replace(prefix,str(self.sandbox)+prefix)
            code=code.replace("Path('/proc')","Path("+repr(str(self.sandbox/'proc'))+")")
            # The production program runs on Linux. macOS Python does not
            # expose Linux listxattr; simulate only this OS boundary here.
            if self.extended_metadata:
                code="import os\nos.listxattr=lambda path:['fixture.foreign']\n"+code
            elif not hasattr(os,'listxattr'):
                code="import os\nos.listxattr=lambda path:[]\n"+code
            self.source_programs.append(code)
            (self.sandbox/'opt/original-sim-voice').mkdir(parents=True,exist_ok=True)
            result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True,check=True,timeout=10)
            if self.patch_timeout and 'header_file_patched=1' in result.stdout:
                raise subprocess.TimeoutExpired(['fixture'],10)
            return result.stdout.strip()
        if 'core show channels count' in command:
            return '1 active channels\n1 active calls\n' if self.active else '0 active channels\n0 active calls\n'
        if 'dialplan show gsm-header' in command:return 'X-Original-Sim-Test'
        if 'dialplan reload' in command:return 'Dialplan reloaded'
        raise AssertionError(command)

    def pins(self):
        old=__import__('hashlib').sha256(self.original).hexdigest()
        new=__import__('hashlib').sha256(self.original.replace(trial.HEADER_ANCHOR.encode(),(trial.HEADER_ANCHOR+trial.HEADER_LINE).encode())).hexdigest()
        return patch.multiple(trial,SERVER_SHA=old,PATCHED_SERVER_SHA=new)


class ServerTransactionChecks(unittest.TestCase):
    def test_actual_generated_python_atomically_patches_only_the_header_and_restores_bytes_and_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            server=SandboxServer(directory)
            server.config.chmod(0o640)
            with server.pins():
                server.patch_header(ATTEMPT)
                self.assertEqual(server.config.read_bytes(),server.original.replace(trial.HEADER_ANCHOR.encode(),(trial.HEADER_ANCHOR+trial.HEADER_LINE).encode()))
                self.assertEqual(server.config.stat().st_mode & 0o777,0o640)
                server.restore_header(ATTEMPT)
            self.assertEqual(server.config.read_bytes(),server.original)
            self.assertEqual(server.config.stat().st_mode & 0o777,0o640)
            self.assertFalse((Path(directory)/'opt/original-sim-voice'/('native-pcm-'+trial.marker(ATTEMPT))).exists())

    def test_uncertain_patch_is_not_repeated_and_can_restore_the_actual_written_file(self):
        with tempfile.TemporaryDirectory() as directory:
            server=SandboxServer(directory);server.patch_timeout=True
            with server.pins():
                with self.assertRaises(subprocess.TimeoutExpired):server.patch_header(ATTEMPT)
                server.restore_header(ATTEMPT)
            self.assertEqual(server.config.read_bytes(),server.original)
            self.assertEqual(sum('header_file_patched=1' in code for code in server.source_programs),1)

    def test_foreign_config_owner_live_process_and_busy_calls_block_restoration(self):
        for kind in ['configuration','owner','live','busy','metadata','permissions']:
            with self.subTest(kind=kind),tempfile.TemporaryDirectory() as directory:
                server=SandboxServer(directory)
                with server.pins():
                    server.patch_header(ATTEMPT)
                    stage=Path(directory)/'opt/original-sim-voice'/('native-pcm-'+trial.marker(ATTEMPT))
                    if kind=='configuration':server.config.write_bytes(b'foreign configuration')
                    if kind=='owner':(stage/'owner').write_text('foreign')
                    if kind=='busy':server.active=True
                    if kind=='metadata':server.extended_metadata=True
                    if kind=='permissions':server.config.chmod((server.config.stat().st_mode & 0o777) ^ 0o100)
                    if kind=='live':
                        process=__import__('json').loads((stage/'patch-process.json').read_text())
                        target=Path(directory)/'proc'/str(process['pid'])/'stat';target.parent.mkdir(parents=True)
                        target.write_text('1 (python3) '+' '.join(['0']*20))
                    before=server.config.read_bytes()
                    with self.assertRaises((RuntimeError,subprocess.CalledProcessError)):server.restore_header(ATTEMPT)
                    self.assertEqual(server.config.read_bytes(),before)


if __name__ == "__main__":
    unittest.main()
