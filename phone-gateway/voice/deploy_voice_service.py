#!/usr/bin/env python3
"""Deploy the reviewed fixed-device voice preview. Default is read-only.

--activate retains the candidate instead of reverting after a test window.
No call is placed. Credentials are read privately or entered through getpass.
The server tool records an APK attestation, not an independent audio verdict.
"""
import argparse
import base64
import zlib
import shlex
import datetime
import fcntl
import getpass
import hashlib
import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import time
import uuid
from run_native_call_trial import CallDevice
from run_native_pcm_trial import HERE, PRIVATE, Server, NODE
from run_voice_module_probe import save
from voice_service import REVIEWED_BACKEND

PREVIOUS_PAGE='9196e26b7359a085e184842bfca63343cd2df3c9f67216a00fe5355bc5ae94c5'
PREVIOUS_SERVICE_SHA='3f0950199f837eab93cd4fb61045cf5515e621cea4cff53ec6190f57da0f5572'
PAGE='/opt/original-sim-voice/webroot/call/index.html'


def parse_public_ui_result(output,service_owner,attempt=None):
    rows=[json.loads(line) for line in output.splitlines() if line.strip()]
    final=[row for row in rows if isinstance(row,dict) and row.get('publicUrl')=='https://works.caufo.me/call/'
           and row.get('owner')==service_owner and row.get('disconnected') is True
           and (attempt is None or row.get('attempt')==attempt)]
    if len(final)!=1:raise RuntimeError('Exactly one owned terminal UI result required')
    return final[0]


def server_python(server,source):
    payload=base64.b64encode(zlib.compress(source.encode())).decode()
    return server.root("python3 -c "+shlex.quote("import base64,zlib;exec(zlib.decompress(base64.b64decode("+repr(payload)+")))"))


def repair_message_routing(server,state):
    service=(HERE/'voice_service.py').read_text()
    return json.loads(server_python(server,f'''from pathlib import Path
import base64,fcntl,hashlib,json,os,stat,sys,subprocess
sys.path.insert(0,'/opt/original-sim-voice')
from arm_call_test import cli,value
stage=Path({state['serverStage']!r})/'message-routing'
tool=Path('/opt/original-sim-voice/voice_service.py')
assert hashlib.sha256(tool.read_bytes()).hexdigest()=={PREVIOUS_SERVICE_SHA!r}
source=base64.b64decode({base64.b64encode(service.encode()).decode()!r})
scope={{'__name__':'voice_service_repair'}};exec(compile(source,str(tool),'exec'),scope)
with Path('/opt/original-sim-voice/test-authorizations/.arm.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 assert value('service-owner')=={state['owner']!r} and value('live')=='1' and not value('test-attempt')
 assert cli('core show channels count').startswith('0 active channels\\n0 active calls\\n')
 paths=[Path('/etc/asterisk/extensions.conf'),Path('/etc/asterisk/pjsip.conf')]
 originals=[p.read_bytes() for p in paths]
 assert hashlib.sha256(originals[0]).hexdigest()=='28bb220eb12ebaeecb38dccbb2cd8ee6d439c456580c233182fdf292f69bf1c1'
 changed=scope['separate_message_routing'](*(b.decode() for b in originals))
 metadata=[p.stat() for p in paths]
 assert all(not p.is_symlink() and not os.listxattr(p) for p in paths)
 stage.mkdir(mode=0o700)
 for p,data in zip(paths,originals):
  backup=stage/p.name;backup.write_bytes(data);backup.chmod(0o600)
 (stage/'voice_service.py').write_bytes(tool.read_bytes());(stage/'voice_service.py').chmod(0o600)
 def replace(p,data,s):
  temporary=p.with_name(p.name+'.voice-message-repair')
  fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
  with os.fdopen(fd,'wb') as out:
   out.write(data);out.flush();os.fchown(out.fileno(),s.st_uid,s.st_gid);os.fchmod(out.fileno(),stat.S_IMODE(s.st_mode));os.fsync(out.fileno())
  os.replace(temporary,p)
 cli('database put original-sim live 0')
 try:
  assert cli('core show channels count').startswith('0 active channels\\n0 active calls\\n')
  for p,text,s in zip(paths,changed,metadata):replace(p,text.encode(),s)
  cli('dialplan reload');cli('pjsip reload')
  assert 'GROUP_COUNT(original-sim@voice)' in cli('dialplan show single-sim')
  assert 'message-in' in cli('dialplan show message-in')
  for endpoint in ['gsmgateway','remote']:
   assert any(line.strip().startswith('message_context') and line.strip().endswith(': message-in') for line in cli('pjsip show endpoint '+endpoint).splitlines())
  replace(tool,source,tool.stat())
 except BaseException:
  for p,data,s in zip(paths,originals,metadata):replace(p,data,s)
  cli('dialplan reload');cli('pjsip reload')
  raise
 finally:cli('database put original-sim live 1')
 print(json.dumps(dict(owner={state['owner']!r},messageContext='message-in',voiceGroupCategory='voice',
   serverDialplanSha256=hashlib.sha256(paths[0].read_bytes()).hexdigest(),backupStage=str(stage),
   enabled=value('live')=='1',callsPlaced=0)))
'''))


