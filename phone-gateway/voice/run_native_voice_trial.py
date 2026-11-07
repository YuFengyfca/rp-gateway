#!/usr/bin/env python3
"""Project-authorized PCM9/16 source comparisons and finite RTP duplex checks.

Read-only without --execute. Execution markers identify an owned experiment;
standing project authorization does not require another boundary question.
"""
import argparse
import base64
import datetime
import fcntl
import getpass
import json
import os
import time
import subprocess
import shlex
import tempfile
from run_capture_loopback_trial import CaptureMedia, coordinate, require_fresh_attempt
from run_native_dump_trial import NativeDumpDevice, CANDIDATE_SHA
from run_native_pcm_trial import HERE, PRIVATE, ORIGINAL_APP, Server, digest, marker, PATCHED_SERVER_SHA, SERVER_SHA, MODULE_SHA, HELPER_SHA

BINARY_SHA='f046e2b89af7a91d6add710fadd2a514dadd4610cb40bd481548ecb5bf6ae132'
DUMP_IRQ_SHA='e7e3740302460069d0e08e2a6ce622ad16179fa37479ffc7fc9fda804e2ceff2'
SCRIPT_SHA='083daf7eff5331994a6ecb8a616721b39d350b0e85a0dbf3c491052d1f6e1bb0'
STREAM_BINARY_SHA='0cd48e428418d149391947f12664ddbd2cca6723593234b43a07e0a0cdfb3544'
DUPLEX_APP_SHA='606d3930dea8221ca7d2193821c2b516e5e449c176eafbb0a374022b7eee4a74'
STREAM_APP_SHA='1cf0fbb97c839b950a9df156c36ba5e64d35504c149720dace7df6115e0af773'
MEDIA_SHA='a95244ae8332bf5758f8e24a34df76bdddbeed74c4a7c58e0a81c48754c9675d'
STATE_SHA='25f097a5ba68d4e61a399b21650c3efe794a8b22161a4d5400bec9fcebfabcb3'


def artifacts():
    pinned={'native_voice_capture':BINARY_SHA,'native_voice_capture.sh':SCRIPT_SHA,
            'native_dump_irq_capture':DUMP_IRQ_SHA,'native_dump_stream_capture':STREAM_BINARY_SHA,'native_dump_stream_gateway.apk':STREAM_APP_SHA,'native_duplex_gateway.apk':DUPLEX_APP_SHA,
            'voice_capture_direction.ko':'d1c3a8668106e9433981fc692c2a896e619207073cf2ebc3641e3f5329dc5360',
            'original_sim_voice.ko':MODULE_SHA,'voice_pcm_play':HELPER_SHA,
            'native_dump_gateway.apk':CANDIDATE_SHA,'check_voice_media.mjs':MEDIA_SHA,
            'phone_call_state.mjs':STATE_SHA,'call_sample_transcription.mjs':'29bb182da1c337773bb52f01accb6ff049068bf1907404a052e4ff7db04c2d09'}
    for name,sha in pinned.items():
        if digest(HERE/name)!=sha:raise RuntimeError('Reviewed voice artifact changed: '+name)
    if BINARY_SHA not in (HERE/'native_voice_capture.sh').read_text():raise RuntimeError('Embedded native identity mismatch')
    if digest(PRIVATE/'gateway-normal.apk')!=ORIGINAL_APP:raise RuntimeError('Ordinary recovery App changed')
    return {**pinned,'gateway-normal.apk':ORIGINAL_APP}


