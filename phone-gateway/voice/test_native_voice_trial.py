"""PCM9 lifecycle and real shell recovery faults; no phone or audio."""
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest
from test_native_dump_shell import Fixture, ATTEMPT, BINARY_SHA as OLD_BINARY
import run_native_voice_trial as trial


class VoiceFixture(Fixture):
    def __init__(self,directory):
        super().__init__(directory)
        old_stage=self.stage
        self.stage=self.root/'data/local/tmp/original-sim-native-voice'/ATTEMPT
        self.stage.parent.mkdir(parents=True);old_stage.rename(self.stage)
        old_helper=self.stage/'native_dump_capture';self.helper=self.stage/'native_voice_capture';old_helper.rename(self.helper)
        self.put('proc/asound/card0/pcm9c/sub0/status','closed')
        for i,v in enumerate([1,1,0,0]):
            self.put(f'mic{i}',str(v));(self.stage/f'mic-idle-{i}').write_text('0\n')
        (self.stage/'digital-mute-permit').write_text(ATTEMPT+'\n')
        helpers=self.root/'helpers.sh';s=helpers.read_text().replace('original-sim-native-dump','original-sim-native-voice').replace('native_dump_capture','native_voice_capture').replace(OLD_BINARY,trial.BINARY_SHA).replace('case "$1" in 10)','case "$1" in 20)');helpers.write_text(s)
        text=(Path(__file__).with_name('native_voice_capture.sh')).read_text()
        for command in ['tinymix','app_process','nohup','timeout','dumpsys']:text=text.replace('/system/bin/'+command,command)
        text=text.replace('/system/bin/sh','/bin/sh').replace('"$helper" --authorized-ten-seconds','/bin/sh "$helper" --authorized-ten-seconds')
        for prefix in ['/data/','/proc/','/sys/']:text=text.replace(prefix,str(self.root)+prefix)
        start=text.index('helper_owned() {');end=text.index('\n}',start)+2
        text=text[:start]+'helper_owned() { [ "${UNKNOWN_HELPER:-0}" = 0 ] || return 1;pid=999999; }\n'+text[end:]
        helpers.write_text(helpers.read_text().replace('tinymix() {','old_tinymix() {'))
        for i,value in enumerate(['0 1','0 1024','1 1']):self.put('mdg'+str(i),value)
        for i in range(2):self.put('gain'+str(i),'7')
        for i,value in enumerate(['0 1','1 1024','1 1']):(self.stage/f'mdg-idle-{i}').write_text(value+'\n')
        import shlex
        wrapper=r'''
tinymix() {
 case "$1" in 'ADCL Gain ADCL Capture Volume') gainkey=gain0;;'ADCR Gain ADCR Capture Volume') gainkey=gain1;;*)gainkey='';;esac
 if [ -n "$gainkey" ];then
  gainpath=ROOT/$gainkey
  if [ "$#" = 2 ];then
   printf '%s=%s\n' "$gainkey" "$2" >> ACTIONS
   [ "${FAIL_CONTROL:-none}" != "$gainkey" ] || return 1
   printf '%s\n' "$2" > "$gainpath";return 0
  fi
  printf '%s: %s (dsrange 0->7)\n' "$1" "$(cat "$gainpath")";return
 fi
 case "$1" in 'VBC DAC0 DSP MDG Set') mdgkey=mdg0;;'VBC DAC1 DSP MDG Set') mdgkey=mdg1;;'VBC DAC0 AUD MDG Set') mdgkey=mdg2;;*) old_tinymix "$@";return;;esac
 mdgpath=ROOT/$mdgkey
 if [ "$#" = 3 ];then
 printf '%s=%s %s\n' "$mdgkey" "$2" "$3" >> ACTIONS
 [ "${FAIL_CONTROL:-none}" != "$mdgkey" ] || return 1
 printf '%s %s\n' "$2" "$3" > "$mdgpath";return 0;fi
 printf '%s: %s (dsrange 0->8191)\n' "$1" "$(cat "$mdgpath")"
}
'''
        with helpers.open('a') as out:out.write(wrapper.replace('ROOT',shlex.quote(str(self.root))).replace('ACTIONS',shlex.quote(str(self.actions))))
        self.script.write_text('. '+shlex.quote(str(helpers))+'\n'+text)

    def prepare_analog_direction(self):
        import shlex
        for name,value in [('input-permit',ATTEMPT+':ANALOG'),('direction-permit',ATTEMPT+':CAPTURE620')]:
            (self.stage/name).write_text(value+'\n')
        (self.stage/'direction.ko').touch()
        (self.stage/'direction-type').write_text('1\n')
        for i in range(4):(self.stage/f'input-idle-{i}').write_text('0\n')
        helpers=self.root/'helpers.sh';params=self.root/'sys/module/voice_capture_direction/parameters'
        additions=r'''
old_sha() { command sha256sum "$@"; }
sha256sum() { case "$1" in */direction.ko) echo 'd1c3a8668106e9433981fc692c2a896e619207073cf2ebc3641e3f5329dc5360 module';;*/native_voice_capture) echo 'BINARY_SHA helper';;*) printf '%s  %s\n' "$(cat "$1")" "$1";;esac; }
insmod() { mkdir -p PARAMS;printf '%s\n' ATTEMPT > PARAMS/attempt_id;echo 620 > PARAMS/captured_bytes;echo 0 > PARAMS/capture_status;echo 1 > PARAMS/record_type;echo 0 > PARAMS/initial_tail;echo Y > PARAMS/tail_restored;echo Y > PARAMS/hook_active;echo 0 > PARAMS/disarm; }
cat() { case "$1" in */voice_capture_direction/parameters/hook_active) if [ "$(command cat PARAMS/disarm)" = 1 ];then echo N;else command cat "$@";fi;;*)command cat "$@";;esac; }
rmmod() { printf 'rmmod=%s\n' "$1" >> ACTIONS;rm -r PARAMS; }
'''
        additions=additions.replace('PARAMS',shlex.quote(str(params))).replace('ATTEMPT',ATTEMPT).replace('BINARY_SHA',trial.BINARY_SHA).replace('ACTIONS',shlex.quote(str(self.actions)))
        with helpers.open('a') as out:out.write(additions)
        text=self.script.read_text()
        for name in ['insmod','rmmod']:text=text.replace('/system/bin/'+name,name)
        self.script.write_text(text)


