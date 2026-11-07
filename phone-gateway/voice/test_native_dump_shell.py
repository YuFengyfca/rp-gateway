"""Actual native-dump shell with fake controls/process metadata. No phone IO."""
from pathlib import Path
import json
import os
import shlex
import subprocess
import tempfile
import time
import unittest

HERE=Path(__file__).resolve().parent
ATTEMPT='a1b2c3d41111422283330123456789ab'
BINARY_SHA='a55e43d40636112bf935b3748ce3bb183a6c7e10cf9ceece7f47dab3a69cd0cb'
APP_SHA='023607dcb02cb8a777c6479140710ed43116fd7274ada579dcfd82705645b5b4'
PROBE_SHA='9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42'


class Fixture:
    def __init__(self, directory):
        self.root=Path(directory);self.stage=self.root/'data/local/tmp/original-sim-native-dump'/ATTEMPT
        self.stage.mkdir(parents=True);self.actions=self.root/'actions';q=shlex.quote
        self.put('data/app/base.apk',APP_SHA);self.put('data/local/tmp/phone-vendor-voip-probe.jar',PROBE_SHA)
        self.put('proc/uptime','100.0 200.0');self.put('proc/asound/card0/pcm0c/sub0/status','closed')
        self.put('proc/asound/card0/pcm16c/sub0/status','closed');(self.stage/'owner').write_text(ATTEMPT)
        (self.stage/'permit').write_text('attempt='+ATTEMPT+'\ntap=DAC1\n')
        for key,value in [('analog0','1'),('analog1','1'),('analog2','0'),('analog3','0'),('speaker','1'),('mix','1'),('dump','0'),('pos','DUMP_POS_DAC0_E'),('adc','ADC_IN_IIS0_ADC'),('record','AUDRCD_IN_ADC0'),('source','ADC_SOURCE_IIS'),('ap01','AP01_TO_DSP_DISABLE'),('mic0','1'),('mic1','0'),('mic2','0'),('mic3','1'),('loop1','DAC1_MIXER_OUT'),('loopselect','DAC0_DAC1_SEL_DAC1'),('adc1','ADC_IN_IIS0_ADC'),('adc2','ADC_IN_IIS0_ADC'),('adc3','ADC_IN_DAC0')]:self.put(key,value)
        self.helper=self.stage/'native_dump_capture';self.helper.write_text('#!/bin/sh\nif [ "${HELPER_FAIL:-0}" = 1 ]; then echo \'{"phase":"native-dump-finished","result":-5}\'; exit 3; fi\nprintf \'{"phase":"native-dump-started"}\\n{"phase":"native-dump-finished","result":0}\\n\'\n');self.helper.chmod(0o700)
        helper_file=self.root/'helpers.sh'
        functions=f'''
id() {{ echo 0; }}
getprop() {{ case "$1" in ro.product.model) echo TYH211U;; *) echo 29;; esac; }}
stat() {{ echo 0:700; }}
pm() {{ echo package:{self.root}/data/app/base.apk; }}
sha256sum() {{ if [ "$1" = {q(str(self.helper))} ]; then printf '%s  %s\\n' "${{BAD_HELPER_SHA:-{BINARY_SHA}}}" "$1"; else printf '%s  %s\\n' "$(cat "$1")" "$1"; fi; }}
app_process() {{ if [ "${{CURRENT_IDLE:-0}}" = 1 ]; then echo '{{"current_call_state":"IDLE"}}'; else printf '{{"call_active_verified":%s}}\\n' "${{ACTIVE:-true}}"; fi; }}
timeout() {{ shift; "$@"; }}
dumpsys() {{ case "${{REGISTRY:-normal}}" in unknown) echo malformed;; ringing) echo 'mCallState=1';; partial) echo 'mCallState=0';; invalid) printf 'mCallState=0\\nmCallState=3\\n';; *) if [ "${{CURRENT_IDLE:-0}}" = 1 ]; then printf 'mCallState=0\\nmCallState=0\\n'; else printf 'mCallState=2\\nmCallState=0\\n'; fi;; esac; }}
sleep() {{ case "$1" in 10) /bin/sleep 1.2;; 0.1) /bin/sleep .01;; *) :;; esac; }}
nohup() ( [ "${{GUARD_FAIL:-0}}" = 0 ] || exit 1; "$@" )
kill() {{ printf 'kill=%s\\n' "$*" >> {q(str(self.actions))}; return 0; }}
tinymix() {{
 case "$1" in 'ADCL Mixer MainMICADCL Switch') key=analog0;; 'ADCR Mixer AuxMICADCR Switch') key=analog1;; 'ADCL Mixer HPMICADCL Switch') key=analog2;; 'ADCR Mixer HPMICADCR Switch') key=analog3;; VBC_MUX_AP01_DSP_RCD) key=ap01;; VBC_MUX_ADC0_SOURCE) key=source;; VBC_MUX_LOOP_DAC1) key=loop1;; VBC_MUX_LOOP_DAC0_DAC1) key=loopselect;; VBC_MUX_ADC1) key=adc1;; VBC_MUX_ADC2) key=adc2;; VBC_MUX_ADC3) key=adc3;; 'Mic Function') key=mic0;; 'Aux Mic Function') key=mic1;; 'HP Mic Function') key=mic2;; 'DMic Function') key=mic3;; 'Speaker Function') key=speaker;; 'SPKL Mixer DACLSPKL Switch') key=mix;; 'S_VBC_DUMP SWITCH') key=dump;; VBC_DUMP_POS) key=pos;; VBC_MUX_ADC0) key=adc;; VBC_MUX_AUDRCD01) key=record;; *) exit 2;; esac
 path={q(str(self.root))}/$key
 if [ "$#" = 2 ]; then
  printf '%s=%s\\n' "$key" "$2" >> {q(str(self.actions))}
  [ "${{FAIL_CONTROL:-none}}" != "$key" ] || return 1
  if [ "$key" = ap01 ]; then
    count=0;[ ! -f {q(str(self.root))}/ap01-write-count ] || count=$(cat {q(str(self.root))}/ap01-write-count)
    count=$((count+1));echo "$count" > {q(str(self.root))}/ap01-write-count
    [ "$count" != "${{FAIL_AP01_WRITE:-none}}" ] || return 1
    if [ "${{INJECT_OTHER_CAPTURE:-0}}" = 1 ] && [ "$count" = 1 ]; then
      mkdir -p {q(str(self.root))}/proc/asound/card0/pcm2c/sub0
      echo 'state: RUNNING' > {q(str(self.root))}/proc/asound/card0/pcm2c/sub0/status
    fi
  fi
  if [ "$key" = source ]; then
    count=0;[ ! -f {q(str(self.root))}/source-write-count ] || count=$(cat {q(str(self.root))}/source-write-count)
    count=$((count+1));echo "$count" > {q(str(self.root))}/source-write-count
    [ "$count" != "${{FAIL_SOURCE_WRITE:-none}}" ] || return 1
  fi
  printf '%s\\n' "$2" > "$path"; return 0
 fi
 v=$(cat "$path")
 case "$key" in speaker|mix|dump|mic*|analog*) if [ "$v" = 1 ]; then printf '%s: On\\n' "$1"; else printf '%s: Off\\n' "$1"; fi;; *) printf '%s: >%s Other\\n' "$1" "$v";; esac
}}
'''
        helper_file.write_text(functions)
        text=(HERE/'native_dump_capture.sh').read_text()
        for command in ['tinymix','app_process','nohup','timeout','dumpsys']:text=text.replace('/system/bin/'+command,command)
        text=text.replace('/system/bin/sh','/bin/sh')
        # Execute the host shell fixture through its trusted interpreter; macOS
        # first-exec checks for a new script are not Android helper startup.
        text=text.replace('"$helper" --authorized-six-seconds', '/bin/sh "$helper" --authorized-six-seconds')
        for prefix in ['/data/','/proc/']:text=text.replace(prefix,str(self.root)+prefix)
        self.script=self.root/'trial.sh';self.script.write_text('. '+q(str(helper_file))+'\n'+text)

    def put(self,name,value):
        path=self.root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(value+'\n')

    def run(self,mode='--recover-now',**changes):
        result=subprocess.run(['/bin/sh',str(self.script),mode,ATTEMPT],capture_output=True,text=True,
            timeout=7,env={**os.environ,**changes})
        if (self.stage/'guardian-started').exists():
            until=time.monotonic()+2
            while not (self.stage/'guardian-done').exists() and time.monotonic()<until:time.sleep(.02)
        actions=self.actions.read_text().splitlines() if self.actions.exists() else []
        return result,actions


