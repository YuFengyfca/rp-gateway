"""Policy invariants and failure recovery with fake tools; no Android I/O."""
import hashlib
import ast
import json
import datetime
import traceback
import shlex
import importlib.util
import os
from pathlib import Path
import signal
import struct
import sys
import subprocess
import tempfile
import unittest
import types
import xml.etree.ElementTree as ET
from prepare_voip_hal import prepare, OFFSET, BEFORE, AFTER, PATCHES, STANDBY_OFFSET

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).parent


class TrialRegistrationTests(unittest.TestCase):
    def test_recovery_requires_trusted_idle_samples_and_remaining_lease(self):
        # Execute only the observer function; never import the trial's live I/O.
        tree = ast.parse((HERE / 'run_native_voip_trial.py').read_text())
        function = ast.Module(body=[node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == 'waitForRegistrationAfterService'],
            type_ignores=[])
        for case in ('immediate', 'recover', 'never', 'unknown', 'sim-missing',
                     'busy', 'lease-expiring', 'reset-consecutive', 'slow-read'):
            with self.subTest(case=case):
                clock, observations = [0], []
                sequence = iter([False, True, True, True] if case == 'recover' else
                    [True, False, True, True, True] if case == 'reset-consecutive' else [])
                def registration():
                    ready = next(sequence, case not in ('never', 'unknown', 'sim-missing'))
                    if case == 'slow-read':
                        clock[0] += 101
                    return dict(ready=ready, singleSimVerified=case != 'sim-missing',
                        voiceState='unknown' if case == 'unknown' else
                            '0(IN_SERVICE)' if ready else '1(OUT_OF_SERVICE)')
                namespace = dict(time=types.SimpleNamespace(monotonic=lambda: clock[0],
                    sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)),
                    trialStartedAt=-301 if case == 'lease-expiring' else 0,
                    state=lambda: dict(current_call_state='ACTIVE' if case == 'busy' else 'IDLE'),
                    voiceRegistration=registration,
                    record=lambda phase, **data: observations.append(data))
                exec(compile(function, '<registration-observer>', 'exec'), namespace)
                expected = {'immediate': 3, 'recover': 4, 'reset-consecutive': 5}
                if case in expected:
                    namespace['waitForRegistrationAfterService']()
                    self.assertEqual(len(observations), expected[case])
                else:
                    with self.assertRaises(AssertionError):
                        namespace['waitForRegistrationAfterService']()
                if case == 'never':
                    self.assertLessEqual(clock[0], 210)
                    self.assertFalse(any(item['consecutiveReady'] for item in observations))


class IncomingPreparationTests(unittest.TestCase):
    def test_audio_comparison_has_no_preparatory_call_and_preserves_identity_gates(self):
        tree = ast.parse((HERE / 'run_native_voip_trial.py').read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
            and node.name == 'prepareIncomingRoute')
        hal = 'd3ed748fc754493d5d7b6736fa0ed6e749196a4cd66d78f7a00127553c02250b'
        policy = '4463ef5c637a21d0c34fa45c471d22ece751d4a7c9846e52ec8c034e000cbd9f'
        for case in ('original', 'service-first', 'direct', 'registration-failed',
                     'phone-busy', 'server-busy', 'wrong-hal', 'wrong-policy'):
            with self.subTest(case=case):
                events = []
                def sample(phase):
                    events.append('registration')
                    if case == 'registration-failed':
                        raise AssertionError('Registration unavailable')
                def server_idle():
                    events.append('server-idle')
                    if case == 'server-busy':
                        raise AssertionError('Server busy')
                namespace = dict(originalIncomingTrial=case == 'original',
                    incomingWithoutServiceCheck=case not in ('original', 'service-first'),
                    verifyOriginalConfiguration=lambda: events.append('original-identity'),
                    stableVoiceRegistration=sample,
                    state=lambda: dict(current_call_state='ACTIVE' if case == 'phone-busy' else 'IDLE'),
                    serverIdle=server_idle,
                    root=lambda command: ('wrong' if case == 'wrong-hal' else hal) + ' hal\n' +
                        ('wrong' if case == 'wrong-policy' else policy) + ' policy',
                    os=types.SimpleNamespace(environ={'ORIGINAL_SIM_AUTHORIZED_HAL_SHA': hal}),
                    record=lambda phase, **data: events.append(phase),
                    passiveServicePreflight=lambda: events.append('10010'),
                    waitForRegistrationAfterService=lambda: events.append('post-service-wait'))
                exec(compile(ast.Module(body=[function], type_ignores=[]), '<incoming-preparation>', 'exec'), namespace)
                if case in ('original', 'service-first', 'direct'):
                    namespace['prepareIncomingRoute']()
                else:
                    with self.assertRaises(AssertionError):
                        namespace['prepareIncomingRoute']()
                if case == 'service-first':
                    self.assertEqual(events, ['10010', 'post-service-wait'])
                else:
                    self.assertNotIn('10010', events)
                    self.assertNotIn('post-service-wait', events)
                self.assertEqual('incoming-service-preflight-skipped' in events, case == 'direct')