class NativeVoiceDevice(NativeDumpDevice):
    supported_taps={'VOICE_C'}
    def __init__(self,serial,loopback=False,direction=False,analog_isolation=False,gain_isolation=False,record_type=1,dump_irq=False,save_audio=False,register_isolation=False,stream=False,duplex=False,dump_tap='DAC1',dump_ap01=True,reapply_source=None,service_dtmf=False):
        super().__init__(serial,True,False,False,False,True)
        if dump_tap not in ['DAC0','DAC1'] or (dump_tap!='DAC1' and not dump_irq):raise ValueError('Unsupported fixed dump tap')
        self.dump_tap=dump_tap
        if type(dump_ap01) is not bool or (not dump_ap01 and not dump_irq):raise ValueError('Unsupported AP01 comparison')
        self.dump_ap01=dump_ap01
        if reapply_source is None:reapply_source=dump_irq
        if type(reapply_source) is not bool or (reapply_source and not dump_irq):raise ValueError('Source replay requires DUMP IRQ')
        self.reapply_source=reapply_source
        if type(service_dtmf) is not bool or (service_dtmf and not duplex):raise ValueError('Audio digit requires native duplex')
        self.service_dtmf=service_dtmf
        self.require_idle_function_cache_match=False
        self.idle_mdgs=None
        self.loopback=loopback
        self.direction=direction
        self.analog_isolation=analog_isolation
        self.gain_isolation=gain_isolation
        self.idle_gains=None
        self.record_type=record_type
        self.capture_device=16 if dump_irq else 9
        self.save_audio=save_audio
        self.register_isolation=register_isolation
        self.stream=stream
        self.duplex=duplex
        self.guard_seconds=120 if duplex else 90
        self.preparation_budget_seconds=40 if duplex else 25
        self.device.recovery_wait_seconds=self.guard_seconds
        if stream:
            self.candidate_sha=STREAM_APP_SHA
            self.candidate_path=HERE/'native_dump_stream_gateway.apk'
        if duplex:
            self.candidate_sha=DUPLEX_APP_SHA
            self.candidate_path=HERE/'native_duplex_gateway.apk'

    def gains(self):
        rows=self.device.phone.root("tinymix 'ADCL Gain ADCL Capture Volume';tinymix 'ADCR Gain ADCR Capture Volume'").splitlines()
        import re
        expected=['ADCL Gain ADCL Capture Volume','ADCR Gain ADCR Capture Volume']
        if len(rows)!=2:raise RuntimeError('Original analog gains unavailable')
        values=[]
        for name,row in zip(expected,rows):
            m=re.fullmatch(re.escape(name)+r': ([0-7]) \(dsrange 0->7\)',row)
            if not m:raise RuntimeError('Unknown analog gain range')
            values.append(int(m[1]))
        return values

    def voice_closed(self):
        n=self.capture_device
        text=self.device.phone.root('cat /proc/asound/card0/pcm'+str(n)+'c/info; cat /proc/asound/card0/pcm'+str(n)+'c/sub0/status')
        expected='FE_ST_DUMP' if n==16 else 'FE_ST_VOICE_C'
        if '\nid: '+expected+' (*)\n' not in text or text.splitlines()[-1]!='closed':raise RuntimeError('Original capture identity or closed state not confirmed')
        return text

    def mdgs(self):
        names=['VBC DAC0 DSP MDG Set','VBC DAC1 DSP MDG Set','VBC DAC0 AUD MDG Set']
        rows=self.device.phone.root("for name in "+" ".join(__import__('shlex').quote(n) for n in names)+';do tinymix "$name";done').splitlines()
        import re
        values=[]
        if len(rows)!=3:raise RuntimeError('Three digital mute controls not found')
        for name,row in zip(names,rows):
            m=re.fullmatch(re.escape(name)+r': ([01]) ([0-9]{1,4}) \(dsrange 0->8191\)',row)
            if not m or int(m[2])>8191:raise RuntimeError('Unknown digital mute value')
            values.append(m[1]+' '+m[2])
        return values

    def preflight(self):
        state=super().preflight();self.voice_closed();self.idle_mdgs=self.mdgs()
        if self.gain_isolation:self.idle_gains=self.gains()
        return state

    def stage(self,attempt):
        self.stage_app(attempt)
        self.dump_directory='/data/local/tmp/original-sim-native-voice/'+marker(attempt)
        d=self.dump_directory;p=self.device.phone
        p.root('set -eu\nparent=/data/local/tmp/original-sim-native-voice\nif [ ! -e "$parent" ];then mkdir -m 700 "$parent";fi\n[ -d "$parent" ] && [ ! -L "$parent" ] && [ "$(stat -c \'%u:%a\' "$parent")" = 0:700 ]\nmkdir -m 700 '+d+'\nprintf \'%s\\n\' '+marker(attempt)+' > '+d+'/owner')
        helper='native_dump_stream_capture' if self.stream else 'native_dump_irq_capture' if self.capture_device==16 else 'native_voice_capture'
        self.device.upload(d+'/native_voice_capture',(HERE/helper).read_bytes(),True)
        self.device.upload(d+'/capture-device',(str(self.capture_device)+'\n').encode())
        if self.capture_device==16:self.device.upload(d+'/dump-tap',(self.dump_tap+'\n').encode())
        if self.capture_device==16:self.device.upload(d+'/dump-ap01',('AP01_TO_DSP_'+('ENABLE' if self.dump_ap01 else 'DISABLE')+'\n').encode())
        if self.reapply_source:self.device.upload(d+'/source-reapply-permit',(marker(attempt)+'\n').encode())
        self.device.upload(d+'/trial.sh',(HERE/'native_voice_capture.sh').read_bytes(),True)
        profile='DUMP16_IRQ' if self.capture_device==16 else 'VOICE_C'
        self.device.upload(d+'/permit',('attempt='+marker(attempt)+'\nprofile='+profile+'\n').encode())
        if self.duplex:
            for name in ['voice.ko','voice_pcm_play']:
                source='original_sim_voice.ko' if name=='voice.ko' else name
                self.device.upload(self.device.directory+'/'+name,(HERE/source).read_bytes(),name=='voice_pcm_play')
            self.device.upload(d+'/duplex-permit',(marker(attempt)+'\n').encode())
        if self.stream:
            self.device.upload(d+'/stream-permit',(marker(attempt)+'\n').encode())
            config='/data/user/0/com.callagent.gateway/files/native-capture-route.properties'
            claim='/data/user/0/com.callagent.gateway/files/native-capture-route.claimed'
            if p.root('if [ -e '+config+' ] || [ -e '+claim+' ];then echo occupied;fi'):raise RuntimeError('Native capture already provisioned')
            self.device.upload(config,('attempt='+marker(attempt)+'\n').encode())
            p.root('chown 10145:10145 '+config+';restorecon -F '+config)
        if self.register_isolation:self.device.upload(d+'/register-permit',(marker(attempt)+':ANA2078\n').encode())
        if self.save_audio:self.device.upload(d+'/audio-sample-permit',(marker(attempt)+'\n').encode())
        self.device.upload(d+'/digital-mute-permit',(marker(attempt)+'\n').encode())
        if self.loopback:self.device.upload(d+'/loopback-permit',(marker(attempt)+':ADC0_DAC1_VBCIF\n').encode())
        if self.direction:
            self.device.upload(d+'/direction.ko',(HERE/'voice_capture_direction.ko').read_bytes())
            self.device.upload(d+'/direction-permit',(marker(attempt)+':CAPTURE620\n').encode())
            self.device.upload(d+'/direction-type',(str(self.record_type)+'\n').encode())
        if self.idle_mics is None:raise RuntimeError('Idle analog values not available')
        if self.analog_isolation:
            self.device.upload(d+'/input-permit',(marker(attempt)+':ANALOG\n').encode())
            for i,value in enumerate(self.idle_mics):self.device.upload(d+'/input-idle-'+str(i),(str(value)+'\n').encode())
        if self.gain_isolation:
            self.device.upload(d+'/gain-permit',(marker(attempt)+':GAIN0\n').encode())
            for i,value in enumerate(self.idle_gains):self.device.upload(d+'/gain-idle-'+str(i),(str(value)+'\n').encode())
        if self.idle_mdgs is None:raise RuntimeError('Idle digital mute states missing')
        for i,value in enumerate(self.idle_mdgs):self.device.upload(d+'/mdg-idle-'+str(i),(value+'\n').encode())

    def install(self):
        super().install()
        if self.duplex:
            card=self.device.register(self.device.attempt)
            self.device.provision(self.device.attempt,card,candidate_sha=self.candidate_sha)
            self.device.app_pid=self.device.phone.root('pidof com.callagent.gateway')

    def collect(self):
        if not self.owns_dump():return {'owned':False}
        result={name:self.device.phone.root('if [ -f '+self.dump_directory+'/'+name+' ];then head -c 16384 '+self.dump_directory+'/'+name+';fi') for name in ['statistics.jsonl','helper-error.log','guardian.log','direction-result.json']}
        if self.duplex:result['duplex']=self.device.collect()
        source=self.dump_directory+'/audio.pcm'
        if self.save_audio and self.device.phone.root('if [ -f '+source+' ];then echo present;fi')=='present':
            size=int(self.device.phone.root('stat -c %s '+source))
            if not 0<=size<=3840000:raise RuntimeError('Sample exceeds capture bound')
            # exec-out has different argument quoting from adb shell: a quoted
            # su command can succeed with only a shell error on stdout. Use the
            # established root shell transport and validate bounded base64.
            encoded=self.device.phone.root('base64 '+source,25)
            if len(encoded)>5300000:raise RuntimeError('Encoded sample exceeds capture bound')
            data=base64.b64decode(''.join(encoded.split()),validate=True)
            if len(data)!=size:raise RuntimeError('Incomplete sample transfer')
            target=PRIVATE/('native-dump-sample-'+marker(self.device.attempt)+'.pcm')
            temporary=None
            try:
                with tempfile.NamedTemporaryFile(dir=PRIVATE,delete=False) as out:
                    temporary=out.name;out.write(data);out.flush();os.fsync(out.fileno())
                if digest(temporary)!=self.device.phone.root('sha256sum '+source).split()[0]:raise RuntimeError('Sample digest mismatch')
                os.replace(temporary,target)
            finally:
                if temporary is not None and os.path.exists(temporary):os.unlink(temporary)
            result['sample']={'path':str(target),'bytes':size,'sha256':digest(target),'rate':48000,'channels':2,'audioSaved':size>0}
        return result

    def restore(self):
        errors=[]
        try:
            if self.owns_dump():
                script=self.dump_directory+'/trial.sh'
                if self.device.phone.root('sha256sum '+script).split()[0]!=SCRIPT_SHA:raise RuntimeError('Unknown recovery script; preserve stage')
                self.device.phone.root('/system/bin/sh '+script+' --recover-now '+marker(self.device.attempt),15)
            self.voice_closed()
        except BaseException as error:errors.append(error)
        try:self.device.recover(self.candidate_sha)
        except BaseException as error:errors.append(error)
        if errors:raise RuntimeError('PCM9 or ordinary App restoration unconfirmed') from errors[0]

    def final_state(self):
        state=super().final_state();state['voiceCapture']=self.voice_closed()
        if self.device.phone.root('if [ -d /sys/module/voice_capture_direction ];then echo present;fi'):raise RuntimeError('Direction module still present')
        # These driver getters are cached/uninitialized at a cold idle boot.
        # trial.sh verifies restoration of controls it actually writes.
        # Observe subsequent stock-HAL initialization instead of rewriting
        # unrelated mute or Function fields to an earlier cache value.
        state['idleDigitalMuteCache']=self.mdgs()
        state['precallDigitalMuteCache']=self.idle_mdgs
        if self.capture_device==16:
            state['adc0Source']=self.source_baseline()
            state['ap01RecordRoute']=self.ap01_baseline()
        if self.gain_isolation and self.gains()!=self.idle_gains:raise RuntimeError('Idle analog gains not restored')
        return state

    def cleanup(self):
        self.final_state()
        if self.owns_dump():
            d=self.dump_directory;p=self.device.phone
            if p.root('if [ -f '+d+'/guardian-started ];then echo started;fi'):
                deadline=time.monotonic()+24
                while p.root('if [ -f '+d+'/guardian-done ];then echo done;fi')!='done':
                    if time.monotonic()>=deadline:raise RuntimeError('Voice guardian not terminal; preserve stage')
                    time.sleep(1)
            names=['native_voice_capture','trial.sh','owner','permit','digital-mute-permit','capture.claimed','helper.pid','statistics.jsonl','helper-error.log','guardian.log','guardian-started','guardian-cancelled','guardian-done','voice-owner','mdg-changed']
            names+=['capture-device','dump-tap','dump-ap01','source-reapply-permit','dump-changed','stream-permit','duplex-permit','duplex-owner']
            names+=['audio-sample-permit','audio.pcm','register-permit','register-active','register-changed']
            names+=['mdg-'+kind+'-'+str(i) for kind in ['active','idle'] for i in range(3)]
            names+=['loopback-permit','route-changed','route-active-adc','route-active-source']
            names+=['direction.ko','direction-permit','direction-type','direction-requested','direction-result.json']
            names+=['input-permit','input-changed']+['input-'+kind+'-'+str(i) for kind in ['active','idle'] for i in range(4)]
            names+=['gain-permit','gain-changed']+['gain-'+kind+'-'+str(i) for kind in ['active','idle'] for i in range(2)]
            if any(name not in names for name in p.root('ls -1A '+d).splitlines()):raise RuntimeError('Unknown stage entries; preserve owner')
            p.root('set -eu\nrm -f '+' '.join(d+'/'+name for name in names)+'\nrmdir '+d)
        self.device.cleanup()