class NativeDumpShellChecks(unittest.TestCase):
    def test_full_start_restore_protocol_with_no_real_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);r,a=f.run('--active-six-second-check')
            self.assertEqual(r.returncode,0,r.stderr);self.assertIn('"phase":"native-dump-routes-restored"',r.stdout)
            self.assertIn('dump=1',a);self.assertIn('pos=DUMP_POS_DAC1_E',a)
            self.assertEqual(a.count('adc=ADC_IN_DAC1'),2)
            self.assertNotIn('speaker=0',a)
            self.assertLess(a.index('mix=0'),len(a)-1-a[::-1].index('adc=ADC_IN_DAC1'))
            self.assertEqual([x for x in a if x.startswith('adc=')][-1],'adc=ADC_IN_IIS0_ADC')
            self.assertTrue((f.stage/'guardian-done').exists());self.assertEqual((f.root/'dump').read_text().strip(),'0')

    def test_busy_pcm_never_disconnects_its_backend(self):
        for pcm in [0,16]:
            with self.subTest(pcm=pcm),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);f.put(f'proc/asound/card0/pcm{pcm}c/sub0/status','state: RUNNING')
                r,a=f.run();self.assertNotEqual(r.returncode,0);self.assertNotIn('dump=0',a)
                self.assertIn('speaker=1',a);self.assertIn('mix=1',a)

    def test_partial_restore_attempts_remaining_controls(self):
        for control in ['speaker','mix','dump','pos','adc','record']:
            with self.subTest(control=control),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);r,a=f.run(FAIL_CONTROL=control)
                self.assertNotEqual(r.returncode,0)
                self.assertEqual(len([x for x in a if not x.startswith('kill=')]),6)
                self.assertNotIn('"phase":"native-dump-routes-restored"',r.stdout)

    def test_helper_start_failure_or_missing_guard_restores_admitted_state(self):
        for changes in [{'HELPER_FAIL':'1'},{'GUARD_FAIL':'1'}]:
            with self.subTest(changes=changes),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);r,a=f.run('--active-six-second-check',**changes)
                self.assertNotEqual(r.returncode,0);self.assertEqual((f.root/'dump').read_text().strip(),'0')
                self.assertIn('"phase":"native-dump-routes-restored"',r.stdout)

    def test_wrong_hash_inactive_call_or_busy_normal_capture_cannot_admit(self):
        for fault in ['hash','inactive','busy']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);env={}
                if fault=='hash':env['BAD_HELPER_SHA']='foreign'
                if fault=='inactive':env['ACTIVE']='false'
                if fault=='busy':f.put('proc/asound/card0/pcm0c/sub0/status','state: RUNNING')
                r,a=f.run('--active-six-second-check',**env)
                self.assertNotEqual(r.returncode,0);self.assertEqual(a,[])

    def test_recovery_signals_only_full_matching_command_not_reused_pid(self):
        for owned in [False,True]:
            with self.subTest(owned=owned),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);(f.stage/'helper.pid').write_text('999')
                command=str(f.helper)+' --authorized-six-seconds '+ATTEMPT+' ' if owned else 'another process '
                f.put('proc/999/cmdline',command)
                # Fake proc cmdline uses spaces; tr preserves them, strip newline as a real proc file has none.
                (f.root/'proc/999/cmdline').write_bytes(command.encode())
                r,a=f.run();self.assertEqual(r.returncode,0,r.stderr)
                self.assertEqual(any(x=='kill=-TERM 999' for x in a),owned)


