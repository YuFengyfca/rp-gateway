"""Run the device launcher with fake tools only. Never touches adb or Android."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest


class VendorStateLauncherTests(unittest.TestCase):
    def run_launcher(self, fault='normal'):
        with tempfile.TemporaryDirectory(prefix='vendor-voip-fixture-') as directory:
            root = Path(directory)
            bins = root / 'bin'
            bins.mkdir()
            log = root / 'operations.txt'
            probe = bins / 'app_process'
            probe.write_text('''#!/usr/bin/env python3
import os,sys,json
from pathlib import Path
args=sys.argv[1:]; fault=os.environ['PROBE_FIXTURE_FAULT']; log=Path(os.environ['PROBE_FIXTURE_LOG'])
mode=args[2]; lease=Path(args[3]) if len(args)>3 else None
if mode=='--inspect':
 print('{"status":"idle_checked","voip_state":0}')
 sys.exit(2 if fault=='inspect_failed' else 0)
if mode=='--switch-check':
 (lease/'pending').write_text('baseline=0\\n')
 with log.open('a') as out: out.write('enable\\n')
 sys.exit(2 if fault=='switch_failed' else 0)
if mode=='--restore-if-pending':
 if (lease/'pending').exists():
  with log.open('a') as out: out.write('restore\\n')
  if fault=='restore_failed': sys.exit(3)
  (lease/'pending').unlink()
 print('{"cleanup_verified":true}')
 sys.exit(0)
sys.exit(2)
''')
            (bins / 'id').write_text('#!/bin/sh\necho 0\n')
            (bins / 'timeout').write_text('#!/bin/sh\nshift\nexec "$@"\n')
            # Keep a liveness-checkable child. Recovery invocation itself is
            # verified above, not an assertion about real-device SIGHUP handling.
            (bins / 'nohup').write_text('#!/bin/sh\n[ "$PROBE_FIXTURE_FAULT" != watchdog_failed ] || exit 1\nexec /bin/sleep 30\n')
            for file in bins.iterdir(): file.chmod(0o700)
            jar = root / 'phone-vendor-voip-probe.jar'
            jar.touch()
            source = Path(__file__).with_name('vendor-voip-state-check.sh').read_text()
            source = source.replace('/system/bin/app_process', str(probe))
            source = source.replace('/system/bin/timeout', str(bins / 'timeout'))
            source = source.replace('/system/bin/nohup', str(bins / 'nohup'))
            source = source.replace('/system/bin/sh', '/bin/sh')
            source = source.replace('/data/local/tmp/phone-vendor-voip-probe.jar', str(jar))
            source = source.replace('/data/local/tmp/phone-voip-check.', str(root / 'phone-voip-check.'))
            script = root / 'launcher.sh'
            script.write_text(source)
            env = dict(os.environ, PATH=str(bins) + os.pathsep + os.environ.get('PATH', ''),
                       PROBE_FIXTURE_FAULT=fault, PROBE_FIXTURE_LOG=str(log))
            process = subprocess.Popen(['/bin/sh', str(script), '--state-only-check'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, env=env, start_new_session=True)
            try:
                stdout, stderr = process.communicate(timeout=6)
                events = log.read_text().splitlines() if log.exists() else []
                return process.returncode, stdout, events
            finally:
                try: os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError: pass

    def test_normal_attempt_restores(self):
        code, output, events = self.run_launcher()
        self.assertEqual(0, code)
        self.assertEqual(['enable', 'restore'], events)
        self.assertIn('"cleanup_verified":true', output)

    def test_failed_idle_inspection_never_switches(self):
        code, _, events = self.run_launcher('inspect_failed')
        self.assertNotEqual(0, code)
        self.assertEqual([], events)

    def test_failed_watchdog_liveness_never_switches(self):
        code, _, events = self.run_launcher('watchdog_failed')
        self.assertNotEqual(0, code)
        self.assertEqual([], events)

    def test_failed_switch_still_restores(self):
        code, _, events = self.run_launcher('switch_failed')
        self.assertNotEqual(0, code)
        self.assertEqual(['enable', 'restore'], events)

    def test_failed_restore_is_reported_and_watchdog_retained(self):
        code, output, events = self.run_launcher('restore_failed')
        self.assertEqual(3, code)
        self.assertEqual(['enable', 'restore'], events)
        self.assertIn('"watchdog_retained":true', output)


class Voip6LauncherTests(unittest.TestCase):
    def run_launcher(self, fault='normal'):
        with tempfile.TemporaryDirectory(prefix='voip6-fixture-') as directory:
            root = Path(directory); bins = root / 'bin'; bins.mkdir()
            log = root / 'events'; state = root / 'state'
            state.write_text('UNKNOWN' if fault == 'unknown_mixer' else 'ADC_IN_IIS0_ADC')
            backend = root / 'backend'
            backend.write_text('UNKNOWN' if fault == 'unknown_backend' else 'On' if fault == 'backend_already_on' else 'Off')
            (root / 'phone-vendor-voip-probe.jar').touch()
            (bins / 'id').write_text('#!/bin/sh\necho 0\n')
            (bins / 'timeout').write_text('#!/bin/sh\nshift\nexec "$@"\n')
            (bins / 'nohup').write_text('#!/bin/sh\n[ "$PROBE_FIXTURE_FAULT" != watchdog_failed ] || exit 1\nexec /bin/sleep 30\n')
            (bins / 'app_process').write_text('''#!/usr/bin/env python3
import os,sys
from pathlib import Path
r=Path(os.environ['VOIP6_FIXTURE_ROOT']); f=os.environ['PROBE_FIXTURE_FAULT']
p=r/'guards'; n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n))
sys.exit(2 if f=='no_active_call' or (f=='call_lost' and n==2) else 0)
''')
            (bins / 'tinymix').write_text('''#!/usr/bin/env python3
import os,sys
from pathlib import Path
r=Path(os.environ['VOIP6_FIXTURE_ROOT']); f=os.environ['PROBE_FIXTURE_FAULT']; p=r/'state'
if sys.argv[1]=='S_VOIP_P_CODEC SWITCH':
 p=r/'backend'
 if len(sys.argv)==2:
  print('S_VOIP_P_CODEC SWITCH: '+p.read_text()); sys.exit(3 if f=='backend_read_failed' else 0)
 value=sys.argv[2]
 with (r/'events').open('a') as out: out.write(('backend_enable' if value=='1' else 'backend_restore')+'\\n')
 if f=='backend_restore_failed' and value=='0': sys.exit(3)
 p.write_text('On' if value=='1' else 'Off')
 sys.exit(3 if f=='backend_write_failed' and value=='1' else 0)
if len(sys.argv)==2:
 print('VBC_MUX_ADC2: >'+p.read_text()+' other'); sys.exit(3 if f=='adc_read_failed' else 0)
value=sys.argv[2]
with (r/'events').open('a') as out: out.write(('enable' if value=='ADC_IN_DAC1' else 'restore')+'\\n')
if f=='restore_failed' and value=='ADC_IN_IIS0_ADC': sys.exit(3)
p.write_text(value)
sys.exit(3 if f=='write_failed' and value=='ADC_IN_DAC1' else 0)
''')
            tool = root / 'phone-voip-pcm-probe'
            tool.write_text('''#!/usr/bin/env python3
import os,sys
from pathlib import Path
r=Path(os.environ['VOIP6_FIXTURE_ROOT'])
with (r/'events').open('a') as out: out.write('play\\n')
sys.exit(3 if os.environ['PROBE_FIXTURE_FAULT']=='play_failed' else 0)
''')
            for file in list(bins.iterdir()) + [tool]: file.chmod(0o700)
            source = Path(__file__).with_name('voip6-loopback-probe.sh').read_text()
            source = source.replace('/system/bin/sh', '/bin/sh')
            for name in ['timeout', 'tinymix', 'app_process', 'nohup']:
                source = source.replace('/system/bin/' + name, str(bins / name))
            source = source.replace('/data/local/tmp', str(root))
            script = root / 'phone-voip6-loopback-probe.sh'; script.write_text(source)
            env = dict(os.environ, PATH=str(bins)+os.pathsep+os.environ.get('PATH', ''),
                       VOIP6_FIXTURE_ROOT=str(root), PROBE_FIXTURE_FAULT=fault)
            process = subprocess.Popen(['/bin/sh', str(script), '--consented-3s-test'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
            try:
                output, _ = process.communicate(timeout=20)
                if fault not in ('unknown_backend', 'backend_restore_failed'):
                    self.assertEqual('On' if fault == 'backend_already_on' else 'Off', backend.read_text())
                return process.returncode, output, log.read_text().splitlines() if log.exists() else [], state.read_text()
            finally:
                try: os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError: pass

    def test_normal_test_restores(self):
        code, _, events, state = self.run_launcher()
        self.assertEqual((0, ['enable', 'backend_enable', 'play', 'backend_restore', 'restore'], 'ADC_IN_IIS0_ADC'), (code, events, state))

    def test_backend_already_on_is_preserved(self):
        code, _, events, _ = self.run_launcher('backend_already_on')
        self.assertEqual(0, code)
        self.assertEqual(['enable', 'backend_enable', 'play', 'backend_enable', 'restore'], events)

    def test_unknown_backend_never_changes_mixer(self):
        code, _, events, _ = self.run_launcher('unknown_backend')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_failed_backend_read_with_valid_text_is_rejected(self):
        code, _, events, _ = self.run_launcher('backend_read_failed')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_failed_adc_read_with_valid_text_is_rejected(self):
        code, _, events, _ = self.run_launcher('adc_read_failed')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_partial_backend_write_failure_restores_both(self):
        code, _, events, state = self.run_launcher('backend_write_failed')
        self.assertNotEqual(0, code)
        self.assertEqual(['enable', 'backend_enable', 'backend_restore', 'restore'], events)
        self.assertEqual('ADC_IN_IIS0_ADC', state)

    def test_backend_restore_failure_still_restores_adc(self):
        code, output, events, state = self.run_launcher('backend_restore_failed')
        self.assertEqual(3, code)
        self.assertEqual(['enable', 'backend_enable', 'play', 'backend_restore', 'restore'], events)
        self.assertEqual('ADC_IN_IIS0_ADC', state)
        self.assertIn('"watchdog_retained":true', output)

    def test_no_active_call_never_changes_mixer(self):
        code, _, events, _ = self.run_launcher('no_active_call')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_call_lost_before_write_never_changes_mixer(self):
        code, _, events, _ = self.run_launcher('call_lost')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_unknown_snapshot_never_changes_mixer(self):
        code, _, events, _ = self.run_launcher('unknown_mixer')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_failed_watchdog_never_changes_mixer(self):
        code, _, events, _ = self.run_launcher('watchdog_failed')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_partial_write_failure_restores(self):
        code, _, events, state = self.run_launcher('write_failed')
        self.assertNotEqual(0, code); self.assertEqual(['enable', 'backend_restore', 'restore'], events)
        self.assertEqual('ADC_IN_IIS0_ADC', state)

    def test_play_failure_restores(self):
        code, _, events, state = self.run_launcher('play_failed')
        self.assertNotEqual(0, code); self.assertEqual(['enable', 'backend_enable', 'play', 'backend_restore', 'restore'], events)
        self.assertEqual('ADC_IN_IIS0_ADC', state)

    def test_restore_failure_retains_watchdog(self):
        code, output, events, _ = self.run_launcher('restore_failed')
        self.assertEqual(3, code); self.assertEqual(['enable', 'backend_enable', 'play', 'backend_restore', 'restore'], events)
        self.assertIn('"watchdog_retained":true', output)


class DurableCallTests(unittest.TestCase):
    """No adb or real telephony: exercise replay and unknown cleanup states."""
    def fixture(self, fault='normal', replay=False, conflict=False):
        with tempfile.TemporaryDirectory(prefix='call-job-fixture-') as directory:
            root = Path(directory); bins = root / 'bin'; bins.mkdir()
            script = root / 'phone-voip6-call-test.sh'
            (bins / 'id').write_text('#!/bin/sh\necho 0\n')
            (bins / 'timeout').write_text('#!/bin/sh\nshift\nexec "$@"\n')
            (bins / 'nohup').write_text('#!/bin/sh\nexec /bin/sleep 30\n')
            (bins / 'sleep').write_text('#!/bin/sh\nexec /bin/sleep 0.01\n')
            tool = '''#!/usr/bin/env python3
import os,sys
from pathlib import Path
r=Path(os.environ['CALL_FIXTURE_ROOT']); f=os.environ['CALL_FIXTURE_FAULT']; name=Path(sys.argv[0]).name
log=r/'events'; state=r/'state'
def event(value):
 with log.open('a') as out: out.write(value+'\\n')
if name=='app_process':
 if '--inspect' in sys.argv: sys.exit(2 if f=='idle_failed' else 0)
 if f=='normal': state.write_text('active')
 sys.exit(0 if f=='normal' else 2)
if name=='am':
 event('dial'); state.write_text('dialing'); sys.exit(0)
if name=='input':
 event('hangup'); state.write_text('idle'); sys.exit(0)
if name=='dumpsys':
 if f=='unknown_state': sys.exit(1)
 print('CallsManager: \\n  mCalls: ')
 if state.exists() and state.read_text() in ('active','dialing'):
  if f=='foreign_call': print('    [XX@other, ACTIVE, another/package, flags]')
  else: print('    [TC@1, '+('RINGING' if f=='incoming_call' else state.read_text().upper())+', com.android.phone/com.android.services.telephony.TelephonyConnectionService, flags]')
 print('  mCallAudioManager:')
 sys.exit(0)
sys.exit(2)
'''
            for name in ['app_process', 'am', 'input', 'dumpsys']:
                (bins / name).write_text(tool.replace('#!/usr/bin/env python3', '#!' + sys.executable))
            for file in bins.iterdir(): file.chmod(0o700)
            playback = root / 'phone-voip6-loopback-probe.sh'
            playback.write_text('#!/bin/sh\necho play >>"$CALL_FIXTURE_ROOT/events"\n')
            source = Path(__file__).with_name('voip6-call-test.sh').read_text()
            source = source.replace('/system/bin/sh', '/bin/sh').replace('/data/local/tmp', str(root))
            for name in ['app_process', 'am', 'input', 'dumpsys', 'timeout', 'nohup']:
                source = source.replace('/system/bin/' + name, str(bins / name))
            source = source.replace('/system/bin/grep', '/usr/bin/grep')
            # Shorten the polling window, retaining its refusal behavior.
            source = source.replace('for step in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20;',
                                    'for step in 1 2 3;')
            script.write_text(source)
            env = dict(os.environ, PATH=str(bins) + os.pathsep + os.environ.get('PATH', ''),
                       CALL_FIXTURE_ROOT=str(root), CALL_FIXTURE_FAULT=fault)
            request = '11111111-1111-4111-8111-111111111111'; number = '13900000000'
            def run(*args):
                child = subprocess.Popen(['/bin/sh', str(script), *args], env=env, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                try:
                    output, _ = child.communicate(timeout=20)
                    return child.returncode, output
                finally:
                    try: os.killpg(child.pid, signal.SIGTERM)
                    except ProcessLookupError: pass
                    child.wait(timeout=2)
            code, _ = run('--consented-once', request, number)
            self.assertEqual(0, code)
            code, _ = run('--run', request)
            journal = (root / ('phone-voip6-call.' + request) / 'journal.jsonl').read_text()
            if replay:
                again, output = run('--consented-once', request, number)
                self.assertEqual(0, again); self.assertIn('already_claimed', output)
                self.assertNotEqual(0, run('--run', request)[0])
            if conflict:
                again, output = run('--consented-once', request, '13800000000')
                self.assertEqual(2, again); self.assertIn('request_conflict', output)
            return code, journal, (root / 'events').read_text().splitlines() if (root / 'events').exists() else []

    def test_active_call_plays_once_and_hangs_up(self):
        code, journal, events = self.fixture()
        self.assertEqual(0, code); self.assertEqual(['dial', 'play', 'hangup'], events)
        self.assertIn('"call_cleanup_verified":true', journal)

    def test_idle_guard_failure_never_dials(self):
        code, _, events = self.fixture('idle_failed')
        self.assertNotEqual(0, code); self.assertEqual([], events)

    def test_unconnected_call_never_plays(self):
        code, _, events = self.fixture('not_connected')
        self.assertNotEqual(0, code); self.assertEqual(['dial', 'hangup'], events)

    def test_unknown_state_never_claims_cleanup(self):
        code, journal, events = self.fixture('unknown_state')
        self.assertNotEqual(0, code); self.assertEqual(['dial'], events)
        self.assertIn('"call_cleanup_verified":false', journal)

    def test_foreign_call_never_hangs_up(self):
        code, journal, events = self.fixture('foreign_call')
        self.assertNotEqual(0, code); self.assertEqual(['dial'], events)
        self.assertIn('"call_cleanup_verified":false', journal)

    def test_incoming_call_cannot_be_claimed_for_cleanup(self):
        code, journal, events = self.fixture('incoming_call')
        self.assertNotEqual(0, code); self.assertEqual(['dial'], events)
        self.assertIn('"call_cleanup_verified":false', journal)

    def test_same_request_cannot_redial(self):
        _, _, events = self.fixture(replay=True)
        self.assertEqual(1, events.count('dial'))

    def test_changed_number_cannot_reuse_request(self):
        _, _, events = self.fixture(conflict=True)
        self.assertEqual(1, events.count('dial'))


class ActiveWaitPolicyTests(unittest.TestCase):
    def test_monotonic_deadline_late_snapshot_cancel_and_budget(self):
        source=Path(__file__).with_name('VendorVoipProbe.java')
        jdk=source.resolve().parents[2]/'work/remote-sim-tools/jdk/bin'
        fixture=r"""