class NativeDuplexServer(Server):
    """Existing owned header transaction, restored even on coordinator failure."""
    header_attempt=None
    def arm(self,attempt):
        self.header_attempt=attempt
        self.patch_header(attempt)
        return super().arm(attempt)
    def inspect(self,expected_sha=None):
        expected=SERVER_SHA
        if self.header_attempt is not None:
            current=self.root('sha256sum /etc/asterisk/extensions.conf').split()[0]
            if current not in (SERVER_SHA,PATCHED_SERVER_SHA):raise RuntimeError('Foreign duplex dialplan')
            expected=current
        state=super().inspect(expected)
        limits=self.root("asterisk -rx 'pjsip show endpoint remote' | sed -n '/^ rtp_timeout /p'; asterisk -rx 'pjsip show endpoint gsmgateway' | sed -n '/^ rtp_timeout /p'")
        if len(limits.splitlines())!=2 or any(line.split(':')[-1].strip()!='60' for line in limits.splitlines()):raise RuntimeError('Owned RTP inactivity limits must be60s before duplex check')
        return {**state,'rtpInactivitySeconds':60}
    def __exit__(self,*args):
        try:
            if self.header_attempt is not None:
                self.restore_header(self.header_attempt)
                super().inspect(SERVER_SHA)
        finally:
            super().__exit__(*args)


