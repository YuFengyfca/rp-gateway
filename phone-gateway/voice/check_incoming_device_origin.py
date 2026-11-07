#!/usr/bin/env python3
"""Real WSS source/reopening checks in two bounded, private PBX instances.

No production registration, cellular call, real microphone or notification.
The host controller keeps SSH credentials in memory and browser tokens on stdin.
"""
import base64
import datetime
import getpass
import hashlib
import http.client
import json
from pathlib import Path
import shlex
import subprocess
import time
import uuid
import zlib

from run_native_pcm_trial import Server, NODE
from gateway_routing import incoming_origin
from voice_service import incoming_parallel_clients_dialplan, incoming_call_identity_dialplan

HERE=Path(__file__).resolve().parent
PRIVATE=HERE.parents[2]/'work/phone-gateway/private-dashboard-state'


def run_parallel(password, modes=None):
    """Check the candidate in private PBXs, without reloading production."""
    modes=modes or ['parallel-native','parallel-web-only','parallel-native-only','parallel-web',
                    'parallel-web-recovery','parallel-native-recovery','parallel-cancel','parallel-answered','parallel-await-failure']
    allowed={'parallel-native','parallel-web-only','parallel-native-only','parallel-web',
             'parallel-web-recovery','parallel-native-recovery','parallel-cancel','parallel-answered','parallel-await-failure'}
    if not modes or not set(modes)<=allowed:raise ValueError('Unknown parallel scenario')
    attempt=uuid.uuid4().hex
    stage='/opt/original-sim-voice/service-deployments/native-incoming-'+attempt
    path=PRIVATE/'native-incoming-routing-current.json'
    ledger=PRIVATE/'voice-call-attempts.jsonl'
    record={'attempt':attempt,'startedAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'productionChanged':False,'cellularCalls':0,'notifications':0,'checks':[],'stage':stage,
            'scope':'isolated real SIP signalling; not native app, media or iPhone acceptance'}
    if path.exists():
        with ledger.open('a') as out:out.write(json.dumps(json.loads(path.read_text()),ensure_ascii=False)+'\n')
    def save():
        path.write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n');path.chmod(0o600)
    def snapshot(server):
        channels=server.root("asterisk -rx 'core show channels concise'").splitlines()
        return {'voiceChannels':[line for line in channels if not line.startswith('Message/')],
                'contacts':server.root("asterisk -rx 'pjsip show contacts'"),
                'default':server.root("asterisk -rx 'database get original-sim gateway'"),
                'routingSha256':server.root('sha256sum /etc/asterisk/extensions.conf').split()[0]}
    save()
    try:
        with Server(password) as server:
            record['productionBefore']=snapshot(server);save()
            assert not record['productionBefore']['voiceChannels'],'Production voice busy before isolated check'
            source=server.root('cat /etc/asterisk/extensions.conf')+'\n'
            candidate=source if '[original-sim-client]' in source else incoming_parallel_clients_dialplan(source)
            if 'X-Original-Call-ID' not in candidate:candidate=incoming_call_identity_dialplan(candidate)
            # This migration only changes incoming; outgoing bytes stay intact.
            def outgoing(text):return text.split('[remote-in]\n',1)[1].split('\n[',1)[0]
            assert outgoing(source)==outgoing(candidate)
            record['candidateRoutingSha256']=hashlib.sha256(candidate.encode()).hexdigest()
            files={name:base64.b64encode((HERE/name).read_bytes()).decode() for name in
                   ('incoming_push.py','check_incoming_recovery.py')}
            files['extensions.conf']=base64.b64encode(candidate.encode()).decode()
            server.root('mkdir -m 700 '+stage)
            packed=base64.b64encode(zlib.compress(json.dumps(files).encode())).decode()
            script=('import base64,zlib,json,pathlib;root=pathlib.Path('+repr(stage)+');'
                    'files=json.loads(zlib.decompress(base64.b64decode('+repr(packed)+')));'
                    '[(root.joinpath(name).write_bytes(base64.b64decode(body)),root.joinpath(name).chmod(0o600)) for name,body in files.items()]')
            assert len(script.encode())<100000
            server.root('python3 -c '+shlex.quote(script))
            for index,mode in enumerate(modes):
                unit='original-sim-native-route-'+attempt[:12]+'-'+str(index)
                folder='/run/native-route-'+attempt[:12]+'-'+str(index)
                device='original' if index%2==0 else 'xiaomi';slot=1 if index%2==0 else 2
                command=('systemd-run --quiet --unit='+unit+' --property=RuntimeMaxSec=90 --property=KillMode=control-group '
                         '/opt/original-sim-voice/push-venv/bin/python '+stage+'/check_incoming_recovery.py --run-isolated --source '+
                         stage+'/incoming_push.py --extensions '+stage+'/extensions.conf --folder '+folder+
                         ' --mode '+mode+' --device '+device+' --sim-slot '+str(slot))
                check={'mode':mode,'device':device,'sim':slot,'unit':unit,'folder':folder}
                record['checks'].append(check);save();server.root(command)
                try:
                    deadline=time.monotonic()+60
                    while time.monotonic()<deadline:
                        status=server.root('systemctl show '+unit+' -p ActiveState --value')
                        if status not in ('active','activating'):break
                        time.sleep(.4)
                    else:raise TimeoutError('Isolated signalling deadline')
                    check['serviceResult']=server.root('systemctl show '+unit+' -p Result -p ExecMainStatus')
                    journal=server.root('journalctl -u '+unit+' --no-pager -n 30 -o cat')
                    rows=[json.loads(line) for line in journal.splitlines() if line.startswith('{')]
                    check['serverResult']=rows[-1] if rows else None
                    check['journal']=journal;save();print(json.dumps(check,ensure_ascii=False),flush=True)
                    assert check['serverResult'] and check['serverResult']['passed'],journal
                    assert check['serverResult']['isolatedAsteriskExited'] and 'ExecMainStatus=0' in check['serviceResult']
                finally:
                    # Only the unit created above; never a production channel.
                    server.root('if systemctl is-active --quiet '+unit+'; then systemctl stop '+unit+'; fi')
            record['productionAfter']=snapshot(server)
            assert record['productionAfter']['routingSha256']==record['productionBefore']['routingSha256']
            assert record['productionAfter']['default']==record['productionBefore']['default']
            record['passed']=True;save()
    except BaseException as error:
        record['passed']=False;record['error']=str(error)[-3000:];save();raise
    return record