class OriginalIncomingTests(unittest.TestCase):
    def test_original_baseline_never_loads_candidates_and_rejects_wrong_identity(self):
        tree = ast.parse((HERE / 'run_native_voip_trial.py').read_text())
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
            and node.name in ('verifyOriginalConfiguration', 'prepareIncomingRoute')]
        trial = next(node for node in tree.body if isinstance(node, ast.Try))
        constants = [node for node in tree.body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id in
                ('originalHal', 'originalPolicy', 'normalSha') for target in node.targets)]
        for case in ('success', 'wrong-hal', 'wrong-policy', 'trial-app', 'wrong-apk', 'lease',
                     'phone-busy', 'server-busy', 'client-failed', 'identity-changed-during-call'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                commands, events = [], []
                namespace = dict(Path=Path, base=Path(folder), private=Path(folder),
                    originalIncomingTrial=True, incomingTrial=True, incomingWithoutServiceCheck=False,
                    mediaMode='--authorized-original-incoming', node='/unused/node',
                    attempt='00000000-0000-4000-8000-000000000000',
                    armed=False, trialAttempted=False, appAttempted=False,
                    preflightArmed=False, runner=None, success=False, restored=False,
                    datetime=datetime, json=json, shlex=shlex, traceback=traceback,
                    os=types.SimpleNamespace(environ={}),
                    socket=types.SimpleNamespace(create_connection=lambda *a, **k:
                        __import__('contextlib').nullcontext()),
                    record=lambda phase, **data: events.append((phase, data)),
                    state=lambda: dict(current_call_state='DIALING' if case == 'phone-busy' else 'IDLE'),
                    stableVoiceRegistration=lambda phase: events.append((phase, {})),
                    install=lambda *a: self.fail('Baseline must not install any APK'),
                    passiveServicePreflight=lambda: self.fail('Baseline must not dial 10010'),
                    waitForRegistrationAfterService=lambda: self.fail('No service preflight was run'),
                    adb=['unused-adb'])
                exec(compile(ast.Module(body=constants, type_ignores=[]), '<constants>', 'exec'), namespace)
                def root(command):
                    commands.append(command)
                    if command.startswith('sha256sum /vendor/lib/hw/'):
                        final_changed = case == 'identity-changed-during-call' and sum(
                            isinstance(item, str) and item.startswith('sha256sum /vendor/lib/hw/') for item in commands) >= 3
                        return ('wrong' if case == 'wrong-hal' or final_changed else namespace['originalHal']) + ' hal\n' + (
                            'wrong' if case == 'wrong-policy' else namespace['originalPolicy']) + ' policy'
                    if '--profile-installed' in command:
                        return json.dumps(dict(trial=case == 'trial-app', playback_usage=2 if case == 'trial-app' else -1))
                    if command == 'sha256sum /ordinary/base.apk':
                        return ('wrong' if case == 'wrong-apk' else namespace['normalSha']) + ' apk'
                    if command.startswith('for p in /data/local/tmp/'):
                        return 'present\nabsent' if case == 'lease' else 'absent\nabsent'
                    self.fail('Unexpected baseline device command: ' + command)
                def server_idle():
                    if case == 'server-busy':
                        raise AssertionError('Server busy')
                def ssh(command):
                    commands.append(command)
                    if 'read_gateway_status.py' in command:
                        return json.dumps(dict(state='IDLE', defaultDialer='true', captureGranted='true', preflightAgeMs=1))
                    return 'ok'
                class Runner:
                    pid = 1
                    returncode = 1 if case == 'client-failed' else 0
                    def wait(self, timeout):
                        assert timeout == 350
                    def poll(self):
                        return self.returncode
                def spawn(command, **kwargs):
                    self.assertEqual(command[-2], '--authorized-incoming')
                    commands.append(command)
                    return Runner()
                namespace.update(root=root, ssh=ssh, serverIdle=server_idle,
                    subprocess=types.SimpleNamespace(check_output=lambda *a, **k: 'package:/ordinary/base.apk',
                        run=lambda *a, **k: None, Popen=spawn, STDOUT=-2))
                module = ast.Module(body=functions + [trial], type_ignores=[])
                exec(compile(module, '<original-incoming-trial>', 'exec'), namespace)
                self.assertFalse(namespace['trialAttempted'])
                self.assertFalse(namespace['appAttempted'])
                self.assertEqual(namespace['success'], case == 'success')
                arms = [command for command in commands if isinstance(command, str) and 'arm_call_test.py arm ' in command]
                self.assertEqual(len(arms), 1 if case in ('success', 'client-failed', 'identity-changed-during-call') else 0)
                self.assertTrue(all('--direction incoming' in command and '--service-check' not in command for command in arms))
                self.assertFalse(any(isinstance(command, str) and ('--enable' in command or '--restore' in command) for command in commands))
                if case in ('success', 'client-failed', 'identity-changed-during-call'):
                    self.assertTrue(any(isinstance(command, str) and 'arm_call_test.py close ' in command for command in commands))


class PolicyTests(unittest.TestCase):
    def test_native_candidate_changes_only_the_two_whitelisted_instructions(self):
        original=(ROOT / 'work/phone-gateway/audio.primary.ud710.so').read_bytes()
        trial=prepare(original)
        self.assertEqual(trial,(HERE/'voip_audio_hal.so').read_bytes())
        self.assertEqual(original[OFFSET:OFFSET+4],BEFORE)
        self.assertEqual(trial[OFFSET:OFFSET+4],AFTER)
        self.assertEqual(len(original),len(trial))
        self.assertEqual([i for i,(a,b) in enumerate(zip(original,trial)) if a!=b],
                         [STANDBY_OFFSET+1, OFFSET+2])
        for offset, before, after in PATCHES:
            self.assertEqual(original[offset:offset+len(before)],before)
            self.assertEqual(trial[offset:offset+len(after)],after)
        with self.assertRaises(ValueError):prepare(trial)
        with self.assertRaises(ValueError):prepare(original[:-1])

    def test_type4_is_excluded_from_both_reclassification_paths_and_other_types_unchanged(self):
        # These are the actual MOVW immediates verified by disassembly, not a
        # claim that stock source code matches the vendor HAL.
        for kind in range(32):
            original=kind<=9 and bool((1<<kind)&0x211)
            candidate=kind<=9 and bool((1<<kind)&0x201)
            self.assertEqual(candidate,False if kind==4 else original)
        self.assertEqual([kind for kind in range(10) if (1<<kind)&0x201],[0,9])
    def test_only_the_dedicated_output_and_two_routes_change(self):
        base = ROOT / 'work/phone-gateway/primary_audio_policy_configuration.xml'
        self.assertEqual(hashlib.sha256(base.read_bytes()).hexdigest(),
                         '8fa097e8ec43459b6c40dbfcf822f2af4a7aadf49a26cbeac704c95d14415b58')
        original = ET.parse(base).getroot()
        trial = ET.parse(HERE / 'voip_audio_policy.xml').getroot()
        ports = trial.find('mixPorts')
        additions = [p for p in ports if p.get('name') == 'original_sim_voip_rx']
        self.assertEqual(len(additions), 1)
        port = additions[0]
        self.assertEqual(port.get('flags'), 'AUDIO_OUTPUT_FLAG_DIRECT|AUDIO_OUTPUT_FLAG_VOIP_RX')
        profile = port.find('profile')
        self.assertEqual(profile.get('format'), 'AUDIO_FORMAT_PCM_16_BIT')
        self.assertEqual(profile.get('samplingRates'), '8000,16000')
        self.assertEqual(profile.get('channelMasks'), 'AUDIO_CHANNEL_OUT_MONO')
        ports.remove(port)
        changed = []
        for route in trial.find('routes'):
            sources = route.get('sources').split(',')
            if 'original_sim_voip_rx' in sources:
                changed.append(route.get('sink'))
                sources.remove('original_sim_voip_rx')
                route.set('sources', ','.join(sources))
        self.assertEqual(sorted(changed), ['Earpiece', 'Speaker'])
        for node in list(original.iter()) + list(trial.iter()):
            node.text = None
            node.tail = None
        self.assertEqual(ET.tostring(trial), ET.tostring(original))


@unittest.skipUnless(importlib.util.find_spec('unicorn'), 'Optional host ARM emulator: pip install unicorn==2.1.4')
class HalMachineCodeTests(unittest.TestCase):
    def test_standby_retains_type4_without_changing_cleanup_or_other_types(self):
        # Run the actual whole Thumb function, not a Python rewrite of its
        # branches. External helpers are stubbed: this does not emulate Android,
        # ALSA or the DSP, and cannot prove that the candidate works on a phone.
        from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_HOOK_CODE
        from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2,
            UC_ARM_REG_R3, UC_ARM_REG_SP, UC_ARM_REG_LR, UC_ARM_REG_PC)
        original = (ROOT/'work/phone-gateway/audio.primary.ud710.so').read_bytes()
        write_only = original[:OFFSET]+AFTER+original[OFFSET+len(BEFORE):]
        candidate = prepare(original)

        def run(blob, kind, standby, pcm_present, log_level):
            emulator = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
            emulator.mem_map(0, 0x60000)
            emulator.mem_write(0, blob)
            emulator.mem_map(0x100000, 0x20000)
            emulator.mem_map(0x200000, 0x10000)
            emulator.mem_map(0x80000, 0x1000)
            def put(address, value):
                emulator.mem_write(address, struct.pack('<I', value))
            # One GOT relocation used by this function: the log-level pointer.
            got = 0x374ec+struct.unpack_from('<i',blob,0x375d0)[0]
            put(got,0x110000); put(0x110000,log_level)
            put(0x1000a4,0x104000)  # device control
            put(0x10213c,kind)
            put(0x1020cc,0x106000 if pcm_present else 0)
            emulator.mem_write(0x1020f0,bytes([standby]))
            emulator.reg_write(UC_ARM_REG_SP,0x208000)
            emulator.reg_write(UC_ARM_REG_R0,0x100000)
            emulator.reg_write(UC_ARM_REG_R1,0x102000)
            emulator.reg_write(UC_ARM_REG_LR,0x80001)
            helpers = {0x56e60:'stream_type_to_usecase',0x57d10:'set_mdg_mute',
                0x57cc0:'pcm_close',0x3b308:'out_deinit_resampler',
                0x57cd0:'set_usecase',0x57a20:'set_audioparam',0x56de0:'log'}
            events = []
            def on_instruction(machine, address, size, user):
                if address in helpers:
                    args = [machine.reg_read(reg) for reg in
                            (UC_ARM_REG_R0,UC_ARM_REG_R1,UC_ARM_REG_R2,UC_ARM_REG_R3)]
                    events.append((helpers[address],args))
                    machine.reg_write(UC_ARM_REG_R0,kind+0x100 if address==0x56e60 else 0)
                    machine.reg_write(UC_ARM_REG_PC,machine.reg_read(UC_ARM_REG_LR))
            emulator.hook_add(UC_HOOK_CODE,on_instruction)
            emulator.emu_start(0x374dd,0x80000,count=500)
            self.assertEqual(emulator.reg_read(UC_ARM_REG_PC),0x80000)
            return {'type':struct.unpack('<I',emulator.mem_read(0x10213c,4))[0],
                'standby':emulator.mem_read(0x1020f0,1)[0],
                'pcm':struct.unpack('<I',emulator.mem_read(0x1020cc,4))[0],
                'return':emulator.reg_read(UC_ARM_REG_R0),'helpers':events}

        for kind in range(21):
            for standby in (0,1):
                for pcm_present in (False,True):
                    for log_level in (0,3):
                        with self.subTest(kind=kind,standby=standby,pcm=pcm_present,log=log_level):
                            before=run(write_only,kind,standby,pcm_present,log_level)
                            after=run(candidate,kind,standby,pcm_present,log_level)
                            self.assertEqual(before.pop('type'),0 if kind==4 and not standby else kind)
                            self.assertEqual(after.pop('type'),kind)
                            self.assertEqual(before,after)
                            if not standby:
                                names=[name for name,args in after['helpers'] if name!='log']
                                self.assertEqual(names,['stream_type_to_usecase','set_mdg_mute']+
                                    (['pcm_close'] if pcm_present else [])+
                                    ['out_deinit_resampler','set_usecase','set_audioparam'])


