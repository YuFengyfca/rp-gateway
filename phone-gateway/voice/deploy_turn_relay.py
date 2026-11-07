#!/usr/bin/env python3
"""Stage, promote and commit the authenticated TURN/TCP relay.

--stage starts a15-minute candidate with independent recovery. --promote
backs up API/page/credentials and transfers recovery to a240-second guardian;
commit requires actual public-session system WKWebView media and cleanup.
No cellular calls, pushes or physical microphone access are performed here.
"""
from pathlib import Path
import argparse
import base64
import datetime
import getpass
import hashlib
import json
import uuid

from run_native_pcm_trial import Server
from deploy_voice_service import server_python

HERE = Path(__file__).resolve().parent
PRIVATE = HERE.parents[2] / 'work/phone-gateway/private-dashboard-state'


def stage(server):
    deployment = json.loads((PRIVATE / 'voice-service-deployment.json').read_text())
    attempt = str(uuid.uuid4())
    config = (HERE / 'turn.conf').read_text()
    assert config.count('__AUTH_SECRET__') == 1
    source = '''from pathlib import Path
import hashlib,json,os,pwd,secrets,shlex,socket,subprocess,time
from datetime import datetime,timezone
def cli(command):return subprocess.check_output(['asterisk','-rx',command],text=True).strip()
assert cli('database get original-sim service-owner')=='Value: '+OWNER
assert cli('core show channels count').startswith('0 active channels\\n0 active calls\\n')
assert cli('database get original-sim gateway')=='Value: gsmgateway'
with socket.socket() as check:check.bind(('0.0.0.0',19998))
target=Path('/opt/original-sim-voice/turn.conf')
assert not target.exists() and not target.is_symlink()
folder=Path(STAGE)/('turn-'+ATTEMPT)
folder.mkdir(mode=0o700)
secret=secrets.token_urlsafe(32)
private=folder/'candidate-secret.json'
fd=os.open(private,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
with os.fdopen(fd,'w') as out:json.dump({'turn_secret':secret},out)
raw=TEMPLATE.replace('__AUTH_SECRET__',secret).encode()
sha=hashlib.sha256(raw).hexdigest()
rules=[['allow','19998/tcp','comment','Original SIM TURN TCP'],
       ['allow','proto','udp','from','8.138.218.226','to','any','port','20002:20065','comment','Original SIM TURN PBX media'],
       ['allow','proto','udp','from','172.19.63.92','to','any','port','20002:20065','comment','Original SIM TURN PBX media']]
unit='original-sim-turn-candidate'
guard='original-sim-turn-recovery-'+ATTEMPT
cleanup="""from pathlib import Path
import subprocess,hashlib
folder=Path(FOLDER)
if not (folder/'committed').exists():
 subprocess.run(['systemctl','stop','original-sim-turn-candidate.service'],timeout=15)
 target=Path('/opt/original-sim-voice/turn.conf')
 if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest()==SHA:
  target.unlink()
  for rule in RULES:subprocess.run(['ufw','--force','delete']+rule,timeout=15,capture_output=True)
 (folder/'recovery-finished').write_text('candidate stopped and owned config/rules reconciled')
""".replace('FOLDER',repr(str(folder))).replace('SHA',repr(sha)).replace('RULES',repr(rules))
(folder/'recover.py').write_text(cleanup)
subprocess.run(['systemd-run','--quiet','--on-active=850s','--unit='+guard,
                '/usr/bin/python3',str(folder/'recover.py')],check=True,timeout=10)
try:
 fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o640)
 with os.fdopen(fd,'wb') as out:out.write(raw)
 group=pwd.getpwnam('turnserver').pw_gid
 os.chown(target,0,group);os.chmod(target,0o640)
 for rule in rules:subprocess.run(['ufw']+rule,check=True,timeout=15,capture_output=True)
 command=['systemd-run','--quiet','--unit='+unit,'--property=User=turnserver','--property=Group=turnserver',
   '--property=RuntimeMaxSec=900','--property=RuntimeDirectory=original-sim-turn',
   '--property=NoNewPrivileges=yes','--property=PrivateTmp=yes','--property=PrivateDevices=yes',
   '--property=ProtectSystem=strict','--property=ProtectHome=yes','--property=ProtectKernelTunables=yes',
   '--property=ProtectKernelModules=yes','--property=RestrictAddressFamilies=AF_INET AF_UNIX',
   '/usr/bin/turnserver','-c',str(target)]
 subprocess.run(command,check=True,timeout=10)
 time.sleep(.8)
 assert subprocess.check_output(['systemctl','is-active',unit],text=True).strip()=='active'
 print(json.dumps({'attempt':ATTEMPT,'stage':str(folder),'candidateService':unit,'guardUnit':guard,
  'configSha256':sha,'listenerPort':19998,'expiresAt':int(time.time())+850,
  'productionApiChanged':False,'productionPageChanged':False,'success':True}))
except BaseException:
 subprocess.run(['/usr/bin/python3',str(folder/'recover.py')],timeout=60,check=False)
 raise
'''
    source = ('OWNER=' + repr(deployment['owner']) + '\nSTAGE=' + repr(deployment['serverStage']) +
              '\nATTEMPT=' + repr(attempt) + '\nTEMPLATE=' + repr(config) + '\n' + source)
    result = json.loads(server_python(server, source))
    result['at'] = datetime.datetime.now().astimezone().isoformat()
    path = PRIVATE / 'turn-relay-current.json'
    if path.exists():
        with (PRIVATE / 'turn-relay-attempts.jsonl').open('a') as history:
            history.write(path.read_text().replace('\n', '') + '\n')
    path.write_text(json.dumps(result, indent=2))
    path.chmod(0o600)
    return result


