#!/usr/bin/env python3
"""Stage encrypted handset intake behind isolated TLS; no production SMS.

The temporary nginx uses the existing certificate on a loopback-only port.
Synthetic messages enter only the isolated database, never the owner's inbox.
"""
import base64
import hashlib
import json
from pathlib import Path
import uuid

from deploy_voice_service import server_python

ROOT = Path(__file__).resolve().parents[3]
PRIVATE = ROOT / 'work/phone-gateway/private-dashboard-state'
BASE_LOCATION = '''location = /sms/api/gateway-incoming {
    client_max_body_size 64k;
    proxy_pass http://127.0.0.1:18789/api/gateway-incoming;
    proxy_set_header Host $host;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_connect_timeout 3s;
    proxy_read_timeout 15s;
    proxy_send_timeout 15s;
    proxy_next_upstream off;
    proxy_cache off;
    proxy_buffering off;
    access_log off;
}

'''
LOCATION = BASE_LOCATION + BASE_LOCATION.replace('gateway-incoming','gateway-sync')


def stage(server):
    owner = uuid.uuid4().hex
    directory = '/opt/smsgate-private/deployments/gateway-sms-' + owner
    files = {name: (ROOT / 'outputs/phone-gateway' / name).read_bytes()
             for name in ('sms_dashboard.py', 'gateway_sms.py')}
    files['nginx-intake.conf'] = LOCATION.encode()
    packed = {name: base64.b64encode(data).decode() for name, data in files.items()}
    result = json.loads(server_python(server, f'''
import base64,hashlib,http.client,json,os,pathlib,secrets,socket,ssl,subprocess,sys,threading,time,uuid
from http.server import ThreadingHTTPServer
p=pathlib.Path({directory!r});p.mkdir(mode=0o700,parents=True)
for name,data in {packed!r}.items():
 f=p/name;f.write_bytes(base64.b64decode(data));f.chmod(0o600)
sys.path.insert(0,str(p))
import sms_dashboard as dashboard
import gateway_sms as sms
key=secrets.token_bytes(32);secret=secrets.token_bytes(32)
store=sms.GatewaySmsStore(p/'fixture.sqlite3',secret,{{'xiaomi-gateway':key}})
class Original:
 def call(self,*args,**kwargs):return []
gateway=dashboard.Gateway(p/'requests.sqlite3',Original(),sms_store=store)
backend=ThreadingHTTPServer(('127.0.0.1',0),dashboard.handler(gateway,hashlib.sha256(b'fixture-owner').hexdigest(),'https://works.caufo.me'))
worker=threading.Thread(target=backend.serve_forever,daemon=True);worker.start()
listener=socket.socket();listener.bind(('127.0.0.1',0));port=listener.getsockname()[1];listener.close()
location=(p/'nginx-intake.conf').read_text().replace('127.0.0.1:18789','127.0.0.1:'+str(backend.server_port))
original=(pathlib.Path('/opt/smsgate-private/nginx-console.conf')).read_text()
original=original.replace({LOCATION!r},'').replace({BASE_LOCATION!r},'')
location+=original.replace('127.0.0.1:18789','127.0.0.1:'+str(backend.server_port))
config='pid '+str(p/'nginx.pid')+'; error_log '+str(p/'nginx-error.log')+'; events {{}} http {{ access_log off; server {{ listen 127.0.0.1:'+str(port)+' ssl; server_name works.caufo.me; ssl_certificate /etc/letsencrypt/live/works.caufo.me/fullchain.pem; ssl_certificate_key /etc/letsencrypt/live/works.caufo.me/privkey.pem; '+location+' }} }}'
(p/'nginx.conf').write_text(config)
process=subprocess.Popen(['/usr/sbin/nginx','-c',str(p/'nginx.conf'),'-p',str(p),'-g','daemon off;'],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
def request(raw,authorization=None,path='gateway-incoming',owner=False):
 context=ssl.create_default_context();c=http.client.HTTPSConnection('works.caufo.me',port,context=context,timeout=5)
 c.sock=context.wrap_socket(socket.create_connection(('127.0.0.1',port),timeout=5),server_hostname='works.caufo.me')
 headers={{'Content-Type':'application/json'}}
 if owner:headers.update({{'Origin':'https://works.caufo.me','X-Phone-Gateway':'1'}})
 if authorization:headers['Authorization']=authorization
 try:
  c.request('POST','/sms/api/'+path,raw,headers);r=c.getresponse();return r.status,r.read(70000)
 finally:c.close()
try:
 for _ in range(30):
  if process.poll() is not None:raise RuntimeError('Isolated TLS proxy exited')
  try:
   with socket.create_connection(('127.0.0.1',port),timeout=.2):break
  except OSError:time.sleep(.05)
 now=int(time.time());ident=str(uuid.uuid4())
 value=dict(version=1,gateway='xiaomi-gateway',id=ident,sender='SYNTHETIC',text='isolated-fixture-'*700,receivedAtMs=now*1000,parts=100,simNumber=2)
 raw=sms.canonical(value);auth='GatewaySMS xiaomi-gateway:%s:%s'%(now,sms.signature(key,now,raw))
 assert len(raw)>4096
 first=request(raw,auth);assert first[0]==200 and json.loads(first[1])['stored'] is True
 duplicate=request(raw,auth);assert duplicate==first
 assert request(raw)[0]==401
 value['text']='conflicting';conflict=sms.canonical(value)
 assert request(conflict,'GatewaySMS xiaomi-gateway:%s:%s'%(now,sms.signature(key,now,conflict)))[0]==409
 assert request(b'x'*65537,auth)[0]==413
 again=sms.GatewaySmsStore(p/'fixture.sqlite3',secret,{{'xiaomi-gateway':key}}).history()
 assert len(again['items'])==1 and again['items'][0]['simNumber']==2
 blob=(p/'fixture.sqlite3').read_bytes();assert b'isolated-fixture-' not in blob
 def sync(reports=[]):
  data=sms.canonical(dict(version=1,gateway='xiaomi-gateway',slots=[2],reports=reports))
  answer=request(data,'GatewaySMS xiaomi-gateway:%s:%s'%(now,sms.signature(key,now,data)),path='gateway-sync')
  assert answer[0]==200;return json.loads(answer[1])
 assert sync()['commands']==[]
 outbound=str(uuid.uuid4());owner_auth='Basic '+base64.b64encode(b'owner:fixture-owner').decode()
 queued=request(sms.canonical(dict(id=outbound,phone='10010',text='isolated-outgoing',sim=2,device='xiaomi')),owner_auth,path='send',owner=True)
 assert queued[0]==200 and json.loads(queued[1])['recipient_state']=='Pending'
 command=sync()['commands'];assert len(command)==1 and command[0]['id']==outbound and command[0]['sim']==2
 assert sync()['commands']==command
 assert sync([dict(id=outbound,revision=1,state='Sent')])['commands']==[]
 assert store.outgoing_status(outbound)['state']=='Sent'
 assert b'isolated-outgoing' not in (p/'fixture.sqlite3').read_bytes()
 print(json.dumps(dict(owner={owner!r},directory=str(p),success=True,tlsIdentityVerified=True,over4kAccepted=True,over64kRejected=True,duplicateCommittedOnce=True,conflictRejected=True,unauthenticatedRejected=True,encryptedAtRest=True,outgoingTlsLifecycle=True,productionChanged=False)))
finally:
 if process.poll() is None:
  process.terminate()
  try:process.wait(timeout=3)
  except subprocess.TimeoutExpired:process.kill();process.wait(timeout=3)
 backend.shutdown();backend.server_close();worker.join(timeout=2)
 for name in ['fixture.sqlite3','fixture.sqlite3-journal','fixture.sqlite3-wal','fixture.sqlite3-shm','requests.sqlite3','requests.sqlite3-journal','nginx.conf','nginx.pid','nginx-error.log']:
  (p/name).unlink(missing_ok=True)
'''))
    result['hashes'] = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    path = PRIVATE / 'gateway-sms-stage-current.json'
    path.write_text(json.dumps(result, indent=2)); path.chmod(0o600)
    return result