class RecoveryFixture(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix='voip-policy-fixture-')
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        bins = self.root / 'bin'; bins.mkdir()
        code = '#!' + sys.executable + '\n' + '''
import hashlib,os,sys,time
from pathlib import Path
r=Path(os.environ['POLICY_FIXTURE_ROOT']); tool=Path(sys.argv[0]).name; args=sys.argv[1:]
fault=os.environ.get('POLICY_FIXTURE_FAULT','')
def event(text):
 with (r/'events').open('a') as f:f.write(text+'\\n')
if tool=='id':print('0')
elif tool=='getprop':
 p=r/('state-'+args[0].replace('init.svc.',''))
 print('TYH211U' if args[0]=='ro.product.model' else '29' if args[0]=='ro.build.version.sdk' else p.read_text() if p.exists() else 'running')
elif tool=='grep':os.execv('/usr/bin/grep',['grep']+args)
elif tool=='service':
 trial=(r/'target').read_bytes()!=(r/'original').read_bytes()
 count=r/'binder-checks';n=int(count.read_text())+1 if count.exists() else 1;count.write_text(str(n))
 print('Service media.audio_policy: '+('not found' if trial and (fault=='binder' or (fault=='binder-delayed' and n==1)) else 'found'))
elif tool=='dumpsys':
 if (r/'target').read_bytes()==(r/'original').read_bytes():print('- name: primary output\\n- name: voice_tx')
 elif fault=='load':print('- name: fallback output')
 else:print('- name: original_sim_voip_rx\\nformat: AUDIO_FORMAT_PCM_16_BIT\\nsampling rates:8000, 16000\\nchannel masks:0x0001\\nflags: AUDIO_OUTPUT_FLAG_DIRECT|AUDIO_OUTPUT_FLAG_VOIP_RX')
elif tool=='sha256sum':print(hashlib.sha256(Path(args[0]).read_bytes()).hexdigest()+'  '+args[0])
elif tool=='app_process':print('{"current_call_state":"ACTIVE","aggregate_call_state":2,}' if fault=='busy' else '{"current_call_state":"IDLE","aggregate_call_state":0,}')
elif tool=='timeout':os.execvp(args[1],args[1:])
elif tool=='readlink':print('mnt:[1]')
elif tool=='stat':
 s=Path(args[-1]).stat();print('0' if args[1]=='%u' else str(s.st_ino) if args[1]=='%i' else str(s.st_dev)+':'+str(s.st_ino))
elif tool=='ls':print(('u:object_r:vendor_file:s0 ' if args[-1].endswith('hal-target') else 'u:object_r:vendor_configs_file:s0 ')+args[-1])
elif tool=='chcon':sys.exit(2 if fault=='label' else 0)
elif tool=='nohup':os.execl('/bin/sleep','sleep','30')
elif tool=='sleep':time.sleep(.003)
elif tool=='mount':
 if fault=='mount' or (fault=='mount-hal' and args[-1].endswith('hal-target')):sys.exit(3)
 source,target=map(Path,args[-2:]);target.unlink();os.link(source,target);event('mount-hal' if target.name=='hal-target' else 'mount')
elif tool=='umount':
 target=Path(args[0])
 if target.name=='hal-target' and (r/'state-vendor.audio-hal-2-0').read_text()!='stopped':sys.exit(3)
 target.unlink();target.write_bytes((r/('hal-original' if target.name=='hal-target' else 'original')).read_bytes());event('unmount-hal' if target.name=='hal-target' else 'unmount')
elif tool=='pidof':print((r/'audio-pid').read_text())
elif tool=='setprop':
 state=r/('state-'+args[-1])
 if args[0]=='ctl.stop':state.write_text('stopped');event('stop');sys.exit(0)
 event('restart')
 if fault!='restart' and not (fault=='native-restart' and args[-1]=='vendor.audio-hal-2-0'):
  state.write_text('running')
  pid=str(int((r/'audio-pid').read_text())+1);(r/'audio-pid').write_text(pid)
  if (r/'hal-target').exists():
   folder=r/'proc'/pid;folder.mkdir(parents=True,exist_ok=True)
   inode=(r/'hal-target').stat().st_ino
   (folder/'maps').write_text('' if fault=='native-load' else '0000-1000 r-xp 0000 01:01 '+str(inode)+' '+str(r/'hal-target')+'\\n')
else:sys.exit(2)
'''
        for name in ('id','getprop','dumpsys','sha256sum','app_process','timeout','readlink','stat',
                     'ls','chcon','nohup','sleep','mount','umount','pidof','setprop','service','grep'):
            tool = bins / name; tool.write_text(code); tool.chmod(0o700)
        self.target = self.root / 'target'
        original = (ROOT / 'work/phone-gateway/primary_audio_policy_configuration.xml').read_bytes()
        self.target.write_bytes(original); (self.root / 'original').write_bytes(original)
        (self.root / 'phone-voip-policy.xml').write_bytes((HERE / 'voip_audio_policy.xml').read_bytes())
        (self.root / 'phone-vendor-voip-probe.jar').write_bytes((HERE.parent / 'vendor-voip-probe.jar').read_bytes())
        (self.root / 'audio-pid').write_text('100')
        source = (HERE / 'trial_voip_policy.sh').read_text()
        source = source.replace('/vendor/etc/primary_audio_policy_configuration.xml', str(self.target))
        source = source.replace('/data/local/tmp/', str(self.root) + '/')
        source = source.replace('/system/bin/', str(bins) + '/')
        # Simulate timeout outcomes with two polling iterations. Keep the real
        # Android script's 15-second bounds; host Python stub startup is slower.
        source = source.replace('for n in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do', 'for n in 1 2; do')
        self.script = self.root / 'trial.sh'; self.script.write_text(source)
        self.env = dict(os.environ, PATH=str(bins)+os.pathsep+os.environ.get('PATH',''),
                        POLICY_FIXTURE_ROOT=str(self.root))
        self.lease = self.root / 'original-sim-voip-policy-trial'

    def run_script(self, mode, fault=''):
        env = dict(self.env, POLICY_FIXTURE_FAULT=fault)
        process = subprocess.Popen(['/bin/sh', str(self.script), mode], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, start_new_session=True)
        def cleanup():
            # These processes operate only on isolated fixture files. Kill the
            # whole mock group so shell EXIT traps cannot spawn more mock tools.
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
        self.addCleanup(cleanup)
        try:
            out, err = process.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            cleanup()
            process.communicate(timeout=5)
            raise
        return process.returncode, out, err

    def events(self):
        p = self.root / 'events'
        return p.read_text().splitlines() if p.exists() else []

    def original_restored(self):
        self.assertEqual(self.target.read_bytes(), (self.root / 'original').read_bytes())


