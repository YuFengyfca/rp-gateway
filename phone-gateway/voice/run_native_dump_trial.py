#!/usr/bin/env python3
"""Read-only by default. Existing PCM16 capture requires separate human consent."""
import argparse
import datetime
import fcntl
import getpass
import json
import os
import shlex
import time
from run_capture_loopback_trial import CaptureDevice, CaptureMedia, coordinate, require_fresh_attempt
from run_native_pcm_trial import HERE, PRIVATE, ORIGINAL_APP, Server, digest, marker

CANDIDATE_SHA='023607dcb02cb8a777c6479140710ed43116fd7274ada579dcfd82705645b5b4'
BINARY_SHA = 'a55e43d40636112bf935b3748ce3bb183a6c7e10cf9ceece7f47dab3a69cd0cb'
SCRIPT_SHA = '61c47dfc6fe4cd2098c171e5d6d398535c979c2da953fa6861201e894c559a51'
MEDIA_SHA = 'ffd2181217157e5a0773696f7c250dac1365ba399e38414f0e3f0bb6e60d1fb9'
STATE_SHA = 'b206e417d49d210ab51612ac9e1d87f1e1ca210d1729c8cb07880dbb48c25822'


def artifacts():
    paths={'native_dump_gateway.apk':CANDIDATE_SHA,'native_dump_capture':BINARY_SHA,
           'native_dump_capture.sh':SCRIPT_SHA,'check_voice_media.mjs':MEDIA_SHA,'phone_call_state.mjs':STATE_SHA}
    for name,sha in paths.items():
        if digest(HERE/name)!=sha:raise RuntimeError('Reviewed native dump artifact changed: '+name)
    binding='[ "$(sha256sum "$helper" | cut -d\' \' -f1)" = '+BINARY_SHA+' ] || exit 2'
    if (HERE/'native_dump_capture.sh').read_text().splitlines().count(binding)!=1:
        raise RuntimeError('Native helper identity binding mismatch; no phone access')
    if digest(PRIVATE/'gateway-normal.apk')!=ORIGINAL_APP:
        raise RuntimeError('Ordinary App recovery identity changed')
    paths['gateway-normal.apk']=ORIGINAL_APP
    return paths


