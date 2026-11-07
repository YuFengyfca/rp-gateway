#!/usr/bin/env python3
"""Check the phone-owned lifecycle with10010 or one coordinated incoming call.

Default is read-only. --execute uses standing project authorization.10010 is
passive; incoming emits a three-second test tone after cellular ACTIVE.
Neither mode uses DTMF, saved audio, a physical Mac microphone or automatic redial.
"""
import argparse
import datetime
import fcntl
import getpass
import hashlib
import json
import math
import os
import re
import time
import uuid
from pathlib import Path

from run_native_pcm_trial import HERE, PRIVATE, Server, SERVER_SHA, digest, marker, IncomingMediaSession
from run_capture_loopback_trial import CaptureDevice, CaptureMedia, coordinate, require_fresh_attempt


def memory_sample_inside_isolation(value, isolation):
    if not isinstance(value, dict) or not isinstance(isolation, dict):return False
    window, clock, sample = (value.get(name) for name in ('window', 'clock', 'sample'))
    if not all(isinstance(row, dict) for row in (window, clock, sample)):return False
    times = [window.get('startedAtMs'), window.get('endedAtMs'), clock.get('sentAtMs'),
             clock.get('receivedAtMs'), clock.get('deviceUptimeMs')]
    if not all(type(number) is int and number > 0 for number in times):return False
    start, end, sent, received, uptime = times
    frames = sample.get('frames')
    if not 0 <= received - sent <= 1000 or not 7500 <= end - start <= 10500 or \
       type(frames) is not int or not 112000 <= frames <= 160000 or sample.get('rate') != 16000 or \
       sample.get('channels') != 1 or sample.get('durationMs') != frames / 16 or \
       abs((end - start) - frames / 16) > 1000:return False
    first, last = isolation.get('startedUptimeSeconds'), isolation.get('endedUptimeSeconds')
    if not all(type(number) in (int, float) and math.isfinite(number) and number > 0 for number in (first, last)):
        return False
    return first < last and uptime + start - received >= first * 1000 and \
        uptime + end - sent <= last * 1000


class CallDevice(CaptureDevice):
    supported_taps={'CALL_SESSION'}
    candidate_path=HERE/'native_call_gateway.apk'
    guard_seconds=120
    preparation_budget_seconds=40

    def __init__(self, serial, incoming=False):
        self.guard_seconds=360 if incoming else 120
        super().__init__(serial)
        self.candidate_sha=digest(self.candidate_path)
        self.device.recovery_wait_seconds=self.guard_seconds

    def preflight(self):
        state=self.device.snapshot();self.device.assert_available()
        self.mixer()
        if self.device.phone.root('if [ -e /data/local/tmp/original-sim-call.lock ];then echo occupied;fi'):
            raise RuntimeError('An earlier native call retains recovery ownership')
        for name in ('native-pcm-route.properties','native-pcm-route.claimed','native-capture-route.properties','native-capture-route.claimed'):
            if self.device.phone.root('if [ -e /data/user/0/com.callagent.gateway/files/'+name+' ];then echo occupied;fi'):
                raise RuntimeError('An external diagnostic route remains provisioned')
        return state

    def stage(self, attempt):
        self.before_sessions=self.device.phone.root('ls -1 /data/local/tmp/original-sim-native-voice').splitlines()
        self.stage_app(attempt)  # Recovery APK only; no module or route provisioning.

    def collect(self):
        p=self.device.phone
        result=p.root('if [ -f /data/user/0/com.callagent.gateway/files/native-call-result.properties ];then cat /data/user/0/com.callagent.gateway/files/native-call-result.properties;fi')
        fields=dict(line.split('=',1) for line in result.splitlines() if '=' in line)
        nonce=fields.get('attempt','')
        if not re.fullmatch('[a-f0-9]{32}',nonce):
            return {'result':result,'sessionFound':False}
        if nonce in getattr(self,'before_sessions',[]):return {'result':result,'sessionFound':False,'stale':True}
        directory='/data/local/tmp/original-sim-native-voice/'+nonce
        if p.root('cat '+directory+'/owner')!=nonce:raise RuntimeError('Foreign native call stage')
        data={'result':result,'sessionFound':True,'attempt':nonce}
        data['controller']=p.root('if [ -f /data/user/0/com.callagent.gateway/files/native-call-controller.'+nonce+'.jsonl ];then cat /data/user/0/com.callagent.gateway/files/native-call-controller.'+nonce+'.jsonl;fi')
        for name in ('statistics.jsonl','capture-error.log','guard.log','isolation.json'):
            data[name]=p.root('if [ -f '+directory+'/'+name+' ];then head -c 65536 '+directory+'/'+name+';fi')
        data['uplink']=p.root('if [ -f /data/user/0/com.callagent.gateway/files/native-pcm-result.properties ];then cat /data/user/0/com.callagent.gateway/files/native-pcm-result.properties;fi')
        return data

    def restore(self):
        deadline=time.monotonic()+10
        while self.device.phone.root('if [ -e /data/local/tmp/original-sim-call.lock ];then echo occupied;fi'):
            if time.monotonic()>=deadline:break
            time.sleep(.2)
        self.session_evidence=self.collect()
        # The phone controller must already have restored the shared controls.
        # App replacement is an independent operation and still runs on failure.
        error=None
        try:
            if self.device.phone.root('if [ -e /data/local/tmp/original-sim-call.lock ];then echo occupied;fi'):
                raise RuntimeError('Native controller cleanup unconfirmed; retain its stage')
            self.mixer()
        except Exception as failure:error=failure
        self.device.recover(self.candidate_sha)
        if error:raise error

    def final_state(self):
        state=self.device.snapshot();state['mixer']=self.mixer()
        return state

    def cleanup(self):
        self.final_state()
        self.device.cleanup()