class RecoveryTests(RecoveryFixture):
    def test_busy_refuses_before_any_mutation(self):
        self.assertNotEqual(self.run_script('--enable-trial','busy')[0],0)
        self.assertEqual(self.events(),[]); self.original_restored()

    def test_unknown_original_policy_is_not_overwritten(self):
        self.target.write_text('foreign-policy')
        self.assertNotEqual(self.run_script('--enable-trial')[0],0)
        self.assertEqual(self.target.read_text(),'foreign-policy'); self.assertEqual(self.events(),[])

    def test_normal_trial_then_restore_and_idempotent_restore(self):
        self.assertEqual(self.run_script('--enable-trial')[0],0)
        self.assertEqual(self.target.read_bytes(),(HERE / 'voip_audio_policy.xml').read_bytes())
        self.assertEqual(self.run_script('--restore')[0],0)
        self.original_restored(); self.assertFalse(self.lease.exists())
        self.assertEqual(self.events(),['mount','restart','unmount','restart'])
        self.assertEqual(self.run_script('--restore')[0],0)
        self.assertEqual(len(self.events()),4)

    def test_pre_mount_label_failure_cleans_partial_lease(self):
        self.assertNotEqual(self.run_script('--enable-trial','label')[0],0)
        self.original_restored(); self.assertFalse(self.lease.exists()); self.assertEqual(self.events(),[])

    def test_mount_failure_restores_without_restarting_audio(self):
        self.assertNotEqual(self.run_script('--enable-trial','mount')[0],0)
        self.original_restored(); self.assertFalse(self.lease.exists()); self.assertEqual(self.events(),[])

    def test_restart_failure_retains_recovery_marker_until_retry(self):
        code,out,_=self.run_script('--enable-trial','restart')
        self.assertNotEqual(code,0); self.assertIn('policy_restore_unconfirmed',out)
        self.original_restored(); self.assertTrue((self.lease/'restart-needed').exists())
        self.assertEqual(self.run_script('--restore')[0],0)
        self.assertFalse(self.lease.exists())

    def test_foreign_replacement_after_trial_is_not_unmounted(self):
        self.assertEqual(self.run_script('--enable-trial')[0],0)
        self.target.unlink(); self.target.write_text('foreign-policy')
        self.assertNotEqual(self.run_script('--restore')[0],0)
        self.assertEqual(self.target.read_text(),'foreign-policy')
        self.assertEqual(self.events(),['mount','restart'])

    def test_running_service_with_unloaded_profile_rolls_back(self):
        self.assertNotEqual(self.run_script('--enable-trial','load')[0],0)
        self.original_restored(); self.assertFalse(self.lease.exists())
        self.assertEqual(self.events(),['mount','restart','unmount','restart'])

    def test_running_process_without_policy_binder_rolls_back(self):
        self.assertNotEqual(self.run_script('--enable-trial','binder')[0],0)
        self.original_restored();self.assertFalse(self.lease.exists())

    def test_policy_binder_can_become_ready_after_process(self):
        self.assertEqual(self.run_script('--enable-trial','binder-delayed')[0],0)
        self.assertGreaterEqual(int((self.root/'binder-checks').read_text()),2)
        self.assertEqual(self.run_script('--restore')[0],0)
        self.original_restored()


