#!/usr/bin/env python3
"""Build a software-only owned-gateway media probe; networking is explicit.

Default: build and reject empty credentials, no registration or media.
--live-echo: use the private independent native identity, observe its registration,
then call only media-check. No SIM, system microphone, audio playback or recording.
"""
import argparse
from datetime import datetime
import glob
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import tempfile
import time

HERE=Path(__file__).resolve().parent


def result_status(before,after,finished,exit_code,error_type=None):
    """Separate actual media, owned cleanup and unrelated browser activity."""
    media=exit_code==0 and len(finished)==1 and finished[0].get('passed') is True
    cleanup=bool(after is not None and not after['nativeContacts'] and
                 after['nativeEchoChannels']==0 and after['gsmAvailable'])
    return dict(passed=media and cleanup and error_type is None,mediaPassed=media,
                cleanupVerified=cleanup,executionErrorType=error_type,
                browserContactChanged=(after['browserContacts']!=before['browserContacts']) if after else None,
                browserRegisteredAfter=bool(after['browserContacts']) if after else None)


def save_evidence(path,record):
    if path.exists():
        previous=json.loads(path.read_text())
        record['previousAttempts']=previous.get('previousAttempts',[])+[{k:v for k,v in previous.items() if k!='previousAttempts'}]
    temporary=path.with_name(path.name+'.'+str(os.getpid())+'.tmp')
    fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'w') as out:
            json.dump(record,out,indent=2);out.write('\n');out.flush();os.fsync(out.fileno())
        os.replace(temporary,path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dependencies',type=Path,default=Path('/tmp/esim-build/native-sip'))
    parser.add_argument('--private-state',type=Path,default=HERE.parents[3]/'work/phone-gateway/private-dashboard-state')
    parser.add_argument('--live-echo',action='store_true')
    parser.add_argument('--ice-trace',action='store_true')
    parser.add_argument('--browser-echo',action='store_true',help='Verify browser WebRTC against the independent identity; does not replace the browser AOR.')
    args=parser.parse_args();root=args.dependencies.resolve()
    # Native and browser probes share one independent AOR. A contact check is
    # only a snapshot; hold this owned lock throughout registration and cleanup.
    if args.live_echo:
        lock_path=args.private_state.resolve()/'native-gateway-media.lock'
        lock_fd=os.open(lock_path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        info=os.fstat(lock_fd)
        if info.st_uid!=os.getuid() or not stat.S_ISREG(info.st_mode):raise RuntimeError('Media probe lock must be owned and regular')
        os.fchmod(lock_fd,0o600)
        fcntl.flock(lock_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    if args.browser_echo:
        if args.ice_trace:parser.error('Native diagnostic switches do not apply to browser echo')
        artifact=HERE/'native_browser_media_probe.mjs'
        program=['/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node',str(artifact)]
        rejected=subprocess.run(program,input=b'',capture_output=True,timeout=10)
        if rejected.returncode!=22 or rejected.stdout or rejected.stderr:raise RuntimeError('Browser probe must reject empty credentials before initialization')
    else:
        subprocess.run([sys.executable,str(HERE/'check_native_registration.py'),'--dependencies',str(root),'--media-build']+(['--ice-trace'] if args.ice_trace else []),check=True)
        artifact=root/'native_gateway_media_probe';program=[str(artifact)]
    if not args.live_echo:return
    private=args.private_state.resolve()
    evidence=private/('browser-gateway-media-validation.json' if args.browser_echo else 'native-gateway-media-validation.json')
    credential_file=private/'native-client-access.json'
    info=credential_file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o600 or info.st_size>4096:
        raise RuntimeError('Private native identity requires an owned regular mode-0600 file')
    credential=json.loads(credential_file.read_text())
    secret=credential['password']
    if credential['username']!='remote-native' or not re.fullmatch('[A-Za-z0-9_-]{32,128}',secret):
        raise RuntimeError('Unexpected private native identity')
    deployment=json.loads((private/'native-account-deployment-current.json').read_text())
    recovery=json.loads((private/'incoming-recovery-deployment-current.json').read_text())
    if not recovery['committed'] or not recovery['rollbackTimerAndServiceInactive']:
        raise RuntimeError('Committed incoming recovery identity required')
    expected_extensions=recovery['manifest']['files']['extensions']['new']
    native_incoming=private/'native-incoming-deployment-current.json'
    if native_incoming.exists():
        incoming=json.loads(native_incoming.read_text())
        if incoming.get('committed'):
            expected_extensions=incoming['commit']['checks']['routeSha256']
            if expected_extensions!=incoming['candidate']['route']:
                raise RuntimeError('Native incoming deployment identity mismatch')
    expected_config=deployment['manifest']['candidateSha256']
    media_deployment=private/'native-media-endpoint-deployment-current.json'
    if media_deployment.exists():
        media=json.loads(media_deployment.read_text())
        if media.get('armed') or media.get('committed'):
            expected_config=media['manifest']['new']
    expected_rtp='58968ae0cd4d784f3c2f074e5a5b2537e4bbf46f38065a6e3e871bef789f69bd'
    ice_deployment=private/'ice-candidates-deployment-current.json'
    if ice_deployment.exists():
        ice=json.loads(ice_deployment.read_text())
        if ice.get('armed') or ice.get('committed'):expected_rtp=ice['manifest']['new']
    control=glob.glob(tempfile.gettempdir()+'/native-pcm-ssh-*/control')
    if len(control)!=1:raise RuntimeError('One existing owned SSH session is required')

    def server_state():
        source=f'''from pathlib import Path
import hashlib,json,re,sys,subprocess
sys.path.insert(0,'/opt/original-sim-voice');from arm_call_test import cli,value
assert hashlib.sha256(Path('/etc/asterisk/pjsip.conf').read_bytes()).hexdigest()=={expected_config!r}
assert hashlib.sha256(Path('/etc/asterisk/rtp.conf').read_bytes()).hexdigest()=={expected_rtp!r}
assert hashlib.sha256(Path('/etc/asterisk/extensions.conf').read_bytes()).hexdigest()=={expected_extensions!r}
recovery={recovery['manifest']!r};stage=Path({recovery['stage']!r})
assert json.loads((stage/'committed').read_text())==recovery and not (stage/'rolled-back').exists()
for suffix in ['.timer','.service']:assert subprocess.run(['systemctl','is-active','--quiet',recovery['unit']+suffix]).returncode!=0
assert value('service-owner')=={deployment['manifest']['owner']!r} and value('live')=='1' and not value('test-attempt')
route=cli('dialplan show media-check@remote-in').split("'_!'",1)[0]
assert 'TIMEOUT(absolute)=20' in route and 'Answer()' in route and 'Echo()' in route and 'Hangup()' in route and 'Dial(' not in route and 'Gosub(' not in route
contacts=cli('pjsip show contacts').splitlines()
def ids(name):return sorted(hashlib.sha256(line.split()[1].encode()).hexdigest() for line in contacts if re.match(r'\\s*Contact:\\s+'+re.escape(name)+r'/',line))
channels=[line.split('!') for line in cli('core show channels concise').splitlines() if line.startswith('PJSIP/remote-native-')]
assert all(len(c)>5 and c[1]=='remote-in' and c[2]=='media-check' for c in channels)
bindings=[]
for line in subprocess.check_output(['ss','-ulnp'],text=True).splitlines():
 if 'asterisk' not in line:continue
 fields=line.split();match=re.search(r':(\\d+)$',fields[3]) if len(fields)>3 else None
 if match and 10000<=int(match[1])<=20000:bindings.append(dict(address=fields[3],receiveQueue=int(fields[1])))
print(json.dumps(dict(nativeContacts=ids('remote-native'),browserContacts=ids('remote'),gsmAvailable=any('gsmgateway/' in line and 'Avail' in line for line in contacts),nativeEchoChannels=len(channels),nativeEchoUp=any(c[4]=='Up' for c in channels),rtpBindings=bindings,routeBoundedAndInternal=True)))
'''
        result=subprocess.run(['/usr/bin/ssh','-S',control[0],'-o','BatchMode=yes','root@8.138.218.226','python3 -'],input=source,text=True,capture_output=True,timeout=15)
        if result.returncode:raise RuntimeError('Owned media preflight failed; details withheld')
        return json.loads(result.stdout)

    try:before=server_state()
    except Exception as error:
        save_evidence(evidence,dict(passed=False,mediaPassed=False,cleanupVerified=False,
            failureStage='preflight',executionErrorType=type(error).__name__,
            configSha256=expected_config,rtpConfigSha256=expected_rtp,extensionsSha256=expected_extensions,
            checkedAt=datetime.now().astimezone().isoformat(),probeStarted=False,cellularCalls=0,physicalMicrophone=False,audioFiles=False))
        raise
    if before['nativeContacts'] or before['nativeEchoChannels'] or not before['gsmAvailable']:
        save_evidence(evidence,dict(passed=False,mediaPassed=False,cleanupVerified=False,
            failureStage='admission',executionErrorType='OccupiedOrUnavailable',before=before,
            configSha256=expected_config,rtpConfigSha256=expected_rtp,extensionsSha256=expected_extensions,
            checkedAt=datetime.now().astimezone().isoformat(),probeStarted=False,cellularCalls=0,physicalMicrophone=False,audioFiles=False))
        raise RuntimeError('Independent native account is occupied or phone not reachable')
    process=subprocess.Popen(program,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
    output=bytearray();errors=bytearray();line_buffer=bytearray();phases=[]
    registered_state=None;media_state=None;execution_error=None
    try:
        process.stdin.write((secret+'\n').encode());process.stdin.flush()
        selector=selectors.DefaultSelector();selector.register(process.stdout,selectors.EVENT_READ,'out');selector.register(process.stderr,selectors.EVENT_READ,'err')
        deadline=time.monotonic()+65
        while selector.get_map() and time.monotonic()<deadline:
            for key,_ in selector.select(.2):
                chunk=os.read(key.fileobj.fileno(),8192)
                if not chunk:selector.unregister(key.fileobj);continue
                if key.data=='err':errors.extend(chunk);continue
                output.extend(chunk);line_buffer.extend(chunk)
                while b'\n' in line_buffer:
                    line,_,rest=line_buffer.partition(b'\n');line_buffer=bytearray(rest)
                    if not line.startswith(b'{"phase":'):continue
                    event=json.loads(line);phases.append(event)
                    if event.get('phase')=='registered':
                        registered_state=server_state()
                        assert len(registered_state['nativeContacts'])==1 and registered_state['gsmAvailable']
                        process.stdin.write(b'CALL\n');process.stdin.flush()
                    elif event.get('phase')=='established':
                        media_state=server_state()
                        assert media_state['nativeEchoUp'] and media_state['nativeEchoChannels']==1
                    print(json.dumps(event),flush=True)
            if len(output)+len(errors)>131072:raise RuntimeError('Native diagnostic output exceeded its limit')
        selector.close()
    except Exception as error:
        execution_error=type(error).__name__
    finally:
        if process.stdin:process.stdin.close();process.stdin=None
        try:out,err=process.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:out,err=process.communicate(timeout=5)
            except subprocess.TimeoutExpired:process.kill();out,err=process.communicate()
        output.extend(out);errors.extend(err)
        text=(bytes(output)+bytes(errors)).decode(errors='replace')
        if secret in text:text='Diagnostic withheld: private credential unexpectedly appeared.'
        log=private/('browser-gateway-media-probe.log' if args.browser_echo else 'native-gateway-media-probe.log');log.write_text(text);log.chmod(0o600)
    try:after=server_state()
    except Exception as error:
        after=None;execution_error=execution_error or type(error).__name__
    finished=[p for p in phases if p.get('phase')=='finished']
    record=dict(**result_status(before,after,finished,process.returncode,execution_error),
        configSha256=expected_config,rtpConfigSha256=expected_rtp,extensionsSha256=expected_extensions,browserWebRTC=args.browser_echo,iceTraceDiagnostic=args.ice_trace,
        before=before,registeredState=registered_state,activeMediaState=media_state,after=after,
        clientFinished=finished[0] if len(finished)==1 else None,exitCode=process.returncode,
        executableSha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
        sourceSha256=hashlib.sha256((artifact if args.browser_echo else HERE/'native_gateway_media_probe.c').read_bytes()).hexdigest(),
        checkedAt=datetime.now().astimezone().isoformat(),cellularCalls=0,physicalMicrophone=False,audioFiles=False)
    record['phases']=phases
    save_evidence(evidence,record)
    if not record['passed']:raise RuntimeError('Native digital echo not verified; inspect private evidence')
    print(json.dumps({k:v for k,v in record.items() if k not in ['before','registeredState','activeMediaState','after','previousAttempts']}))

if __name__=='__main__':main()