class CallMedia(CaptureMedia):
    modes={'CALL_SESSION':'--authorized-service-check'}
    result_key='nativeCallSession'
    timeout_seconds=120
    def __init__(self,device,transcribe=False):
        super().__init__('CALL_SESSION');self.path=PRIVATE/'native-call-media.jsonl';self.device=device;self.transcribe=transcribe
    def __call__(self,attempt):
        self.environment={'ORIGINAL_SIM_LIVE_CALL_ATTEMPT':attempt}
        if self.transcribe:self.environment['ORIGINAL_SIM_CALL_TRANSCRIBE_ATTEMPT']=attempt
        result=super().__call__(attempt)
        return self.attach_progress(result)

    def attach_progress(self,result,minimum_seconds=30):
        deadline=time.monotonic()+10
        while True:
            phone=self.device.collect()
            if phone.get('sessionFound'):break
            if time.monotonic()>=deadline:raise RuntimeError('Phone did not publish an owned terminal session')
            time.sleep(.2)
        fields=dict(line.split('=',1) for line in phone['result'].splitlines() if '=' in line)
        uplink=dict(line.split('=',1) for line in phone['uplink'].splitlines() if '=' in line)
        rows=[json.loads(line) for line in phone['statistics.jsonl'].splitlines() if line.strip()]
        end=next((row for row in rows if row.get('phase')=='native-dump-finished'),{})
        isolation=json.loads(phone['isolation.json']) if phone['isolation.json'] else {}
        progress=fields.get('cleanup_verified')=='true' and uplink.get('helper_terminal')=='true' and \
            uplink.get('cleanup_error')=='0' and int(uplink.get('native_accepted_frames','0'))>=16000*minimum_seconds and \
            end.get('cleanupError')==0 and end.get('frames',0)>=48000*minimum_seconds and \
            isolation.get('analogInputBits')==0 and isolation.get('checks',0)>0 and \
            0<isolation.get('maximumCheckGapMs',0)<=2000 and \
            isolation.get('endedUptimeSeconds',0)-isolation.get('startedUptimeSeconds',0)>=minimum_seconds
        result['continuousPcmProgressVerified']=progress
        if result.get('memoryTranscription') is not None:
            sample=result['memoryTranscription'];ready=sample.get('isolationReady',{})
            result['memorySampleInsideIsolationVerified']=memory_sample_inside_isolation(sample,isolation) and \
                ready.get('attempt')==phone['attempt'] and ready.get('startedUptimeSeconds')==isolation.get('startedUptimeSeconds')
        result['phoneLifecycle']=phone
        return result


class IncomingCallMedia(IncomingMediaSession):
    mode='--authorized-incoming'
    direction='incoming'
    def __init__(self,device):
        super().__init__();self.device=device;self.path=PRIVATE/'native-call-incoming-media.jsonl'
    def prepare(self,attempt):
        self.environment={'ORIGINAL_SIM_LIVE_CALL_ATTEMPT':attempt}
        return super().prepare(attempt)
    def __call__(self,attempt):
        if attempt!=self.attempt or self.process is None:raise RuntimeError('Foreign incoming observer')
        deadline=time.monotonic()+260;announced=False
        while self.process.poll() is None:
            if not announced:
                for row in self.rows():
                    if row.get('phase')=='server-window-confirmed':
                        until=row.get('safeDeadlineMs');remaining=until-int(time.time()*1000) if type(until) is int else -1
                        if not 150000<=remaining<=180000:raise RuntimeError('Incoming notice does not leave a fresh response window')
                        print(json.dumps({'phase':'incoming-ready','attempt':attempt,'safeDeadlineMs':until,'remainingMs':remaining}),flush=True)
                        announced=True;break
            if time.monotonic()>=deadline:raise RuntimeError('Incoming observer deadline expired; no restart')
            time.sleep(.1)
        if self.process.returncode:raise RuntimeError('Incoming media process failed; preserve its evidence')
        results=[row for row in self.rows() if row.get('nativeCallSession') is True and row.get('experimentCompleted') is True]
        if len(results)!=1:raise RuntimeError('Missing single incoming lifecycle result')
        return CallMedia.attach_progress(self,results[0],minimum_seconds=10)
    def close(self):
        super().close()
        return self.process is None or self.process.poll() is not None
    def release_lock(self):return self.release_lock_after_idle()


