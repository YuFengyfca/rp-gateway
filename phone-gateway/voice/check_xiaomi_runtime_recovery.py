#!/usr/bin/env python3
"""Check the owned gateway's process-death recovery, never a device reboot.

Default is read-only. --terminate-owned-process kills exactly the checked,
idle application PID once. Android must restart its existing sticky service;
this tool never starts an Activity/service or restarts Shizuku to make it pass.
No calls, SMS, notifications, microphone access or saved audio.
"""
import argparse
import datetime
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET

from run_native_pcm_trial import Server

ROOT = Path(__file__).resolve().parents[3]
PRIVATE = ROOT / 'work/phone-gateway/private-dashboard-state'
ADB = ROOT / 'work/remote-sim-tools/platform-tools/adb'
PKG = 'com.callagent.gateway'
SERIAL = 'd6bb9d80'


def phone(*args):
    result = subprocess.run([str(ADB), '-P', '5038', '-s', SERIAL, 'shell', *args],
                            capture_output=True, timeout=10)
    if result.returncode:
        raise RuntimeError('Checked handset operation failed, exit=' + str(result.returncode))
    return result.stdout.decode()


def snapshot():
    ps = phone('ps', '-A', '-o', 'UID,PID,PPID,NAME')
    processes = [line.split() for line in ps.splitlines()[1:]]
    owned = [r for r in processes if len(r) == 4 and r[3] == PKG]
    if len(owned) != 1:
        raise RuntimeError('Exactly one owned application process required')
    uid, pid, _, _ = owned[0]
    assert uid.isdigit() and int(uid) >= 10000 and pid.isdigit()
    stat = phone('run-as', PKG, 'cat', '/proc/' + pid + '/stat')
    start = stat.rsplit(') ', 1)[1].split()[19]
    assert start.isdigit()
    raw = phone('run-as', PKG, 'cat', 'shared_prefs/gateway.xml')
    prefs = {e.attrib['name']: e.attrib.get('value', e.text) for e in ET.fromstring(raw)}
    assert prefs.get('user') == 'xiaomi-gateway' and prefs.get('sms_upload_key')
    assert prefs.get('autoconnect', 'true') == 'true'
    canonical = json.dumps(prefs, sort_keys=True, ensure_ascii=False).encode()
    calls = phone('dumpsys', 'telecom').split('mCallAudioManager:', 1)[0]
    assert re.search(r'mCalls:\s*$', calls), 'Handset must be idle'
    status = json.loads(phone('run-as', PKG, 'cat', 'files/owner-sms-status.json'))
    package = phone('dumpsys', 'package', PKG)
    start_user = package.index('    User 0: ceDataInode=')
    end_user = package.find('\n    User ', start_user + 1)
    user = package[start_user:end_user if end_user >= 0 else None]
    permissions = {name: bool(re.search(r'android.permission.' + name + r': granted=true', user))
                   for name in ('READ_SMS', 'RECEIVE_SMS', 'SEND_SMS', 'READ_PHONE_STATE', 'CALL_PHONE')}
    assert all(permissions.values()), 'Previously granted gateway permissions must remain'
    autostart = phone('cmd', 'appops', 'get', '--user', '0', PKG, '10008')
    assert re.search(r'MIUIOP\(10008\): allow(?:;|\s|$)', autostart), \
        'MIUI autostart must remain allowed before recovery can be evaluated'
    bridge = [dict(uid=r[0], pid=int(r[1])) for r in processes
              if len(r) == 4 and r[3] == PKG + ':telephony_pcm']
    return dict(uid=int(uid), pid=int(pid), startTicks=int(start),
                configSha256=hashlib.sha256(canonical).hexdigest(),
                bootId=phone('cat', '/proc/sys/kernel/random/boot_id').strip(),
                bootMs=int(float(phone('cat', '/proc/uptime').split()[0]) * 1000),
                sms=status, permissions=permissions, autostartAllowed=True, bridge=bridge,
                shizuku=[dict(uid=r[0], pid=int(r[1])) for r in processes
                         if len(r) == 4 and r[3] == 'shizuku_server'])