class NativeDumpMicrophoneChecks(unittest.TestCase):
    def prepare(self,f,changed=False):
        (f.stage/'mic-permit').write_text(ATTEMPT+'\n')
        for index,value in enumerate([0,0,0,1]):(f.stage/f'mic-idle-{index}').write_text(str(value)+'\n')
        if changed:
            (f.stage/'mic-changed').touch()
            for index,value in enumerate([1,0,0,1]):
                (f.stage/f'mic-active-{index}').write_text(str(value)+'\n')
                f.put(f'mic{index}','0')

    def test_mic_mode_requires_separate_permit_before_any_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);r,a=f.run('--active-six-second-mic-check')
            self.assertNotEqual(r.returncode,0);self.assertEqual(a,[])

    def test_all_four_microphones_isolated_and_active_values_restored_without_speaker_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f);r,a=f.run('--active-six-second-mic-check')
            self.assertEqual(r.returncode,0,r.stderr)
            for index,value in enumerate([1,0,0,1]):
                self.assertIn(f'mic{index}=0',a)
                self.assertEqual((f.root/f'mic{index}').read_text().strip(),str(value))
            self.assertNotIn('mix=0',a);self.assertNotIn('speaker=0',a)
            self.assertIn('"enabled":[false,false,false,false]',r.stdout)
            self.assertIn('native-dump-microphones-restored',r.stdout)

    def test_idle_recovery_uses_idle_values_instead_of_in_call_mic_on(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f,True);r,a=f.run(CURRENT_IDLE='1')
            self.assertEqual(r.returncode,0,r.stderr)
            for index,value in enumerate([0,0,0,1]):self.assertEqual((f.root/f'mic{index}').read_text().strip(),str(value))

    def test_unknown_call_restores_active_values_but_refuses_success(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f,True);r,a=f.run(ACTIVE='false',REGISTRY='unknown')
            self.assertNotEqual(r.returncode,0);self.assertIn('mic0=1',a);self.assertIn('mic3=1',a)
            self.assertIn('native-dump-microphone-state-unknown',r.stdout)

    def test_partial_mic_recovery_still_attempts_every_other_mic_and_route(self):
        for index in range(4):
            with self.subTest(index=index),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f,True);r,a=f.run(FAIL_CONTROL=f'mic{index}')
                self.assertNotEqual(r.returncode,0)
                for other in range(4):self.assertTrue(any(x.startswith(f'mic{other}=') for x in a))
                self.assertIn('dump=0',a);self.assertIn('adc=ADC_IN_IIS0_ADC',a)

    def test_guard_restores_idle_microphones_without_host(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f,True);r,a=f.run('--guard',CURRENT_IDLE='1')
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertTrue((f.stage/'guardian-done').exists())
            self.assertEqual((f.root/'mic0').read_text().strip(),'0')
            self.assertEqual((f.root/'mic3').read_text().strip(),'1')

    def test_fast_offhook_only_selects_recovery_values_without_claiming_active(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f,True);r,a=f.run(ACTIVE='false')
            self.assertEqual(r.returncode,0,r.stderr);self.assertIn('mic0=1',a)

    def test_partial_invalid_or_ringing_registry_cannot_choose_fast_restore(self):
        for state in ['partial','invalid','ringing']:
            with self.subTest(state=state),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f,True);r,a=f.run(ACTIVE='false',REGISTRY=state)
                self.assertNotEqual(r.returncode,0)
                self.assertIn('native-dump-microphone-state-unknown',r.stdout)

    def test_v1_same_dac1_branch_preserves_original_selectors_and_speaker_path(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f);(f.stage/'dac1-v1-permit').write_text(ATTEMPT+'\n')
            r,a=f.run('--active-six-second-mic-v1-check')
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertIn('pos=DUMP_POS_V1',a);self.assertEqual(a.count('adc=ADC_IN_DAC_LOOP'),2)
            self.assertFalse(any(x.startswith('loop') for x in a))
            self.assertNotIn('speaker=0',a);self.assertNotIn('mix=0',a)
            self.assertEqual((f.root/'loop1').read_text().strip(),'DAC1_MIXER_OUT')

    def test_v1_refuses_missing_permit_foreign_selectors_or_other_consumers(self):
        for fault in ['permit','loop1','loopselect','adc1','adc2','adc3']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f)
                if fault!='permit':(f.stage/'dac1-v1-permit').write_text(ATTEMPT+'\n');f.put(fault,'foreign')
                r,a=f.run('--active-six-second-mic-v1-check')
                self.assertNotEqual(r.returncode,0);self.assertEqual(a,[])

    def test_vbcif_requires_separate_permit_and_original_source_before_any_write(self):
        for fault in ['permit','source']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f)
                if fault=='source':(f.stage/'vbcif-permit').write_text(ATTEMPT+'\n');f.put('source','unknown')
                r,a=f.run('--active-six-second-mic-vbcif-check')
                self.assertNotEqual(r.returncode,0);self.assertEqual(a,[])

    def test_vbcif_only_changes_owned_source_and_restores_original_after_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f);(f.stage/'vbcif-permit').write_text(ATTEMPT+'\n')
            r,a=f.run('--active-six-second-mic-vbcif-check')
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertEqual(a.count('source=ADC_SOURCE_VBCIF'),3)
            self.assertEqual((f.root/'source').read_text().strip(),'ADC_SOURCE_IIS')
            self.assertIn('"adc0Source":"ADC_SOURCE_VBCIF"',r.stdout)
            self.assertFalse(any(x.startswith('loop') for x in a))
            self.assertNotIn('speaker=0',a);self.assertNotIn('mix=0',a)

    def test_vbcif_partial_write_failure_still_attempts_all_original_routes(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f);(f.stage/'vbcif-permit').write_text(ATTEMPT+'\n')
            r,a=f.run('--active-six-second-mic-vbcif-check',FAIL_CONTROL='source')
            self.assertNotEqual(r.returncode,0)
            self.assertIn('source=ADC_SOURCE_IIS',a);self.assertIn('dump=0',a)
            self.assertIn('adc=ADC_IN_IIS0_ADC',a)

    def test_source_reassertion_failure_after_start_or_isolation_still_restores_source_and_mics(self):
        for failed_write in ['2','3']:
            with self.subTest(failed_write=failed_write),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f);(f.stage/'vbcif-permit').write_text(ATTEMPT+'\n')
                r,a=f.run('--active-six-second-mic-vbcif-check',FAIL_SOURCE_WRITE=failed_write)
                self.assertNotEqual(r.returncode,0)
                self.assertEqual((f.root/'source').read_text().strip(),'ADC_SOURCE_IIS')
                self.assertIn('dump=0',a);self.assertIn('adc=ADC_IN_IIS0_ADC',a)

    def test_guard_restores_source_independently_and_original_mode_does_not_write_it(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);(f.stage/'vbcif-permit').write_text(ATTEMPT+'\n');(f.stage/'source-changed').touch();f.put('source','ADC_SOURCE_VBCIF')
            r,a=f.run('--guard');self.assertEqual(r.returncode,0,r.stderr)
            self.assertEqual((f.root/'source').read_text().strip(),'ADC_SOURCE_IIS')
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f);r,a=f.run('--active-six-second-mic-check')
            self.assertEqual(r.returncode,0,r.stderr);self.assertFalse(any(x.startswith('source=') for x in a))

    def prepare_analog(self,f):
        self.prepare(f)
        for name in ['ap01-permit','vbcif-permit','analog-mic-permit']:(f.stage/name).write_text(ATTEMPT+'\n')
        for index,value in enumerate([1,1,0,0]):
            f.put(f'mic{index}',str(value));(f.stage/f'mic-idle-{index}').write_text('0\n')

    def test_analog_isolation_requires_new_marker_and_cannot_alias_function_mode(self):
        for fault in ['missing','nonce','function','wrong-mode']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare_analog(f)
                if fault=='missing':(f.stage/'analog-mic-permit').unlink()
                if fault=='nonce':(f.stage/'analog-mic-permit').write_text('0'*32+'\n')
                if fault=='function':f.put('mic3','1')
                r,a=f.run('--active-six-second-mic-vbcif-ap01-check' if fault=='wrong-mode' else '--active-six-second-analog-mic-vbcif-ap01-check')
                self.assertNotEqual(r.returncode,0);self.assertEqual(a,[])

    def test_analog_only_isolation_preserves_all_function_controls_and_labels_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare_analog(f)
            r,a=f.run('--active-six-second-analog-mic-vbcif-ap01-check')
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertFalse(any(x.startswith('mic') for x in a))
            for i,v in enumerate([1,1,0,0]):self.assertEqual((f.root/f'analog{i}').read_text().strip(),str(v))
            self.assertIn('"kind":"analog-mixer","functionEnabled":[true,true,false,false]',r.stdout)
            self.assertNotIn('speaker=0',a);self.assertEqual(a.count('ap01=AP01_TO_DSP_ENABLE'),1)

    def test_analog_partial_failure_and_idle_guard_restore_only_the_analog_family(self):
        for fault in [None,'analog0','analog1','analog2','analog3']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare_analog(f)
                (f.stage/'mic-changed').touch()
                for i,v in enumerate([1,1,0,0]):
                    (f.stage/f'mic-active-{i}').write_text(str(v)+'\n');f.put(f'analog{i}','0')
                r,a=f.run('--guard',CURRENT_IDLE='1',**({'FAIL_CONTROL':fault} if fault else {}))
                self.assertEqual(r.returncode==0,fault is None,r.stderr)
                self.assertFalse(any(x.startswith('mic') for x in a))
                for i in range(4):self.assertTrue(any(x.startswith(f'analog{i}=') for x in a))
                self.assertIn('dump=0',a)

    def test_ap01_requires_separate_permit_original_source_and_unused_other_capture(self):
        for fault in ['permit','route','source','consumer']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f)
                if fault!='permit':(f.stage/'ap01-permit').write_text(ATTEMPT+'\n')
                if fault=='route':f.put('ap01','AP01_TO_DSP_ENABLE')
                if fault=='source':f.put('source','ADC_SOURCE_VBCIF')
                if fault=='consumer':f.put('proc/asound/card0/pcm2c/sub0/status','state: RUNNING')
                r,a=f.run('--active-six-second-mic-ap01-check')
                self.assertNotEqual(r.returncode,0);self.assertEqual(a,[])

    def test_ap01_records_actual_capture_refusal_without_relaxing_admission(self):
        for state in ['closed','state: SETUP','state: RUNNING']:
            with self.subTest(state=state),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f);(f.stage/'ap01-permit').write_text(ATTEMPT+'\n')
                f.put('proc/asound/card0/pcm5c/sub0/status',state)
                r,a=f.run('--active-six-second-mic-ap01-check')
                self.assertEqual(r.returncode==0,state!='state: RUNNING',r.stderr)
                self.assertIn(state,(f.stage/'capture-admission.log').read_text())
                if state=='state: RUNNING':
                    self.assertEqual(a,[])
                    self.assertFalse((f.stage/'guardian-started').exists())
                    self.assertNotIn('all-admission-checks-passed',(f.stage/'admission.log').read_text())

    def test_ap01_running_voice_exception_requires_original_hal_pair_and_lifetime(self):
        for fault in [None,'exe','uid','cmdline','playback-owner','lifetime','other-capture']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f);(f.stage/'ap01-permit').write_text(ATTEMPT+'\n')
                f.put('proc/asound/card0/pcm5c/sub0/status','state: RUNNING\nowner_pid   : 88')
                f.put('proc/asound/card0/pcm5p/sub0/status','state: RUNNING\nowner_pid   : '+('99' if fault=='playback-owner' else '88'))
                f.put('proc/88/exe','bad' if fault=='exe' else '37aa892fa1b24979e803e904f04e4c6cd8b9e8a164c56d2a736a94b4f8f50d31')
                f.put('proc/88/status','Uid:\t'+('2000\t2000\t2000\t2000' if fault=='uid' else '1041\t1041\t1041\t1041'))
                f.put('proc/88/stat','88 (audio@2.0) S '+' '.join(['0']*18+['12345']))
                (f.root/'proc/88/cmdline').write_bytes((b'foreign' if fault=='cmdline' else b'/vendor/bin/hw/android.hardware.audio@2.0-service')+b'\0')
                with (f.root/'helpers.sh').open('a') as out:out.write('\nreadlink() { echo /vendor/bin/hw/android.hardware.audio@2.0-service; }\n')
                if fault=='lifetime':(f.stage/'voice-owner').write_text('88:999\n')
                if fault=='other-capture':f.put('proc/asound/card0/pcm2c/sub0/status','state: RUNNING\nowner_pid   : 88')
                r,a=f.run('--active-six-second-mic-ap01-check')
                self.assertEqual(r.returncode==0,fault is None,r.stderr)
                if fault is None:self.assertEqual((f.stage/'voice-owner').read_text(),'88:12345\n')
                else:self.assertEqual(a,[])

    def test_ap01_two_explicit_modes_restore_both_sources_without_playback_route_writes(self):
        for combo in [False,True]:
            with self.subTest(combo=combo),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f);(f.stage/'ap01-permit').write_text(ATTEMPT+'\n')
                if combo:(f.stage/'vbcif-permit').write_text(ATTEMPT+'\n')
                r,a=f.run('--active-six-second-mic-vbcif-ap01-check' if combo else '--active-six-second-mic-ap01-check')
                self.assertEqual(r.returncode,0,r.stderr)
                self.assertEqual(a.count('ap01=AP01_TO_DSP_ENABLE'),1)
                self.assertEqual((f.root/'ap01').read_text().strip(),'AP01_TO_DSP_DISABLE')
                self.assertEqual((f.root/'source').read_text().strip(),'ADC_SOURCE_IIS')
                self.assertEqual(any(x=='source=ADC_SOURCE_VBCIF' for x in a),combo)
                self.assertFalse(any(x.startswith('loop') for x in a));self.assertNotIn('speaker=0',a)

    def test_ap01_initial_write_failure_still_restores_every_owned_route_and_mic(self):
        for failed_write in ['1']:
            with self.subTest(failed_write=failed_write),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);self.prepare(f);(f.stage/'ap01-permit').write_text(ATTEMPT+'\n');(f.stage/'vbcif-permit').write_text(ATTEMPT+'\n')
                r,a=f.run('--active-six-second-mic-vbcif-ap01-check',FAIL_AP01_WRITE=failed_write)
                self.assertNotEqual(r.returncode,0)
                self.assertEqual((f.root/'ap01').read_text().strip(),'AP01_TO_DSP_DISABLE')
                self.assertEqual((f.root/'source').read_text().strip(),'ADC_SOURCE_IIS')
                self.assertIn('dump=0',a)

    def test_ap01_guard_and_partial_recovery_attempt_both_original_controls(self):
        for fail in [False,True]:
            with self.subTest(fail=fail),tempfile.TemporaryDirectory() as directory:
                f=Fixture(directory);(f.stage/'ap01-permit').write_text(ATTEMPT+'\n');(f.stage/'ap01-changed').touch();f.put('ap01','AP01_TO_DSP_ENABLE')
                (f.stage/'vbcif-permit').write_text(ATTEMPT+'\n');(f.stage/'source-changed').touch();f.put('source','ADC_SOURCE_VBCIF')
                r,a=f.run('--guard',**({'FAIL_CONTROL':'ap01'} if fail else {}))
                self.assertEqual(r.returncode==0,not fail)
                self.assertEqual((f.root/'source').read_text().strip(),'ADC_SOURCE_IIS')
                self.assertIn('dump=0',a)
                if not fail:self.assertEqual((f.root/'ap01').read_text().strip(),'AP01_TO_DSP_DISABLE')

    def test_ap01_recovery_defers_global_changes_for_new_foreign_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f,True)
            (f.stage/'ap01-permit').write_text(ATTEMPT+'\n');(f.stage/'ap01-changed').touch();f.put('ap01','AP01_TO_DSP_ENABLE')
            (f.stage/'vbcif-permit').write_text(ATTEMPT+'\n');(f.stage/'source-changed').touch();f.put('source','ADC_SOURCE_VBCIF')
            f.put('proc/asound/card0/pcm2c/sub0/status','state: RUNNING')
            r,a=f.run();self.assertNotEqual(r.returncode,0)
            self.assertIn('native-dump-recovery-deferred-other-capture',r.stdout)
            self.assertFalse(any(x.startswith('ap01=') or x.startswith('source=') for x in a))
            self.assertIn('mic0=1',a)

    def test_new_capture_before_ap01_reassertion_stops_without_rewriting_shared_route(self):
        with tempfile.TemporaryDirectory() as directory:
            f=Fixture(directory);self.prepare(f);(f.stage/'ap01-permit').write_text(ATTEMPT+'\n')
            r,a=f.run('--active-six-second-mic-ap01-check',INJECT_OTHER_CAPTURE='1')
            self.assertNotEqual(r.returncode,0)
            self.assertEqual(a.count('ap01=AP01_TO_DSP_ENABLE'),1)
            self.assertNotIn('ap01=AP01_TO_DSP_DISABLE',a)
            self.assertIn('native-dump-recovery-deferred-other-capture',r.stdout)


if __name__=='__main__':unittest.main()