public class ActiveWaitChecks {
 static long clock;static int reads,sleeps;
 static String idle="{\"call_active_verified\":false}";
 static String active="{\"call_active_verified\":true}";
 static void require(boolean v){if(!v)throw new AssertionError();}
 public static void main(String[] args)throws Exception{
  clock=0;reads=sleeps=0;
  String result=VendorVoipProbe.awaitActive(200,()->{reads++;clock+=10000000;return reads==3 ? active:idle;},()->clock,ms->{sleeps++;clock+=ms*1000000;});
  require(active.equals(result)&&reads==3&&sleeps==2);
  clock=0;reads=0;
  require(VendorVoipProbe.awaitActive(100,()->{reads++;clock+=150000000;return active;},()->clock,ms->{throw new AssertionError();})==null && reads==1);
  clock=0;reads=0;
  require(VendorVoipProbe.awaitActive(100,()->{reads++;return idle;},()->clock,ms->{clock+=ms*1000000;})==null && reads==2);
  clock=0;
  try{VendorVoipProbe.awaitActive(100,()->idle,()->clock,ms->{throw new InterruptedException();});throw new AssertionError();}catch(InterruptedException expected){}
  for(long budget:new long[]{-1,0,65001})try{VendorVoipProbe.awaitActive(budget,()->active,()->0L,ms->{});throw new AssertionError();}catch(IllegalArgumentException expected){}
  clock=10;
  try{VendorVoipProbe.awaitActive(100,()->{clock=0;return active;},()->clock,ms->{});throw new AssertionError();}catch(IllegalStateException expected){}
  clock=0;reads=0;
  require(active.equals(VendorVoipProbe.awaitActive(100,()->{if(++reads==1)throw new IllegalStateException("unknown_call_state");return active;},()->clock,ms->{clock+=ms*1000000;}))&&reads==2);
  clock=0;reads=0;
  require(VendorVoipProbe.awaitActive(100,()->{reads++;throw new IllegalStateException("unknown_call_state");},()->clock,ms->{clock+=ms*1000000;})==null&&reads==2);
  clock=0;
  try{VendorVoipProbe.awaitActive(100,()->{throw new IllegalStateException("dump_failed");},()->clock,ms->{throw new AssertionError();});throw new AssertionError();}catch(IllegalStateException expected){require("dump_failed".equals(expected.getMessage()));}
  String verified=VendorVoipProbe.completedWaitSnapshot(active,1000);
  require(verified.endsWith("\"active_wait_completed\":true,\"verified_elapsed_ms\":1000}"));
  try{VendorVoipProbe.completedWaitSnapshot(idle,1000);throw new AssertionError();}catch(IllegalArgumentException expected){}
  Thread.currentThread().interrupt();
  try{VendorVoipProbe.awaitActive(100,()->{throw new AssertionError();},()->0L,ms->{});throw new AssertionError();}catch(InterruptedException expected){}finally{Thread.interrupted();}
  System.out.println("active_wait_policy=passed");
 }
}
"""
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);test=root/'ActiveWaitChecks.java';test.write_text(fixture)
            result=subprocess.run([str(jdk/'javac'),'-d',folder,str(source),str(test)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(jdk/'java'),'-cp',folder,'ActiveWaitChecks'],capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,0,result.stderr);self.assertIn('active_wait_policy=passed',result.stdout)


if __name__ == '__main__':
    unittest.main()