class NativeVoiceMedia(CaptureMedia):
    modes={'VOICE_C':'--authorized-native-voice-service'}
    result_key='nativeVoiceDiagnostic'
    def __init__(self,device,record):
        super().__init__('VOICE_C');self.path=PRIVATE/'native-voice-media.jsonl';self.device=device;self.record=record
    def __call__(self,attempt):
        if self.device.stream:self.environment={'ORIGINAL_SIM_CAPTURE_STREAM_ATTEMPT':attempt}
        if self.device.service_dtmf:self.environment['ORIGINAL_SIM_NATIVE_DTMF_ATTEMPT']=attempt
        result=super().__call__(attempt)
        if result.get('clientGeneratedTone') is not self.device.service_dtmf:raise RuntimeError('Generated audio differs from selected10010 comparison')
        starts=[r for r in result.get('nativeVoiceResult',{}).get('rows',[]) if r.get('phase')=='native-dump-started']
        if len(starts)!=1 or starts[0].get('device')!=self.device.capture_device:raise RuntimeError('Capture endpoint mismatch')
        if self.device.capture_device==16:
            controls=[r for r in result.get('nativeVoiceResult',{}).get('rows',[]) if r.get('phase')=='native-voice-controls']
            expected={'dumpPoint':'DUMP_POS_'+self.device.dump_tap+'_E','adc0':'ADC_IN_'+self.device.dump_tap,
                      'ap01':'AP01_TO_DSP_'+('ENABLE' if self.device.dump_ap01 else 'DISABLE')}
            if len(controls)!=3 or any(r.get(k)!=v for r in controls for k,v in expected.items()):raise RuntimeError('Observed capture route differs from selected comparison')
            result['analogIsolationAssessment']=assess_analog_isolation(result.get('nativeVoiceResult',{}).get('rows',[]))
        if result.get('recordingSaved') is not (self.device.save_audio or self.device.stream):raise RuntimeError('Sample persistence does not match selected mode')
        if self.device.direction:
            rows=result.get('nativeVoiceResult',{}).get('rows',[])
            if len([r for r in rows if r.get('phase')=='native-voice-direction' and r.get('bytes')==620 and r.get('transportResult')==0 and r.get('recordType')==self.device.record_type and r.get('tailRestored') is True and r.get('restored') is True])!=1:
                raise RuntimeError('Owned direction startup or module restoration not confirmed')
        if self.device.stream:
            rows=result.get('nativeVoiceResult',{}).get('rows',[])
            sent=[r for r in rows if r.get('phase')=='native-capture-stream-finished']
            end=next(r for r in rows if r.get('phase')=='native-dump-finished')
            if len(sent)!=1 or sent[0].get('bytes')!=end['frames']*4:raise RuntimeError('Native stream transfer incomplete')
            if result.get('peakRms',0)<0.01:raise RuntimeError('No decoded native capture signal reached browser')
        if self.device.duplex:
            evidence=self.device.device.collect()
            props=dict(line.split('=',1) for line in evidence.get('nativeResult','').splitlines() if '=' in line)
            wanted={'attempt':marker(attempt),'local_passed':'true','helper_terminal':'true','native_error':'0','native_accepted_frames':'80000','native_drained':'true','cleanup_error':'0','helper_exit':'0','pipe_accepted_frames':'80000','pipe_failure':'none'}
            if any(props.get(k)!=v for k,v in wanted.items()):raise RuntimeError('Concurrent native uplink did not drain cleanly')
            result['concurrentNativeUplink']=evidence
        return result
    def close(self):
        try:return super().close()
        finally:self.record('native-voice-device-evidence',result=self.device.collect())