class CallServer(Server):
    """Only an armed10010 test gets120 seconds; restore the byte-exact dialplan.
    A separate150-second server timer survives loss of this host process.
    """
    changed_sha=None
    patch_directory=None
    incoming=False
    def inspect(self, expected_sha=None):
        return super().inspect(self.changed_sha or SERVER_SHA)

    def arm(self,attempt):
        if self.incoming:
            marker(attempt)
            return self.root('python3 /opt/original-sim-voice/arm_call_test.py arm '+attempt+' --direction incoming')
        self.patch_directory='/opt/original-sim-voice/native-call-'+marker(attempt)
        self.timer_unit='native-call-'+attempt
        anchor=' same => n,Dial(PJSIP/gsmgateway,60,b(gsm-header^s^1(${EXTEN}))U(gsm-test-tone^${DB(original-sim/test-attempt)}))'
        extension=' same => n,ExecIf($["${DB(original-sim/test-attempt)}" != "" & "${DB(original-sim/test-number)}" = "10010"]?Set(TIMEOUT(absolute)=120))'
        original=(PRIVATE/'server-extensions.conf').read_bytes()
        if hashlib.sha256(original).hexdigest()!=SERVER_SHA or original.count(anchor.encode())!=1:
            raise RuntimeError('Original dialplan snapshot differs')
        changed=original.replace(anchor.encode(),(extension+'\n'+anchor).encode())
        self.changed_sha=hashlib.sha256(changed).hexdigest()
        recovery=f'''#!/usr/bin/python3
from pathlib import Path
import hashlib,json,os,stat,subprocess
d=Path({self.patch_directory!r});p=Path('/etc/asterisk/extensions.conf')
assert (d/'owner').read_text()=={self.owner_token!r}
if (d/'restored').exists():
 assert (d/'restored').read_text()=={self.owner_token!r}
 raise SystemExit(0)
channels=subprocess.check_output(['asterisk','-rx','core show channels count'],text=True)
assert channels.startswith('0 active channels\\n0 active calls\\n'), 'Keep restoration pending while calls exist'
current=hashlib.sha256(p.read_bytes()).hexdigest()
assert current in ({SERVER_SHA!r},{self.changed_sha!r}), 'Foreign dialplan; preserve it'
if current!={SERVER_SHA!r}:
 original=(d/'extensions.conf').read_bytes();assert hashlib.sha256(original).hexdigest()=={SERVER_SHA!r}
 metadata=json.loads((d/'metadata.json').read_text());identity=p.stat()
 assert not p.is_symlink() and not os.listxattr(p)
 assert (identity.st_uid,identity.st_gid,stat.S_IMODE(identity.st_mode))==(metadata['uid'],metadata['gid'],metadata['mode'])
 temporary=p.with_name('.native-call-'+{marker(attempt)!r})
 fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,metadata['mode'])
 with os.fdopen(fd,'wb') as stream:
  stream.write(original);stream.flush();os.fchown(stream.fileno(),metadata['uid'],metadata['gid']);os.fsync(stream.fileno())
 os.replace(temporary,p)
 subprocess.run(['asterisk','-rx','dialplan reload'],check=True,stdout=subprocess.DEVNULL)
assert hashlib.sha256(p.read_bytes()).hexdigest()=={SERVER_SHA!r}
(d/'restored').write_text({self.owner_token!r})
'''
        script=f'''from pathlib import Path
import hashlib,json,os,stat,subprocess
p=Path('/etc/asterisk/extensions.conf');original=p.read_bytes()
assert not p.is_symlink() and not os.listxattr(p)
assert hashlib.sha256(original).hexdigest()=={SERVER_SHA!r}
d=Path({self.patch_directory!r});d.mkdir(mode=0o700)
(d/'owner').write_text({self.owner_token!r});(d/'extensions.conf').write_bytes(original)
identity=p.stat();(d/'metadata.json').write_text(json.dumps(dict(uid=identity.st_uid,gid=identity.st_gid,mode=stat.S_IMODE(identity.st_mode))))
(d/'recover.py').write_text({recovery!r});(d/'recover.py').chmod(0o700)
subprocess.run(['systemd-run','--quiet','--on-active=150s','--unit=native-call-{attempt}','/usr/bin/python3',str(d/'recover.py')],check=True)
temporary=p.with_name('.native-call-'+{marker(attempt)!r})
fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,stat.S_IMODE(identity.st_mode))
with os.fdopen(fd,'wb') as stream:
 stream.write({changed!r});stream.flush();os.fchown(stream.fileno(),identity.st_uid,identity.st_gid);os.fsync(stream.fileno())
os.replace(temporary,p)
subprocess.run(['asterisk','-rx','dialplan reload'],check=True,stdout=subprocess.DEVNULL)
assert hashlib.sha256(p.read_bytes()).hexdigest()=={self.changed_sha!r}
'''
        self.root("python3 - <<'CALL_LIFECYCLE_PY'\n"+script+"\nCALL_LIFECYCLE_PY")
        super().arm(attempt)

    def __exit__(self,*args):
        try:
            if self.patch_directory:
                self.root('python3 '+self.patch_directory+'/recover.py')
                self.changed_sha=None
                self.inspect()
                self.root('systemctl stop '+self.timer_unit+'.timer')
        finally:super().__exit__(*args)