class NativeRecoveryTests(RecoveryFixture):
    def setUp(self):
        super().setUp()
        self.hal=self.root/'hal-target'
        original=(ROOT/'work/phone-gateway/audio.primary.ud710.so').read_bytes()
        self.hal.write_bytes(original);(self.root/'hal-original').write_bytes(original)
        (self.root/'phone-voip-hal.so').write_bytes((HERE/'voip_audio_hal.so').read_bytes())
        folder=self.root/'proc/100';folder.mkdir(parents=True)
        (folder/'maps').write_text('0000-1000 r-xp 0000 01:01 '+str(self.hal.stat().st_ino)+' '+str(self.hal)+'\n')
        source=self.script.read_text().replace('/vendor/lib/hw/audio.primary.ud710.so',str(self.hal))
        source=source.replace('/proc/',str(self.root)+'/proc/')
        self.script.write_text(source)

    def test_native_enable_restore_and_loaded_inode_check(self):
        self.assertEqual(self.run_script('--check-native-only')[0],0)
        self.assertEqual(self.events(),[])
        self.assertEqual(self.run_script('--enable-native-trial')[0],0)
        self.assertEqual(self.hal.read_bytes(),(HERE/'voip_audio_hal.so').read_bytes())
        self.assertEqual(self.run_script('--restore')[0],0)
        self.assertEqual(self.hal.read_bytes(),(self.root/'hal-original').read_bytes())
        self.original_restored();self.assertFalse(self.lease.exists())
        self.assertEqual(self.events(),['mount','mount-hal','restart','restart','stop','stop','unmount-hal','unmount','restart','restart'])

    def test_native_unknown_original_refuses_all_mounts(self):
        self.hal.write_text('foreign-hal')
        self.assertNotEqual(self.run_script('--enable-native-trial')[0],0)
        self.assertEqual(self.events(),[]);self.original_restored()
        self.assertEqual(self.hal.read_text(),'foreign-hal')

    def test_native_runtime_map_failure_restores_both_and_retains_reload_marker(self):
        code,out,_=self.run_script('--enable-native-trial','native-load')
        self.assertNotEqual(code,0);self.assertIn('restore_unconfirmed',out)
        self.original_restored()
        self.assertEqual(self.hal.read_bytes(),(self.root/'hal-original').read_bytes())
        self.assertTrue((self.lease/'restart-needed').exists())
        self.assertEqual(self.run_script('--restore')[0],0)

    def test_native_restart_failure_retains_marker_until_recovery(self):
        self.assertNotEqual(self.run_script('--enable-native-trial','native-restart')[0],0)
        self.original_restored()
        self.assertEqual(self.hal.read_bytes(),(self.root/'hal-original').read_bytes())
        self.assertTrue((self.lease/'restart-needed').exists())
        self.assertEqual(self.run_script('--restore')[0],0)

    def test_native_foreign_replacement_does_not_unmount_either_member(self):
        self.assertEqual(self.run_script('--enable-native-trial')[0],0)
        before=self.events();self.hal.unlink();self.hal.write_text('foreign-hal')
        self.assertNotEqual(self.run_script('--restore')[0],0)
        self.assertEqual(self.events(),before);self.assertEqual(self.hal.read_text(),'foreign-hal')

    def test_native_preparation_failure_cleans_lease_without_any_mount(self):
        self.assertNotEqual(self.run_script('--enable-native-trial','label')[0],0)
        self.assertEqual(self.events(),[]);self.original_restored()
        self.assertEqual(self.hal.read_bytes(),(self.root/'hal-original').read_bytes())
        self.assertFalse(self.lease.exists())

    def test_native_mount_failure_restores_already_mounted_policy(self):
        self.assertNotEqual(self.run_script('--enable-native-trial','mount-hal')[0],0)
        self.original_restored()
        self.assertEqual(self.hal.read_bytes(),(self.root/'hal-original').read_bytes())
        self.assertFalse(self.lease.exists())


if __name__ == '__main__': unittest.main()