def activate(server, staged, previous_dashboard_sha='9addcd5037271238522733ff76b75128f6282de0de4a74682bd077fa800c77a5', previous_module_sha=None):
    """Owned atomic replacement and delayed recovery; no message insertion."""
    assert staged['success'] and staged['productionChanged'] is False
    result = json.loads(server_python(server, f'''
import fcntl,hashlib,hmac,http.client,json,os,pathlib,secrets,shutil,subprocess,time
p=pathlib.Path({staged['directory']!r});owner={staged['owner']!r}
root=pathlib.Path('/opt/smsgate-private');state=root/'dashboard-state'
paths=[root/'sms_dashboard.py',root/'nginx-console.conf',state/'credentials.json']
expected={staged['hashes']!r}
for name,digest in expected.items():assert hashlib.sha256((p/name).read_bytes()).hexdigest()==digest
assert hashlib.sha256(paths[0].read_bytes()).hexdigest()=={previous_dashboard_sha!r}
if {previous_module_sha!r} is None:assert not (root/'gateway_sms.py').exists()
else:
 assert hashlib.sha256((root/'gateway_sms.py').read_bytes()).hexdigest()=={previous_module_sha!r}
 paths.append(root/'gateway_sms.py')
def atomic(path,data):
 temporary=path.with_name(path.name+'.sms-'+owner)
 fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
 with os.fdopen(fd,'wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
 os.replace(temporary,path)
with (root/'.sms-deploy.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 calls=subprocess.run(['/usr/sbin/asterisk','-rx','core show channels count'],capture_output=True,text=True,check=True).stdout
 assert '0 active calls' in calls
 cfg=json.loads(paths[2].read_text())
 before={{str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}}
 for index,path in enumerate(paths):
  assert not path.is_symlink();shutil.copyfile(path,p/('rollback-'+str(index)));(p/('rollback-'+str(index))).chmod(0o600)
 cfg.setdefault('gateway_sms_key',secrets.token_urlsafe(32))
 previous=paths[1].read_bytes()
 if previous.startswith({LOCATION.encode()!r}):previous=previous[len({LOCATION.encode()!r}):]
 elif previous.startswith({BASE_LOCATION.encode()!r}):previous=previous[len({BASE_LOCATION.encode()!r}):]
 additions=(p/'nginx-intake.conf').read_bytes()+previous
 assert additions.count(b'location = /sms/api/gateway-incoming')==1
 guard="""import pathlib,subprocess,os
p=pathlib.Path(DIRECTORY)
if (p/'committed').exists():raise SystemExit(0)
marker=pathlib.Path('/opt/smsgate-private/.sms-intake-owner')
if not marker.exists() or marker.read_text()!=OWNER:raise SystemExit(2)
paths=PATHS
for index,name in enumerate(paths):
 target=pathlib.Path(name);temporary=target.with_name(target.name+'.sms-restore-'+OWNER)
 temporary.write_bytes((p/('rollback-'+str(index))).read_bytes());temporary.chmod(0o600);os.replace(temporary,target)
subprocess.run(['systemctl','restart','sms-dashboard.service'],check=True)
subprocess.run(['/usr/sbin/nginx','-t'],check=True,capture_output=True)
subprocess.run(['systemctl','reload','nginx'],check=True)
(p/'restored').write_text('guard restored configuration')
""".replace('DIRECTORY',repr(str(p))).replace('OWNER',repr(owner)).replace('PATHS',repr([str(x) for x in paths]))
 # Only substitute Python literal placeholders, before any generated contents.
 (p/'restore.py').write_text(guard);(p/'restore.py').chmod(0o600)
 compile(guard,str(p/'restore.py'),'exec')
 atomic(root/'.sms-intake-owner',owner.encode())
 subprocess.run(['systemd-run','--unit=sms-intake-'+owner,'--on-active=120s','/usr/bin/python3',str(p/'restore.py')],check=True,capture_output=True)
 try:
  atomic(root/'gateway_sms.py',(p/'gateway_sms.py').read_bytes())
  atomic(paths[0],(p/'sms_dashboard.py').read_bytes())
  atomic(paths[2],json.dumps(cfg).encode())
  atomic(paths[1],additions)
  subprocess.run(['/usr/sbin/nginx','-t'],check=True,capture_output=True)
  subprocess.run(['systemctl','restart','sms-dashboard.service'],check=True)
  subprocess.run(['systemctl','reload','nginx'],check=True)
  for _ in range(30):
   try:
    c=http.client.HTTPConnection('127.0.0.1',18789,timeout=1);c.request('GET','/api/health');r=c.getresponse();r.read();c.close()
    if r.status==401:break
   except OSError:pass
   time.sleep(.1)
  else:raise RuntimeError('Dashboard failed to become ready')
  c=http.client.HTTPSConnection('works.caufo.me',timeout=5)
  c.request('POST','/sms/api/gateway-incoming',b'{{}}',{{'Content-Type':'application/json'}});r=c.getresponse();r.read();c.close();assert r.status==401
  timestamp=str(int(time.time()));raw=b'{{}}'
  mac=hmac.new(cfg['gateway_sms_key'].encode(),b'original-card-sms/v1\\n'+timestamp.encode()+b'\\n'+hashlib.sha256(raw).hexdigest().encode(),hashlib.sha256).hexdigest()
  c=http.client.HTTPSConnection('works.caufo.me',timeout=5)
  c.request('POST','/sms/api/gateway-incoming',raw,{{'Content-Type':'application/json','Authorization':'GatewaySMS xiaomi-gateway:'+timestamp+':'+mac}});checked=c.getresponse();checked.read();c.close();assert checked.status==400
  after=json.loads(paths[2].read_text());assert {{k:v for k,v in after.items() if k!='gateway_sms_key'}}=={{k:v for k,v in cfg.items() if k!='gateway_sms_key'}}
  assert subprocess.run(['systemctl','is-active','sms-dashboard.service'],capture_output=True,text=True).stdout.strip()=='active'
  atomic(p/'committed',b'HTTPS auth rejection and service ready; no synthetic production SMS')
  subprocess.run(['systemctl','stop','sms-intake-'+owner+'.timer'],capture_output=True,check=True)
 except BaseException:
  subprocess.run(['/usr/bin/python3',str(p/'restore.py')],check=True)
  raise
 print(json.dumps(dict(owner=owner,directory=str(p),published=True,noProductionMessageInserted=True,existingCredentialsPreserved=True,before=before,dashboardSha=hashlib.sha256(paths[0].read_bytes()).hexdigest(),moduleSha=hashlib.sha256((root/'gateway_sms.py').read_bytes()).hexdigest(),intakeUnauthenticatedStatus=r.status,authenticatedInvalidEnvelopeStatus=checked.status)))
'''))
    path = PRIVATE / 'gateway-sms-server-current.json'
    path.write_text(json.dumps(result, indent=2)); path.chmod(0o600)
    return result
