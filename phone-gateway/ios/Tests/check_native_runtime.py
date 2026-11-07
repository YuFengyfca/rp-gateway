#!/usr/bin/env python3
"""Exercise actual Swift client + owned C runtime; default builds only.

--live-echo requires an existing owned SSH master, idle voice/native accounts,
and a private native credential. Only the bounded internal media-check route is
used. No phone, notification, physical audio device or recording is involved.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import glob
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
import uuid
from check_native_gateway_media import save_evidence
from native_readiness_lab import ReadinessLab

HERE=Path(__file__).resolve().parent


@contextmanager
def runtime_locks(private):
    # The shared voice guard uses O_EXCL in phone/web tools. flock alone would
    # both ignore their ownership and leave an empty file blocking later work.
    path=private/'voice-call.lock'
    voice=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    identity=os.fstat(voice);media=None
    try:
        token=str(uuid.uuid4()).encode()
        if os.write(voice,token)!=len(token):raise RuntimeError('Cannot write probe ownership')
        media=os.open(private/'native-gateway-media.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        info=os.fstat(media)
        if info.st_uid!=os.getuid() or not stat.S_ISREG(info.st_mode):raise RuntimeError('Unowned probe lock')
        fcntl.flock(media,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        try:
            current=path.lstat()
            if (current.st_dev,current.st_ino)==(identity.st_dev,identity.st_ino):path.unlink()
        except FileNotFoundError:pass
        finally:
            if media is not None:os.close(media)
            os.close(voice)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dependencies',type=Path,default=Path('/tmp/esim-build/native-sip'))
    parser.add_argument('--private-state',type=Path,default=HERE.parents[3]/'work/phone-gateway/private-dashboard-state')
    parser.add_argument('--live-echo',action='store_true')
    parser.add_argument('--fresh-runtime-only',action='store_true',help='Diagnostic comparison: omit partial-startup exercises in the fixture, never product recovery.')
    parser.add_argument('--apple-audio',action='store_true',help='Use production Apple driver with substituted hardware endpoints.')
    parser.add_argument('--incoming',action='store_true',help='Synthetic internal PBX incoming leg to the owned native contact; no GSM call.')
    parser.add_argument('--incoming-action',choices=('answer','decline','cancel'),default='answer')
    parser.add_argument('--incoming-readiness',action='store_true',help='Actual app readiness API over owned TLS plus real native WSS incoming.')
    args=parser.parse_args();root=args.dependencies.resolve();private=args.private_state.resolve()
    if args.incoming_readiness:
        args.incoming=True
        if not args.apple_audio:parser.error('--incoming-readiness requires --apple-audio')
    if not args.live_echo:
        subprocess.run([sys.executable,str(HERE/'check_native_swift.py'),'--dependencies',str(root),'--runtime-probe',*(['--apple-audio'] if args.apple_audio else [])],check=True)
        return
    with runtime_locks(private):
        run_live(args,root,private)


def run_live(args,root,private):
    build=json.loads((root/('native-apple-runtime-build.json' if args.apple_audio else 'native-runtime-build.json')).read_text())
    for name,digest in build['sourceSha256'].items():
        if hashlib.sha256((HERE.parent/name).read_bytes()).hexdigest()!=digest:raise RuntimeError('Runtime source changed since build')
    if build.get('appleAudioDriver',False)!=args.apple_audio:raise RuntimeError('Driver build mode mismatch')
    executable=root/('native_apple_runtime_checks' if args.apple_audio else 'native_swift_runtime_checks')
    if hashlib.sha256(executable.read_bytes()).hexdigest()!=build['executableSha256']:raise RuntimeError('Runtime artifact changed')
    credential_path=private/'native-client-access.json';info=credential_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o600 or info.st_size>4096:raise RuntimeError('Private credential identity mismatch')
    credential=json.loads(credential_path.read_text());secret=credential['password']
    if credential['username']!='remote-native' or not re.fullmatch('[A-Za-z0-9_-]{32,128}',secret):raise RuntimeError('Invalid native identity')
    controls=glob.glob(tempfile.gettempdir()+'/native-pcm-ssh-*/control')
    if len(controls)!=1:raise RuntimeError('One owned SSH master is required')
    deployment=json.loads((private/'voice-service-deployment.json').read_text())
    expected_extensions=deployment.get('extensionsSha256','318a55720e0a5cfafab149b5da994370fe19212aba63021e99f58e2509759f6d')
    if not re.fullmatch('[0-9a-f]{64}',expected_extensions):raise RuntimeError('Invalid deployed route identity')
    attempt=str(uuid.uuid4());context='native-incoming-'+attempt.replace('-','');unit='original-sim-'+context
    server_failures=[];readiness=None
    def server(source):
        result=subprocess.run(['/usr/bin/ssh','-S',controls[0],'-o','BatchMode=yes','root@8.138.218.226','python3 -'],input=source,text=True,capture_output=True,timeout=15)
        if result.returncode:
            detail=result.stderr[-2500:]
            if secret in detail:detail='Private diagnostic withheld.'
            server_failures.append({'sourceSha256':hashlib.sha256(source.encode()).hexdigest(),'stderr':detail})
            raise RuntimeError('Runtime server operation failed; inspect bounded private diagnostic')
        return json.loads(result.stdout)
    def state():
        source='''from pathlib import Path
import hashlib,json,re,sys
import subprocess
def cli(command):return subprocess.check_output(['/usr/sbin/asterisk','-rx',command],text=True,timeout=5)
def value(key):
 response=cli('database get original-sim '+key)
 return response.split('Value: ',1)[1].strip() if 'Value: ' in response else ''
assert value('service-owner')==OWNER and value('live')=='1' and not value('test-attempt')
assert hashlib.sha256(Path('/etc/asterisk/extensions.conf').read_bytes()).hexdigest()==EXPECTED_EXTENSIONS
route=cli('dialplan show media-check@remote-in').split("'_!'",1)[0]
assert all(s in route for s in ('TIMEOUT(absolute)=20','Answer()','Echo()','Hangup()')) and 'Dial(' not in route and 'Gosub(' not in route
contacts=cli('pjsip show contacts').splitlines()
contact_users=[]
for line in cli('database show registrar/contact').splitlines():
 row=re.fullmatch(r'/registrar/contact/remote-native;@[0-9a-f]{32}: (.+)',line)
 if not row:continue
 entry=json.loads(row[1]);user=re.match(r'sip:(remote-native-[A-Za-z0-9]{15})@',entry.get('uri',''))
 if entry.get('endpoint')=='remote-native' and user:contact_users.append(user[1])
def ids(name):return sorted(hashlib.sha256(line.split()[1].encode()).hexdigest() for line in contacts if re.match(r'\\s*Contact:\\s+'+re.escape(name)+r'/',line))
channels=[line.split('!') for line in cli('core show channels concise').splitlines() if line.startswith(('PJSIP/','Local/'))]
owned=[c for c in channels if c[0].startswith('PJSIP/remote-native-')]
if not INCOMING:assert all(len(c)>5 and c[1]=='remote-in' and c[2]=='media-check' for c in owned)
local=[c for c in channels if re.fullmatch(r'Local/echo@'+re.escape(CONTEXT)+r'-[0-9a-f]{8};[12]',c[0])]
print(json.dumps(dict(nativeContacts=ids('remote-native'),nativeContactUsers=sorted(contact_users),browserContacts=ids('remote'),nativeChannels=len(owned),
 echoUp=any(c[4]=='Up' for c in owned),otherVoiceChannels=len(channels)-len(owned)-len(local),ownedLocalChannels=len(local),
 tyyhAvailable=any('gsmgateway/' in line and 'Avail' in line for line in contacts),
 miAvailable=any('xiaomi-gateway/' in line and 'Avail' in line for line in contacts),configuredGateway=value('gateway'))))
'''.replace('OWNER',repr(deployment['owner'])).replace('INCOMING',repr(args.incoming)).replace('CONTEXT',repr(context)).replace('EXPECTED_EXTENSIONS',repr(expected_extensions))
        return server(source)
    def incoming_route(action):
        source='''import json,re,subprocess,sys
import subprocess
def cli(command):return subprocess.check_output(['/usr/sbin/asterisk','-rx',command],text=True,timeout=5)
context=CONTEXT;unit=UNIT;attempt=ATTEMPT
family='original-sim-native-incoming'
def call_observation():
 result={}
 for key in ('started','dialstatus','hangupcause'):
  value=cli('database get '+family+' '+attempt+'/'+key)
  result[key]=value.split('Value: ',1)[1].strip() if 'Value: ' in value else None
 result['channels']=[{'type':x.split('!',1)[0].split('/',1)[0],'state':x.split('!')[4],'app':x.split('!')[5]} for x in cli('core show channels concise').splitlines() if (x.startswith('Local/echo@'+context+'-') or x.startswith('PJSIP/remote-native-')) and len(x.split('!'))>5]
 return result
if ACTION=='arm':
 header=cli('dialplan show incoming-origin-header')
 assert 'X-GSM-Device' in header and 'X-GSM-SIM' in header
 uris=[];observed=[]
 for line in cli('database show registrar/contact').splitlines():
  row=re.fullmatch(r'/registrar/contact/remote-native;@[0-9a-f]{32}: (.+)',line)
  if not row:continue
  entry=json.loads(row[1]);uri=entry.get('uri','')
  transport=re.search(r'(?:;|\\?)transport=([a-z]+)',uri,re.I)
  transport=transport[1].lower() if transport else None
  forbidden=set(',&^()<>'+chr(34)+chr(92))
  valid=uri.startswith('sip:') and len(uri)<=516 and all(32<ord(c)<127 and c not in forbidden for c in uri)
  observed.append({'endpointMatches':entry.get('endpoint')=='remote-native','transport':transport,'validSipContact':valid})
  if entry.get('endpoint')=='remote-native' and valid and transport in ('ws','wss'):uris.append(uri)
 assert len(uris)==1,'Unique native websocket contact not found: '+json.dumps(observed)
 assert not re.search(r"'echo'\\s*=>",cli('dialplan show '+context))
 guard='import subprocess;[subprocess.run(["asterisk","-rx",x]) for x in '+repr(['dialplan remove extension '+name+'@'+context for name in ('echo','end')])+']'
 subprocess.run(['systemd-run','--quiet','--on-active=90s','--unit='+unit,'/usr/bin/python3','-c',guard],check=True,timeout=10)
 steps=[('Set','DB('+family+'/'+attempt+'/started)=1'),('Set','CALLERID(num)=native-check'),('Set','TIMEOUT(absolute)=25'),('Dial','PJSIP/remote-native/'+uris[0]+',15,b(incoming-origin-header^s^1(xiaomi^2))'),('Set','DB('+family+'/'+attempt+'/dialstatus)='+chr(36)+'{DIALSTATUS}'),('Set','DB('+family+'/'+attempt+'/hangupcause)='+chr(36)+'{HANGUPCAUSE}'),('Hangup','')]
 if READINESS:
  agi='/opt/original-sim-voice/push-venv/bin/python,'+READY_FOLDER+'/incoming.py,'
  steps=[('Set','DB('+family+'/'+attempt+'/started)=1'),('Set','CALLERID(num)=10010'),('Set','TIMEOUT(absolute)=25'),
   ('Set','CHANNEL(hangup_handler_push)='+context+',end,1(${UNIQUEID})'),('AGI',agi+'agi-start'),
   ('Set','REMOTE_READY_MODE=expired'),('AGI',agi+'agi-await,${UNIQUEID},--client,native'),
   ('GotoIf','$["${REMOTE_READY_MODE}" != "ready"]?14'),('Set','REMOTE_CONTACTS=${PJSIP_DIAL_CONTACTS(remote-native)}'),
   ('GotoIf','$[${REGEX("sip:${REMOTE_READY_CONTACT}@" ${REMOTE_CONTACTS})} = 0]?14'),
   ('Dial','${REMOTE_CONTACTS},15,b(incoming-origin-header^s^1(${INCOMING_DEVICE}^${INCOMING_SIM}))'),
   ('Set','DB('+family+'/'+attempt+'/dialstatus)=${DIALSTATUS}'),('Set','DB('+family+'/'+attempt+'/hangupcause)=${HANGUPCAUSE}'),('Hangup','')]
  for priority,(app,data) in enumerate([('AGI',agi+'agi-end,${ARG1}'),('Return','')],1):
   response=cli('dialplan add extension "end,'+str(priority)+','+app+'('+data+')" into '+context)
   assert 'added' in response.lower(),'Cannot add cleanup handler'
 for priority,(app,data) in enumerate(steps,1):
  arg='echo,'+str(priority)+','+app+'('+data+')'
  quoted='"'+arg.replace('\\\\','\\\\\\\\').replace('"','\\\\"')+'"'
  response=cli('dialplan add extension '+quoted+' into '+context)
  assert 'added' in response.lower(),'Cannot add priority '+str(priority)+': '+response[:300]
 print(json.dumps({'routeAdded':True,'guard':unit,'absoluteSeconds':25,'registeredContactProperties':observed,'dialplan':cli('dialplan show '+context)}))
elif ACTION=='originate':
 response=cli('channel originate Local/echo@'+context+'/n application Echo')
 import time;time.sleep(.25)
 print(json.dumps({'internalOriginateRequested':True,'response':response.strip(),'observation':call_observation()}))
elif ACTION=='cancel':
 count=0
 for line in cli('core show channels concise').splitlines():
  channel=line.split('!',1)[0]
  if re.fullmatch(r'Local/echo@'+re.escape(context)+r'-[0-9a-f]{8};[12]',channel):cli('channel request hangup '+channel);count+=1
 assert count>0,'No owned caller to cancel'
 print(json.dumps({'ownedCallerHangupRequests':count}))
elif ACTION=='clean':
 status=call_observation()
 for line in cli('core show channels concise').splitlines():
  channel=line.split('!',1)[0]
  if re.fullmatch(r'Local/echo@'+re.escape(context)+r'-[0-9a-f]{8};[12]',channel):cli('channel request hangup '+channel)
 import time
 until=time.monotonic()+2
 while call_observation()['channels'] and time.monotonic()<until:time.sleep(.05)
 assert not call_observation()['channels'],'Owned channels still alive'
 cli('dialplan remove extension echo@'+context)
 if READINESS:cli('dialplan remove extension end@'+context)
 empty=not re.search(r"'echo'\\s*=>",cli('dialplan show '+context))
 assert empty
 subprocess.run(['systemctl','stop',unit+'.timer'],check=False,timeout=10,capture_output=True)
 cli('database deltree '+family+' '+attempt)
 print(json.dumps({'routeRemoved':bool(empty),'afterClientObservation':status}))
'''.replace('CONTEXT',repr(context)).replace('UNIT',repr(unit)).replace('ACTION',repr(action)).replace('ATTEMPT',repr(attempt)).replace('READINESS',repr(args.incoming_readiness)).replace('READY_FOLDER',repr(readiness.folder if readiness else ''))
        return server(source)
    path=private/('native-apple-runtime-current.json' if args.apple_audio else 'native-runtime-incoming-current.json' if args.incoming else 'native-runtime-current.json')
    exercise='incoming-'+args.incoming_action if args.incoming else 'outgoing-echo'
    record=dict(attempt=attempt,passed=False,appleAudioDriver=args.apple_audio,hardwareAPIsSubstituted=args.apple_audio,build=build,incoming=args.incoming,exercise=exercise,readinessIntegration=args.incoming_readiness,cellularCalls=0,physicalMicrophone=False,audioFiles=False)
    def publish(stage):
        record['verificationStage']=stage
        existing=json.loads(path.read_text()) if path.exists() else None
        if existing and existing.get('attempt')==attempt:
            record['previousAttempts']=existing.get('previousAttempts',[])
            temporary=path.with_name(path.name+'.checkpoint')
            fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'w') as out:json.dump(record,out,indent=2);out.flush();os.fsync(out.fileno())
            os.replace(temporary,path)
        else:save_evidence(path,record)
    process=None;output=bytearray();errors=bytearray();phases=[];failure=None;route_started=False
    try:
        before=state();record['before']=before
        if before['nativeContacts'] or before['nativeChannels'] or before['otherVoiceChannels']:raise RuntimeError('Native account or voice channels occupied')
        if args.incoming_readiness:
            readiness=ReadinessLab(server,controls[0],attempt).__enter__()
            record['readinessService']={'folder':readiness.folder,'unit':readiness.unit,'sourceSha256':readiness.source_hashes}
        environment=dict(os.environ)
        environment.pop('OC_RUNTIME_FRESH_ONLY',None)
        if args.fresh_runtime_only:environment['OC_RUNTIME_FRESH_ONLY']='1'
        record['startupContractsSkipped']=args.fresh_runtime_only
        process=subprocess.Popen([str(executable)],cwd=root,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=environment)
        process.stdin.write((secret+'\n').encode());process.stdin.flush()
        selector=selectors.DefaultSelector();selector.register(process.stdout,selectors.EVENT_READ,'out');selector.register(process.stderr,selectors.EVENT_READ,'err')
        line_buffer=bytearray();deadline=time.monotonic()+65;call_sent=False
        while selector.get_map() and time.monotonic()<deadline:
            for key,_ in selector.select(.2):
                chunk=os.read(key.fileobj.fileno(),8192)
                if not chunk:selector.unregister(key.fileobj);continue
                if key.data=='err':errors.extend(chunk);continue
                output.extend(chunk);line_buffer.extend(chunk)
                while b'\n' in line_buffer:
                    line,_,rest=line_buffer.partition(b'\n');line_buffer=bytearray(rest)
                    if not line.startswith(b'{'):continue
                    event=json.loads(line);phases.append(event);print(json.dumps(event),flush=True)
                    if event.get('phase')=='registered':
                        if call_sent:raise RuntimeError('Duplicate readiness')
                        registered=state();record['registered']=registered
                        assert len(registered['nativeContacts'])==1 and registered['nativeChannels']==0
                        assert registered['nativeContactUsers']==[event.get('registeredContact')]
                        command=b'INCOMING_READY\n'+json.dumps(readiness.configuration()).encode()+b'\n' if readiness else b'INCOMING\n' if args.incoming else b'CALL\n'
                        process.stdin.write(command);process.stdin.flush();call_sent=True
                    elif event.get('phase')=='waiting-incoming':
                        if not args.incoming or route_started:raise RuntimeError('Unexpected incoming trigger')
                        route_started=True;record['incomingRoute']=incoming_route('arm')
                        record['originate']=incoming_route('originate')
                    elif event.get('phase')=='incoming':
                        pending=state();record['pendingAnswer']=pending
                        assert args.incoming and pending['nativeChannels']==1 and not pending['echoUp']
                        if readiness:
                            assert event.get('device')=='unknown' and event.get('simSlot')==0
                            observed=readiness.observation();record['readinessAtIncoming']=observed
                            assert observed['subscribers']==0 and len(observed['calls'])==1
                            assert observed['calls'][0]['native_ready_contact']==record['registered']['nativeContactUsers'][0]
                            assert observed['calls'][0]['device'] is None and observed['calls'][0]['sim_slot'] is None
                        else:assert event.get('device')=='MI' and event.get('simSlot')==2
                        command={'answer':b'ANSWER\n','decline':b'DECLINE\n','cancel':b'WAIT_CANCEL\n'}[args.incoming_action]
                        process.stdin.write(command);process.stdin.flush()
                    elif event.get('phase')=='waiting-cancel':
                        assert args.incoming and args.incoming_action=='cancel'
                        record['callerCancel']=incoming_route('cancel')
                    elif event.get('phase')=='established':
                        active=state();record['active']=active
                        assert active['nativeChannels']==1 and active['echoUp']
                    elif event.get('phase')=='connection-reopened':
                        reopened=state();record['reopened']=reopened
                        assert len(reopened['nativeContacts'])==1 and reopened['nativeChannels']==0
                        assert reopened['nativeContactUsers']==[event.get('registeredContact')]
                        assert reopened['nativeContactUsers']!=record['registered']['nativeContactUsers']
                        record['reopenedContactChanged']=reopened['nativeContacts']!=record['registered']['nativeContacts']
                        process.stdin.write(b'CLOSE_REOPENED\n');process.stdin.flush()
            if len(output)+len(errors)>131072:raise RuntimeError('Runtime diagnostic output exceeded limit')
        selector.close()
    except Exception as error:failure=type(error).__name__
    finally:
        if process:
            process.stdin.close();process.stdin=None
            try:out,err=process.communicate(timeout=12)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:out,err=process.communicate(timeout=5)
                except subprocess.TimeoutExpired:process.kill();out,err=process.communicate()
            output.extend(out);errors.extend(err);record['exitCode']=process.returncode
        text=(bytes(output)+bytes(errors)).decode(errors='replace')
        if secret in text:text='Private credential unexpectedly appeared; diagnostic withheld.';failure='CredentialInOutput'
        log=private/('native-apple-runtime-probe.log' if args.apple_audio else 'native-runtime-probe.log');log.write_text(text);log.chmod(0o600)
        for line in bytes(out if process else b'').splitlines():
            if line.startswith(b'{'):
                try:phases.append(json.loads(line))
                except json.JSONDecodeError:pass
        record.update(phases=phases,failure=failure,serverFailures=server_failures,checkedAt=datetime.now().astimezone().isoformat())
        # Persist first failing layer before independent cleanup checks.
        publish('client-terminal')
        if route_started:
            try:record['incomingRouteCleanup']=incoming_route('clean')
            except Exception as error:record['routeCleanupError']=type(error).__name__
        if readiness:
            try:
                record['readinessAfter']=readiness.observation()
                record['readinessTLSConnections']=readiness.connections
                readiness.close();record['readinessServiceStopped']=True
            except Exception as error:record['readinessCleanupError']=type(error).__name__
    try:
        after=state();record['after']=after
        record['cleanupVerified']=not after['nativeContacts'] and after['nativeChannels']==0 and after['ownedLocalChannels']==0 and (not route_started or record.get('incomingRouteCleanup',{}).get('routeRemoved') is True)
        record['deviceAvailabilityBeforeAfter']={name:[record.get('before',{}).get(name),after[name]] for name in ('tyyhAvailable','miAvailable')}
        record['browserContactsChanged']=after['browserContacts']!=record.get('before',{}).get('browserContacts')
    except Exception as error:record.update(cleanupVerified=False,postflightError=type(error).__name__)
    finished=[p for p in phases if p.get('phase')=='finished']
    record['passed']=not failure and record.get('exitCode')==0 and len(finished)==1 and finished[0].get('passed') is True and finished[0].get('exercise')==exercise and record['cleanupVerified']
    if args.apple_audio:
        driver=[p for p in phases if p.get('phase')=='apple-driver-cleaned']
        record['passed']=record['passed'] and len(driver)==1 and driver[0].get('productionAppleDriver') is True
        if exercise in ('outgoing-echo','incoming-answer'):
            media=[p for p in phases if p.get('phase')=='apple-driver-media']
            record['passed']=record['passed'] and len(media)==1 and media[0].get('pauseResume') is True and media[0].get('activationGate') is True and media[0].get('systemCallCoordinator') is True and media[0].get('systemProviderSubstituted') is True
    record['mediaVerified']=record['passed'] and exercise in ('outgoing-echo','incoming-answer') and finished[0].get('muteAndUnmute') is True
    if args.incoming_readiness:
        rows=record.get('readinessAfter',{}).get('calls',[])
        record['readinessVerified']=bool(record.get('readinessAtIncoming') and len(rows)==1 and rows[0]['ended']==1 and
                                         record.get('readinessTLSConnections',0)>0 and record.get('readinessServiceStopped'))
        record['cleanupVerified']=record['cleanupVerified'] and record.get('readinessServiceStopped',False)
        record['passed']=record['passed'] and record['readinessVerified']
    publish('postflight')
    print(json.dumps({k:v for k,v in record.items() if k not in ('build','before','registered','active','after','previousAttempts')}))
    if not record['passed']:raise RuntimeError('Runtime verification incomplete; inspect private evidence')


if __name__=='__main__':main()