def promote(server, expose_page=True):
    """Transfer recovery ownership before changing API/page; never commit yet."""
    current = json.loads((PRIVATE / 'turn-relay-current.json').read_text())
    deployment = json.loads((PRIVATE / 'voice-service-deployment.json').read_text())
    assert current['systemWebKitMedia']['success'] and current['systemWebKitMedia']['cleanupVerified']
    files = {key: base64.b64encode((HERE / name).read_bytes()).decode() for key, name in
             [('api', 'incoming_push.py'), ('page', 'index.html'), ('unit', 'original-sim-turn.service'), ('tests', 'test_incoming_push.py')]}
    source = '''from pathlib import Path
import base64,fcntl,hashlib,json,os,shutil,stat,subprocess,time
folder=Path(CURRENT['stage']);guard=CURRENT['guardUnit']+'-promotion'
api=Path('/opt/original-sim-voice/incoming_push.py');page=Path('/opt/original-sim-voice/webroot/call/index.html')
credentials=Path('/opt/smsgate-private/dashboard-state/credentials.json');unit=Path('/etc/systemd/system/original-sim-turn.service')
digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
run=lambda args:subprocess.run(args,check=True,capture_output=True,text=True,timeout=15)
cli=lambda c:run(['asterisk','-rx',c]).stdout.strip()
def replace(path,data,identity):
 temporary=path.with_name(path.name+'.turn-'+CURRENT['attempt'])
 fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,identity['mode'])
 with os.fdopen(fd,'wb') as stream:
  stream.write(data);stream.flush();os.fchown(stream.fileno(),identity['uid'],identity['gid']);os.fchmod(stream.fileno(),identity['mode']);os.fsync(stream.fileno())
 os.replace(temporary,path)
 directory=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
 try:os.fsync(directory)
 finally:os.close(directory)
with (folder/'promotion.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 assert not (folder/'committed').exists() and not (folder/'promotion-committed').exists()
 assert cli('database get original-sim service-owner')=='Value: '+OWNER
 assert cli('core show channels count').startswith('0 active channels\\n0 active calls\\n')
 assert cli('database get original-sim gateway')=='Value: gsmgateway'
 assert 'Contact:  remote/' not in cli('pjsip show contacts')
 assert digest(api)=='2cda0f78d6ba60dc642e7215514ff9f21eb35c5121aed35a8ec5e72ffaedd592'
 assert digest(page)==OLD_PAGE and not unit.exists()
 assert digest(Path('/opt/original-sim-voice/turn.conf'))==CURRENT['configSha256']
 assert run(['systemctl','is-active','original-sim-turn-candidate']).stdout.strip()=='active'
 metadata={}
 for label,path in [('api',api),('page',page),('credentials',credentials)]:
  info=path.stat();assert not path.is_symlink() and not os.listxattr(path) and stat.S_ISREG(info.st_mode) and info.st_uid==0
  metadata[label]={'uid':info.st_uid,'gid':info.st_gid,'mode':stat.S_IMODE(info.st_mode),'beforeSha256':digest(path)}
  shutil.copy2(path,folder/(label+'-before'))
 cfg=json.loads(credentials.read_text());assert 'turn_secret' not in cfg
 cfg['turn_secret']=json.loads((folder/'candidate-secret.json').read_text())['turn_secret']
 raw_credentials=json.dumps(cfg,ensure_ascii=False,indent=2).encode()
 raw_api=base64.b64decode(FILES['api']);raw_page=base64.b64decode(FILES['page']) if EXPOSE_PAGE else page.read_bytes();raw_unit=base64.b64decode(FILES['unit'])
 test_dir=folder/'api-checks';test_dir.mkdir(mode=0o700,exist_ok=True)
 (test_dir/'incoming_push.py').write_bytes(raw_api);(test_dir/'test_incoming_push.py').write_bytes(base64.b64decode(FILES['tests']))
 tests=subprocess.run(['/opt/original-sim-voice/push-venv/bin/python','-m','unittest','discover','-s',str(test_dir),'-p','test_incoming_push.py','-q'],capture_output=True,text=True,timeout=20)
 assert tests.returncode==0 and 'skipped' not in tests.stderr, 'Production-runtime candidate tests did not all pass'
 metadata['new']={'api':hashlib.sha256(raw_api).hexdigest(),'page':hashlib.sha256(raw_page).hexdigest(),'credentials':hashlib.sha256(raw_credentials).hexdigest(),'unit':hashlib.sha256(raw_unit).hexdigest()}
 (folder/'promotion-metadata.json').write_text(json.dumps(metadata))
 rollback="""from pathlib import Path
import fcntl,hashlib,json,os,stat,subprocess,time
folder=Path(FOLDER)
with (folder/'promotion.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 if (folder/'promotion-committed').exists():raise SystemExit(0)
 while True:
  calls=subprocess.check_output(['asterisk','-rx','core show channels count'],text=True)
  if calls.splitlines()[:2]==['0 active channels','0 active calls']:break
  (folder/'rollback-waiting-for-idle').touch();time.sleep(5)
 info=json.loads((folder/'promotion-metadata.json').read_text())
 paths={'api':'/opt/original-sim-voice/incoming_push.py','page':'/opt/original-sim-voice/webroot/call/index.html','credentials':'/opt/smsgate-private/dashboard-state/credentials.json'}
 for label,name in paths.items():
  p=Path(name)
  if hashlib.sha256(p.read_bytes()).hexdigest()==info['new'][label]:
   temporary=p.with_name(p.name+'.turn-restore');data=(folder/(label+'-before')).read_bytes()
   with temporary.open('xb') as out:out.write(data);out.flush();os.fsync(out.fileno())
   os.chown(temporary,info[label]['uid'],info[label]['gid']);os.chmod(temporary,info[label]['mode']);os.replace(temporary,p)
 unit=Path('/etc/systemd/system/original-sim-turn.service')
 if unit.exists() and hashlib.sha256(unit.read_bytes()).hexdigest()==info['new']['unit']:
  subprocess.run(['systemctl','disable','--now','original-sim-turn'],check=False,timeout=20,capture_output=True);unit.unlink();subprocess.run(['systemctl','daemon-reload'],check=True,timeout=15)
 subprocess.run(['systemctl','restart','original-sim-incoming'],check=True,timeout=20)
 marker=folder/'committed'
 if marker.exists():marker.unlink()
 subprocess.run(['/usr/bin/python3',str(folder/'recover.py')],check=True,timeout=75)
 (folder/'promotion-rolled-back').touch()
""".replace('FOLDER',repr(str(folder)))
 compile(rollback,'turn-rollback','exec')
 (folder/'rollback-promotion.py').write_text(rollback)
 run(['systemd-run','--quiet','--on-active=240s','--unit='+guard,'--property=TimeoutStartSec=86400','/usr/bin/python3',str(folder/'rollback-promotion.py')])
 # The promotion guardian now owns config/firewall recovery. The original
 # candidate guardian must not remove resources under the permanent service.
 (folder/'committed').write_text('recovery ownership transferred to '+guard)
 run(['systemctl','stop',CURRENT['guardUnit']+'.timer'])
 try:
  run(['systemctl','stop','original-sim-turn-candidate'])
  replace(unit,raw_unit,{'uid':0,'gid':0,'mode':0o644})
  run(['systemctl','daemon-reload']);run(['systemctl','enable','--now','original-sim-turn'])
  replace(api,raw_api,metadata['api']);replace(credentials,raw_credentials,metadata['credentials'])
  run(['systemctl','restart','original-sim-incoming'])
  assert run(['systemctl','is-active','original-sim-turn']).stdout.strip()=='active'
  assert run(['systemctl','is-active','original-sim-incoming']).stdout.strip()=='active'
  replace(page,raw_page,metadata['page'])
  print(json.dumps({'attempt':CURRENT['attempt'],'publishedAwaitingCommit':True,'promotionGuard':guard,'newPageSha256':metadata['new']['page'],'newApiSha256':metadata['new']['api'],'productionTests':tests.stderr.strip(),'expiresAt':int(time.time())+240}))
 except BaseException:
  # Release this transaction lock before the recovery process acquires it.
  fcntl.flock(lock,fcntl.LOCK_UN)
  subprocess.run(['/usr/bin/python3',str(folder/'rollback-promotion.py')],timeout=90,check=False)
  raise
'''
    source = ('CURRENT=' + repr(current) + '\nOWNER=' + repr(deployment['owner']) +
              '\nOLD_PAGE=' + repr(deployment['pageSha256']) + '\nEXPOSE_PAGE=' + repr(expose_page) + '\nFILES=' + repr(files) + '\n' + source)
    result = json.loads(server_python(server, source))
    current['promotion'] = result
    current['published'] = True
    (PRIVATE / 'turn-relay-current.json').write_text(json.dumps(current, indent=2))
    deployment['pageSha256'] = result['newPageSha256']
    deployment['turnPromotionPending'] = result
    (PRIVATE / 'voice-service-deployment.json').write_text(json.dumps(deployment, ensure_ascii=False, indent=2))
    return result