def assess_analog_isolation(rows):
    """Use complete isolated bins only. Signal presence is not source proof."""
    isolated=[r for r in rows if r.get('phase')=='native-voice-controls' and r.get('point')=='isolated' and r.get('kind')=='analog-register']
    ended=[r for r in rows if r.get('phase')=='native-voice-isolation-end']
    result={'intervalVerified':False,'fullSeconds':[],'rms':[],'freshFrames':[],
            'allZero':None,'sustainedSignal':False,'sourceVerified':False}
    if len(isolated)!=1 or len(ended)!=1:return result
    try:start=float(isolated[0]['uptime'])*1000+20;end=float(ended[0]['uptime'])*1000-20
    except (KeyError,TypeError,ValueError):return result
    if not start<end:return result
    bins=[r for r in rows if r.get('phase')=='native-dump-energy' and
          isinstance(r.get('startedUptimeMs'),int) and isinstance(r.get('uptimeMs'),int) and
          start<=r['startedUptimeMs']<r['uptimeMs']<=end and r.get('frames',0)>=45600]
    result.update(intervalVerified=True,fullSeconds=[r['second'] for r in bins],rms=[r['rms'] for r in bins],freshFrames=[r['frames'] for r in bins])
    if bins:
        result['allZero']=all(r['rms']==0 for r in bins)
        result['sustainedSignal']=len(bins)>=2 and all(r['rms']>.01 for r in bins)
    return result