def bootstrap_check():
    credentials=dict(line.split(': ',1) for line in (PRIVATE/'access.txt').read_text().splitlines() if ': ' in line)
    authorization=base64.b64encode((credentials['Username']+':'+credentials['Password']).encode()).decode()
    context=ssl.create_default_context()
    connection=http.client.HTTPSConnection('works.caufo.me',18463,context=context,timeout=10)
    connection.sock=context.wrap_socket(socket.create_connection(('127.0.0.1',18463),timeout=10),server_hostname='works.caufo.me')
    try:
        connection.request('GET','/sms/api/voice-session',headers={'Authorization':'Basic '+authorization,'X-Phone-Gateway':'1'})
        response=connection.getresponse();body=response.read(8193)
        if response.status!=200 or len(body)>8192:raise RuntimeError('Unified owner login is unavailable')
        result=json.loads(body)
        if result.get('username')!='remote' or not re.fullmatch('[A-Za-z0-9_-]{24,128}',result.get('password','')):
            raise RuntimeError('Unified voice identity differs')
        return {'httpsOwnerBootstrap':True,'sipDomain':result.get('sip_domain'),'secretLogged':False}
    finally:connection.close()


def refresh_page(server,state):
    """Replace only static HTML; preserve registered clients and active calls."""
    page=(HERE/'index.html').read_bytes()
    page_sha=hashlib.sha256(page).hexdigest()
    evidence=json.loads(server_python(server,f'''from pathlib import Path
import base64,fcntl,hashlib,json,os,stat,sys
sys.path.insert(0,'/opt/original-sim-voice')
from voice_service import status
p=Path({PAGE!r});stage=Path({state['serverStage']!r})
assert not stage.is_symlink() and stage.is_dir() and stage.stat().st_uid==0 and stat.S_IMODE(stage.stat().st_mode)==0o700
with Path('/opt/original-sim-voice/test-authorizations/.arm.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 current=status()
 assert current['owner']=={state['owner']!r} and current['enabled'] and not current['diagnosticActive']
 assert current['backendAttestedSha256']=={REVIEWED_BACKEND!r}
 assert not p.is_symlink() and not os.listxattr(p)
 old=p.read_bytes();old_sha=hashlib.sha256(old).hexdigest()
 assert old_sha in ({state['pageSha256']!r},{page_sha!r})
 if old_sha!={page_sha!r}:
  backup=stage/('page-rollback-'+old_sha+'.html')
  if backup.exists():assert not backup.is_symlink() and backup.read_bytes()==old
  else:
   with backup.open('xb') as out:os.fchmod(out.fileno(),0o600);out.write(old);out.flush();os.fsync(out.fileno())
  s=p.stat();temporary=p.with_name(p.name+'.normal-service-update')
  fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
  with os.fdopen(fd,'wb') as out:
   out.write(base64.b64decode({base64.b64encode(page).decode()!r}));out.flush()
   os.fchown(out.fileno(),s.st_uid,s.st_gid);os.fchmod(out.fileno(),stat.S_IMODE(s.st_mode));os.fsync(out.fileno())
  os.replace(temporary,p)
 assert hashlib.sha256(p.read_bytes()).hexdigest()=={page_sha!r}
 print(json.dumps(dict(owner=current['owner'],previousPageSha256=old_sha,pageSha256={page_sha!r},
   existingClientsPreserved=True,serverReloaded=False,callsPlaced=0)))
'''))
    state['pageSha256']=page_sha;state['pageRefresh']=evidence
    state['updatedAt']=datetime.datetime.now().astimezone().isoformat()
    save(PRIVATE/'voice-service-deployment.json',state)
    return evidence