def run(password):
    attempt=uuid.uuid4().hex
    stage='/opt/original-sim-voice/service-deployments/device-origin-'+attempt
    record={'attempt':attempt,'phase':'isolated-source-check','startedAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'productionChanged':False,'cellularCalls':0,'notifications':0,'checks':[],'stage':stage}
    path=PRIVATE/'incoming-device-origin-current.json'
    ledger=PRIVATE/'voice-call-attempts.jsonl'
    def save():
        path.write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n');path.chmod(0o600)
    def snapshot(server):
        return {'channels':server.root("asterisk -rx 'core show channels count'"),
                'default':server.root("asterisk -rx 'database get original-sim gateway'"),
                'contacts':server.root("asterisk -rx 'pjsip show contacts'")}
    if path.exists():
        with ledger.open('a') as out:out.write(json.dumps(json.loads(path.read_text()),ensure_ascii=False)+'\n')
    save()
    try:
        with Server(password) as server:
            record['productionBefore']=snapshot(server)
            assert record['productionBefore']['channels'].startswith('0 active channels\n0 active calls')
            server.root('mkdir -m 700 '+stage)
            # Read the current deployment, never a stale historical fixture.
            source=server.root('cat /etc/asterisk/extensions.conf')+'\n'
            fixture=PRIVATE/'device-origin-extensions.conf'
            fixture.write_text(incoming_origin(source) if '[incoming-origin-header]' not in source else source)
            fixture.chmod(0o600)
            files={name:base64.b64encode((HERE/name).read_bytes()).decode() for name in
                   ('incoming_push.py','check_incoming_recovery.py','test_incoming_push.py')}
            files['extensions.conf']=base64.b64encode(fixture.read_bytes()).decode()
            packed=base64.b64encode(zlib.compress(json.dumps(files).encode())).decode()
            script=('import base64,zlib,json,pathlib;root=pathlib.Path('+repr(stage)+');'
                    'files=json.loads(zlib.decompress(base64.b64decode('+repr(packed)+')));'
                    'assert set(files)=='+repr(set(files))+';'
                    '[(root.joinpath(name).write_bytes(base64.b64decode(body)),root.joinpath(name).chmod(0o600)) for name,body in files.items()]')
            # One compressed SSH write avoids a separate SFTP startup per file.
            assert len(script.encode())<100000
            server.root('python3 -c '+shlex.quote(script))
            record['unitTests']=server.root('cd '+stage+' && /opt/original-sim-voice/push-venv/bin/python -m unittest test_incoming_push 2>&1')
            print(record['unitTests'],flush=True)
            for device,slot in [('original',1),('xiaomi',2)]:
                unit='original-sim-origin-'+attempt[:12]+'-'+device
                # sockaddr_un has a short path limit. Keep runtime separate
                # from the permanent, traceable source/deployment directory.
                folder='/run/origin-'+attempt[:12]+'-'+device
                command=('systemd-run --quiet --unit='+unit+' --property=RuntimeMaxSec=100 --property=KillMode=control-group '
                         '/opt/original-sim-voice/push-venv/bin/python '+stage+'/check_incoming_recovery.py --run-isolated --source '+
                         stage+'/incoming_push.py --extensions '+stage+'/extensions.conf --folder '+folder+
                         ' --mode browser --device '+device+' --sim-slot '+str(slot))
                server.root(command);ready=None;deadline=time.monotonic()+15
                while time.monotonic()<deadline:
                    value=server.root('if test -f '+folder+'/ready.json; then cat '+folder+'/ready.json; else systemctl show '+unit+' -p ActiveState --value; fi')
                    if value.startswith('{'):ready=json.loads(value);break
                    if value not in ('active','activating'):
                        raise RuntimeError('Lab terminal before ready: '+server.root('journalctl -u '+unit+' --no-pager -n 12 -o cat'))
                    time.sleep(.3)
                assert ready,'Lab did not become ready'
                mappings=[('18443',ready['httpsPort']),('18444',ready['apiPort'])];forwarded=[]
                try:
                    for local,remote in mappings:
                        subprocess.run(['/usr/bin/ssh','-S',server.control,'-O','forward','-L',
                                        '127.0.0.1:'+local+':127.0.0.1:'+str(remote),'root@8.138.218.226'],
                                       check=True,capture_output=True,timeout=5)
                        forwarded.append((local,remote))
                    probe_started=time.monotonic()
                    connection=http.client.HTTPConnection('127.0.0.1',18444,timeout=8)
                    try:
                        connection.request('GET','/session',headers={'X-Forwarded-Proto':'https','X-Phone-Gateway':'1',
                                           'Cookie':'__Host-original-card='+ready['sessionToken']})
                        response=connection.getresponse();response.read()
                        probe={'device':device,'apiStatus':response.status,'apiMs':round((time.monotonic()-probe_started)*1000)}
                    except Exception as error:
                        probe={'device':device,'apiError':type(error).__name__}
                    finally:connection.close()
                    record.setdefault('transportProbes',[]).append(probe);save();print(json.dumps(probe),flush=True)
                    assert probe.get('apiStatus')==200,'Isolated API tunnel failed before browser or SIP'
                    ready['pageBase64']=base64.b64encode((HERE/'index.html').read_bytes()).decode()
                    browser=subprocess.run([NODE,str(HERE/'check_incoming_browser.mjs')],input=json.dumps(ready),
                                           text=True,capture_output=True,timeout=60)
                    check={'device':device,'sim':slot,'browserExit':browser.returncode,
                           'browserOutput':browser.stdout[-2500:],'browserError':browser.stderr[-2200:]}
                    record['checks'].append(check);save();print(json.dumps(check,ensure_ascii=False),flush=True)
                    assert browser.returncode==0,'Browser source/reopening check failed'
                    deadline=time.monotonic()+10
                    while time.monotonic()<deadline:
                        status=server.root('systemctl show '+unit+' -p ActiveState --value')
                        if status not in ('active','activating'):break
                        time.sleep(.25)
                    check['serviceResult']=server.root('systemctl show '+unit+' -p Result -p ExecMainStatus')
                    journal=server.root('journalctl -u '+unit+' --no-pager -n 12 -o cat')
                    rows=[json.loads(line) for line in journal.splitlines() if line.startswith('{')]
                    check['serverResult']=rows[-1] if rows else None
                    assert check['serverResult'] and check['serverResult']['passed'] and check['serverResult']['sourceDevice']==device,journal
                    assert 'ExecMainStatus=0' in check['serviceResult']
                    save()
                finally:
                    for local,remote in forwarded:
                        subprocess.run(['/usr/bin/ssh','-S',server.control,'-O','cancel','-L',
                                        '127.0.0.1:'+local+':127.0.0.1:'+str(remote),'root@8.138.218.226'],capture_output=True,timeout=5)
            record['productionAfter']=snapshot(server)
            assert record['productionAfter']['channels'].startswith('0 active channels\n0 active calls')
            assert record['productionAfter']['default']=='Value: gsmgateway'
            record['passed']=True;save()
    except BaseException as error:
        record['passed']=False;record['error']=str(error)[-2600:];save();raise
    print('Both device origins and SIM sources survived real WSS page reopening; production untouched.',flush=True)
    return record


if __name__=='__main__':
    run(getpass.getpass('Server password (memory only): '))
