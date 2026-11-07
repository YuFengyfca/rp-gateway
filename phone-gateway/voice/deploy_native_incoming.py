#!/usr/bin/env python3
"""Deploy the checked additive native/web incoming service, with owned rollback.

Only the API implementation and extensions.conf change. Existing database rows,
credentials, phone identities, browser assets and SMS service remain in place.
The additive nullable column is deliberately retained after a file rollback.
"""
import base64
from datetime import datetime
import getpass
import hashlib
import json
from pathlib import Path
import uuid

from deploy_voice_service import server_python
from run_native_pcm_trial import Server
from voice_service import incoming_parallel_clients_dialplan

HERE = Path(__file__).resolve().parent
PRIVATE = HERE.parents[2] / 'work/phone-gateway/private-dashboard-state'
OLD_ROUTE = '318a55720e0a5cfafab149b5da994370fe19212aba63021e99f58e2509759f6d'
OLD_API = '664b5b4cd84966a5e016b1372aab9e02d947d8fe63dfdd088c13bbc9f6b6813e'

# The same small remote program handles promotion, checking, commit and the
# independent systemd recovery. Neither recovery nor commit restores a DB copy.
REMOTE = r'''
from pathlib import Path
import base64,fcntl,hashlib,http.client,json,os,re,secrets,sqlite3,stat,subprocess,sys,time
folder=Path(FOLDER)
config=json.loads((folder/'config.json').read_text())
paths={'api':Path('/opt/original-sim-voice/incoming_push.py'),'route':Path('/etc/asterisk/extensions.conf')}
state=Path('/opt/original-sim-voice/push-state')
protected=[Path(p) for p in config['protected']]
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def command(argv):return subprocess.run(argv,check=True,text=True,capture_output=True,timeout=12).stdout.strip()
def cli(c):return command(['/usr/sbin/asterisk','-rx',c])
def identity():
 assert cli('database get original-sim service-owner')=='Value: '+config['owner']
 assert cli('database get original-sim live')=='Value: 1'
 assert cli('database get original-sim test-attempt')=='Database entry not found.'
 assert cli('database get original-sim gateway')=='Value: gsmgateway'
def idle():
 # A persistent Message/ast_msg_queue is not a voice call.
 return not any(r and not r.startswith('Message/') for r in cli('core show channels concise').splitlines())
def available():
 rows=cli('pjsip show contacts').splitlines()
 return {name:any(re.match(r'\s*Contact:\s+'+re.escape(endpoint)+'/',r) and 'Avail' in r for r in rows)
         for name,endpoint in [('TYYH','gsmgateway'),('MI','xiaomi-gateway')]}
def db_rows():
 with sqlite3.connect(state/'calls.sqlite3') as db:
  result={}
  for table in ('subscriptions','sessions'):
   # Preserve values without copying private payloads into deployment records.
   result[table]={row[0]:hashlib.sha256(json.dumps(row,ensure_ascii=False).encode()).hexdigest()
                  for row in db.execute('SELECT * FROM '+table).fetchall()}
  return result
def replace(path,raw,info):
 tmp=path.with_name('.'+path.name+'.native-'+config['attempt'])
 fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
 try:
  with os.fdopen(fd,'wb') as stream:
   stream.write(raw);stream.flush();os.fchown(stream.fileno(),info['uid'],info['gid'])
   os.fchmod(stream.fileno(),info['mode']);os.fsync(stream.fileno())
  os.replace(tmp,path)
  directory=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
  try:os.fsync(directory)
  finally:os.close(directory)
 finally:
  if tmp.exists():tmp.unlink()
def snapshot():
 identity();assert idle(), 'Voice call in progress'
 phones=available();assert all(phones.values()), 'Phone unavailable'
 return {'phones':phones,'protected':{str(p):digest(p) for p in protected},'rows':db_rows()}
def preserved(before):
 assert {str(p):digest(p) for p in protected}==before['protected'], 'Unrelated configuration changed'
 current=db_rows()
 for table,rows in before['rows'].items():
  assert all(current[table].get(k)==v for k,v in rows.items()), 'Existing private row changed: '+table
 return {table:len(rows) for table,rows in before['rows'].items()}
def probe(include_native=True):
 # One owned, short-lived cookie, inserted without pruning any user session.
 token=secrets.token_hex(32);hashed=hashlib.sha256(token.encode()).hexdigest()
 owner=json.loads(Path('/opt/smsgate-private/dashboard-state/credentials.json').read_text())['owner_hash']
 with sqlite3.connect(state/'calls.sqlite3') as db:
  db.execute('INSERT INTO sessions VALUES (?,?,?,?)',(hashed,owner,time.time(),time.time()+90))
 result={}
 def request(path,body=None,authenticated=True):
  conn=http.client.HTTPSConnection('works.caufo.me',timeout=8)
  headers={'Origin':'https://works.caufo.me','X-Phone-Gateway':'1'}
  if authenticated:headers['Cookie']='__Host-original-card='+token
  if body is not None:headers['Content-Type']='application/json'
  try:
   conn.request('GET' if body is None else 'POST','/sms/api/calls/'+path,
                None if body is None else json.dumps(body),headers)
   response=conn.getresponse();return response.status,json.loads(response.read(32768))
  finally:conn.close()
 try:
  assert request('native/listen',{},False)[0]==401
  clients=[('web','e'*32)]+([('native','remote-native-'+'E'*15)] if include_native else [])
  for client,contact in clients:
   prefix='' if client=='web' else 'native/'
   status,_=request(prefix+'listen',{});assert status==400, (client,'listen',status)
   status,value=request(prefix+'ready',{'contact':contact,'id':config['attempt']})
   assert status==200 and value=={'accepted':False,'registered':False}, (client,status)
   result[client]={'authenticatedHandler':True,'unregisteredContactRejected':True}
  status,value=request('key');assert status==200 and isinstance(value.get('publicKey'),str)
  assert request('logout',{})==(200,{'loggedIn':False})
  with sqlite3.connect(state/'calls.sqlite3') as db:
   assert db.execute('SELECT 1 FROM sessions WHERE token_hash=?',(hashed,)).fetchone() is None
  result['logoutVerified']=True
 finally:
  with sqlite3.connect(state/'calls.sqlite3') as db:
   db.execute('DELETE FROM sessions WHERE token_hash=? AND owner_hash=?',(hashed,owner))
 return result
with Path('/opt/original-sim-voice/test-authorizations/.arm.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 if ACTION=='apply':
  assert not (folder/'metadata.json').exists()
  before=snapshot();metadata={'before':before,'files':{}}
  assert not any('Contact:  remote-native/' in r for r in cli('pjsip show contacts').splitlines())
  for name,path in paths.items():
   assert not path.is_symlink() and stat.S_ISREG(path.stat().st_mode) and not os.listxattr(path)
   assert digest(path)==config['old'][name]
   info=path.stat();metadata['files'][name]={'uid':info.st_uid,'gid':info.st_gid,'mode':stat.S_IMODE(info.st_mode)}
   (folder/(name+'.before')).write_bytes(path.read_bytes())
   raw=(folder/(name+'.candidate')).read_bytes();assert hashlib.sha256(raw).hexdigest()==config['new'][name]
  (folder/'metadata.json').write_text(json.dumps(metadata))
  command(['systemd-run','--quiet','--on-active=180s','--unit='+config['guard'],
           '--property=TimeoutStartSec=86400','/usr/bin/python3',str(folder/'recover.py')])
  assert command(['systemctl','is-active',config['guard']+'.timer'])=='active'
  for name,path in paths.items():replace(path,(folder/(name+'.candidate')).read_bytes(),metadata['files'][name])
  command(['systemctl','restart','original-sim-incoming.service'])
  command(['/usr/sbin/asterisk','-rx','dialplan reload'])
  print(json.dumps({'published':True,'guard':config['guard'],'phones':before['phones']}))
 elif ACTION=='rollback':
  if (folder/'committed').exists() or (folder/'rolled-back').exists():raise SystemExit(0)
  identity()
  while not idle():
   (folder/'waiting-for-idle').touch();fcntl.flock(lock,fcntl.LOCK_UN);time.sleep(3);fcntl.flock(lock,fcntl.LOCK_EX)
   if (folder/'committed').exists():raise SystemExit(0)
   identity()
  metadata=json.loads((folder/'metadata.json').read_text())
  assert all(digest(p) in (config['old'][n],config['new'][n]) for n,p in paths.items()), 'Foreign revision; recovery stopped'
  for name,path in paths.items():
   if digest(path)==config['new'][name]:replace(path,(folder/(name+'.before')).read_bytes(),metadata['files'][name])
  command(['systemctl','restart','original-sim-incoming.service']);command(['/usr/sbin/asterisk','-rx','dialplan reload'])
  assert all(digest(p)==config['old'][n] for n,p in paths.items())
  (folder/'rolled-back').write_text(str(time.time()));print(json.dumps({'rolledBack':True}))
 elif ACTION=='verify':
  metadata=json.loads((folder/'metadata.json').read_text());identity();assert idle()
  assert not (folder/'rolled-back').exists()
  assert all(digest(p)==config['new'][n] for n,p in paths.items())
  assert command(['systemctl','is-active','original-sim-incoming.service'])=='active'
  assert all(available().values())
  with sqlite3.connect(state/'calls.sqlite3') as db:
   assert 'native_ready_contact' in {r[1] for r in db.execute('PRAGMA table_info(calls)')}
  route=cli('dialplan show s@gsm-in')
  assert 'incoming-web-only' in route and 'Local/web@original-sim-client/n&Local/native@original-sim-client/n' in route
  branch=cli('dialplan show client@original-sim-client')
  assert 'REMOTE_READY_MODE=expired' in branch and '--client,${REMOTE_CLIENT}' in branch
  assert 'REMOTE_ENDPOINT=remote-native' in cli('dialplan show native@original-sim-client')
  result={'api':probe(),'preservedRows':preserved(metadata['before']),'phones':available(),
          'routeSha256':digest(paths['route']),'apiSha256':digest(paths['api']),'noVoiceCalls':idle()}
  assert result['noVoiceCalls']
  (folder/'verified.json').write_text(json.dumps(result));print(json.dumps(result))
 elif ACTION=='commit':
  result=json.loads((folder/'verified.json').read_text());metadata=json.loads((folder/'metadata.json').read_text())
  identity();assert idle() and not (folder/'rolled-back').exists()
  assert all(digest(p)==config['new'][n] for n,p in paths.items())
  preserved(metadata['before']);assert all(available().values())
  fd=os.open(folder/'committed',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
  with os.fdopen(fd,'w') as out:out.write(config['attempt']);out.flush();os.fsync(out.fileno())
  command(['systemctl','stop',config['guard']+'.timer'])
  print(json.dumps({'committed':True,'attempt':config['attempt'],'checks':result}))
 else:raise ValueError('Unknown action')
'''