class NativeDumpDevice(CaptureDevice):
    candidate_sha=CANDIDATE_SHA
    candidate_path=HERE/'native_dump_gateway.apk'

    def __init__(self,serial,microphone_isolation=False,dac1_upstream=False,vbcif_source=False,ap01_route=False,analog_mic=False):
        super().__init__(serial)
        self.dump_directory=None
        self.microphone_isolation=microphone_isolation
        self.idle_mics=None
        self.dac1_upstream=dac1_upstream
        self.vbcif_source=vbcif_source
        self.ap01_route=ap01_route
        self.analog_mic=analog_mic
        self.idle_functions=None

    def loop_baseline(self):
        text=self.device.phone.root('tinymix VBC_MUX_LOOP_DAC1; tinymix VBC_MUX_LOOP_DAC0_DAC1; tinymix VBC_MUX_ADC1; tinymix VBC_MUX_ADC2; tinymix VBC_MUX_ADC3')
        lines=text.splitlines()
        if len(lines)!=5 or '>DAC1_MIXER_OUT ' not in lines[0] or '>DAC0_DAC1_SEL_DAC1 ' not in lines[1] or any('>ADC_IN_IIS0_ADC ' not in line for line in lines[2:4]) or '>ADC_IN_DAC0 ' not in lines[4]:
            raise RuntimeError('Original dormant DAC1 loop branch not confirmed')
        return text

    def microphones(self):
        names=(['ADCL Mixer MainMICADCL Switch','ADCR Mixer AuxMICADCR Switch','ADCL Mixer HPMICADCL Switch','ADCR Mixer HPMICADCR Switch'] if self.analog_mic else ['Mic Function','Aux Mic Function','HP Mic Function','DMic Function'])
        raw=self.device.phone.root("for name in "+" ".join(shlex.quote(name) for name in names)+'; do tinymix "$name"; done').splitlines()
        if len(raw)!=4:raise RuntimeError('Four physical microphone controls not confirmed')
        values=[]
        for name,line in zip(names,raw):
            if line==name+': On':values.append(1)
            elif line==name+': Off':values.append(0)
            else:raise RuntimeError('Unknown microphone state')
        return values

    def dump_baseline(self):
        p=self.device.phone
        text=p.root("tinymix VBC_DUMP_POS; tinymix 'S_VBC_DUMP SWITCH'; tinymix VBC_MUX_AUDRCD01; cat /proc/asound/card0/pcm0c/sub0/status; cat /proc/asound/card0/pcm16c/sub0/status")
        if '>DUMP_POS_DAC0_E ' not in text or 'S_VBC_DUMP SWITCH: Off' not in text or '>AUDRCD_IN_ADC0 ' not in text or text.splitlines()[-2:]!=['closed','closed']:
            raise RuntimeError('Original dump route and closed PCM0/16 not confirmed')
        return text

    def source_baseline(self):
        text=self.device.phone.root('tinymix VBC_MUX_ADC0_SOURCE')
        if '>ADC_SOURCE_IIS ' not in text:raise RuntimeError('Original ADC0 source not confirmed')
        return text

    def ap01_baseline(self):
        text=self.device.phone.root('tinymix VBC_MUX_AP01_DSP_RCD')
        if '>AP01_TO_DSP_DISABLE ' not in text:raise RuntimeError('Original AP01 record route not confirmed')
        return text

    def preflight(self):
        state=super().preflight();self.dump_baseline()
        if '\nid: FE_ST_DUMP (*)\n' not in self.device.phone.root('cat /proc/asound/card0/pcm16c/info'):
            raise RuntimeError('Fixed existing DUMP endpoint not confirmed')
        if self.microphone_isolation:self.idle_mics=self.microphones()
        if self.analog_mic:
            self.idle_functions=self.device.phone.root("for name in 'Mic Function' 'Aux Mic Function' 'HP Mic Function' 'DMic Function'; do tinymix \"$name\"; done")
            if self.idle_functions!='Mic Function: Off\nAux Mic Function: Off\nHP Mic Function: Off\nDMic Function: On':raise RuntimeError('Original Function baseline not confirmed')
        if self.dac1_upstream:self.loop_baseline()
        if self.vbcif_source or self.ap01_route:self.source_baseline()
        if self.ap01_route:self.ap01_baseline()
        return state

    def stage(self,attempt):
        self.stage_app(attempt)
        self.dump_directory='/data/local/tmp/original-sim-native-dump/'+marker(attempt)
        p=self.device.phone;d=self.dump_directory
        p.root('set -eu\nparent=/data/local/tmp/original-sim-native-dump\nif [ ! -e "$parent" ]; then mkdir -m 700 "$parent"; fi\n[ -d "$parent" ] && [ ! -L "$parent" ] && [ "$(stat -c \'%u:%a\' "$parent")" = 0:700 ]\nmkdir -m 700 '+d+'\nprintf \'%s\\n\' '+marker(attempt)+' > '+d+'/owner')
        self.device.upload(d+'/native_dump_capture',(HERE/'native_dump_capture').read_bytes(),True)
        self.device.upload(d+'/trial.sh',(HERE/'native_dump_capture.sh').read_bytes(),True)
        self.device.upload(d+'/permit',('attempt='+marker(attempt)+'\ntap=DAC1\n').encode())
        if self.microphone_isolation:
            if self.idle_mics is None:raise RuntimeError('Idle microphone recovery baseline missing')
            for index,value in enumerate(self.idle_mics):self.device.upload(d+'/mic-idle-'+str(index),(str(value)+'\n').encode())
            self.device.upload(d+'/mic-permit',(marker(attempt)+'\n').encode())
        if self.dac1_upstream:self.device.upload(d+'/dac1-v1-permit',(marker(attempt)+'\n').encode())
        if self.vbcif_source:self.device.upload(d+'/vbcif-permit',(marker(attempt)+'\n').encode())
        if self.ap01_route:self.device.upload(d+'/ap01-permit',(marker(attempt)+'\n').encode())
        if self.analog_mic:self.device.upload(d+'/analog-mic-permit',(marker(attempt)+'\n').encode())

    def owns_dump(self):
        if not self.dump_directory:return False
        return self.device.phone.root('if [ -f '+self.dump_directory+'/owner ]; then cat '+self.dump_directory+'/owner; fi')==marker(self.device.attempt)

    def collect(self):
        if not self.owns_dump():return {'owned':False}
        result={}
        for name in ['statistics.jsonl','helper-error.log','guardian.log','admission.log','capture-admission.log']:
            result[name]=self.device.phone.root('if [ -f '+self.dump_directory+'/'+name+' ]; then head -c 16384 '+self.dump_directory+'/'+name+'; fi')
        return result

    def restore(self):
        errors=[]
        try:
            if self.owns_dump():
                script=self.dump_directory+'/trial.sh'
                exists=self.device.phone.root('if [ -f '+script+' ]; then echo present; fi')
                if exists:
                    if self.device.phone.root('sha256sum '+script).split()[0]!=SCRIPT_SHA:raise RuntimeError('Unknown recovery script; retain stage')
                    self.device.phone.root('/system/bin/sh '+script+' --recover-now '+marker(self.device.attempt),15)
                self.dump_baseline()
        except BaseException as error:errors.append(error)
        try:self.device.recover(self.candidate_sha)
        except BaseException as error:errors.append(error)
        if errors:raise RuntimeError('Native dump or ordinary App restoration unconfirmed') from errors[0]

    def final_state(self):
        state=super().final_state();state['dumpRoute']=self.dump_baseline()
        if self.microphone_isolation:
            current=self.microphones()
            if current!=self.idle_mics:raise RuntimeError('Idle microphone baseline not restored')
            state['microphones']=current
        if self.dac1_upstream:state['dac1Loop']=self.loop_baseline()
        if self.vbcif_source or self.ap01_route:state['adc0Source']=self.source_baseline()
        if self.ap01_route:state['ap01RecordRoute']=self.ap01_baseline()
        if self.analog_mic:
            actual=self.device.phone.root("for name in 'Mic Function' 'Aux Mic Function' 'HP Mic Function' 'DMic Function'; do tinymix \"$name\"; done")
            if getattr(self,'require_idle_function_cache_match',True) and actual!=self.idle_functions:raise RuntimeError('Function switches changed during analog-only isolation')
            state['microphoneFunctions']=actual
        return state

    def cleanup(self):
        self.final_state()
        if self.owns_dump():
            d=self.dump_directory;p=self.device.phone
            if p.root('if [ -f '+d+'/guardian-started ]; then echo started; fi'):
                until=time.monotonic()+12
                while p.root('if [ -f '+d+'/guardian-done ]; then echo done; fi')!='done':
                    if time.monotonic()>=until:raise RuntimeError('Native dump guardian terminal state not confirmed')
                    time.sleep(1)
            names=['native_dump_capture','trial.sh','owner','permit','capture.claimed','helper.pid','statistics.jsonl','helper-error.log','guardian.log','guardian-started','guardian-cancelled','guardian-done','admission.log','capture-admission.log','voice-owner']
            names+=['mic-permit','mic-changed','dac1-v1-permit','vbcif-permit','source-changed','ap01-permit','ap01-changed','analog-mic-permit']+['mic-'+kind+'-'+str(index) for kind in ['idle','active'] for index in range(4)]
            actual=p.root('ls -1A '+d).splitlines()
            if any(name not in names for name in actual):raise RuntimeError('Unknown native dump stage entry; preserve owner and files')
            p.root('set -eu\nrm -f '+' '.join(d+'/'+name for name in names)+'\nrmdir '+d)
        self.device.cleanup()