def valid_voice_measurement(value,tap):
    if tap!='VOICE_C' or not isinstance(value,dict):return False
    expected={'nativeVoiceDiagnostic':True,'experimentCompleted':True,'cellularActiveVerified':True,
              'realMicrophone':False,
              'independentCellularDownlinkVerified':False,'intelligibleVoiceVerified':False,'fullDuplexVerified':False}
    if any(value.get(k) is not v for k,v in expected.items()):return False
    digit=value.get('nativeServiceAudioDigit')
    if value.get('clientGeneratedTone') is True:
        if not isinstance(digit,dict) or digit.get('ok') is not True or digit.get('digit')!='1' or digit.get('method')!='in-band-pcm' or digit.get('durationMs')!=250 or digit.get('frequencies')!=[697,1209]:return False
    elif value.get('clientGeneratedTone') is not False or digit is not None:return False
    if any(type(value.get(k)) is not int or value[k]!=1 for k in ['realSimCalls','dialActions']):return False
    hangup=value.get('hangupVerification',{})
    if hangup.get('cellularIdleVerified') is not True or hangup.get('sipTerminationConfirmed') is not True:return False
    result=value.get('nativeVoiceResult',{})
    if result.get('ok') is not True or not isinstance(result.get('rows'),list):return False
    ends=[r for r in result['rows'] if isinstance(r,dict) and r.get('phase')=='native-dump-finished']
    if len(ends)!=1:return False
    end=ends[0]
    starts=[r for r in result['rows'] if r.get('phase')=='native-dump-started']
    if len(starts)!=1 or starts[0].get('device') not in [9,16]:return False
    dump=starts[0]['device']==16;rate=48000 if dump else 8000;channels=2 if dump else 1
    saved=end.get('audioSaved')
    if type(saved) is not bool or value.get('recordingSaved') is not (saved or value.get('remoteRecordingSaved') is True) or (saved and (not dump or end.get('sampleBytes')!=end.get('frames',-1)*channels*2)):return False
    return all(type(end.get(k)) is int and end[k]==v for k,v in {'result':0,'cleanupError':0,'bins':10,'configuredRate':rate,'channels':channels,'periodFrames':960,'bufferPeriods':2}.items()) and end.get('access')=='mmap-irq' and end.get('voiceVerified') is False and end.get('clockVerified') is False and type(end.get('frames')) is int and 0<end['frames']<=rate*20 and type(end.get('captureElapsedMs')) is int and 10000<=end['captureElapsedMs']<=10200


