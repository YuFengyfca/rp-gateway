"""Native endpoint admission and independent recovery; no device or calls."""
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import run_native_dump_trial as trial
from test_capture_loopback_trial import Fake, ATTEMPT


def result():
    return dict(nativeDumpDiagnostic=True, experimentCompleted=True, cellularActiveVerified=True,
        clientGeneratedTone=False, realMicrophone=False, recordingSaved=False,
        independentCellularDownlinkVerified=False, intelligibleVoiceVerified=False, fullDuplexVerified=False,
        realSimCalls=1, dialActions=1,
        nativeDumpResult={'ok':True,'rows':[{'phase':'native-dump-finished','result':0,
            'frames':48000,'cleanupError':0,'configuredRate':48000,'channels':2,'periodFrames':960,'bufferPeriods':2,'access':'mmap-noirq','clockVerified':False,'audioSaved':False,'voiceVerified':False}]},
        hangupVerification={'cellularIdleVerified':True,'sipTerminationConfirmed':True})


class NativeDumpTrialChecks(unittest.TestCase):
    def test_unapproved_execution_rejected_before_device_access(self):
        with patch.dict(trial.os.environ,{},clear=True), patch('sys.argv',['runner','--execute','--attempt',ATTEMPT]), \
             patch.object(trial,'NativeDumpDevice') as device, patch.object(trial,'Server') as server:
            with self.assertRaises(SystemExit):trial.main()
            device.assert_not_called();server.assert_not_called()

    def test_microphone_isolation_requires_its_own_approval_before_device_access(self):
        with patch.dict(trial.os.environ,{'ORIGINAL_SIM_NATIVE_DUMP_AUTHORIZED':'yes'},clear=True), \
             patch('sys.argv',['runner','--execute','--microphone-isolation','--attempt',ATTEMPT]), \
             patch.object(trial,'NativeDumpDevice') as device, patch.object(trial,'Server') as server:
            with self.assertRaises(SystemExit):trial.main()
            device.assert_not_called();server.assert_not_called()

    def test_vbcif_new_route_permission_is_required_before_any_phone_access(self):
        with patch.dict(trial.os.environ,{'ORIGINAL_SIM_NATIVE_DUMP_AUTHORIZED':'yes','ORIGINAL_SIM_NATIVE_DUMP_MIC_AUTHORIZED':'yes'},clear=True), \
             patch('sys.argv',['runner','--execute','--microphone-isolation','--vbcif-source','--attempt',ATTEMPT]), \
             patch.object(trial,'NativeDumpDevice') as device,patch.object(trial,'Server') as server:
            with self.assertRaises(SystemExit):trial.main()
            device.assert_not_called();server.assert_not_called()

    def test_vbcif_cannot_combine_with_other_tap_or_nonmic_mode(self):
        for flags in [['--vbcif-source'],['--vbcif-source','--microphone-isolation','--dac1-upstream']]:
            with patch('sys.argv',['runner']+flags),patch.object(trial,'NativeDumpDevice') as device:
                with self.assertRaises(SystemExit):trial.main()
                device.assert_not_called()

    def test_vbcif_refuses_unknown_original_source_and_has_dedicated_media_mode(self):
        device=trial.NativeDumpDevice('fixture',True,False,True)
        with patch.object(device.device.phone,'root',return_value='>ADC_SOURCE_VBCIF Other'):
            with self.assertRaisesRegex(RuntimeError,'Original ADC0 source'):device.source_baseline()
        media=trial.NativeDumpMedia(SimpleNamespace(microphone_isolation=True,dac1_upstream=False,vbcif_source=True),lambda *a,**k:None)
        self.assertEqual(media.modes['DAC1'],'--authorized-native-dump-mic-vbcif-service')

    def test_analog_mode_has_new_permission_gate_before_any_device_access(self):
        env={name:'yes' for name in ['ORIGINAL_SIM_NATIVE_DUMP_AUTHORIZED','ORIGINAL_SIM_NATIVE_DUMP_MIC_AUTHORIZED','ORIGINAL_SIM_NATIVE_DUMP_VBCIF_AUTHORIZED','ORIGINAL_SIM_NATIVE_DUMP_AP01_AUTHORIZED']}
        argv=['runner','--execute','--microphone-isolation','--vbcif-source','--ap01-dsp-route','--analog-microphone-isolation','--attempt',ATTEMPT]
        with patch.dict(trial.os.environ,env,clear=True),patch('sys.argv',argv),patch.object(trial,'NativeDumpDevice') as device,patch.object(trial,'Server') as server:
            with self.assertRaises(SystemExit):trial.main()
            device.assert_not_called();server.assert_not_called()
        for omitted in ['--microphone-isolation','--vbcif-source','--ap01-dsp-route']:
            with patch('sys.argv',[a for a in argv if a!=omitted]),patch.object(trial,'NativeDumpDevice') as device:
                with self.assertRaises(SystemExit):trial.main()
                device.assert_not_called()

    def test_analog_mode_reads_only_its_controls_and_selects_distinct_media(self):
        device=trial.NativeDumpDevice('fixture',True,False,True,True,True)
        controls=['ADCL Mixer MainMICADCL Switch','ADCR Mixer AuxMICADCR Switch','ADCL Mixer HPMICADCL Switch','ADCR Mixer HPMICADCR Switch']
        with patch.object(device.device.phone,'root',return_value='\n'.join(n+': Off' for n in controls)) as root:
            self.assertEqual(device.microphones(),[0,0,0,0]);command=root.call_args.args[0]
            for n in controls:self.assertIn(n,command)
            self.assertNotIn('Function',command)
        media=trial.NativeDumpMedia(device,lambda *a,**k:None)
        self.assertEqual(media.modes['DAC1'],'--authorized-native-dump-analog-mic-vbcif-ap01-service')

    def test_ap01_new_route_gate_precedes_any_phone_or_server_access(self):
        env={'ORIGINAL_SIM_NATIVE_DUMP_AUTHORIZED':'yes','ORIGINAL_SIM_NATIVE_DUMP_MIC_AUTHORIZED':'yes','ORIGINAL_SIM_NATIVE_DUMP_VBCIF_AUTHORIZED':'yes'}
        for combo in [False,True]:
            argv=['runner','--execute','--microphone-isolation','--ap01-dsp-route','--attempt',ATTEMPT]+(['--vbcif-source'] if combo else [])
            with patch.dict(trial.os.environ,env,clear=True),patch('sys.argv',argv),patch.object(trial,'NativeDumpDevice') as device,patch.object(trial,'Server') as server:
                with self.assertRaises(SystemExit):trial.main()
                device.assert_not_called();server.assert_not_called()

    def test_ap01_modes_reject_v1_and_require_original_route_at_final_state(self):
        for flags in [['--ap01-dsp-route'],['--ap01-dsp-route','--microphone-isolation','--dac1-upstream']]:
            with patch('sys.argv',['runner']+flags),patch.object(trial,'NativeDumpDevice') as device:
                with self.assertRaises(SystemExit):trial.main()
                device.assert_not_called()
        device=trial.NativeDumpDevice('fixture',True,False,False,True)
        with patch.object(device.device.phone,'root',return_value='>AP01_TO_DSP_ENABLE Other'):
            with self.assertRaisesRegex(RuntimeError,'Original AP01 record route'):device.ap01_baseline()

    def test_ap01_and_vbcif_ap01_media_modes_remain_explicit(self):
        for combo in [False,True]:
            device=SimpleNamespace(microphone_isolation=True,dac1_upstream=False,vbcif_source=combo,ap01_route=True)
            media=trial.NativeDumpMedia(device,lambda *a,**k:None)
            self.assertEqual(media.modes['DAC1'],'--authorized-native-dump-mic-vbcif-ap01-service' if combo else '--authorized-native-dump-mic-ap01-service')

    def test_unknown_idle_microphone_state_is_not_replaced_with_defaults(self):
        device=trial.NativeDumpDevice('fixture',True)
        with patch.object(device.device.phone,'root',return_value='Mic Function: Unknown'):
            with self.assertRaises(RuntimeError):device.microphones()

    def test_mic_media_mode_does_not_change_default_speaker_mode(self):
        mic=trial.NativeDumpMedia(SimpleNamespace(microphone_isolation=True),lambda *a,**k:None)
        ordinary=trial.NativeDumpMedia(SimpleNamespace(microphone_isolation=False),lambda *a,**k:None)
        self.assertEqual(mic.modes['DAC1'],'--authorized-native-dump-mic-service')
        self.assertEqual(ordinary.modes['DAC1'],'--authorized-native-dump-service')

    def test_v1_mode_requires_mic_isolation_before_any_device_access(self):
        with patch('sys.argv',['runner','--dac1-upstream']),patch.object(trial,'NativeDumpDevice') as device:
            with self.assertRaises(SystemExit):trial.main()
            device.assert_not_called()

    def test_upstream_selects_only_its_explicit_media_mode(self):
        media=trial.NativeDumpMedia(SimpleNamespace(microphone_isolation=True,dac1_upstream=True),lambda *a,**k:None)
        self.assertEqual(media.modes['DAC1'],'--authorized-native-dump-mic-v1-service')

    def test_v1_refuses_a_consumed_or_unknown_loop_branch(self):
        device=trial.NativeDumpDevice('fixture',True,True)
        original='VBC_MUX_LOOP_DAC1: >DAC1_MIXER_OUT Other\nVBC_MUX_LOOP_DAC0_DAC1: >DAC0_DAC1_SEL_DAC1 Other\nVBC_MUX_ADC1: >ADC_IN_IIS0_ADC Other\nVBC_MUX_ADC2: >ADC_IN_IIS0_ADC Other\nVBC_MUX_ADC3: >ADC_IN_DAC0 Other'
        with patch.object(device.device.phone,'root',return_value=original):self.assertEqual(device.loop_baseline(),original)
        for changed in [original.replace('>DAC1_MIXER_OUT','>DAC1_MIXERDG_OUT'),original.replace('>ADC_IN_IIS0_ADC','>ADC_IN_DAC_LOOP'),original.replace('>ADC_IN_DAC0','>ADC_IN_IIS0_ADC'),'unknown']:
            with patch.object(device.device.phone,'root',return_value=changed):
                with self.assertRaises(RuntimeError):device.loop_baseline()

    def test_final_state_refuses_idle_microphone_mismatch(self):
        device=trial.NativeDumpDevice('fixture',True);device.idle_mics=[0,0,0,1]
        with patch.object(trial.CaptureDevice,'final_state',return_value={}), \
             patch.object(device,'dump_baseline',return_value='original'), \
             patch.object(device,'microphones',return_value=[1,0,0,1]):
            with self.assertRaisesRegex(RuntimeError,'microphone baseline'):device.final_state()

    def test_recovery_apk_verified_before_phone_access(self):
        with patch.object(trial,'digest',side_effect=lambda path:
                'unknown' if path.name=='gateway-normal.apk' else {
                    'native_dump_gateway.apk':trial.CANDIDATE_SHA,'native_dump_capture':trial.BINARY_SHA,
                    'native_dump_capture.sh':trial.SCRIPT_SHA,'check_voice_media.mjs':trial.MEDIA_SHA,
                    'phone_call_state.mjs':trial.STATE_SHA}[path.name]):
            with self.assertRaisesRegex(RuntimeError,'recovery identity'):trial.artifacts()

    def test_current_artifact_binding_and_stale_embedded_binary_refusal(self):
        self.assertIn('native_dump_capture',trial.artifacts())
        script=(trial.HERE/'native_dump_capture.sh').read_text()
        with patch('pathlib.Path.read_text',return_value=script.replace(trial.BINARY_SHA,'0'*64)):
            with self.assertRaisesRegex(RuntimeError,'helper identity binding'):trial.artifacts()

    def test_native_cleanup_includes_admission_logs_and_preserves_unknown_entries(self):
        for foreign in [False,True]:
            device=trial.NativeDumpDevice('fixture');device.dump_directory='/owned';commands=[]
            def root(command):
                commands.append(command)
                if command=='ls -1A /owned':return 'owner\nadmission.log\ncapture-admission.log\nvoice-owner'+('\nforeign' if foreign else '')
                return ''
            with patch.object(device,'final_state'),patch.object(device,'owns_dump',return_value=True),patch.object(device.device.phone,'root',side_effect=root),patch.object(device.device,'cleanup') as app:
                if foreign:
                    with self.assertRaisesRegex(RuntimeError,'Unknown native dump stage'):device.cleanup()
                    self.assertFalse(any('rm -f' in c for c in commands));app.assert_not_called()
                else:
                    device.cleanup();app.assert_called_once()
                    command=next(c for c in commands if 'rm -f' in c)
                    for name in ['admission.log','capture-admission.log','voice-owner']:self.assertIn('/owned/'+name,command)

    def test_dump_recovery_failure_still_restores_app(self):
        device=trial.NativeDumpDevice('fixture');calls=[]
        with patch.object(device,'owns_dump',side_effect=RuntimeError('USB lost')), \
             patch.object(device.device,'recover',side_effect=lambda sha:calls.append(sha)):
            with self.assertRaises(RuntimeError):device.restore()
        self.assertEqual(calls,[trial.CANDIDATE_SHA])

    def test_measurement_rejects_overclaims_malformed_rows_and_missing_hangup(self):
        self.assertTrue(trial.valid_native_dump(result(),'DAC1'))
        changes=[{'realSimCalls':True},{'dialActions':2},{'fullDuplexVerified':True},
                 {'recordingSaved':True},{'nativeDumpResult':{'ok':True,'rows':[None]}},
                 {'hangupVerification':{'cellularIdleVerified':False,'sipTerminationConfirmed':True}}]
        for change in changes:
            value=result();value.update(change);self.assertFalse(trial.valid_native_dump(value,'DAC1'))
        for key,value in [('result',False),('frames',0),('frames',576001),('clockVerified',True),('cleanupError',1),('audioSaved',True)]:
            row=result();row['nativeDumpResult']['rows'][0][key]=value
            self.assertFalse(trial.valid_native_dump(row,'DAC1'))
        self.assertFalse(trial.valid_native_dump(result(),'DAC0'))

    def test_custom_backend_coordinator_restores_even_invalid_result(self):
        for value in [result(),{**result(),'experimentCompleted':False}]:
            fixture=Fake(value=value);rows=[]
            if value['experimentCompleted']:
                trial.coordinate(fixture,fixture,ATTEMPT,'DAC1',fixture,
                    lambda phase,**fields:rows.append(phase),validate=trial.valid_native_dump)
            else:
                with self.assertRaises(RuntimeError):
                    trial.coordinate(fixture,fixture,ATTEMPT,'DAC1',fixture,
                        lambda phase,**fields:rows.append(phase),validate=trial.valid_native_dump)
            self.assertEqual(fixture.events.count('media'),1)
            self.assertEqual(fixture.events.count('restore'),1)
            self.assertEqual(fixture.events.count('window-close'),1)

    def test_dedicated_media_mode_and_candidate_do_not_select_source6(self):
        media=trial.NativeDumpMedia(None,lambda *a,**k:None)
        self.assertEqual(media.modes,{'DAC1':'--authorized-native-dump-service'})
        self.assertEqual(media.result_key,'nativeDumpDiagnostic')
        self.assertEqual(trial.NativeDumpDevice.candidate_sha,trial.CANDIDATE_SHA)


if __name__=='__main__':unittest.main()