class NativeDumpMedia(CaptureMedia):
    modes={'DAC1':'--authorized-native-dump-service'}
    result_key='nativeDumpDiagnostic'
    def __init__(self,device,record):
        super().__init__('DAC1');self.path=PRIVATE/'native-dump-media.jsonl'
        self.device=device;self.record=record
        if device is not None and device.microphone_isolation:self.modes={'DAC1':'--authorized-native-dump-mic-service'}
        if device is not None and getattr(device,'dac1_upstream',False):self.modes={'DAC1':'--authorized-native-dump-mic-v1-service'}
        if device is not None and getattr(device,'vbcif_source',False):self.modes={'DAC1':'--authorized-native-dump-mic-vbcif-service'}
        if device is not None and getattr(device,'ap01_route',False):self.modes={'DAC1':'--authorized-native-dump-mic-vbcif-ap01-service' if device.vbcif_source else '--authorized-native-dump-mic-ap01-service'}
        if device is not None and getattr(device,'analog_mic',False):self.modes={'DAC1':'--authorized-native-dump-analog-mic-vbcif-ap01-service'}
    def close(self):
        try:return super().close()
        finally:self.record('native-dump-device-evidence',result=self.device.collect())


def valid_native_dump(value,tap):
    if tap!='DAC1' or not isinstance(value,dict):return False
    for key,expected in {'nativeDumpDiagnostic':True,'experimentCompleted':True,'cellularActiveVerified':True,
        'clientGeneratedTone':False,'realMicrophone':False,'recordingSaved':False,
        'independentCellularDownlinkVerified':False,'intelligibleVoiceVerified':False,'fullDuplexVerified':False}.items():
        if value.get(key) is not expected:return False
    if type(value.get('realSimCalls')) is not int or value['realSimCalls']!=1 or type(value.get('dialActions')) is not int or value['dialActions']!=1:return False
    native=value.get('nativeDumpResult');hangup=value.get('hangupVerification')
    if not isinstance(native,dict) or native.get('ok') is not True or not isinstance(native.get('rows'),list) or not isinstance(hangup,dict):return False
    if hangup.get('cellularIdleVerified') is not True or hangup.get('sipTerminationConfirmed') is not True:return False
    if not 1 <= len(native['rows']) <= 32 or any(not isinstance(r,dict) for r in native['rows']):return False
    ends=[r for r in native['rows'] if r.get('phase')=='native-dump-finished']
    if len(ends)!=1:return False
    end=ends[0]
    return all(type(end.get(key)) is int and end[key]==expected for key,expected in
               {'result':0,'cleanupError':0,'configuredRate':48000,'channels':2,'periodFrames':960,'bufferPeriods':2}.items()) and end.get('access')=='mmap-noirq' and type(end.get('frames')) is int and 0<end['frames']<=576000 and end.get('clockVerified') is False and end.get('audioSaved') is False and end.get('voiceVerified') is False


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--execute',action='store_true');parser.add_argument('--attempt')
    parser.add_argument('--microphone-isolation',action='store_true',help='Separate microphone-isolation approval required for execution')
    parser.add_argument('--dac1-upstream',action='store_true',help='Same DAC1 channel at its dormant V1 mixer tap')
    parser.add_argument('--vbcif-source',action='store_true',help='Separate ADC0 digital-source scope approval required; no combination with V1')
    parser.add_argument('--ap01-dsp-route',action='store_true',help='Separate AP01 capture-routing approval required')
    parser.add_argument('--analog-microphone-isolation',action='store_true',help='Separate analog-mixer isolation approval; only VBCIF+AP01')
    args=parser.parse_args()
    if args.analog_microphone_isolation and (not args.microphone_isolation or not args.vbcif_source or not args.ap01_dsp_route or args.dac1_upstream):parser.error('Analog isolation requires only the explicit PCM16/DAC1 VBCIF+AP01 mode')
    if args.ap01_dsp_route and (not args.microphone_isolation or args.dac1_upstream):parser.error('AP01 route requires microphone isolation and endpoint DAC1 only')
    if args.vbcif_source and (not args.microphone_isolation or args.dac1_upstream):parser.error('VBCIF comparison requires microphone isolation and endpoint DAC1 only')
    if args.dac1_upstream and not args.microphone_isolation:parser.error('DAC1 upstream comparison requires the microphone-isolation mode')
    if args.execute and (os.environ.get('ORIGINAL_SIM_NATIVE_DUMP_AUTHORIZED')!='yes' or not args.attempt):parser.error('Separate native PCM16 human approval flag and fresh UUID required')
    if args.execute and args.microphone_isolation and os.environ.get('ORIGINAL_SIM_NATIVE_DUMP_MIC_AUTHORIZED')!='yes':parser.error('Separate physical microphone isolation approval required')
    if args.execute and args.vbcif_source and os.environ.get('ORIGINAL_SIM_NATIVE_DUMP_VBCIF_AUTHORIZED')!='yes':parser.error('Separate ADC0 VBCIF route approval required')
    if args.execute and args.ap01_dsp_route and os.environ.get('ORIGINAL_SIM_NATIVE_DUMP_AP01_AUTHORIZED')!='yes':parser.error('Separate AP01 capture route approval required')
    if args.execute and args.analog_microphone_isolation and os.environ.get('ORIGINAL_SIM_NATIVE_DUMP_ANALOG_MIC_AUTHORIZED')!='yes':parser.error('Separate analog microphone mixer isolation approval required')
    if args.execute:marker(args.attempt)
    with (PRIVATE/'native-voip-trial.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        reviewed=artifacts();device=NativeDumpDevice('S8090S00402142011746',args.microphone_isolation,args.dac1_upstream,args.vbcif_source,args.ap01_dsp_route,args.analog_microphone_isolation);before=device.preflight()
        if not args.execute:
            print(json.dumps({'executed':False,'pcmOpened':False,'phone':before,'artifacts':reviewed}));return
        require_fresh_attempt(args.attempt)
        journal=PRIVATE/'native-dump-execution.jsonl'
        def record(phase,**fields):
            row={'time':datetime.datetime.now().astimezone().isoformat(),'attempt':args.attempt,'phase':phase,**fields}
            with journal.open('a') as out:
                journal.chmod(0o600);out.write(json.dumps(row,ensure_ascii=False)+'\n');out.flush();os.fsync(out.fileno())
            print(json.dumps({k:v for k,v in row.items() if k not in ['result','evidence']},ensure_ascii=False),flush=True)
        record('native-dump-authorization-reserved',artifacts=reviewed)
        password=getpass.getpass('SSH password (not stored): ')
        with Server(password) as server:
            password=None
            def validate(value,tap):
                return valid_native_dump(value,tap) and value.get('nativeDumpIsolation')==('analog-microphone' if args.analog_microphone_isolation else 'microphone' if args.microphone_isolation else 'speaker') and value.get('nativeDumpPoint')==('mixer' if args.dac1_upstream else 'endpoint') and value.get('nativeDumpSource')==('vbcif' if args.vbcif_source else 'original') and value.get('nativeDumpBridge')==('ap01' if args.ap01_dsp_route else 'original')
            coordinate(device,server,args.attempt,'DAC1',NativeDumpMedia(device,record),record,validate=validate)


if __name__=='__main__':main()