def valid(value,tap):
    incoming=value.get('direction')=='incoming'
    return tap=='CALL_SESSION' and value.get('continuousPcmProgressVerified') is True and value.get('nativeCallSession') is True and value.get('measuredSamples')==(140 if incoming else 300) and \
        value.get('experimentCompleted') is True and value.get('realSimCalls')==1 and value.get('dialActions')==(0 if incoming else 1) and \
        value.get('cellularActiveVerified') is True and value.get('realMicrophone') is False and \
        (not incoming or value.get('receivedCalls')==1 and value.get('clientGeneratedTone') is True) and \
        value.get('fullDuplexVerified') is False and value.get('recordingSaved') is False and \
        (value.get('memoryTranscription') is None or value.get('memorySampleInsideIsolationVerified') is True) and \
        value.get('hangupVerification',{}).get('cellularIdleVerified') is True and \
        value.get('hangupVerification',{}).get('sipTerminationConfirmed') is True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute',action='store_true');parser.add_argument('--attempt')
    parser.add_argument('--incoming',action='store_true',help='Prepare one real incoming call; never dial the human tester')
    parser.add_argument('--transcribe-10010',action='store_true',help='Local bounded memory-only transcription; no saved audio')
    parser.add_argument('--serial',default='S8090S00402142011746');args=parser.parse_args()
    if args.execute and not args.attempt:parser.error('Execution needs a fresh experiment UUID')
    if args.transcribe_10010:
        if not args.execute or args.incoming:parser.error('Transcription requires the outgoing10010 execution')
        for key in ('ORIGINAL_SIM_ASR_EXECUTABLE','ORIGINAL_SIM_ASR_MODEL'):
            file=Path(os.environ.get(key,''))
            if not file.is_absolute() or not file.is_file() or file.is_symlink():parser.error('Explicit regular local ASR assets required')
    attempt=str(uuid.UUID(args.attempt)) if args.attempt else str(uuid.uuid4())
    device=CallDevice(args.serial,incoming=args.incoming)
    if not args.execute:print(json.dumps(device.preflight()));return
    require_fresh_attempt(attempt)
    path=PRIVATE/'native-call-execution.jsonl'
    def record(phase,**fields):
        row={'attempt':attempt,'time':datetime.datetime.now().astimezone().isoformat(timespec='seconds'),'phase':phase,**fields}
        with path.open('a') as stream:path.chmod(0o600);stream.write(json.dumps(row,ensure_ascii=False)+'\n');stream.flush()
        # Keep detailed phone/control metadata in the private journal.
        print(json.dumps({k:v for k,v in row.items() if k not in ('result','evidence','before')},ensure_ascii=False),flush=True)
    with (PRIVATE/'native-voip-trial.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        password=getpass.getpass('SSH password (not stored): ')
        try:
            with CallServer(password) as server:
                password=None
                server.incoming=args.incoming
                coordinate(device,server,attempt,'CALL_SESSION',IncomingCallMedia(device) if args.incoming else CallMedia(device,args.transcribe_10010),record,validate=valid)
        finally:
            record('phone-call-lifecycle-evidence',result=getattr(device,'session_evidence',{}),fullDuplexVerified=False)


if __name__=='__main__':main()