def deploy(server):
    routing = json.loads((PRIVATE / 'native-incoming-routing-current.json').read_text())
    assert routing['passed'] and len(routing['checks']) == 9
    runtime = json.loads((PRIVATE / 'native-apple-runtime-current.json').read_text())
    assert runtime['passed'] and runtime['cleanupVerified'] and runtime['readinessVerified']
    api = (HERE / 'incoming_push.py').read_bytes()
    assert all(c['serverResult']['sourceSha256'] == hashlib.sha256(api).hexdigest() for c in routing['checks'])
    original = base64.b64decode(server.root("base64 -w0 /etc/asterisk/extensions.conf"))
    assert hashlib.sha256(original).hexdigest() == OLD_ROUTE
    changed = incoming_parallel_clients_dialplan(original.decode()).encode()
    assert hashlib.sha256(changed).hexdigest() == '27cc11b227dede0ce99af0ad07937fe84042a43fb77612358dee547f15046426'
    deployment = json.loads((PRIVATE / 'voice-service-deployment.json').read_text())
    attempt = str(uuid.uuid4())
    folder = '/opt/original-sim-voice/service-deployments/native-clients-' + attempt
    config = {'attempt': attempt, 'owner': deployment['owner'], 'old': {'api': OLD_API, 'route': OLD_ROUTE},
              'new': {'api': hashlib.sha256(api).hexdigest(), 'route': hashlib.sha256(changed).hexdigest()},
              'guard': 'original-sim-native-clients-' + attempt,
              'protected': ['/etc/asterisk/pjsip.conf', '/etc/asterisk/rtp.conf',
                            '/opt/original-sim-voice/webroot/call/index.html',
                            '/opt/smsgate-private/sms_dashboard.py',
                            '/opt/smsgate-private/dashboard-state/credentials.json',
                            '/opt/original-sim-voice/push-state/vapid.pem']}
    recover = 'FOLDER=' + repr(folder) + "\nACTION='rollback'\n" + REMOTE
    compile(recover, 'native-incoming-recovery', 'exec')
    files = {'config.json': json.dumps(config).encode(), 'api.candidate': api, 'route.candidate': changed,
             'recover.py': recover.encode()}
    staging = 'FOLDER=' + repr(folder) + '\nFILES=' + repr({k:base64.b64encode(v).decode() for k,v in files.items()}) + '''
from pathlib import Path
import base64,os
folder=Path(FOLDER);folder.mkdir(mode=0o700)
for name,raw in FILES.items():
 fd=os.open(folder/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
 with os.fdopen(fd,'wb') as out:out.write(base64.b64decode(raw))
'''
    server_python(server, staging)
    record = {'attempt': attempt, 'stage': folder, 'startedAt': datetime.now().astimezone().isoformat(),
              'candidate': config['new'], 'published': False, 'committed': False}
    target = PRIVATE / 'native-incoming-deployment-current.json'
    if target.exists():
        with (PRIVATE / 'voice-call-attempts.jsonl').open('a') as out:
            out.write(json.dumps({'nativeIncomingDeployment':json.loads(target.read_text())})+'\n')
    def save():
        target.write_text(json.dumps(record,ensure_ascii=False,indent=2));target.chmod(0o600)
    def action(name):
        source = 'FOLDER='+repr(folder)+'\nACTION='+repr(name)+'\nPROGRAM='+repr(REMOTE)+'''\nimport traceback
try:exec(compile(PROGRAM,'native-incoming-deployment','exec'))
except Exception:
 from pathlib import Path
 (Path(FOLDER)/(ACTION+'-failure.log')).write_text(traceback.format_exc())
 raise
'''
        return json.loads(server_python(server, source))
    save()
    try:
        record['promotion'] = action('apply');record['published'] = True;save()
        record['verification'] = action('verify');save()
        record['commit'] = action('commit');record['committed'] = True
        record['completedAt'] = datetime.now().astimezone().isoformat();save()
        deployment['nativeIncoming'] = dict(record['commit'], evidence=target.name)
        deployment['extensionsSha256'] = config['new']['route']
        (PRIVATE / 'voice-service-deployment.json').write_text(json.dumps(deployment,ensure_ascii=False,indent=2))
        return record
    except BaseException as error:
        record['errorType'] = type(error).__name__;save()
        # Even if the host disconnects or rollback must wait for an incoming
        # call, the independent guardian remains responsible for recovery.
        try:record['rollback'] = action('rollback')
        except Exception as recovery:record['rollbackErrorType'] = type(recovery).__name__
        save();raise


if __name__ == '__main__':
    with Server(getpass.getpass('Server password: ')) as server:
        result = deploy(server)
        print(json.dumps({k:result[k] for k in ('attempt','committed','verification')},ensure_ascii=False))
