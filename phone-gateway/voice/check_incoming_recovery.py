#!/usr/bin/env python3
"""Explicit isolated Asterisk signalling check; no SIM, media or notifications.

Run only in an owned systemd unit with RuntimeMaxSec and KillMode=control-group.
Runtime state directories and the UDP transport are private to the temporary lab.
The production incoming-ready branch is tested verbatim; admission and the
legacy route are excluded. This is not a cellular/iPhone acceptance test.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid


class Agent:
    """Small loopback SIP peer: registration and unanswered INVITEs only."""
    def __init__(self, server, contact, account='remote', response='180 Ringing'):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(('127.0.0.1', 0))
        self.socket.settimeout(.1)
        self.server = server
        self.contact = contact
        self.account = account
        self.response = response
        self.messages = []
        self.sequence = 0
        self.closed = False
        self.thread = threading.Thread(target=self.receive, daemon=True)
        self.thread.start()

    @property
    def uri(self):
        return 'sip:' + self.contact + '@127.0.0.1:' + str(self.socket.getsockname()[1])

    def receive(self):
        while not self.closed:
            try:
                raw, address = self.socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            message = raw.decode('utf-8')
            self.messages.append((time.monotonic(), message))
            if message.startswith('INVITE '):
                self.reply(message, address, self.response, SDP if self.response=='200 OK' else '')
            elif message.startswith('CANCEL '):
                self.reply(message, address, '200 OK')
                original = next(m for _, m in self.messages if m.startswith('INVITE ') and
                                header(m, 'Call-ID') == header(message, 'Call-ID'))
                self.reply(original, address, '487 Request Terminated')
            elif message.startswith('BYE '):
                self.reply(message,address,'200 OK')
            elif message.startswith('OPTIONS '):
                self.reply(message, address, '200 OK')
            elif message.startswith('SIP/2.0 200 ') and header(message,'CSeq').endswith(' INVITE'):
                self.ack(message,address)

    def reply(self, request, address, status, body=''):
        headers = ['SIP/2.0 ' + status]
        for name in ['Via', 'From', 'To', 'Call-ID', 'CSeq']:
            value = header(request, name)
            if name == 'To' and ';tag=' not in value:
                value += ';tag=lab-' + self.contact[:8]
            headers.append(name + ': ' + value)
        headers += ['Contact: <' + self.uri + '>']
        if body:headers += ['Content-Type: application/sdp']
        headers += ['Content-Length: '+str(len(body.encode())), '', body]
        self.socket.sendto('\r\n'.join(headers).encode(), address)

    def ack(self, response, address):
        target=header(response,'Contact').strip('<>')
        lines=['ACK '+target+' SIP/2.0','Via: SIP/2.0/UDP 127.0.0.1:'+str(self.socket.getsockname()[1])+';branch=z9hG4bK-'+secrets.token_hex(8),
               'Max-Forwards: 10','From: '+header(response,'From'),'To: '+header(response,'To'),
               'Call-ID: '+header(response,'Call-ID'),'CSeq: '+header(response,'CSeq').split()[0]+' ACK','Content-Length: 0','','']
        self.socket.sendto('\r\n'.join(lines).encode(),address)

    def cancel(self):
        lines=['CANCEL '+self.target+' SIP/2.0','Via: SIP/2.0/UDP 127.0.0.1:'+str(self.socket.getsockname()[1])+';branch='+self.branch,
               'Max-Forwards: 10','From: '+self.from_value,'To: <'+self.target+'>',
               'Call-ID: '+self.call_id,'CSeq: '+str(self.sequence)+' CANCEL','Content-Length: 0','','']
        self.socket.sendto('\r\n'.join(lines).encode(),self.server)

    def request(self, method, target, body=''):
        self.sequence += 1
        self.call_id = str(uuid.uuid4())
        self.branch = 'z9hG4bK-' + secrets.token_hex(8)
        self.from_value = '<sip:' + self.account + '@127.0.0.1>;tag=' + secrets.token_hex(8)
        self.target = target
        lines = [method + ' ' + target + ' SIP/2.0',
                 'Via: SIP/2.0/UDP 127.0.0.1:' + str(self.socket.getsockname()[1]) + ';branch=' + self.branch,
                 'Max-Forwards: 10', 'From: ' + self.from_value, 'To: <' + target + '>',
                 'Call-ID: ' + self.call_id, 'CSeq: ' + str(self.sequence) + ' ' + method,
                 'Contact: <' + self.uri + '>']
        if method == 'REGISTER':
            lines.append('Expires: 120')
        if method == 'INVITE':lines.extend(getattr(self,'invite_headers',[]))
        if body:
            lines.append('Content-Type: application/sdp')
        lines += ['Content-Length: ' + str(len(body.encode())), '', body]
        self.socket.sendto('\r\n'.join(lines).encode(), self.server)
        return self.call_id

    def register(self):
        ident = self.request('REGISTER', 'sip:'+self.account+'@127.0.0.1')
        try:
            wait_for(lambda: any(m.startswith('SIP/2.0 200 ') and header(m, 'Call-ID') == ident
                                 for _, m in self.messages), 4, 'registration')
        except RuntimeError as error:
            raise RuntimeError(str(error) + ': ' + repr([m.split('\r\n')[0] for _, m in self.messages])) from error

    def close(self):
        self.closed = True
        self.socket.close()
        self.thread.join(1)


def header(message, name):
    values = re.findall(r'^' + re.escape(name) + r':\s*(.*?)\r?$', message, re.M | re.I)
    if len(values) != 1:
        raise ValueError('Expected one SIP header: ' + name)
    return values[0]


SDP='v=0\r\no=lab 1 1 IN IP4 127.0.0.1\r\ns=lab\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 39999 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n'


def wait_for(predicate, seconds, name):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(.05)
    raise RuntimeError('Timed out waiting for ' + name)


def browser_check(folder,store,control,caller,cli,https_port,api_port,token,secret,push,device,sim_slot):
    """Wait for the owned real-browser runner, with no production browser AOR."""
    control['caller']=caller
    (folder/'ready.json').write_text(json.dumps({'httpsPort':https_port,'apiPort':api_port,
        'sessionToken':token,'controlToken':secret,'expectedDevice':device,'expectedSim':sim_slot,
        'sourceSha256':hashlib.sha256(Path(push.__file__).read_bytes()).hexdigest()}))
    wait_for(lambda:control.get('finished'),65,'owned browser result')
    if not control.get('passed'):
        with store.db() as db:rows=[dict(r) for r in db.execute('SELECT channel,caller,ready_contact,ended FROM calls')]
        print(json.dumps({'phase':'browser-lab-state','channels':cli('core show channels concise'),
            'calls':rows,'callerMessages':[m.split('\r\n')[0] for _,m in caller.messages]}),file=sys.stderr)
        raise RuntimeError('Browser did not pass')
    wait_for(lambda:'0 active channels' in cli('core show channels count'),4,'browser decline cleanup')
    with store.db() as db:
        calls=db.execute('SELECT ended,device,sim_slot FROM calls').fetchall()
        assert len(calls)==1 and calls[0]['ended']==1
        assert calls[0]['device']==device and calls[0]['sim_slot']==sim_slot
        assert db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0]==0
    assert any(re.match(r'SIP/2.0 (?:480|486|603) ',m) for _,m in caller.messages)
    assert not any(m.startswith('SIP/2.0 200 ') and header(m,'CSeq').endswith(' INVITE') for _,m in caller.messages)
    return {'passed':True,'sourceDevice':device,'sourceSim':sim_slot,'forgedDeviceHeaderIgnored':True,
            'browserPageReopened':True,'callerReceivedDecline':True,
            'noAutomaticAnswer':True,'endedCallNotResurrected':True}


def parallel_check(mode,store,cli,ready,registered,futures,recoveries,agents,port,account,device,sim_slot):
    server=('127.0.0.1',port)
    web=Agent(server,'a'*32)
    native=Agent(server,'remote-native-'+'A1b'*5,'remote-native')
    caller=Agent(server,'lab-caller',account)
    agents.extend([web,native,caller])
    if mode!='parallel-native-only':web.register()
    if mode!='parallel-web-only':native.register()
    caller.invite_headers=['X-GSM-SIM: '+str(sim_slot),'X-GSM-Device: forged-device',
                           'X-Original-Call-ID: 00000000-0000-4000-8000-000000000000']
    caller.request('INVITE','sip:s@127.0.0.1:'+str(port),SDP)
    def pending():
        with store.db() as db:return db.execute('SELECT id,channel FROM calls WHERE ended=0').fetchone()
    call=wait_for(pending,5,'parallel pending call')
    def offers(agent):return [m for _,m in agent.messages if m.startswith('INVITE ')]
    def offer(agent):return wait_for(lambda:offers(agent),4,'client offer')[-1]
    def cancelled(agent):return any(m.startswith('CANCEL ') for _,m in agent.messages)
    def answered():return any(m.startswith('SIP/2.0 200 ') and header(m,'CSeq').endswith(' INVITE') for _,m in caller.messages)
    if mode=='parallel-await-failure':
        wait_for(lambda:not store.call(call['id'])['active'],5,'failed readiness ends incoming')
        assert not offers(web) and not offers(native) and not answered()
        return {'passed':True,'failedReadinessCannotBypassContactGate':True}
    for client,agent in [('web',web),('native',native)]:
        if (client=='web' and mode=='parallel-native-only') or (client=='native' and mode=='parallel-web-only'):continue
        assert ready(call['id'],agent.contact,client)['accepted']
        message=offer(agent)
        assert header(message,'X-GSM-Device')==device and header(message,'X-GSM-SIM')==str(sim_slot)
        if client=='native':assert header(message,'X-Original-Call-ID')==call['id']
    assert not answered()
    result={'noAutomaticAnswer':True,'originPreserved':True,'clientStateIndependent':True}
    if mode=='parallel-web-only':
        web.reply(offer(web),server,'486 Busy Here')
        wait_for(lambda:not store.call(call['id'])['active'],4,'web-only decline')
        assert not offers(native) and not answered()
        result['webOnlyDeclinePreserved']=True
    elif mode=='parallel-cancel':
        caller.cancel()
        wait_for(lambda:cancelled(web) and cancelled(native),4,'both cancellation')
        wait_for(lambda:not store.call(call['id'])['active'],4,'cancel ends pending')
        assert not ready(call['id'],web.contact)['accepted']
        assert not ready(call['id'],native.contact,'native')['accepted']
        result['callerCancelEndsBoth']=True
    else:
        winner=web if mode in ('parallel-web','parallel-web-recovery') else native
        loser=native if winner is web else web
        if mode in ('parallel-web-recovery','parallel-native-recovery'):
            client='web' if winner is web else 'native'
            newer=Agent(server,'b'*32 if client=='web' else 'remote-native-'+'C2d'*5,
                        'remote' if client=='web' else 'remote-native')
            agents.append(newer);newer.register()
            started=time.monotonic();assert ready(call['id'],newer.contact,client)['accepted']
            message=offer(newer)
            assert header(message,'X-GSM-Device')==device and header(message,'X-GSM-SIM')==str(sim_slot)
            if client=='native':assert header(message,'X-Original-Call-ID')==call['id']
            assert cancelled(winner) and not cancelled(loser) and not answered()
            assert len({header(m,'Call-ID') for m in offers(loser)})==1
            result['recoveredClient']=client;result['recoveryDelaySeconds']=time.monotonic()-started
            result['otherClientKeptRinging']=True;winner=newer
        winner.reply(offer(winner),server,'200 OK',SDP)
        wait_for(answered,4,'answer reaches original caller')
        if mode!='parallel-native-only':wait_for(lambda:cancelled(loser),4,'other client cancelled after answer')
        result['answerReachedCaller']=True;result['singleAnswerWinner']=True
        if mode=='parallel-answered':
            newer=Agent(server,'remote-native-'+'E3f'*5,'remote-native');agents.append(newer);newer.register()
            assert ready(call['id'],newer.contact,'native')['accepted']
            time.sleep(.4)
            assert not offers(newer) and not cancelled(native)
            assert any(row.startswith('PJSIP/'+account+'-') and '!Up!' in row for row in cli('core show channels concise').splitlines())
            result['answeredCallPreserved']=True
    for future in list(futures):future.result(timeout=3)
    result['recoveryTasksChecked']=len(futures)
    if mode.endswith('-recovery'):assert any(recoveries)
    else:assert not any(recoveries)
    result['passed']=True
    return result


def run(source, extensions, folder, mode, device='original', sim_slot=2):
    parallel=mode.startswith('parallel-')
    sys.path.insert(0, str(source.parent))
    import incoming_push as push
    assert Path(push.__file__).resolve() == source.resolve()
    for name in ['etc', 'run', 'log', 'spool', 'db', 'state', 'agi']:
        (folder / name).mkdir(mode=0o700)
    push.setup(folder / 'push')
    store = push.Store(folder / 'push')
    with store.db() as db:
        db.execute("INSERT INTO settings VALUES ('readiness','1')")
    push.SOCKET = str(folder / 'rpc.sock')
    rpc = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    rpc.bind(push.SOCKET)
    rpc.listen(8)
    rpc.settimeout(.1)
    done = threading.Event()
    def serve():
        while not done.is_set():
            try:
                connection, _ = rpc.accept()
            except socket.timeout:
                continue
            except OSError:
                if done.is_set():
                    return
                raise
            with connection:
                connection.settimeout(2)
                data = b''
                while not data.endswith(b'\n') and len(data) < 1024:
                    data += connection.recv(1024 - len(data))
                message = json.loads(data)
                if message['action'] == 'route':
                    result = store.route(message['channel'],message.get('client','web'))
                elif message['action'] == 'start':
                    store.start(message['channel'], message['caller'], message.get('simSlot'), message.get('pbxChannel'))
                    result = {'ok': True}
                elif message['action'] == 'end':
                    store.end(message['channel'])
                    result = {'ok': True}
                else:
                    raise ValueError('Unexpected lab RPC')
                connection.sendall(json.dumps(result).encode() + b'\n')
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    config = folder / 'etc' / 'asterisk.conf'
    dirs = {'astetcdir': folder / 'etc', 'astmoddir': Path('/usr/lib/x86_64-linux-gnu/asterisk/modules'),
            'astvarlibdir': folder / 'db', 'astdbdir': folder / 'db', 'astkeydir': folder / 'db',
            # Asterisk needs its installed XML docs even with a private config;
            # this installed, read-only data is not a runtime state directory.
            'astdatadir': Path('/usr/share/asterisk'), 'astagidir': folder / 'agi',
            'astspooldir': folder / 'spool', 'astrundir': folder / 'run', 'astlogdir': folder / 'log'}
    config.write_text('[directories]\n' + ''.join(k + ' => ' + str(v) + '\n' for k, v in dirs.items()) +
                      '\n[options]\nverbose=0\ndebug=0\nmaxcalls=16\n')
    modules = ['res_sorcery_config', 'res_sorcery_memory', 'res_sorcery_astdb', 'res_pjproject',
               'res_pjsip', 'res_pjsip_authenticator_digest', 'res_pjsip_endpoint_identifier_user',
               'res_pjsip_registrar', 'res_pjsip_session', 'res_pjsip_pubsub', 'res_pjsip_sdp_rtp', 'res_rtp_asterisk',
               'chan_pjsip', 'func_pjsip_contact', 'func_strings', 'func_logic', 'func_channel',
               'app_dial', 'app_exec', 'app_stack', 'res_speech', 'res_agi', 'res_pjsip_header_funcs', 'pbx_config', 'bridge_simple', 'codec_ulaw']
    (folder / 'etc' / 'modules.conf').write_text('[modules]\nautoload=no\n' +
                            ''.join('load=' + m + '.so\n' for m in modules))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as port_socket:
        port_socket.bind(('127.0.0.1', 0))
        port = port_socket.getsockname()[1]
    (folder / 'etc' / 'pjsip.conf').write_text('''[global]
type=global
endpoint_identifier_order=username
[lab-udp]
type=transport
protocol=udp
bind=127.0.0.1:PORT
[gsmgateway]
type=endpoint
context=gsm-in
disallow=all
allow=ulaw
direct_media=no
[remote]
type=endpoint
aors=remote
context=reject
disallow=all
allow=ulaw
direct_media=no
[remote]
type=aor
max_contacts=1
remove_existing=yes
'''.replace('PORT', str(port)))
    if parallel:
        p=folder/'etc'/'pjsip.conf'
        p.write_text(p.read_text()+'''
[remote-native]
type=endpoint
aors=remote-native
context=reject
disallow=all
allow=ulaw
direct_media=no
[remote-native]
type=aor
max_contacts=1
remove_existing=yes
''')
    https_port=None
    if mode=='browser':
        def tcp_port():
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0));return sock.getsockname()[1]
        https_port=tcp_port();http_port=tcp_port()
        (folder/'etc'/'http.conf').write_text('[general]\nenabled=yes\nbindaddr=127.0.0.1\nbindport='+str(http_port)+'\nprefix=call\n')
        p=folder/'etc'/'pjsip.conf';content=p.read_text()
        content=content.replace('context=gsm-in\n','context=gsm-in\ncallerid=10010\n',1)
        content=content.replace('context=reject\n','context=reject\nwebrtc=yes\ndtls_auto_generate_cert=yes\ntransport=lab-wss\n',1)
        p.write_text(content+'\n[lab-wss]\ntype=transport\nprotocol=ws\nbind=127.0.0.1\n')
        p=folder/'etc'/'modules.conf';p.write_text(p.read_text()+'load=res_crypto.so\nload=res_srtp.so\nload=res_http_websocket.so\nload=res_pjsip_transport_websocket.so\nload=res_pjsip_nat.so\nload=res_pjsip_caller_id.so\n')
    (folder / 'etc' / 'rtp.conf').write_text('[general]\nrtpstart=30000\nrtpend=30020\n')
    (folder / 'etc' / 'logger.conf').write_text('[logfiles]\nconsole=warning,error\n')
    wrapper = folder / 'agi' / 'incoming.py'
    wrapper.write_text('import sys\nsys.path.insert(0,' + repr(str(source.parent)) + ')\n' +
                       'import incoming_push as m\nm.SOCKET=' + repr(push.SOCKET) + '\n'+
                       ('if "agi-await" in sys.argv: sys.exit(71)\n' if mode=='parallel-await-failure' else '')+'m.main()\n')
    text = extensions.read_text()
    account={'original':'gsmgateway','xiaomi':'xiaomi-gateway'}[device]
    if device!='original':
        p=folder/'etc'/'pjsip.conf';p.write_text(p.read_text().replace('[gsmgateway]','['+account+']'))
    if parallel:
        start=text.index(' same => n,GotoIf($["${PJSIP_DIAL_CONTACTS(remote-native)}" = ""]?incoming-web-only)')
        end=text.index(' same => n(closed),Hangup(21)',start)
        client_branch='\n[original-sim-client]\n'+text.split('\n[original-sim-client]\n',1)[1].split('\n[',1)[0]
    else:
        start = text.index(' same => n,Set(REMOTE_TRIED_CONTACT=)\n')
        end = text.index(' same => n(legacy-ring)', start)
        client_branch=''
    ready = text[start:end]
    agi = 'AGI(' + sys.executable + ',' + str(wrapper)
    ready = ready.replace('AGI(/opt/original-sim-voice/push-venv/bin/python,/opt/original-sim-voice/incoming_push.py', agi)
    client_branch=client_branch.replace('AGI(/opt/original-sim-voice/push-venv/bin/python,/opt/original-sim-voice/incoming_push.py',agi)
    prefix = ('[gsm-in]\nexten => s,1,Ringing()\n same => n,Set(CHANNEL(hangup_handler_push)=lab-end,s,1(${UNIQUEID}))\n same => n,' + agi + ',agi-start,${PJSIP_HEADER(read,X-GSM-SIM)})\n')
    suffix = (('' if parallel else ' same => n(legacy-ring),Hangup(21)\n same => n(no-client),Hangup(18)\n same => n(incoming-done),Hangup()\n')+
              '[reject]\nexten => _X.,1,Hangup(21)\n'
              '[lab-end]\nexten => s,1,'+agi+',agi-end,${ARG1})\n same => n,Return()\n')
    origin_header=''
    if '\n[incoming-origin-header]\n' in text:
        origin_header='\n[incoming-origin-header]\n'+text.split('\n[incoming-origin-header]\n',1)[1].split('\n[',1)[0]
    (folder / 'etc' / 'extensions.conf').write_text(prefix + ready + suffix + origin_header+client_branch)
    def cli(command):
        return subprocess.check_output(['/usr/sbin/asterisk', '-C', str(config), '-rx', command],
                                       text=True, timeout=3)
    def registered(contact,client='web'):
        return bool(re.search(r'^\s*contact\s*:\s*sip:' + re.escape(contact) + '@',
                              cli('pjsip show aor '+push.client_profile(client)[2]), re.M))
    store.contact_registered = registered
    store.native_contact_registered=lambda contact:registered(contact,'native')
    recoveries=[];recovery_futures=[]
    recovery_pool=ThreadPoolExecutor(max_workers=1)
    if mode!='baseline':
        def recover(channel,contact,client='web'):
            result=push.recover_pending_remote(channel,contact,lambda c:registered(c,client),lambda ch,c:store.pending_contact(ch,c,client),cli,client=client)
            recoveries.append(result)
        def schedule(channel,contact):
            recovery_futures.append(recovery_pool.submit(recover,channel,contact))
        store.retry_pending=schedule
        store.retry_native_pending=lambda channel,contact:recovery_futures.append(recovery_pool.submit(recover,channel,contact,'native'))
    token=store.new_session('lab-owner');secret=secrets.token_hex(24);control={}
    if mode=='browser':push.ORIGIN='https://works.caufo.me:18443'
    class LabHandler(push.handler(store,'lab-owner',secret)):
        def do_POST(self):
            if not self.path.startswith('/lab/'):
                return super().do_POST()
            if self.headers.get('X-Lab-Token')!=secret:
                self.reply(403,{});return
            if self.path=='/lab/start' and not control.get('started') and control.get('caller'):
                control['started']=True
                control['caller'].request('INVITE','sip:s@127.0.0.1:'+str(port),SDP)
                self.reply(200,{'started':True})
            elif self.path=='/lab/finish':
                data=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))))
                control['passed']=data.get('passed') is True;control['finished']=True
                self.reply(200,{'finished':True})
            else:self.reply(409,{})
    http_server=ThreadingHTTPServer(('127.0.0.1',0),LabHandler)
    http_thread=threading.Thread(target=http_server.serve_forever,daemon=True);http_thread.start()
    def ready(ident,contact,client='web'):
        connection=http.client.HTTPConnection('127.0.0.1',http_server.server_port,timeout=4)
        # Local HTTP adapter supplies the same authenticated reverse-proxy
        # boundary. No public endpoint, production session or cookie is used.
        connection.request('POST','/native/ready' if client=='native' else '/ready',json.dumps({'id':ident,'contact':contact}),
                           {'X-Forwarded-Proto':'https','X-Phone-Gateway':'1','Origin':push.ORIGIN,
                            'Content-Type':'application/json','Cookie':push.SESSION_COOKIE+'='+token})
        response=connection.getresponse();data=json.loads(response.read());connection.close()
        assert response.status==200
        return data
    output = (folder / 'console.log').open('w')
    process = subprocess.Popen(['/usr/sbin/asterisk', '-C', str(config), '-f', '-g', '-n'],
                               stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
    agents = [];proxy=None
    result = {'mode': mode, 'sourceSha256': hashlib.sha256(source.read_bytes()).hexdigest(),
              'productionReadyBranchSha256': hashlib.sha256(text[start:end].encode()).hexdigest(),
              'isolated': True, 'cellularCalls': 0, 'notifications': 0, 'audio': False}
    try:
        wait_for(lambda: process.poll() is None and (folder / 'run' / 'asterisk.ctl').exists(), 8, 'private control socket')
        wait_for(lambda: 'remote' in cli('pjsip show aor remote'), 5, 'private endpoint')
        (folder / 'modules.txt').write_text(cli('module show'))
        if mode=='browser':
            # Match production: nginx terminates TLS and proxies plain WS to
            # Asterisk. Direct Asterisk TLS stalled the second handshake after
            # closing the first document, before a new REGISTER was possible.
            proxy_config=folder/'etc'/'nginx.conf'
            proxy_config.write_text('daemon off;\nmaster_process off;\npid '+str(folder/'run'/'nginx.pid')+';\n'
                'error_log '+str(folder/'log'/'nginx.log')+' warn;\nevents { worker_connections 64; }\nhttp { access_log off;\n'
                'server { listen 127.0.0.1:'+str(https_port)+' ssl; server_name works.caufo.me;\n'
                'ssl_certificate /etc/letsencrypt/live/works.caufo.me/fullchain.pem;\n'
                'ssl_certificate_key /etc/letsencrypt/live/works.caufo.me/privkey.pem;\n'
                'location /call/ws { proxy_pass http://127.0.0.1:'+str(http_port)+'; proxy_http_version 1.1;\n'
                'proxy_set_header Host works.caufo.me; proxy_set_header Upgrade $http_upgrade;\n'
                'proxy_set_header Connection "upgrade"; proxy_read_timeout 70s; proxy_buffering off; } } }\n')
            proxy=subprocess.Popen(['/usr/sbin/nginx','-p',str(folder)+'/', '-c',str(proxy_config)],
                                   stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT)
            def proxy_ready():
                if proxy.poll() is not None:raise RuntimeError('Private TLS proxy exited')
                try:
                    with socket.create_connection(('127.0.0.1',https_port),timeout=.2):return True
                except OSError:return False
            wait_for(proxy_ready,5,'private TLS proxy')
            caller=Agent(('127.0.0.1',port),'lab-caller',account);agents.append(caller)
            caller.invite_headers=['X-GSM-SIM: '+str(sim_slot),'X-GSM-Device: forged-device']
            result.update(browser_check(folder,store,control,caller,cli,https_port,http_server.server_port,token,secret,push,device,sim_slot))
            for future in list(recovery_futures):future.result(timeout=3)
            result['recoveryTasksChecked']=len(recovery_futures)
            return result
        if parallel:
            result.update(parallel_check(mode,store,cli,ready,registered,recovery_futures,recoveries,agents,port,account,device,sim_slot))
            return result
        old = Agent(('127.0.0.1', port), 'a' * 32,response={'decline':'486 Busy Here','answered':'200 OK'}.get(mode,'180 Ringing'))
        new = Agent(('127.0.0.1', port), 'b' * 32)
        caller = Agent(('127.0.0.1', port), 'lab-caller', 'gsmgateway')
        agents += [old, new, caller]
        old.register()
        caller.request('INVITE', 'sip:s@127.0.0.1:' + str(port),SDP)
        def pending():
            with store.db() as db:
                return db.execute('SELECT id,channel FROM calls WHERE ended=0').fetchone()
        call = wait_for(pending, 6, 'pending call')
        assert ready(call['id'],new.contact)=={'accepted':False,'registered':False}
        assert ready(call['id'],old.contact)['accepted']
        wait_for(lambda: any(m.startswith('INVITE ') for _, m in old.messages), 5, 'first browser INVITE')
        if mode=='cancelled':
            caller.cancel()
        if mode in ('cancelled','decline'):
            wait_for(lambda:not store.call(call['id'])['active'],4,'call ended')
        elif mode=='answered':
            wait_for(lambda:any(r.split('!')[0].startswith('PJSIP/gsmgateway-') and r.split('!')[4]=='Up'
                               for r in cli('core show channels concise').splitlines() if len(r.split('!'))==14),4,'call answered')
        new.register()
        ready_at = time.monotonic()
        accepted=ready(call['id'],new.contact)['accepted']
        assert accepted==(mode not in ('cancelled','decline'))
        if mode == 'baseline':
            time.sleep(3)
            result['newContactRegistered'] = registered(new.contact)
            result['newContactReady'] = store.route(call['channel'])['contact'] == new.contact
            result['replacementInvitesWithin3Seconds'] = sum(m.startswith('INVITE ') for _, m in new.messages)
            result['oldDialStillWaiting'] = 'Dial' in cli('core show channels concise')
            assert result['newContactRegistered'] and result['newContactReady'] and result['replacementInvitesWithin3Seconds'] == 0 and result['oldDialStillWaiting']
            result['reproducedDelayedReroute'] = True
        elif mode == 'recovery':
            wait_for(lambda: any(m.startswith('INVITE ') for _, m in new.messages), 4, 'replacement INVITE')
            result['staleLegCancelled'] = any(recoveries)
            assert result['staleLegCancelled']
            result['replacementInviteDelaySeconds'] = round(next(t for t,m in new.messages if m.startswith('INVITE '))-ready_at,3)
            result['replacementInvites'] = len({header(m,'Call-ID') for _,m in new.messages if m.startswith('INVITE ')})
            result['oldLegReceivedCancel'] = any(m.startswith('CANCEL ') for _,m in old.messages)
            result['callerStillRinging'] = any(m.startswith('SIP/2.0 180 ') for _,m in caller.messages) and not any(re.match(r'SIP/2.0 (?:[2-6][0-9]{2}) ',m) for _,m in caller.messages)
            assert result['replacementInvites']==1 and result['oldLegReceivedCancel'] and result['callerStillRinging']
            offer=next(m for _,m in new.messages if m.startswith('INVITE '))
            new.reply(offer,new.server,'200 OK',SDP)
            wait_for(lambda:any(m.startswith('SIP/2.0 200 ') and header(m,'CSeq').endswith(' INVITE')
                                for _,m in caller.messages),4,'replacement answer reaches caller')
            wait_for(lambda:'!Up!' in cli('core show channels concise'),3,'replacement call Up')
            result['replacementAnswerReachedCaller']=True
            result['replacementUp']=True
        elif mode in ('decline','cancelled','answered'):
            time.sleep(.6)
            result['replacementInvites']=sum(m.startswith('INVITE ') for _,m in new.messages)
            result['noStaleLegCancellation']=not any(recoveries)
            assert result['replacementInvites']==0 and result['noStaleLegCancellation']
            if mode=='answered':
                result['answeredCallPreserved']='!Up!' in cli('core show channels concise')
                assert result['answeredCallPreserved'] and not any(m.startswith('CANCEL ') for _,m in old.messages)
            else:
                result['endedCallNotResurrected']=not store.call(call['id'])['active']
        for future in list(recovery_futures):future.result(timeout=3)
        result['recoveryTasksChecked']=len(recovery_futures)
        result['passed'] = True
        result['observedSeconds'] = round(time.monotonic() - ready_at, 3)
    finally:
        for agent in agents:
            agent.close()
        http_server.shutdown();http_server.server_close();http_thread.join(1)
        recovery_pool.shutdown(wait=True)
        try:
            cli('core stop now')
        except Exception:
            process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(3)
        if proxy is not None:
            proxy.terminate()
            try:proxy.wait(3)
            except subprocess.TimeoutExpired:proxy.kill();proxy.wait(3)
        output.close()
        done.set()
        rpc.close()
        thread.join(1)
        result['isolatedAsteriskExited'] = process.poll() is not None
    return result


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-isolated', action='store_true', required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--extensions', type=Path, required=True)
    parser.add_argument('--folder', type=Path, required=True)
    parser.add_argument('--mode', choices=['baseline','recovery','decline','cancelled','answered','browser','parallel-native','parallel-native-only','parallel-web','parallel-web-recovery','parallel-native-recovery','parallel-cancel','parallel-answered','parallel-web-only','parallel-await-failure'], default='baseline')
    parser.add_argument('--device',choices=['original','xiaomi'],default='original')
    parser.add_argument('--sim-slot',type=int,choices=[1,2],default=2)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{32}', os.environ.get('INVOCATION_ID', '')):
        raise ValueError('An owned bounded systemd invocation is required')
    if args.folder.exists() or args.folder.parent.is_symlink():
        raise ValueError('Fresh owned lab folder required')
    args.folder.mkdir(mode=0o700)
    print(json.dumps(run(args.source, args.extensions, args.folder, args.mode,args.device,args.sim_slot)))