class NativeVoiceChecks(unittest.TestCase):
    def test_dump_irq_reapplies_source_by_default_but_preserves_explicit_control(self):
        self.assertTrue(trial.NativeVoiceDevice('fixture',dump_irq=True,gain_isolation=True).reapply_source)
        self.assertFalse(trial.NativeVoiceDevice('fixture',dump_irq=True,gain_isolation=True,reapply_source=False).reapply_source)
        self.assertFalse(trial.NativeVoiceDevice('fixture').reapply_source)

    def test_service_digit_requires_exact_audio_metadata_and_duplex(self):
        with self.assertRaises(ValueError):trial.NativeVoiceDevice('fixture',service_dtmf=True)
        end=dict(phase='native-dump-finished',result=0,cleanupError=0,bins=10,configuredRate=48000,channels=2,periodFrames=960,bufferPeriods=2,access='mmap-irq',voiceVerified=False,clockVerified=False,audioSaved=False,frames=479760,captureElapsedMs=10004)
        value=dict(nativeVoiceDiagnostic=True,experimentCompleted=True,cellularActiveVerified=True,clientGeneratedTone=False,realMicrophone=False,independentCellularDownlinkVerified=False,intelligibleVoiceVerified=False,fullDuplexVerified=False,realSimCalls=1,dialActions=1,recordingSaved=False,hangupVerification=dict(cellularIdleVerified=True,sipTerminationConfirmed=True),nativeVoiceResult=dict(ok=True,rows=[dict(phase='native-dump-started',device=16),end]))
        self.assertTrue(trial.valid_voice_measurement(value,'VOICE_C'))
        value['clientGeneratedTone']=True
        self.assertFalse(trial.valid_voice_measurement(value,'VOICE_C'))
        digit=dict(ok=True,digit='1',method='in-band-pcm',durationMs=250,frequencies=[697,1209])
        value['nativeServiceAudioDigit']=digit.copy()
        self.assertTrue(trial.valid_voice_measurement(value,'VOICE_C'))
        for key,bad in [('ok',False),('digit','2'),('method','telephone-event'),('durationMs',300),('frequencies',[440,880])]:
            value['nativeServiceAudioDigit']={**digit,key:bad}
            self.assertFalse(trial.valid_voice_measurement(value,'VOICE_C'))

    def test_isolation_assessment_excludes_audible_boundary_bins(self):
        rows=[{'phase':'native-voice-controls','point':'isolated','kind':'analog-register','uptime':'101.10'},
              {'phase':'native-voice-isolation-end','uptime':'104.90'}]
        rows += [dict(phase='native-dump-energy',second=i,startedUptimeMs=100000+i*1000,uptimeMs=101000+i*1000,frames=48000,rms=0 if i in [2,3] else .2) for i in range(6)]
        value=trial.assess_analog_isolation(rows)
        self.assertEqual(value['fullSeconds'],[2,3]);self.assertTrue(value['allZero'])
        self.assertFalse(value['sustainedSignal']);self.assertFalse(value['sourceVerified'])
        self.assertFalse(trial.assess_analog_isolation(rows[1:])['intervalVerified'])
        for r in rows:
            if r.get('phase')=='native-dump-energy':r['rms']=.1
        value=trial.assess_analog_isolation(rows)
        self.assertTrue(value['sustainedSignal']);self.assertFalse(value['sourceVerified'])

    def test_unmarked_execution_refuses_before_phone_or_server(self):
        with patch.dict(trial.os.environ,{},clear=True),patch('sys.argv',['runner','--execute','--attempt','a1b2c3d4-1111-4222-8333-0123456789ab']),patch.object(trial,'NativeVoiceDevice') as device,patch.object(trial,'Server') as server:
            with self.assertRaises(SystemExit):trial.main()
            device.assert_not_called();server.assert_not_called()

    def test_mode_and_artifact_identity_are_fixed_to_voice9(self):
        self.assertIn('native_voice_capture',trial.artifacts())
        media=trial.NativeVoiceMedia(None,lambda *a,**k:None)
        self.assertEqual(media.tap,'VOICE_C');self.assertEqual(media.modes,{'VOICE_C':'--authorized-native-voice-service'})
        with self.assertRaises(ValueError):trial.CaptureMedia('unknown')

    def test_voice_restore_error_does_not_skip_ordinary_app_recovery(self):
        device=trial.NativeVoiceDevice('fixture');calls=[]
        with patch.object(device,'owns_dump',side_effect=RuntimeError('USB lost')),patch.object(device.device,'recover',side_effect=lambda sha:calls.append(sha)):
            with self.assertRaises(RuntimeError):device.restore()
        self.assertEqual(calls,[trial.CANDIDATE_SHA])

    def test_actual_shell_only_changes_digital_mutes_and_restores_actual_pairs(self):
        with tempfile.TemporaryDirectory() as directory:
            f=VoiceFixture(directory);r,a=f.run('--active-ten-second-check')
            self.assertEqual(r.returncode,0,r.stderr)
            self.assertIn('native-voice-restored',r.stdout)
            self.assertFalse(any(x.startswith(('mic','speaker','mix=','adc=','source=','ap01=','dump=')) for x in a))
            for i,v in enumerate(['0 1','0 1024','1 1']):self.assertEqual((f.root/f'mdg{i}').read_text().strip(),v)
            self.assertFalse(any(x.startswith('analog') for x in a))

    def test_admission_rejects_inactive_foreign_capture_or_missing_nonce(self):
        for fault in ['inactive','foreign','permit','helper']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);env={}
                if fault=='inactive':env['ACTIVE']='false'
                if fault=='foreign':f.put('proc/asound/card0/pcm2c/sub0/status','state: RUNNING')
                if fault=='permit':(f.stage/'digital-mute-permit').write_text('bad\n')
                if fault=='helper':env['UNKNOWN_HELPER']='1'
                r,a=f.run('--active-ten-second-check',**env)
                self.assertNotEqual(r.returncode,0)
                self.assertFalse(any(x.startswith('analog') and x.endswith('=0') for x in a))

    def test_each_digital_mute_write_failure_still_restores_other_outputs(self):
        for i in range(3):
            with self.subTest(i=i),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);r,a=f.run('--active-ten-second-check',FAIL_CONTROL=f'mdg{i}')
                self.assertNotEqual(r.returncode,0)
                for j in range(3):self.assertTrue(any(x.startswith(f'mdg{j}=') for x in a))
                self.assertFalse(any(x.startswith('mic') for x in a))

    def test_guard_restores_idle_mute_pairs_and_refuses_held_voice_pcm(self):
        for held in [False,True]:
            with self.subTest(held=held),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);(f.stage/'mdg-changed').touch()
                for i,v in enumerate(['0 1','0 1024','1 1']):(f.stage/f'mdg-active-{i}').write_text(v+'\n')
                if held:f.put('proc/asound/card0/pcm9c/sub0/status','state: RUNNING')
                r,a=f.run('--guard',CURRENT_IDLE='1',UNKNOWN_HELPER='1')
                self.assertEqual(r.returncode==0,not held,r.stderr)
                for i,v in enumerate(['0 1','1 1024','1 1']):self.assertEqual((f.root/f'mdg{i}').read_text().strip(),v)
                self.assertFalse(any(x.startswith('kill=') for x in a))

    def test_loopback_route_restores_on_success_and_either_control_failure(self):
        for fault in ['none','adc','source']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);(f.stage/'loopback-permit').write_text(ATTEMPT+':ADC0_DAC1_VBCIF\n')
                r,a=f.run('--active-ten-second-check',FAIL_CONTROL=fault)
                self.assertEqual(r.returncode==0,fault=='none',r.stderr)
                self.assertIn('adc=ADC_IN_IIS0_ADC',a);self.assertIn('source=ADC_SOURCE_IIS',a)
                if fault=='none':
                    self.assertIn('native-voice-adc0-dac1-vbcif',r.stdout)
                    self.assertEqual((f.root/'adc').read_text().strip(),'ADC_IN_IIS0_ADC')
                    self.assertEqual((f.root/'source').read_text().strip(),'ADC_SOURCE_IIS')

    def test_route_restore_is_attempted_even_when_digital_mute_restore_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            f=VoiceFixture(directory);(f.stage/'route-changed').touch();(f.stage/'mdg-changed').touch()
            for key,value in [('adc','ADC_IN_IIS0_ADC'),('source','ADC_SOURCE_IIS')]:
                (f.stage/('route-active-'+key)).write_text(value+'\n')
            for i,v in enumerate(['0 1','0 1024','1 1']):(f.stage/f'mdg-active-{i}').write_text(v+'\n')
            r,a=f.run('--recover-now',UNKNOWN_HELPER='1',FAIL_CONTROL='mdg0')
            self.assertNotEqual(r.returncode,0);self.assertIn('adc=ADC_IN_IIS0_ADC',a);self.assertIn('source=ADC_SOURCE_IIS',a)

    def test_direction_restore_never_unloads_a_foreign_module(self):
        for owned in [False,True]:
            with self.subTest(owned=owned),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);(f.stage/'direction-requested').touch()
                params='sys/module/voice_capture_direction/parameters/'
                for key,value in [('attempt_id',ATTEMPT if owned else 'foreign'),('captured_bytes','620'),('capture_status','0'),('record_type','1'),('initial_tail','0'),('tail_restored','Y'),('hook_active','N'),('disarm','0')]:f.put(params+key,value)
                helpers=f.root/'helpers.sh'
                with helpers.open('a') as out:out.write('\nrmmod() { printf "rmmod=%s\\n" "$1" >> "'+str(f.actions)+'";rm -r "'+str(f.root/'sys/module/voice_capture_direction')+'"; }\n')
                f.script.write_text(f.script.read_text().replace('/system/bin/rmmod','rmmod'))
                r,a=f.run('--recover-now',UNKNOWN_HELPER='1')
                self.assertEqual(r.returncode==0,owned,r.stderr)
                self.assertEqual('rmmod=voice_capture_direction' in a,owned)
                if owned:self.assertIn('"bytes":620',(f.stage/'direction-result.json').read_text())

    def test_direction_analog_isolation_restores_inputs_without_muting_outputs(self):
        for fault in ['none','analog0','analog1','analog2','analog3']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);f.prepare_analog_direction()
                r,a=f.run('--active-ten-second-check',FAIL_CONTROL=fault)
                self.assertEqual(r.returncode==0,fault=='none',r.stderr)
                self.assertFalse(any(x.startswith(('mic','mdg','speaker','mix=','adc=','source=')) for x in a))
                self.assertIn('rmmod=voice_capture_direction',a)
                for i,v in enumerate([1,1,0,0]):self.assertEqual((f.root/f'analog{i}').read_text().strip(),str(v))
                if fault=='none':self.assertIn('"kind":"analog-mixer"',r.stdout)

    def test_gain_comparison_preserves_routes_and_restores_both_gains_on_failure(self):
        for fault in ['none','gain0','gain1']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);(f.stage/'gain-permit').write_text(ATTEMPT+':GAIN0\n')
                for i in range(2):(f.stage/f'gain-idle-{i}').write_text('7\n')
                r,a=f.run('--active-ten-second-check',FAIL_CONTROL=fault)
                self.assertEqual(r.returncode==0,fault=='none',r.stderr)
                for i in range(2):self.assertEqual((f.root/f'gain{i}').read_text().strip(),'7')
                self.assertFalse(any(x.startswith(('mdg','mic','analog','speaker','mix=','adc=','source=')) for x in a))
                if fault=='none':self.assertIn('"gains":[0,0]',r.stdout)

    def test_dump_irq_route_and_gain_restore_after_each_control_failure(self):
        for fault in ['none','source','ap01','pos','dump','adc','record']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);(f.stage/'capture-device').write_text('16\n');(f.stage/'gain-permit').write_text(ATTEMPT+':GAIN0\n')
                for i in range(2):(f.stage/f'gain-idle-{i}').write_text('7\n')
                r,a=f.run('--active-ten-second-check',FAIL_CONTROL=fault,BAD_HELPER_SHA=trial.DUMP_IRQ_SHA)
                self.assertEqual(r.returncode==0,fault=='none',r.stderr)
                for key,value in [('pos','DUMP_POS_DAC0_E'),('source','ADC_SOURCE_IIS'),('adc','ADC_IN_IIS0_ADC'),('ap01','AP01_TO_DSP_DISABLE'),('dump','0'),('record','AUDRCD_IN_ADC0')]:
                    self.assertEqual((f.root/key).read_text().strip(),value)
                    self.assertTrue(any(x.startswith(key+'=') for x in a))
                if fault=='none':self.assertIn('native-voice-dump-irq-route',r.stdout)

    def test_dump_irq_recovery_does_not_disconnect_a_held_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            f=VoiceFixture(directory);(f.stage/'capture-device').write_text('16\n');(f.stage/'dump-changed').touch()
            f.put('proc/asound/card0/pcm16c/sub0/status','state: RUNNING')
            r,a=f.run('--recover-now',UNKNOWN_HELPER='1',BAD_HELPER_SHA=trial.DUMP_IRQ_SHA)
            self.assertNotEqual(r.returncode,0)
            self.assertFalse(any(x.startswith(('dump=','source=','adc=','ap01=','pos=','record=')) for x in a))

    def test_fixed_dump_comparisons_apply_selected_tap_and_restore_baseline(self):
        for tap,ap01,replay in [('DAC0','AP01_TO_DSP_ENABLE',False),('DAC1','AP01_TO_DSP_DISABLE',False),('DAC1','AP01_TO_DSP_ENABLE',True)]:
            with self.subTest(tap=tap,ap01=ap01,replay=replay),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory)
                for name,value in [('capture-device','16'),('dump-tap',tap),('dump-ap01',ap01),('gain-permit',ATTEMPT+':GAIN0'),('gain-idle-0','7'),('gain-idle-1','7')]:
                    (f.stage/name).write_text(value+'\n')
                if replay:(f.stage/'source-reapply-permit').write_text(ATTEMPT+'\n')
                r,a=f.run('--active-ten-second-check',BAD_HELPER_SHA=trial.DUMP_IRQ_SHA)
                self.assertEqual(r.returncode,0,r.stderr)
                self.assertIn('pos=DUMP_POS_'+tap+'_E',a)
                self.assertIn('adc=ADC_IN_'+tap,a)
                if ap01=='AP01_TO_DSP_DISABLE':self.assertNotIn('ap01=AP01_TO_DSP_ENABLE',a)
                self.assertEqual(a.count('source=ADC_SOURCE_VBCIF'),3 if replay else 1)
                self.assertEqual((f.root/'adc').read_text().strip(),'ADC_IN_IIS0_ADC')
                self.assertEqual((f.root/'ap01').read_text().strip(),'AP01_TO_DSP_DISABLE')

    def test_register_isolation_preserves_unrelated_bits_and_restores_active_or_idle(self):
        for idle in [False,True]:
            with self.subTest(idle=idle),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory)
                (f.stage/'capture-device').write_text('16\n')
                (f.stage/'register-permit').write_text(ATTEMPT+':ANA2078\n')
                f.put('proc/asound/card0/sprd-codec','sc27xx-audio-codec analog part\n0x0070 | 0x0008 0x0c00 0xa003 0x003f')
                # Emulate only the kernel's codec_reg write side effect. Keep
                # the production parser, bit masking and recovery functions.
                text=f.script.read_text();start=text.index('register_write() {');end=text.index('\n}',start)+2
                writer='register_write() { printf "register=%s\\n" "$1" >> '+str(f.actions)+'; printf "sc27xx-audio-codec analog part\\n0x0070 | 0x0008 0x0c00 0x%04x 0x003f\\n" "$1" > '+str(f.root/'proc/asound/card0/sprd-codec')+'; }'
                text=text[:start]+writer+text[end:];f.script.write_text(text)
                if idle:
                    (f.stage/'register-active').write_text(str(0xa003));(f.stage/'register-changed').touch()
                    r,a=f.run('--recover-now',CURRENT_IDLE='1',BAD_HELPER_SHA=trial.DUMP_IRQ_SHA)
                    self.assertEqual(r.returncode,0,r.stderr);self.assertIn('register=40960',a)
                else:
                    r,a=f.run('--active-ten-second-check',BAD_HELPER_SHA=trial.DUMP_IRQ_SHA)
                    self.assertEqual(r.returncode,0,r.stderr);self.assertIn('register=40960',a);self.assertIn('register=40963',a)
                    self.assertFalse(any(x.startswith(('analog','mic','mdg','gain')) for x in a))

    def test_duplex_uses_separate_apk_and_restores_server_header_on_body_failure(self):
        from run_native_pcm_trial import Server,SERVER_SHA
        device=trial.NativeVoiceDevice('fixture',dump_irq=True,register_isolation=True,stream=True,duplex=True)
        self.assertEqual(device.candidate_sha,trial.DUPLEX_APP_SHA)
        self.assertEqual(device.candidate_path.name,'native_duplex_gateway.apk')
        for failure in [False,True]:
            with self.subTest(restoreFailure=failure):
                server=trial.NativeDuplexServer();server.header_attempt='test'
                with patch.object(server,'restore_header',side_effect=RuntimeError('restore failed') if failure else None) as restore,patch.object(Server,'inspect') as inspect,patch.object(Server,'__exit__') as close:
                    if failure:
                        with self.assertRaises(RuntimeError):server.__exit__(RuntimeError,None,None)
                    else:
                        server.__exit__(RuntimeError,None,None);inspect.assert_called_once_with(SERVER_SHA)
                    restore.assert_called_once_with('test');close.assert_called_once()

    def test_duplex_legacy_reservation_requires_matching_module_helper_and_open_pair(self):
        import subprocess,shlex
        for fault in ['none','nonce','running','hash','permit','owner','lifetime']:
            with self.subTest(fault=fault),tempfile.TemporaryDirectory() as directory:
                f=VoiceFixture(directory);pid='424242';h=f.root/'data/local/tmp/original-sim-native-pcm'/ATTEMPT/'voice_pcm_play'
                h.parent.mkdir(parents=True);h.write_text('89c819f59d890258b4fa565b660d7f1b44f1233198a00322b99cf15fbb2f1e1a' if fault!='hash' else 'wrong')
                for stream in ['c','p']:f.put('proc/asound/card0/pcm6'+stream+'/sub0/status','state: '+('RUNNING' if fault=='running' else 'OPEN')+'\nowner_pid   : '+('424243' if fault=='owner' and stream=='p' else pid))
                f.put('proc/asound/card0/pcm6c/info','card: 0\nid: FE_ST_VOIP (*)')
                f.put('proc/asound/card1/id','RemoteSIMVoice')
                f.put('sys/module/original_sim_voice/parameters/attempt_id','foreign' if fault=='nonce' else ATTEMPT)
                f.put('proc/'+pid+'/status','Uid:\t0\t0\t0\t0'.replace('\\t','\t'))
                f.put('proc/'+pid+'/stat',pid+' (voice_pcm_play) '+' '.join(['S']+['0']*18+['777']))
                cmd=f.root/'proc'/pid/'cmdline';cmd.write_bytes(('\0'.join([str(h),'--socket','1',ATTEMPT,'80000','10145'])+'\0').encode().replace(b'\\0',b'\0'))
                (f.root/'proc'/pid/'exe').symlink_to(h)
                if fault!='permit':(f.stage/'duplex-permit').write_text(ATTEMPT+'\n')
                if fault=='lifetime':(f.stage/'duplex-owner').write_text(pid+':778')
                source=Path(trial.__file__).with_name('native_voice_capture.sh').read_text()
                fn=source[source.index('duplex_reservation_owned() {'):source.index('\nother_captures_closed() {')]
                for prefix in ['/data/','/proc/','/sys/']:fn=fn.replace(prefix,str(f.root)+prefix)
                script='. '+shlex.quote(str(f.root/'helpers.sh'))+'\ndirectory='+shlex.quote(str(f.stage))+'\nattempt='+ATTEMPT+'\n'+fn+'\nduplex_reservation_owned\n'
                r=subprocess.run(['/bin/sh'],input=script,text=True,capture_output=True)
                self.assertEqual(r.returncode==0,fault=='none',r.stderr)
                if fault=='none':self.assertIn('native-duplex-reservation-verified',r.stdout)

    def test_cold_boot_idle_cache_initialization_is_observed_without_unowned_writes(self):
        device=trial.NativeVoiceDevice('fixture');device.idle_mdgs=['0 1024','0 0','0 0']
        current=['0 1','1 4','1 1']
        with patch.object(trial.NativeDumpDevice,'final_state',return_value={'callState':'IDLE'}),patch.object(device,'voice_closed',return_value='closed'),patch.object(device,'mdgs',return_value=current),patch.object(device.device.phone,'root',return_value='') as root:
            result=device.final_state()
            self.assertEqual(result['idleDigitalMuteCache'],current)
            self.assertFalse(device.require_idle_function_cache_match)
            self.assertFalse(any('tinymix' in call.args[0] for call in root.call_args_list))

    def test_private_sample_transfer_is_atomic_and_rejects_digest_mismatch(self):
        import hashlib,base64
        from types import SimpleNamespace
        for mismatch in [False,True]:
            with self.subTest(mismatch=mismatch),tempfile.TemporaryDirectory() as directory:
                import uuid
                target=Path(directory)/('native-dump-sample-'+ATTEMPT+'.pcm');target.write_bytes(b'old')
                device=trial.NativeVoiceDevice('fixture',dump_irq=True,gain_isolation=True,save_audio=True)
                device.device.attempt=str(uuid.UUID(hex=ATTEMPT))
                device.dump_directory='/data/local/tmp/original-sim-native-voice/'+ATTEMPT
                payload=b'\x12\x34\x56\x78';sha='0'*64 if mismatch else hashlib.sha256(payload).hexdigest()
                def root(command,*args):
                    if 'echo present' in command:return 'present'
                    if command.startswith('stat -c %s'):return str(len(payload))
                    if command.startswith('sha256sum'):return sha+' audio.pcm'
                    if command.startswith('base64 '):return base64.b64encode(payload).decode()
                    return ''
                with patch.object(device,'owns_dump',return_value=True),patch.object(device.device.phone,'root',side_effect=root),patch.object(trial,'PRIVATE',Path(directory)):
                    if mismatch:
                        with self.assertRaises(RuntimeError):device.collect()
                        self.assertEqual(target.read_bytes(),b'old')
                    else:
                        result=device.collect();self.assertEqual(target.read_bytes(),payload)
                        self.assertEqual(target.stat().st_mode&0o777,0o600);self.assertEqual(result['sample']['sha256'],sha)
                self.assertEqual(len(list(Path(directory).iterdir())),1)


if __name__=='__main__':unittest.main()
