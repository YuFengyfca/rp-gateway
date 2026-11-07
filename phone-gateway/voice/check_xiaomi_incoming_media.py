#!/usr/bin/env python3
"""Phone-originated SIP -> PBX -> current public webpage.

The debug handset emits880Hz and the browser emits440Hz. Both receivers must
recognize the other's authenticated decoded signal. This diagnoses the incoming
transport topology; it does not prove GSM input, Safari or human duplex.
Explicit --live-cellular-10010 additionally drives the production PCM backend
using one fixed10010 call and a temporary no-push route. No physical Mac
microphone or recording is used in either mode.
"""
from pathlib import Path
import argparse
import datetime
import hashlib
import json
import os
import re
import select
import socket
import shlex
import subprocess
import sys
import time
import uuid

from run_native_pcm_trial import Server, NODE

ROOT = Path(__file__).resolve().parents[3]
PRIVATE = ROOT / 'work/phone-gateway/private-dashboard-state'
ADB = ROOT / 'work/remote-sim-tools/platform-tools/adb'


def phone(*args, data=None, timeout=10):
    result = subprocess.run([str(ADB), '-s', 'd6bb9d80', *args], input=data,
                            capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('Owned phone operation failed: '+result.stderr.decode(errors='replace')[:160])
    return result.stdout.decode()


def cli(server, command):
    return server.root('/usr/sbin/asterisk -rx '+shlex.quote(command))


def extension_argument(extension, priority, app, data):
    # Asterisk's CLI lexer is separate from the SSH shell. Preserve spaces
    # and the expression engine's quotes inside one CLI argument.
    value=f'{extension},{priority},{app}({data})'
    return '"'+value.replace('\\','\\\\').replace('"','\\"')+'"'


def assert_idle():
    calls = phone('shell', 'dumpsys', 'telecom').split('mCallAudioManager:', 1)[0]
    if not calls.rstrip().endswith('mCalls:'):
        raise RuntimeError('Handset idle state is not confirmed')


def run(password, rtp_delay_ms=0, live_cellular=False, webkit=False, decline=False, reservation_probe=None):
    if decline and (not live_cellular or reservation_probe is None):raise ValueError("Decline check requires live10010 and an explicit port observer")
    attempt = str(uuid.uuid4())
    record = dict(attempt=attempt, startedAt=datetime.datetime.now().astimezone().isoformat(),
                  cellularCallsPlaced=0, physicalAudioOpened=None if live_cellular else False, audioSaved=False,
                  rtpStartDelayMs=rtp_delay_ms, liveCellular10010=live_cellular,
                  browserEngine='Playwright WebKit (macOS build)' if webkit else 'Chromium', snapshots=[], declineBeforeAnswer=decline)
    lock = PRIVATE / 'voice-call.lock'
    descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(descriptor, attempt.encode()); os.close(descriptor)
    browser = None
    added = []
    unit = 'xiaomi-media-'+attempt
    context = None
    extension = 'incoming' if live_cellular else 'echo'
    alias_added = False
    capture = None
    capture_thread = None
    capture_status = {'overflow': False}
    config_written = False
    captured = bytearray()
    try:
        assert phone('shell', 'getprop', 'ro.product.device').strip() == 'houji'
        assert_idle()
        if live_cellular:
            installed=re.search(r'\bversionCode=(\d+)\b',phone('shell','dumpsys','package','com.callagent.gateway'))
            if not installed or int(installed[1])<435:
                raise RuntimeError('Live10010 mode requires the reviewed debug435 candidate; no call started')
        account = json.loads((PRIVATE/'xiaomi-sip-media-check-account.json').read_text())
        username = account['username']; context = account['context']
        if not re.fullmatch(r'xiaomi-media-[0-9a-f]{8}', username) or context != username:
            raise RuntimeError('Independent media identity differs')
        if live_cellular:
            context = 'xiaomi-live-'+attempt[:8]
        with Server(password) as server:
            try:
                if not cli(server, 'core show channels count').startswith('0 active channels\n0 active calls'):
                    raise RuntimeError('PBX is busy')
                contacts = cli(server, 'pjsip show contacts')
                if re.search(r'Contact:\s+(?:remote|remote-native|xiaomi-media-[0-9a-f]+)/', contacts):
                    raise RuntimeError('Existing remote or diagnostic connection must be preserved')
                record['contactsBefore'] = contacts
                current_plan=cli(server,'dialplan show '+context)
                if '0 extensions (0 priorities)' not in current_plan and not (live_cellular and 'no existence' in current_plan):
                    raise RuntimeError('Diagnostic context is not empty')
                browser = subprocess.Popen([NODE, str(Path(__file__).with_name('check_incoming_browser_media.mjs')),
                                            attempt, '--decline-phone' if decline else '--cellular-downlink' if live_cellular else '--phone-bridge',
                                            *(['--webkit'] if webkit else [])], cwd=ROOT, stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, text=True,stdin=subprocess.PIPE if decline else None)
                until = time.monotonic()+30; lines=[]; ready=None
                while time.monotonic() < until:
                    if not select.select([browser.stdout], [], [], .5)[0]:
                        if browser.poll() is not None: break
                        continue
                    line=browser.stdout.readline(); lines.append(line)
                    if not line: break
                    try: value=json.loads(line)
                    except json.JSONDecodeError: continue
                    if value.get('phase')=='incoming-media-ready' and value.get('attempt')==attempt:
                        ready=value; break
                if ready is None:
                    raise RuntimeError('Public browser did not become ready: '+''.join(lines)[-800:])
                contact_user=ready['contactUser']
                if not re.fullmatch(r'[a-z0-9]{1,32}',contact_user): raise RuntimeError('Invalid browser contact')
                # Resolve the complete contact; CLI's summary truncates URI identity.
                registry=cli(server,'database show registrar/contact')
                uris=[]
                for line in registry.splitlines():
                    row=re.fullmatch(r'/registrar/contact/remote;@[0-9a-f]{32}: (.+)',line)
                    if row:
                        entry=json.loads(row[1]); uri=entry.get('uri','')
                        if entry.get('endpoint')=='remote' and re.fullmatch(r'sip:'+contact_user+r'@[^\s,()]+',uri):
                            uris.append(uri)
                if len(uris)!=1: raise RuntimeError('Exact public browser contact not found')
                removal=['dialplan remove extension '+extension+'@'+context]
                if live_cellular:
                    if re.search(r"^\s*'incoming'\s*=>",cli(server,'dialplan show incoming@gsm-in'),re.M):
                        raise RuntimeError('Explicit incoming route already exists; preserve it')
                    removal.append('dialplan remove extension incoming@gsm-in')
                cleanup=('import subprocess; commands='+repr(removal)+'; owner='+repr(context)+
                         '; plan=subprocess.check_output(["/usr/sbin/asterisk","-rx","dialplan show incoming@gsm-in"],text=True); '+
                         '[subprocess.run(["/usr/sbin/asterisk","-rx",v],check=False) for v in commands '+
                         'if not v.endswith("incoming@gsm-in") or owner in plan]')
                guard=['systemd-run','--quiet','--on-active=90s','--unit='+unit,'/usr/bin/python3','-c',cleanup]
                server.root(shlex.join(guard))
                applications=[('Set','CALLERID(num)=check-'+attempt[:8]),('Set','TIMEOUT(absolute)=25'),
                              ('Dial','PJSIP/remote/'+uris[0]+',20'),('Hangup','')]
                for priority,(app,data) in enumerate(applications,1):
                    response=cli(server,'dialplan add extension '+extension_argument(extension,priority,app,data)+' into '+context)
                    if 'added' not in response.lower(): raise RuntimeError('Diagnostic extension not added')
                    added.append(priority)
                record['installedPlan']=cli(server,'dialplan show '+context)
                if 'Set(CALLERID(num)=check-'+attempt[:8]+')' not in record['installedPlan']:
                    raise RuntimeError('Diagnostic caller-ID application was parsed incorrectly')
                if live_cellular:
                    # Only this handset's fixed10010 local-dial flow enters the
                    # no-push test. Other calls follow the unmodified wildcard
                    # whose body never reads EXTEN. The file config is untouched.
                    predicate='$[${REGEX("^PJSIP/xiaomi-gateway-[0-9a-f]{8}$" ${CHANNEL(name)})} = 1 & "${CALLERID(num)}" = "10010"]'
                    alias=f'{predicate}?{context},incoming,1:gsm-in,_!,1'
                    response=cli(server,'dialplan add extension '+extension_argument('incoming',1,'GotoIf',alias)+' into gsm-in')
                    record['aliasSetupResponse']=response
                    if 'added' not in response.lower():raise RuntimeError('Owned no-push route not added: '+response[:300])
                    alias_added=True
                    record['installedAlias']=cli(server,'dialplan show incoming@gsm-in')
                    if 'GotoIf('+alias+')' not in record['installedAlias']:
                        raise RuntimeError('Owned no-push predicate was parsed incorrectly')
                config={'attempt':attempt,'username':username,'password':account['password'],
                        'expiresAt':int(time.time()*1000)+60000,'browserBridge':True,
                        'rtpStartDelayMs':rtp_delay_ms}
                config['liveCellular10010']=live_cellular
                phone('shell',shlex.join(['run-as','com.callagent.gateway','sh','-c',
                                         'test ! -e files/sip-media-check.json']))
                phone('shell','run-as','com.callagent.gateway','tee','files/sip-media-check.json',
                      data=json.dumps(config).encode())
                config_written=True
                phone('shell','run-as','com.callagent.gateway','chmod','600','files/sip-media-check.json')
                assert_idle()
                if live_cellular:
                    capture=subprocess.Popen([str(ADB),'-s','d6bb9d80','logcat','-T','1','-v','brief','-s',
                                               'GsmCallManager:I','RtpSession:I','CallOrchestrator:I','GatewayPCM:I'],
                                              stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                    import threading
                    def drain():
                        while True:
                            chunk=capture.stdout.read1(4096)
                            if not chunk:break
                            if len(captured)+len(chunk)>262144:capture_status['overflow']=True
                            else:captured.extend(chunk)
                    capture_thread=threading.Thread(target=drain,daemon=True)
                    capture_thread.start()
                record['broadcast']=phone('shell','am','broadcast','--receiver-include-background',
                     '-a','com.callagent.gateway.INTERNAL_SIP_MEDIA_CHECK',
                     '-n','com.callagent.gateway/.diagnostics.SipMediaSelfCheckReceiver')
                began=time.monotonic(); last_snapshot=0; result=None
                while time.monotonic()-began<(58 if live_cellular else 42):
                    if time.monotonic()-last_snapshot>2:
                        record['snapshots'].append({'elapsed':round(time.monotonic()-began,3),
                            'channels':cli(server,'core show channels concise'),
                            'rtp':cli(server,'pjsip show channelstats')})
                        last_snapshot=time.monotonic()
                    if decline and 'reservedPort' not in record:
                        text=captured.decode(errors='replace')
                        marker='Dialler-initiated call to 10010'
                        if marker in text:
                            ports=re.findall(r'Current inbound SIP INVITE sent \(rtp=(\d+)\)',text.split(marker,1)[1])
                            if ports:
                                if len(ports)!=1:raise RuntimeError('Ambiguous owned RTP reservation')
                                record['reservedPort']=int(ports[0]);record['portOccupiedBeforeDecline']=reservation_probe('occupied',record['reservedPort'])
                                browser.stdin.write('decline\n');browser.stdin.flush()
                    raw=phone('shell',shlex.join(['run-as','com.callagent.gateway','sh','-c',
                              'cat files/sip-media-check-result.json 2>/dev/null || true']))
                    try: current=json.loads(raw)
                    except json.JSONDecodeError: current={}
                    if current.get('attempt')==attempt: result=current; break
                    time.sleep(.3)
                record['phoneResult']=result
                record['cellularCallsPlaced']=result.get('cellularCallsPlaced',0) if result else 0
                if result is None: raise RuntimeError('No owned final phone result')
                if not result.get('success'):
                    raise RuntimeError('Phone media check: '+str(result.get('error','unknown failure')))
                browser_output,_=browser.communicate(timeout=20)
                record['browserExit']=browser.returncode
                browser_record=json.loads((PRIVATE/'xiaomi-incoming-browser-media.json').read_text())
                if browser_record.get('attempt')!=attempt: raise RuntimeError('Browser result identity differs')
                record['browserResult']=browser_record
                record['success']=bool(result.get('success') and browser.returncode==0 and browser_record.get('success'))
                if not record['success']: raise RuntimeError('Known-signal phone/browser bridge incomplete')
                if decline:
                    assert browser_record.get('declinedWithoutAnswer')
                    record['portReleasedAfterDecline']=reservation_probe('available',record['reservedPort'])
            finally:
                if browser is not None and browser.poll() is None:
                    browser.terminate()
                    try: browser.communicate(timeout=7)
                    except subprocess.TimeoutExpired:
                        browser.kill();browser.communicate(timeout=3)
                if alias_added:
                    if context not in cli(server,'dialplan show incoming@gsm-in'):
                        raise RuntimeError('Temporary incoming route ownership changed')
                    cli(server,'dialplan remove extension incoming@gsm-in')
                if added:
                    # This context is restricted to the independent account and
                    # these four priorities. Never hang up a production channel.
                    cli(server,'dialplan remove extension '+extension+'@'+context)
                record['afterContext']=cli(server,'dialplan show '+context) if context else None
                if '0 extensions (0 priorities)' not in (record['afterContext'] or ''):
                    raise RuntimeError('Independent context cleanup unconfirmed')
                server.root(shlex.join(['systemctl','stop',unit+'.timer'])) if added else None
                after_channels=cli(server,'core show channels concise').splitlines()
                record['afterChannels']='\n'.join(v for v in after_channels if not v.startswith('Message/'))
                record['afterChannelsIncludesOnlyVoice']=True
                record['unrelatedMessageChannelsPreserved']=sum(v.startswith('Message/') for v in after_channels)
                record['afterContacts']=cli(server,'pjsip show contacts')
                record['defaultGateway']=cli(server,'database get original-sim gateway')
                if live_cellular and not decline and not record['afterChannels'] and record.get('phoneResult',{}).get('success'):
                    status=json.loads(server.root('python3 /opt/original-sim-voice/read_gateway_status.py --gateway xiaomi-gateway --observe-live'))
                    record['afterProductionMediaStatus']=status
                    source=record['phoneResult']
                    if not source['startedBootMs'] <= int(status.get('audioAtMs','0')) <= source['finishedBootMs']:
                        raise RuntimeError('Media snapshot is not from this owned call')
                    if int(status.get('rxAudioPackets','0'))<100 or int(status.get('txPackets','0'))<100:
                        raise RuntimeError('Production bidirectional RTP progress missing')
                    if any(status.get(k)!='0' for k in ('rxAuthFailures','rxMalformed','rxUnexpectedPt','writeFailures')):
                        raise RuntimeError('Production media rejected packets or failed writes')
                    if status.get('captureSource')!='SHIZUKU_VOICE_DOWNLINK_8K':
                        raise RuntimeError('Production digital capture identity differs')
    except Exception as error:
        record['success']=False;record['failure']=str(error)[:1200]
    finally:
        if browser is not None:
            if browser.poll() is None: browser.terminate();browser.wait(timeout=7)
            if browser.stdout: browser.stdout.close()
        if browser is not None and browser.stdin is not None:browser.stdin.close()
        if capture is not None:
            capture.terminate();capture.wait(timeout=3)
            capture_thread.join(timeout=2)
            record['ownedPhoneLog']=captured.decode(errors='replace')
            record['phoneObserverOverflow']=capture_status['overflow']
            capture.stdout.close();capture.stderr.close()
        if live_cellular:
            try:assert_idle();record['cellularIdleAfter']=True
            except Exception as error:record['cellularIdleAfter']=False;record['success']=False;record['idleFailure']=str(error)
            if record.get('success') and not decline:
                try:
                    text=record.get('ownedPhoneLog','')
                    if text.count('Dialler-initiated call to 10010')!=1:raise ValueError('Call log ownership is ambiguous')
                    text=text.split('Dialler-initiated call to 10010',1)[1]
                    stats=[];initialized=[];verified=[]
                    for line in text.splitlines():
                        if 'GatewayPCM' not in line or ': {' not in line:continue
                        value=json.loads(line.split(': ',1)[1])
                        if value.get('event')=='pcm_stats':stats.append(value)
                        if value.get('event')=='audio_initialized':initialized.append(value)
                        if value.get('event')=='voice_tx_route_verified':verified.append(value)
                    if capture_status['overflow'] or len(initialized)!=1 or len(verified)!=1 or len(stats)<5:
                        raise ValueError('Digital backend observer incomplete')
                    if initialized[0].get('capture_source')!='voice_downlink' or verified[0].get('device_type')!=18:
                        raise ValueError('Digital backend endpoint identity differs')
                    if len({v['pid'] for v in stats+initialized+verified})!=1:raise ValueError('PCM process identity changed')
                    for left,right in zip(stats,stats[1:]):
                        if not (left['downlink_frames']<right['downlink_frames'] and left['uplink_frames']<right['uplink_frames']):
                            raise ValueError('PCM frames did not continue')
                    if stats[-1]['uplink_peak']<=100 or stats[-1]['downlink_peak']<=100:raise ValueError('PCM signal progress missing')
                    record['verifiedProductionBackend']={'freshPcmWindows':len(stats),'downlinkFrames':stats[-1]['downlink_frames'],
                        'uplinkFrames':stats[-1]['uplink_frames'],'downlinkPeak':stats[-1]['downlink_peak'],'uplinkPeak':stats[-1]['uplink_peak'],
                        'trueCellularIncomingVerified':False}
                except Exception as error:
                    record['success']=False;record['observerFailure']=str(error)
        # Remove only our unconsumed config, not another actor's new request.
        if config_written:
            marker=shlex.quote('"attempt": "'+attempt+'"')
            cleanup=f'if [ ! -e files/sip-media-check.json ]; then echo absent; elif grep -Fq {marker} files/sip-media-check.json; then rm files/sip-media-check.json && echo removed; else echo foreign; fi'
            record['configCleanup']=phone('shell',shlex.join(['run-as','com.callagent.gateway','sh','-c',cleanup])).strip()
        record['finishedAt']=datetime.datetime.now().astimezone().isoformat()
        release=((not live_cellular or record.get('cellularIdleAfter')) and not record.get('afterChannels') and
                 record.get('configCleanup')!='foreign')
        if not release:record['lockRetainedForReconciliation']=True
        target=PRIVATE/('xiaomi-live-incoming-topology.json' if live_cellular else 'xiaomi-phone-browser-bridge.json')
        with (PRIVATE/'voice-call-attempts.jsonl').open('a') as out:
            out.write(json.dumps({**record,'phase':'isolated-phone-incoming-browser-media'})+'\n')
        target.write_text(json.dumps(record,indent=2)+'\n')
        if release:
            if lock.read_text()==attempt:lock.unlink()
    print(json.dumps({k:v for k,v in record.items() if k not in ('snapshots','browserResult','contactsBefore','afterContacts','ownedPhoneLog')}))
    return record



def run_browser_echo(password, webkit=False, system_webkit=False):
    """Actual public incoming page and PBX Echo, without using either phone."""
    attempt=str(uuid.uuid4()); context='web-echo-'+attempt[:8]; unit='web-echo-'+attempt
    assert not (webkit and system_webkit)
    record=dict(attempt=attempt, browserEngine='System macOS WKWebView' if system_webkit else 'Playwright WebKit (macOS build)' if webkit else 'Chromium',
                startedAt=datetime.datetime.now().astimezone().isoformat(),cellularCallsPlaced=0,
                physicalMicrophones=0,audioSaved=False)
    lock=PRIVATE/'voice-call.lock';fd=os.open(lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    os.write(fd,attempt.encode());os.close(fd);browser=None;added=False;clear=False
    try:
        with Server(password) as server:
            try:
                if [v for v in cli(server,'core show channels concise').splitlines() if not v.startswith('Message/')]:
                    raise RuntimeError('Existing voice channel preserved; echo not started')
                if re.search(r'Contact:\s+(?:remote|remote-native)/',cli(server,'pjsip show contacts')):
                    raise RuntimeError('Existing normal remote client preserved; echo not started')
                browser_environment=os.environ.copy()
                if os.environ.get('ORIGINAL_SIM_BROWSER_TUNNEL')=='1':
                    assert system_webkit, 'Owned SOCKS is configured only for system WKWebView'
                    with socket.socket() as candidate:
                        candidate.bind(('127.0.0.1',0));port=candidate.getsockname()[1]
                    subprocess.run(['/usr/bin/ssh','-S',server.control,'-O','forward','-D',f'127.0.0.1:{port}',
                                    '-o','ExitOnForwardFailure=yes','root@8.138.218.226'],check=True,capture_output=True,timeout=10)
                    browser_environment['ORIGINAL_SIM_BROWSER_SOCKS_PORT']=str(port)
                    record['httpsTransport']='Owned SSH SOCKS; closes with this SSH master'
                browser_command=([sys.executable,str(Path(__file__).with_name('check_system_webkit_media.py')),attempt] if system_webkit else
                    [NODE,str(Path(__file__).with_name('check_incoming_browser_media.mjs')),attempt,*(['--pbx-echo','--webkit'] if webkit else [])])
                browser=subprocess.Popen(browser_command,cwd=ROOT,
                    stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,env=browser_environment)
                # The browser's existing positional interface keeps mode at argv3.
                lines=[];ready=None;until=time.monotonic()+30
                while time.monotonic()<until:
                    if not select.select([browser.stdout],[],[],.5)[0]:
                        if browser.poll() is not None:break
                        continue
                    line=browser.stdout.readline();lines.append(line)
                    if not line:break
                    try:value=json.loads(line)
                    except json.JSONDecodeError:continue
                    if value.get('phase')=='incoming-media-ready' and value.get('attempt')==attempt:
                        ready=value;break
                if ready is None:raise RuntimeError('Public incoming client not ready: '+''.join(lines)[-700:])
                who=ready['contactUser'];assert re.fullmatch('[a-z0-9]{1,32}',who)
                uris=[]
                for line in cli(server,'database show registrar/contact').splitlines():
                    row=re.fullmatch(r'/registrar/contact/remote;@[0-9a-f]{32}: (.+)',line)
                    if not row:continue
                    entry=json.loads(row[1]);uri=entry.get('uri','')
                    if entry.get('endpoint')=='remote' and re.fullmatch('sip:'+who+r'@[^\s,()]+',uri):uris.append(uri)
                assert len(uris)==1,'Complete owned contact not found'
                guard='import subprocess;subprocess.run(["asterisk","-rx",'+repr('dialplan remove extension echo@'+context)+'])'
                server.root(shlex.join(['systemd-run','--quiet','--on-active=90s','--unit='+unit,'/usr/bin/python3','-c',guard]))
                for priority,(app,data) in enumerate([('Set','CALLERID(num)=check-'+attempt[:8]),
                    ('Set','TIMEOUT(absolute)=25'),('Dial','PJSIP/remote/'+uris[0]+',20'),('Hangup','')],1):
                    response=cli(server,'dialplan add extension '+extension_argument('echo',priority,app,data)+' into '+context)
                    if 'added' not in response.lower():raise RuntimeError('Owned echo route not added')
                    added=True
                record['plan']=cli(server,'dialplan show '+context)
                record['originate']=cli(server,'channel originate Local/echo@'+context+'/n application Echo')
                if os.environ.get('ORIGINAL_SIM_TURN_ICE') or os.environ.get('ORIGINAL_SIM_FORCE_RELAY') == '1':
                    # Verify the actual server-side TCP socket, independently
                    # of privacy-redacted browser candidate addresses/types.
                    until=time.monotonic()+50;observations=[]
                    while True:
                        try:
                            output,_=browser.communicate(timeout=min(1,max(.1,until-time.monotonic())))
                            break
                        except subprocess.TimeoutExpired:
                            if time.monotonic()>=until:raise
                            raw=server.root("ss -tin '( sport = :19998 )'")
                            sent=[int(v) for v in re.findall(r'bytes_acked:(\d+)',raw)]
                            received=[int(v) for v in re.findall(r'bytes_received:(\d+)',raw)]
                            observations.append(dict(bytesAcked=max(sent,default=0),bytesReceived=max(received,default=0)))
                    record['turnTcpObservations']=observations
                else:
                    output,_=browser.communicate(timeout=50)
                record['browserExit']=browser.returncode
                result=json.loads((PRIVATE/('system-webkit-media-current.json' if system_webkit else 'web-incoming-media-current.json')).read_text());assert result['attempt']==attempt
                record['browserResult']=result;record['success']=browser.returncode==0 and result.get('success',False)
                if os.environ.get('ORIGINAL_SIM_TURN_ICE') or os.environ.get('ORIGINAL_SIM_FORCE_RELAY') == '1':
                    if not record['success']:
                        raise RuntimeError('Browser media check failed: '+str(result.get('failure','no successful result'))[:250])
                    assert any(v['bytesAcked']>10000 and v['bytesReceived']>10000 for v in observations), 'No actual bidirectional server TURN TCP media flow'
            finally:
                if browser is not None and browser.poll() is None:
                    browser.terminate()
                    try:browser.communicate(timeout=7)
                    except subprocess.TimeoutExpired:browser.kill();browser.communicate(timeout=3)
                for line in cli(server,'core show channels concise').splitlines():
                    channel=line.split('!',1)[0]
                    if re.fullmatch('Local/echo@'+re.escape(context)+r'-[0-9a-f]{8};[12]',channel):
                        cli(server,'channel request hangup '+channel)
                if added:
                    cli(server,'dialplan remove extension echo@'+context)
                    server.root(shlex.join(['systemctl','stop',unit+'.timer']))
                record['afterContext']=cli(server,'dialplan show '+context)
                channels=cli(server,'core show channels concise').splitlines()
                record['afterVoiceChannels']=[v for v in channels if not v.startswith('Message/')]
                record['unrelatedMessageChannelsPreserved']=sum(v.startswith('Message/') for v in channels)
                own_channels=[v for v in channels if v.startswith('Local/echo@'+context+'-')]
                events=record.get('browserResult',{}).get('signaling',[])
                dialog=record.get('browserResult',{}).get('dialog')
                terminal=any(v.get('callId')==dialog and v.get('method')=='BYE' and v.get('start','').startswith('SIP/2.0 200') for v in events)
                record['ownedSipTerminationVerified']=terminal
                unanswered=bool(record.get('browserResult')) and not any(v.get('direction')=='sent' and v.get('method')=='INVITE' and v.get('start','').startswith('SIP/2.0 200') for v in events)
                record['unansweredDialogAbsenceVerified']=unanswered and cli(server,'pjsip show channels').strip()=='No objects found.'
                clear=not own_channels and ('0 extensions (0 priorities)' in record['afterContext'] or 'no existence' in record['afterContext']) and (terminal or not added or record['unansweredDialogAbsenceVerified'])
                record['cleanupVerified']=clear
                record['afterContacts']=cli(server,'pjsip show contacts')
                record['defaultGateway']=cli(server,'database get original-sim gateway')
    except Exception as error:record['success']=False;record['failure']=str(error)[:1000]
    finally:
        record['success']=bool(record.get('success') and clear)
        record['finishedAt']=datetime.datetime.now().astimezone().isoformat()
        if not clear and added:record['lockRetainedForReconciliation']=True
        elif lock.read_text()==attempt:lock.unlink()
        with (PRIVATE/'voice-call-attempts.jsonl').open('a') as out:out.write(json.dumps({**record,'phase':'public-incoming-browser-echo'})+'\n')
        (PRIVATE/'web-incoming-echo-current.json').write_text(json.dumps(record,indent=2)+'\n')
    return record


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rtp-delay-ms',type=int,choices=(0,3000,6000),default=0)
    parser.add_argument('--live-cellular-10010',action='store_true')
    parser.add_argument('--webkit',action='store_true')
    args=parser.parse_args()
    import getpass
    result=run(getpass.getpass('PBX SSH password: '),args.rtp_delay_ms,args.live_cellular_10010,args.webkit)
    sys.exit(0 if result['success'] else 1)