def commit(server):
    current = json.loads((PRIVATE / 'turn-relay-current.json').read_text())
    assert current['publicSystemWebKitMedia']['success'] and current['publicSystemWebKitMedia']['cleanupVerified']
    assert current['publicSystemWebKitMedia']['browserResult']['iceCredentialSource'] == 'authenticated public session'
    result = json.loads(server_python(server, 'CURRENT=' + repr(current) + '\n' + '''from pathlib import Path
import fcntl,hashlib,json,os,subprocess,time
folder=Path(CURRENT['stage'])
run=lambda args:subprocess.run(args,check=True,capture_output=True,text=True,timeout=15)
with (folder/'promotion.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 assert not (folder/'promotion-rolled-back').exists()
 info=json.loads((folder/'promotion-metadata.json').read_text())
 paths={'api':'/opt/original-sim-voice/incoming_push.py','page':'/opt/original-sim-voice/webroot/call/index.html','credentials':'/opt/smsgate-private/dashboard-state/credentials.json','unit':'/etc/systemd/system/original-sim-turn.service'}
 for label,name in paths.items():assert hashlib.sha256(Path(name).read_bytes()).hexdigest()==info['new'][label]
 assert run(['systemctl','is-active','original-sim-turn']).stdout.strip()=='active'
 assert run(['systemctl','is-enabled','original-sim-turn']).stdout.strip()=='enabled'
 assert run(['systemctl','is-active','original-sim-incoming']).stdout.strip()=='active'
 assert run(['asterisk','-rx','core show channels count']).stdout.startswith('0 active channels\\n0 active calls\\n')
 path=folder/'promotion-committed'
 fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
 with os.fdopen(fd,'w') as out:out.write(CURRENT['attempt']);out.flush();os.fsync(out.fileno())
 run(['systemctl','stop',CURRENT['promotion']['promotionGuard']+'.timer'])
 print(json.dumps({'committed':True,'attempt':CURRENT['attempt'],'pageSha256':info['new']['page'],'apiSha256':info['new']['api'],'relayEnabled':True,'atMs':int(time.time()*1000)}))
'''))
    current['commit'] = result
    current['published'] = True
    (PRIVATE / 'turn-relay-current.json').write_text(json.dumps(current, indent=2))
    for name in ['voice-service-deployment.json', 'dual-device-current.json']:
        path = PRIVATE / name
        state = json.loads(path.read_text())
        state['pageSha256'] = result['pageSha256']
        state['turnRelay'] = dict(result, evidence='turn-relay-current.json')
        state.pop('turnPromotionPending', None)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--stage', action='store_true')
    group.add_argument('--promote', action='store_true')
    group.add_argument('--commit', action='store_true')
    args = parser.parse_args()
    with Server(getpass.getpass('Server password: ')) as server:
        print(json.dumps(stage(server) if args.stage else promote(server) if args.promote else commit(server)))