def start_incoming_standby(server,device,state,attempt,record):
    """Register first, then report readiness; no App installation or arm window.

    The detached client has a one-hour admission wait and60-second call limit.
    Its host call lock is retained until SIP and cellular cleanup are confirmed.
    """
    journal=PRIVATE/'voice-service-deployment.jsonl'
    with journal.open('a') as output:
        journal.chmod(0o600);offset=output.tell()
        command=[NODE,str(HERE/'check_voice_connection.mjs'),state['owner'],'--wait-incoming-ui',attempt]
        process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,start_new_session=True)
    try:
        deadline=time.monotonic()+22;ready=None
        while process.poll() is None and time.monotonic()<deadline:
            with journal.open() as source:source.seek(offset);text=source.read(65537)
            if len(text)>65536:raise RuntimeError('Standby registration log exceeded bound')
            for line in text.splitlines():
                try:row=json.loads(line)
                except ValueError:continue
                if row.get('phase')=='public-incoming-ready' and row.get('attempt')==attempt:ready=row;break
            if ready:break
            time.sleep(.1)
        if ready is None:raise RuntimeError('Incoming standby did not finish registration')
        contact=ready.get('contactUser','')
        if not re.fullmatch('[a-z0-9]{1,32}',contact):raise RuntimeError('Unknown registered contact')
        contacts=server.root("asterisk -rx 'pjsip show contacts'")
        if sum('remote/sip:'+contact+'@' in line for line in contacts.splitlines())!=1:
            raise RuntimeError('Standby contact not confirmed by server')
        start=subprocess.check_output(['/bin/ps','-p',str(process.pid),'-o','lstart='],text=True).strip()
        if not start:raise RuntimeError('Standby process identity unavailable')
        standby={**ready,'pid':process.pid,'processStart':start,'command':command,'journalOffset':offset,
                 'beforeSessions':device.before_sessions,'status':'waiting','createdAt':datetime.datetime.now().astimezone().isoformat()}
        state['incomingStandby']=standby;save(PRIVATE/'voice-service-deployment.json',state)
        record('normal-incoming-standby-ready',standby=standby)
        return standby
    except BaseException:
        if process.poll() is None:process.terminate();process.wait(timeout=12)
        raise


