#!/usr/bin/env python3
"""Run on the gateway server: isolated loopback SIP, AGI and encrypted DB only.
RP_SMS_AGI selects a candidate; RP_SMS_REPEAT and RP_SMS_PADDING vary byte length.
No production inbox, phone, SMS send, notification or recording is used.
"""
import base64,hashlib,json,os,pathlib,subprocess,tempfile,threading,time,uuid,sys,socket
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
sys.path.insert(0,'/opt/smsgate-private')
from gateway_sms import GatewaySmsStore
with tempfile.TemporaryDirectory(prefix='rp-sms-agi-') as temp:
 p=pathlib.Path(temp)
 for name in ('etc','db','agi','spool','run','log'): (p/name).mkdir()
 key=os.urandom(32);token=uuid.uuid4().hex;(p/'token').write_text(token)
 store=GatewaySmsStore(p/'fixture.sqlite3',key,{'gsmgateway':os.urandom(32)})
 ident=str(uuid.uuid4());at=int(time.time()*1000)
 repeat=int(os.environ.get('RP_SMS_REPEAT','1000'));padding=int(os.environ.get('RP_SMS_PADDING','0'))
 assert 0<=repeat<=1000 and padding in (0,1,2)
 body='第一行\r\n, \"引号\" ) \\ ${NOT_EXECUTED}\n'+'长短信内容'*repeat+'中x'+'X'*padding
 expected=dict(version=1,gateway='gsmgateway',id=ident,sender='10010',text=body,receivedAtMs=at,parts=8,simNumber=2)
 seen=[];event=threading.Event()
 class Handler(BaseHTTPRequestHandler):
  def log_message(self,*args):pass
  def do_POST(self):
   raw=self.rfile.read(int(self.headers['Content-Length']));value=json.loads(raw)
   assert self.headers['X-Asterisk-Token']==token
   assert value==expected,'AGI value mismatch (contents withheld)'
   result=store.accept_sip('gsmgateway',value);seen.append(result)
   data=json.dumps(result).encode();self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);event.set()
 server=ThreadingHTTPServer(('127.0.0.1',0),Handler);threading.Thread(target=server.serve_forever,daemon=True).start()
 candidate=pathlib.Path(os.environ.get('RP_SMS_AGI','/opt/smsgate-private/asterisk_sms_ingest.py')).read_text().replace("INTAKE = 'http://127.0.0.1:18787/api/sip-incoming'",f"INTAKE = 'http://127.0.0.1:{server.server_port}/intake'").replace("TOKEN_PATH = '/opt/smsgate-private/sip-intake-token'",f'TOKEN_PATH = {str(p/"token")!r}').replace("syslog.openlog('rp-sms',", "syslog.openlog('rp-sms-lab',")

 agi=p/'agi'/'ingest.py';agi.write_text(candidate);agi.chmod(0o700)
 dirs={'astetcdir':p/'etc','astmoddir':pathlib.Path('/usr/lib/x86_64-linux-gnu/asterisk/modules'),'astvarlibdir':p/'db','astdbdir':p/'db','astkeydir':p/'db','astdatadir':pathlib.Path('/usr/share/asterisk'),'astagidir':p/'agi','astspooldir':p/'spool','astrundir':p/'run','astlogdir':p/'log'}
 conf=p/'etc'/'asterisk.conf';conf.write_text('[directories]\n'+''.join(k+' => '+str(v)+'\n' for k,v in dirs.items())+'\n[options]\nverbose=4\ndebug=0\n')
 modules=('res_sorcery_config','res_sorcery_memory','res_sorcery_astdb','res_pjproject','res_pjsip','res_pjsip_authenticator_digest','res_pjsip_endpoint_identifier_user','res_pjsip_session','res_pjsip_messaging','res_speech','res_agi','pbx_config','func_base64')
 (p/'etc'/'modules.conf').write_text('[modules]\nautoload=no\n'+''.join('load='+x+'.so\n' for x in modules))
 udp=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);udp.bind(('127.0.0.1',0));port=udp.getsockname()[1];udp.close()
 (p/'etc'/'pjsip.conf').write_text('[global]\ntype=global\nendpoint_identifier_order=username\n[lab]\ntype=transport\nprotocol=udp\nbind=127.0.0.1:'+str(port)+'\n[gsmgateway]\ntype=endpoint\ncontext=check\nmessage_context=check\ndisallow=all\nallow=ulaw\n')
 (p/'etc'/'extensions.conf').write_text('[check]\nexten => _!,1,AGI('+str(agi)+',gsmgateway)\n same => n,Hangup()\n')
 (p/'etc'/'logger.conf').write_text('[logfiles]\nconsole => error,warning\n')
 log=open(p/'log'/'console','wb');process=subprocess.Popen(['asterisk','-f','-g','-C',str(conf)],stdout=log,stderr=log)
 try:
  for _ in range(100):
   if process.poll() is not None:raise RuntimeError('Isolated PBX exited')
   if (p/'run'/'asterisk.ctl').exists() and 'Asterisk Ready.' in (p/'log'/'console').read_text():break
   time.sleep(.05)
  client=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);client.bind(('127.0.0.1',0));client.settimeout(5)
  received=time.strftime('%Y-%m-%dT%H:%M:%S',time.gmtime(at//1000))+'.'+str(at%1000).zfill(3)+'Z'
  for i in range(2):
   event.clear()
   lines=['MESSAGE sip:in@127.0.0.1:'+str(port)+' SIP/2.0','Via: SIP/2.0/UDP 127.0.0.1:'+str(client.getsockname()[1])+';branch=z9hG4bK'+uuid.uuid4().hex,'From: <sip:gsmgateway@127.0.0.1>;tag=fixture','To: <sip:in@127.0.0.1>','Call-ID: '+uuid.uuid4().hex,'CSeq: '+str(i+1)+' MESSAGE','Max-Forwards: 4','Content-Type: text/plain;charset=UTF-8','X-SMS-From: 10010','X-SMS-Id: '+ident,'X-SMS-Received: '+received,'X-SMS-Parts: 8','X-SMS-Sim-Slot: 1','Content-Length: '+str(len(body.encode()))]
   client.sendto(('\r\n'.join(lines)+'\r\n\r\n'+body).encode(),('127.0.0.1',port))
   reply=client.recv(65535)
   if not reply.startswith(b'SIP/2.0 202'):
    print((p/'log'/'console').read_text()[-5000:]);raise RuntimeError(reply[:200])
   if not event.wait(8):
    print((p/'log'/'console').read_text()[-1000:]);raise RuntimeError('No isolated AGI upload')
  client.close()
  rows=store.history()['items'];assert len(rows)==1 and rows[0]['contentPreview']==body and rows[0]['simNumber']==2 and rows[0]['device']=='original'
  print(json.dumps({'realAsteriskAGI':True,'multilineUnicodeBytes':len(body.encode()),'sameIdentityUploads':len(seen),'encryptedUniqueRows':len(rows),'actualSim':2,'productionInboxTouched':False}))
 finally:
  process.terminate()
  try:process.wait(timeout=5)
  except subprocess.TimeoutExpired:process.kill();process.wait()
  server.shutdown();log.close()
