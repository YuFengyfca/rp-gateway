#!/usr/bin/env python3
"""Owned TLS readiness service and fixed-destination test tunnel.

Uses the candidate incoming API with empty private state, production certificate
validation and the actual native registrar. Never changes production listeners,
credentials, subscriptions, phone routes or system proxy settings.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import select
import secrets
import socket
import socketserver
import ssl
import subprocess
import threading
import time
import zlib


def serve(folder):
    import grp
    import sys
    from http.server import ThreadingHTTPServer
    sys.path.insert(0,str(folder))
    import incoming_push as push
    if not re.fullmatch('[0-9a-f]{32}',os.environ.get('INVOCATION_ID','')):
        raise RuntimeError('Owned bounded unit required')
    if (folder/'state').exists():raise RuntimeError('Fresh state required')
    push.setup(folder/'state');store=push.Store(folder/'state')
    store.native_contact_registered=lambda contact:push.registered_remote_contact(contact,'native')
    # No recovery callback: this internal trial has one new connection. The
    # separate private-PBX matrix covers replacement while another leg rings.
    listener=push.notify_socket(store,str(folder/'rpc.sock'))
    password=secrets.token_hex(24)
    class Handler(push.handler(store,hashlib.sha256(password.encode()).hexdigest())):
        def do_POST(self):
            if self.path not in ('/sms/api/calls/native/listen','/sms/api/calls/native/ready'):
                self.reply(404,{});return
            if not isinstance(self.connection,ssl.SSLSocket):
                self.reply(403,{});return
            self.path=self.path.removeprefix('/sms/api/calls')
            self.headers.replace_header('X-Forwarded-Proto','https') if 'X-Forwarded-Proto' in self.headers else self.headers.add_header('X-Forwarded-Proto','https')
            super().do_POST()
        def reply(self,status,data,cookie=None):
            print(json.dumps({'phase':'private-api','path':self.path,'status':status,
                              'accepted':data.get('accepted'),'offers':len(data.get('calls',[]))}),flush=True)
            super().reply(status,data,cookie)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);tls.minimum_version=ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain('/etc/letsencrypt/live/works.caufo.me/fullchain.pem','/etc/letsencrypt/live/works.caufo.me/privkey.pem')
    server.socket=tls.wrap_socket(server.socket,server_side=True)
    (folder/'ready.json').write_text(json.dumps({'port':server.server_port,'password':password}))
    print(json.dumps({'phase':'private-api-started','port':server.server_port,'subscribers':0}),flush=True)
    try:server.serve_forever()
    finally:server.server_close();listener.close()


class ReadinessLab:
    def __init__(self,server,control,attempt):
        self.server=server;self.control=control
        self.folder='/run/native-ready-'+attempt.replace('-','')[:16]
        self.unit='original-sim-native-ready-'+attempt.replace('-','')[:16]
        self.proxy=None;self.thread=None;self.forward=None;self.connections=0;self.sockets=set();self.lock=threading.Lock()
        self.secret=None
    def __enter__(self):
        try:return self.start()
        except BaseException:
            self.close();raise
    def start(self):
        here=Path(__file__).resolve().parent
        files={'native_readiness_lab.py':Path(__file__).read_bytes(),
               'incoming_push.py':(here.parents[1]/'voice/incoming_push.py').read_bytes()}
        files['incoming.py']=('import sys\nsys.path.insert(0,'+repr(self.folder)+')\nimport incoming_push as m\nm.SOCKET='+repr(self.folder+'/rpc.sock')+'\nm.main()\n').encode()
        self.source_hashes={name:hashlib.sha256(raw).hexdigest() for name,raw in files.items()}
        packed=base64.b64encode(zlib.compress(json.dumps({name:base64.b64encode(raw).decode() for name,raw in files.items()}).encode())).decode()
        self.server('''import pathlib,json,base64,zlib,grp,os,subprocess
root=pathlib.Path(FOLDER);root.mkdir(mode=0o750);group=grp.getgrnam('asterisk').gr_gid;os.chown(root,0,group)
files=json.loads(zlib.decompress(base64.b64decode(PACKED)))
for name,raw in files.items():
 p=root/name;p.write_bytes(base64.b64decode(raw));p.chmod(0o640);os.chown(p,0,group)
subprocess.run(['systemd-run','--quiet','--unit='+UNIT,'--property=RuntimeMaxSec=120','--property=KillMode=control-group',
 '/opt/original-sim-voice/push-venv/bin/python',str(root/'native_readiness_lab.py'),'--serve','--folder',str(root)],check=True,timeout=10)
print(json.dumps({'started':True}))
'''.replace('FOLDER',repr(self.folder)).replace('PACKED',repr(packed)).replace('UNIT',repr(self.unit)))
        until=time.monotonic()+12;ready=None
        while time.monotonic()<until:
            ready=self.server('from pathlib import Path\nimport json\np=Path('+repr(self.folder+'/ready.json')+');print(p.read_text() if p.exists() else "{}")')
            if ready:break
            time.sleep(.1)
        if not ready:raise RuntimeError('Readiness TLS service did not start')
        self.secret=ready['password']
        with socket.socket() as probe:probe.bind(('127.0.0.1',0));local=probe.getsockname()[1]
        self.forward='127.0.0.1:'+str(local)+':127.0.0.1:'+str(ready['port'])
        subprocess.run(['/usr/bin/ssh','-S',self.control,'-O','forward','-L',self.forward,'root@8.138.218.226'],check=True,capture_output=True,timeout=5)
        owner=self
        class Proxy(socketserver.BaseRequestHandler):
            def handle(self):
                peer=None
                try:
                    self.request.settimeout(10);raw=b''
                    while b'\r\n\r\n' not in raw and len(raw)<4096:
                        part=self.request.recv(1)
                        if not part:return
                        raw+=part
                    if raw.split(b'\r\n',1)[0] not in (b'CONNECT works.caufo.me:443 HTTP/1.1',b'CONNECT works.caufo.me:443 HTTP/1.0'):
                        self.request.sendall(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n');return
                    peer=socket.create_connection(('127.0.0.1',local),timeout=8)
                    with owner.lock:owner.connections+=1;owner.sockets.update((self.request,peer))
                    self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                    deadline=time.monotonic()+90
                    while time.monotonic()<deadline:
                        readable,_,_=select.select([peer,self.request],[],[],.5)
                        for source in readable:
                            chunk=source.recv(65536)
                            if not chunk:return
                            (peer if source is self.request else self.request).sendall(chunk)
                except (OSError,ValueError):pass
                finally:
                    with owner.lock:
                        owner.sockets.discard(self.request)
                        if peer:owner.sockets.discard(peer)
                    if peer:peer.close()
        class Server(socketserver.ThreadingTCPServer):
            daemon_threads=True
        self.proxy=Server(('127.0.0.1',0),Proxy)
        self.thread=threading.Thread(target=self.proxy.serve_forever,daemon=True);self.thread.start()
        self.port=self.proxy.server_address[1]
        return self
    def configuration(self):return {'proxyPort':self.port,'password':self.secret}
    def observation(self):
        return self.server('''import sqlite3,json,pathlib,subprocess
root=pathlib.Path(FOLDER);db=sqlite3.connect(root/'state/calls.sqlite3');db.row_factory=sqlite3.Row
calls=[dict(r) for r in db.execute('SELECT id,channel,ended,device,sim_slot,native_ready_contact FROM calls')]
print(json.dumps({'calls':calls,'subscribers':db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0],
 'journal':subprocess.check_output(['journalctl','-u',UNIT,'--no-pager','-o','cat','-n','24'],text=True,timeout=5)}))
'''.replace('FOLDER',repr(self.folder)).replace('UNIT',repr(self.unit)))
    def close(self):
        if self.proxy:
            self.proxy.shutdown();self.proxy.server_close()
            with self.lock:
                for sock in self.sockets:
                    try:sock.shutdown(socket.SHUT_RDWR)
                    except OSError:pass
            self.thread.join(2);self.proxy=None
        if self.forward:
            subprocess.run(['/usr/bin/ssh','-S',self.control,'-O','cancel','-L',self.forward,'root@8.138.218.226'],capture_output=True,timeout=5)
            self.forward=None
        stopped=self.server('''import subprocess,json
unit=UNIT
if subprocess.run(['systemctl','is-active','--quiet',unit]).returncode==0:
 subprocess.run(['systemctl','stop',unit],check=True,timeout=10)
print(json.dumps({'stopped':subprocess.run(['systemctl','is-active','--quiet',unit]).returncode!=0}))
'''.replace('UNIT',repr(self.unit)))
        if not stopped.get('stopped'):raise RuntimeError('Private readiness unit remains active')
    def __exit__(self,*args):self.close()


if __name__=='__main__':
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serve',action='store_true',required=True)
    parser.add_argument('--folder',type=Path,required=True)
    args=parser.parse_args();serve(args.folder)