def summarize(rows):
    path=PRIVATE/'native-voice-trial-result.json'
    prior=json.loads(path.read_text()) if path.exists() else {'attempts':[]}
    ev=next((r['result'] for r in rows if r['phase']=='native-voice-device-evidence'),{})
    media=next((r['result'] for r in rows if r['phase']=='capture-media-evidence'),[])
    active=any(r.get('activeVerified') is True or r.get('cellularActiveVerified') is True for r in media)
    item={'attempt':rows[0]['attempt'],'phases':[r['phase'] for r in rows],'artifacts':rows[0].get('artifacts'),
          'deviceEvidence':ev,'media':media,'actual10010Calls':int(active),'restored':any(r['phase']=='final-state-confirmed' for r in rows),
          'completed':any(r['phase']=='capture-trial-finished' for r in rows) and rows[-1]['phase'] in ['capture-trial-finished','duplex-server-restored'],'terminal':rows[-1],
          'independentCellularDownlinkVerified':False,'fullDuplexVerified':False,'audioSaved':ev.get('sample',{}).get('audioSaved',False) or any(r.get('recordingSaved') is True for r in media)}
    prior['attempts'].append(item);prior['updatedAt']=datetime.datetime.now().astimezone().isoformat()
    temporary=path.with_suffix('.json.tmp');temporary.write_text(json.dumps(prior,ensure_ascii=False,indent=2)+'\n');temporary.chmod(0o600);temporary.replace(path)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--execute',action='store_true');parser.add_argument('--attempt')
    parser.add_argument('--loopback',action='store_true',help='Before PCM9 startup select ADC0 DAC1 with VBCIF; restore after close')
    parser.add_argument('--direction',action='store_true',help='One owned scene13 startup with appended downlink type; restore original call instruction')
    parser.add_argument('--analog-isolation',action='store_true',help='With --direction, isolate physical analog inputs while preserving playback')
    parser.add_argument('--gain-isolation',action='store_true',help='Reduce two analog PGA gains without disconnecting DAPM paths')
    parser.add_argument('--record-type',type=int,choices=[1,2],default=1,help='Explicit direction:1 downlink,2 uplink calibration; requires --direction')
    parser.add_argument('--dump-irq',action='store_true',help='Fixed PCM16 DAC1_E/VBCIF/AP01 with IRQ and clock-preserving gain comparison')
    parser.add_argument('--duplex',action='store_true',help='Run frozen native uplink concurrently after capture connects')
    parser.add_argument('--dump-tap',choices=['DAC0','DAC1'],default='DAC1',help='Fixed native dump source; compare real downlink routing under analog isolation')
    parser.add_argument('--dump-direct',action='store_true',help='Keep AP01_TO_DSP_DISABLE rather than enabling the extra AP-to-DSP capture path')
    parser.add_argument('--dump-reapply-source',action=argparse.BooleanOptionalAction,default=None,help='Reissue source after PCM startup; enabled by default for DUMP IRQ, disable only for causal control')
    parser.add_argument('--service-audio-digit',action='store_true',help='Send one in-band digit1 to the owned10010 call after native playback is RUNNING')
    parser.add_argument('--stream',action='store_true',help='Feed fixed native capture through App G.722 RTP to remote browser')
    parser.add_argument('--register-isolation',action='store_true',help='Keep DAPM clock demand but clear SC2730 ANA_CDC1 microphone connections briefly')
    parser.add_argument('--save-test-audio',action='store_true',help='Retain bounded10010 PCM privately for local intelligibility verification; DUMP IRQ only')
    args=parser.parse_args()
    if args.dump_reapply_source is None:args.dump_reapply_source=args.dump_irq
    if args.loopback and args.direction:parser.error('Use one causal comparison per trial')
    if args.analog_isolation and not args.direction:parser.error('Analog comparison requires the direction backend')
    if args.gain_isolation and (args.analog_isolation or args.loopback):parser.error('Gain comparison uses original routing and no input disconnection')
    if args.record_type!=1 and not args.direction:parser.error('Explicit selector requires direction backend')
    if args.dump_irq and ((args.gain_isolation==args.register_isolation) or args.direction or args.loopback or args.analog_isolation):parser.error('DUMP IRQ requires exactly one gain/register comparison')
    if args.register_isolation and not args.dump_irq:parser.error('Register comparison requires DUMP IRQ')
    if args.stream and not args.dump_irq:parser.error('Native stream requires DUMP IRQ')
    if args.dump_tap!='DAC1' and not args.dump_irq:parser.error('Alternate tap requires DUMP IRQ')
    if args.dump_direct and not args.dump_irq:parser.error('Direct comparison requires DUMP IRQ')
    if args.dump_reapply_source and not args.dump_irq:parser.error('Source replay requires DUMP IRQ')
    if args.duplex and not args.stream:parser.error('Duplex requires native stream')
    if args.service_audio_digit and not args.duplex:parser.error('Service audio digit requires duplex')
    if args.save_test_audio and not args.dump_irq:parser.error('Test audio saving requires fixed DUMP IRQ profile')
    if args.execute and (os.environ.get('ORIGINAL_SIM_NATIVE_VOICE_AUTHORIZED')!='yes' or not args.attempt):parser.error('Project authorization marker and fresh UUID required')
    if args.execute:marker(args.attempt)
    journal=PRIVATE/'native-voice-execution.jsonl'
    with (PRIVATE/'native-voip-trial.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        reviewed=artifacts();device=NativeVoiceDevice('S8090S00402142011746',args.loopback,args.direction,args.analog_isolation,args.gain_isolation,args.record_type,args.dump_irq,args.save_test_audio,args.register_isolation,args.stream,args.duplex,args.dump_tap,not args.dump_direct,args.dump_reapply_source,args.service_audio_digit);before=device.preflight()
        if not args.execute:print(json.dumps({'executed':False,'pcmOpened':False,'phone':before,'artifacts':reviewed}));return
        require_fresh_attempt(args.attempt)
        if journal.exists() and args.attempt in journal.read_text():raise RuntimeError('Attempt already reserved; no duplicate')
        rows=[]
        def record(phase,**fields):
            row={'time':datetime.datetime.now().astimezone().isoformat(),'attempt':args.attempt,'phase':phase,**fields};rows.append(row)
            with journal.open('a') as out:journal.chmod(0o600);out.write(json.dumps(row,ensure_ascii=False)+'\n');out.flush();os.fsync(out.fileno())
            print(json.dumps({k:v for k,v in row.items() if k not in ['result','evidence']}),flush=True)
        record('native-voice-project-authorized',artifacts=reviewed,loopback=args.loopback,direction=args.direction,analogIsolation=args.analog_isolation,gainIsolation=args.gain_isolation,registerIsolation=args.register_isolation,recordType=args.record_type,captureDevice=device.capture_device,saveTestAudio=args.save_test_audio,stream=args.stream,duplex=args.duplex,dumpTap=args.dump_tap,dumpAp01=not args.dump_direct,reapplySource=args.dump_reapply_source,serviceAudioDigit=args.service_audio_digit)
        password=getpass.getpass('SSH password (not stored): ')
        try:
            selected_server=NativeDuplexServer(password) if args.duplex else Server(password)
            with selected_server as server:
                password=None
                coordinate(device,server,args.attempt,'VOICE_C',NativeVoiceMedia(device,record),record,validate=valid_voice_measurement)
            if args.duplex:record('duplex-server-restored',serverSha256=SERVER_SHA)
        except BaseException as error:
            if args.duplex:record('duplex-trial-failed',failure=type(error).__name__,fullDuplexVerified=False)
            raise
        finally:summarize(rows)


if __name__=='__main__':main()