def server_idle(server):
    assert server.root("asterisk -rx 'core show channels count'").startswith(
        '0 active channels\n0 active calls\n'), 'PBX must be idle'
    assert server.root("asterisk -rx 'database get original-sim gateway'") == 'Value: gsmgateway'
    contacts = server.root("asterisk -rx 'pjsip show contacts'")
    assert not re.search(r'Contact:\s+(?:remote|remote-native|xiaomi-media-[0-9a-f]+)/', contacts), \
        'Preserve an existing remote client'
    assert re.search(r'Contact:\s+gsmgateway/.* Avail ', contacts)


def options(server):
    value = json.loads(server.root('python3 /opt/original-sim-voice/read_gateway_status.py '
                                  '--gateway xiaomi-gateway --observe-live'))
    assert value['state'] == 'IDLE'
    return value


def save(value):
    target = PRIVATE / 'xiaomi-runtime-recovery-current.json'
    temp = target.with_suffix('.json.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    os.replace(temp, target)


def run(password, execute=False):
    attempt = str(uuid.uuid4())
    lock = PRIVATE / 'voice-call.lock'
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, attempt.encode()); os.close(fd)
    record = dict(attempt=attempt, at=datetime.datetime.now().astimezone().isoformat(),
                  mode='owned-process-death' if execute else 'read-only',
                  callsPlaced=0, smsSubmitted=0, deviceRebooted=False,
                  manualRecovery=False, success=False)
    try:
        with Server(password) as server:
            server_idle(server)
            before = record['before'] = snapshot()
            record['beforeOptions'] = options(server)
            assert before['shizuku'] and before['bridge']
            if not execute:
                record['preflightPassed'] = True
                return record
            # Persist intent before the one mutation. Match UID-owned PID and
            # its /proc start time in the target shell immediately before kill.
            save(record)
            pid, ticks = before['pid'], before['startTicks']
            check = (f's=$(cat /proc/{pid}/stat) || exit 75; '
                     f's=${{s##*) }}; set -- $s; '
                     f'[ "${{20}}" = {ticks} ] || exit 75; kill -9 {pid}')
            latest = snapshot()
            assert (latest['pid'], latest['startTicks']) == (pid, ticks)
            server_idle(server)
            phone('run-as', PKG, 'sh', '-c', shlex.quote(check))
            record['terminatedPid'] = pid
            save(record)
            deadline = time.monotonic() + 75
            failures = []
            while time.monotonic() < deadline:
                try:
                    current = snapshot()
                    assert current['pid'] != pid
                    assert current['uid'] == before['uid'] and current['bootId'] == before['bootId']
                    assert current['configSha256'] == before['configSha256']
                    assert current['sms']['httpStatus'] == 200 and current['sms']['errorClass'] == ''
                    assert current['sms']['successAtMs'] > latest['bootMs']
                    assert 0 <= current['bootMs'] - current['sms']['successAtMs'] < 15000
                    assert len(current['bridge']) == 1 and current['bridge'] != before['bridge']
                    assert current['shizuku'] == before['shizuku']
                    record['afterOptions'] = options(server)
                    server_idle(server)
                    record['after'] = current
                    record['success'] = True
                    break
                except (AssertionError, RuntimeError, subprocess.SubprocessError) as error:
                    failures.append(type(error).__name__)
                    time.sleep(3)
            record['transientObservations'] = failures
            if not record['success']:
                raise RuntimeError('Autonomous process recovery was not confirmed; no manual start attempted')
            return record
    except BaseException as error:
        record['error'] = type(error).__name__ + ': ' + str(error)[:220]
        raise
    finally:
        record['finishedAt'] = datetime.datetime.now().astimezone().isoformat()
        save(record)
        with (PRIVATE / 'xiaomi-runtime-recovery-attempts.jsonl').open('a') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        if lock.exists() and lock.read_text() == attempt:
            lock.unlink()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--terminate-owned-process', action='store_true')
    args = parser.parse_args()
    result = run(getpass.getpass('Server password: '), args.terminate_owned_process)
    print(json.dumps(result, ensure_ascii=False))