def deploy(server,device,owner,record):
    device.preflight();server.inspect()
    if device.candidate_sha!=REVIEWED_BACKEND:raise RuntimeError('Candidate differs from the reviewed native backend')
    page=(HERE/'index.html').read_bytes();service=(HERE/'voice_service.py').read_bytes()
    stage='/opt/original-sim-voice/service-deployments/'+uuid.UUID(owner).hex
    source=f'''from pathlib import Path
import base64,hashlib,json,os,stat
p=Path({PAGE!r});original=p.read_bytes();s=p.stat()
assert not p.is_symlink() and not os.listxattr(p)
assert hashlib.sha256(original).hexdigest()=={PREVIOUS_PAGE!r}
parent=Path('/opt/original-sim-voice/service-deployments')
parent.mkdir(mode=0o700,exist_ok=True)
assert not parent.is_symlink() and parent.stat().st_uid==0 and stat.S_IMODE(parent.stat().st_mode)==0o700
d=Path({stage!r});d.mkdir(mode=0o700)
(d/'owner').write_text({owner!r});(d/'index.html').write_bytes(original)
(d/'page-metadata.json').write_text(json.dumps(dict(uid=s.st_uid,gid=s.st_gid,mode=stat.S_IMODE(s.st_mode))))
data=base64.b64decode({base64.b64encode(service).decode()!r})
target=Path('/opt/original-sim-voice/voice_service.py')
assert not target.exists() and not target.is_symlink()
target.write_bytes(data);target.chmod(0o700)
'''
    server_python(server,source);record('server-backup-created',stage=stage)
    record('owner-bootstrap-verified',**bootstrap_check())
    staged=committed=enabled=False
    try:
        staged=True;device.stage(owner);device.install();server.wait_gateway();device.ready()
        record('reviewed-phone-backend-reachable',sha256=device.candidate_sha)
        root=device.device
        # Hold the recovery mutex permanently after committing. A waiting old
        # guardian cannot pass its cancellation check and later restore the APK.
        root.phone.root(f'''set -eu
umask 077
[ "$(cat {root.directory}/owner)" = {root.owner_token} ]
mkdir {root.directory}/recovery.lock
printf '%s\\n' {owner} > {root.directory}/recovery.lock/commit-owner
touch {root.directory}/guardian-cancelled
''')
        committed=True
        if root.installed_sha()!=REVIEWED_BACKEND:raise RuntimeError('Candidate changed at commit')
        page_sha=hashlib.sha256(page).hexdigest()
        server_python(server,f'''from pathlib import Path
import base64,hashlib,os,json
p=Path({PAGE!r});d=Path({stage!r})
assert (d/'owner').read_text()=={owner!r}
assert hashlib.sha256(p.read_bytes()).hexdigest()=={PREVIOUS_PAGE!r}
identity=json.loads((d/'page-metadata.json').read_text());temporary=d/'new-page'
fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,identity['mode'])
with os.fdopen(fd,'wb') as out:
 out.write(base64.b64decode({base64.b64encode(page).decode()!r}));out.flush();os.fchown(out.fileno(),identity['uid'],identity['gid']);os.fsync(out.fileno())
os.replace(temporary,p)
assert hashlib.sha256(p.read_bytes()).hexdigest()=={page_sha!r}
''')
        result=json.loads(server.root('python3 /opt/original-sim-voice/voice_service.py enable --owner '+owner+' --backend-sha256 '+REVIEWED_BACKEND))
        enabled=result.get('enabled') is True and result.get('owner')==owner
        if not enabled:raise RuntimeError('Normal routing did not confirm its owner')
        state={'owner':owner,'phoneStage':root.directory,'phoneStageOwner':root.owner_token,
               'serverStage':stage,'backendSha256':REVIEWED_BACKEND,'pageSha256':page_sha,
               'enabled':True,'phoneCommitted':True,'normalRouting':result,'callsPlaced':0,
               'humanDuplexVerified':False,'updatedAt':datetime.datetime.now().astimezone().isoformat()}
        save(PRIVATE/'voice-service-deployment.json',state);record('normal-voice-preview-enabled',**state)
        return state
    finally:
        # Once committed, leave the reviewed backend installed even if the
        # SSH result was lost. Re-read server/phone state before any next step.
        if staged and not committed:
            device.restore();record('uncommitted-phone-restored')
        if committed and not enabled:
            record('phone-committed-server-result-unconfirmed',phoneStage=device.device.directory,owner=owner)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--activate',action='store_true')
    parser.add_argument('--verify-web',action='store_true',help='Check public owner login/SIP registration; requires no connected client or call')
    parser.add_argument('--verify-outgoing',action='store_true',help='Make one10010 call through the ordinary public UI with a silent synthetic microphone')
    parser.add_argument('--repair-message-routing',action='store_true',help='Separate SIP messages from the known persistent voice routing')
    parser.add_argument('--standby-incoming',action='store_true',help='Register a bounded normal UI client before coordinating a real incoming call')
    parser.add_argument('--refresh-page',action='store_true',help='Update static HTML without disconnecting existing clients or reloading the PBX')
    parser.add_argument('--serial',default='S8090S00402142011746');args=parser.parse_args()
    if sum([args.activate,args.verify_web,args.verify_outgoing,args.repair_message_routing,args.standby_incoming,args.refresh_page])>1:parser.error('Select one action')
    device=CallDevice(args.serial)
    if not any([args.activate,args.verify_web,args.verify_outgoing,args.repair_message_routing,args.standby_incoming,args.refresh_page]):
        print(json.dumps({'activate':False,'reviewedBackend':REVIEWED_BACKEND,
                          'candidateSha256':device.candidate_sha,'installedSha256':device.device.installed_sha()}));return
    owner=str(uuid.uuid4());journal=PRIVATE/'voice-service-deployment.jsonl'
    def record(phase,**fields):
        row={'phase':phase,'time':datetime.datetime.now().astimezone().isoformat(),**fields}
        with journal.open('a') as out:journal.chmod(0o600);out.write(json.dumps(row)+'\n')
        print(json.dumps(row),flush=True)
    with (PRIVATE/'native-voip-trial.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.refresh_page:
            state=json.loads((PRIVATE/'voice-service-deployment.json').read_text())
            with Server(getpass.getpass('SSH password (not stored): ')) as server:
                record('normal-static-page-refreshed',evidence=refresh_page(server,state))
            return
        if args.repair_message_routing:
            state=json.loads((PRIVATE/'voice-service-deployment.json').read_text())
            with Server(getpass.getpass('SSH password (not stored): ')) as server:
                evidence=repair_message_routing(server,state)
                state['messageRoutingRepair']=evidence;save(PRIVATE/'voice-service-deployment.json',state)
                record('message-routing-repaired',evidence=evidence)
            return
        if args.verify_web or args.verify_outgoing or args.standby_incoming:
            state=json.loads((PRIVATE/'voice-service-deployment.json').read_text())
            with Server(getpass.getpass('SSH password (not stored): ')) as server:
                current=json.loads(server.root('python3 /opt/original-sim-voice/voice_service.py status'))
                if current.get('owner')!=state['owner'] or not current.get('enabled') or current['channels']!=['0 active channels','0 active calls']:
                    raise RuntimeError('Owned normal service not idle')
                contacts=server.root("asterisk -rx 'pjsip show contacts'")
                if any(re.search(r'^\s*Contact:\s+remote/',line) for line in contacts.splitlines()):
                    raise RuntimeError('A remote client is already connected; preserve it')
                if sum('gsmgateway/' in line and ' Avail ' in line for line in contacts.splitlines())!=1:
                    raise RuntimeError('Phone SIP contact is not reachable; no call attempted')
                command=[NODE,str(HERE/'check_voice_connection.mjs'),state['owner']]
                if args.verify_outgoing or args.standby_incoming:
                    if args.serial!='S8090S00402142011746' or device.device.installed_sha()!=REVIEWED_BACKEND:
                        raise RuntimeError('Persistent phone backend differs')
                    device.device.phone.idle()
                    network=json.loads(device.device.phone.root('''set -eu
[ "$(sha256sum /data/local/tmp/network-registration-probe.jar | cut -d ' ' -f 1)" = b155d92d569353f35bdaa0870ed3bff7b3ae3e28b2b6db3df24c066e7d6ac1b5 ]
CLASSPATH=/data/local/tmp/network-registration-probe.jar app_process /system/bin NetworkRegistrationProbe --read-only'''))
                    if network.get('imsRegistered') is not True:
                        raise RuntimeError('Cellular IMS is not registered; no automatic call attempted')
                    device.before_sessions=device.device.phone.root('ls -1 /data/local/tmp/original-sim-native-voice').splitlines()
                    if args.standby_incoming:
                        start_incoming_standby(server,device,state,owner,record);return
                    command+=['--call-10010',owner]
                    record('public-ui10010-starting',attempt=owner,serviceOwner=state['owner'],network=network)
                result=subprocess.run(command,capture_output=True,text=True,timeout=180 if args.verify_outgoing else 50)
                # Preserve child observations before parsing; the checker emits
                # progress JSON lines as well as its single terminal result.
                with journal.open('a') as out:
                    journal.chmod(0o600);out.write(result.stdout)
                if result.returncode:
                    record('public-ui-check-failed',outgoing=args.verify_outgoing,exitCode=result.returncode,
                           error=result.stderr[-6000:])
                    raise RuntimeError('Public UI check failed; inspect its owned call and ledger before repeating')
                evidence=parse_public_ui_result(result.stdout,state['owner'],owner if args.verify_outgoing else None)
                if args.verify_outgoing:
                    deadline=time.monotonic()+10
                    while True:
                        evidence['nativeSession']=device.collect()
                        properties=evidence['nativeSession'].get('result','')
                        if evidence['nativeSession'].get('sessionFound') and 'controller_terminal=true' in properties.splitlines():break
                        if time.monotonic()>=deadline:break
                        time.sleep(.25)
                    properties=evidence['nativeSession'].get('result','')
                    if not evidence['nativeSession'].get('sessionFound') or not all(value in properties.splitlines() for value in
                        ['controller_terminal=true','controller_exit=0','restored=true','cleanup_verified=true']):
                        record('normal-phone-cleanup-unconfirmed',evidence=evidence)
                        raise RuntimeError('Native lifecycle not confirmed; preserve its ownership')
                    evidence['serverAfter']=json.loads(server.root('python3 /opt/original-sim-voice/voice_service.py status'))
                    if evidence['serverAfter'].get('owner')!=state['owner'] or not evidence['serverAfter'].get('enabled') or \
                       evidence['serverAfter'].get('channels')!=['0 active channels','0 active calls']:
                        record('normal-service-final-state-unconfirmed',evidence=evidence)
                        raise RuntimeError('Normal routing final state differs')
                # A check can outlive a human feedback update. Merge just its
                # result into current state instead of overwriting that update
                # with the snapshot taken before the browser was started.
                latest=json.loads((PRIVATE/'voice-service-deployment.json').read_text())
                if latest.get('owner')!=state['owner']:raise RuntimeError('Deployment owner changed during verification')
                latest['publicWebOutgoing' if args.verify_outgoing else 'publicWebConnection']=evidence
                save(PRIVATE/'voice-service-deployment.json',latest)
                record('public-ui10010-verified' if args.verify_outgoing else 'public-owner-login-verified',evidence=evidence)
                return
        record('deployment-started',owner=owner)
        with Server(getpass.getpass('SSH password (not stored): ')) as server:deploy(server,device,owner,record)


if __name__=='__main__':main()
