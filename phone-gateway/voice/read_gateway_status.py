#!/usr/bin/env python3
"""Read bounded gateway metadata via an OPTIONS qualify, never a call.

Run only as root on the project PBX. Raw SIP remains in memory; only the
whitelisted status header is returned. A guard disables temporary SIP logging.
"""
import fcntl
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time
import uuid

AST = '/usr/sbin/asterisk'
FIELDS = set('sdk healthAtMs elapsedMs defaultDialer captureGranted phoneStateGranted '
             'simAccounts state audioAtMs txPackets rxPackets rxDatagrams rxAuthFailures rxMalformed rxUnexpectedPt rxAudioPackets acceptedFrames writeFailures '
             'head32 trackUnder peakRawCapRMS peakPlayRMS captureSource audioState routedTo '
             'signalAcceptedFrames signalWriteFailures playRate audioMode micMuted musicMuted '
             'musicVol musicMax musicDb100 voiceVol telecomMuted telecomRoute routeAtMs captureRate routedFrom captureSilenced'.split())


def parse_status(value):
    if len(value) > 1024 or '\r' in value or '\n' in value:
        raise ValueError('Invalid diagnostic header length or framing')
    result = {}
    for field in value.split(';'):
        key, separator, item = field.partition('=')
        if not separator or key in result or (key != 'v' and key not in FIELDS):
            raise ValueError('Unknown or duplicate diagnostic field')
        if not re.fullmatch(r'[A-Za-z0-9_@.-]{1,64}', item):
            raise ValueError('Invalid diagnostic token')
        if key == 'captureSilenced' and item not in ('true', 'false', 'unknown'):
            raise ValueError('Invalid capture policy state')
        result[key] = item
    if result.get('v') != '1':
        raise ValueError('Unsupported diagnostic schema')
    if 'healthAtMs' in result and 'elapsedMs' in result:
        if not result['healthAtMs'].isdigit() or not result['elapsedMs'].isdigit():
            raise ValueError('Invalid diagnostic clock')
        age = int(result['elapsedMs']) - int(result['healthAtMs'])
        if age < 0:
            raise ValueError('Preflight clock is newer than response')
        result['preflightAgeMs'] = age
    return result


def cli(command):
    return subprocess.check_output([AST, '-rx', command], text=True, timeout=5)


def parse_response(block, address, port):
    if not re.match(r'<--- Received SIP response .* from TLS:' + re.escape(address) + ':' + str(port) + r' --->', block):
        return None
    start = re.search(r'^SIP/2\.0 200 OK\r?\n', block, re.M)
    if not start:
        return None
    tail = block[start.start():]
    end = re.search(r'\r?\n\r?\n', tail)
    if not end:
        return None  # Wait for the complete header block.
    head = tail[:end.start()]
    if not re.search(r'^CSeq: \d+ OPTIONS\r?$', head, re.M):
        return None
    headers = re.findall(r'^X-Original-SIM-Status: ([^\r\n]*)\r?$', head, re.M)
    if len(headers) > 1:
        raise ValueError('Duplicate gateway status header')
    return parse_status(headers[0]) if headers else None


def gateway_contact(output, gateway='gsmgateway', registry_output=None):
    if gateway not in ('gsmgateway', 'xiaomi-gateway'):
        raise ValueError('Unknown gateway identity')
    contacts = [line for line in output.splitlines() if line.strip().startswith('Contact:') and '/sip:' in line]
    if any(not re.search(r'Contact:\s+(?:gsmgateway|xiaomi-gateway|remote|remote-native)/sip:', line) for line in contacts):
        raise RuntimeError('An unrelated PBX contact is present')
    gateways = [line for line in contacts if re.search(r'Contact:\s+'+re.escape(gateway)+r'/sip:', line)]
    if len(gateways) != 1 or ' Avail ' not in gateways[0]:
        raise RuntimeError('Exactly one reachable gateway contact is required')
    uri = None
    if registry_output is not None:
        # The CLI summary truncates long AoR/URI columns. Match its status hash
        # to the full registrar record, never infer an address from that column.
        summary = re.search(r'\s([0-9a-f]{10})\s+Avail\s', gateways[0])
        records = []
        for line in registry_output.splitlines():
            row = re.fullmatch(r'/registrar/contact/'+re.escape(gateway)+r';@([0-9a-f]{32}): (.+)', line)
            if row:
                records.append((row[1], json.loads(row[2])))
        if not summary or len(records) != 1 or not records[0][0].startswith(summary[1]):
            raise RuntimeError('Gateway registrar identity changed or is ambiguous')
        record = records[0][1]
        if record.get('endpoint') != gateway:
            raise RuntimeError('Gateway registrar endpoint does not match')
        uri = record.get('uri', '')
        if not re.fullmatch(r'sip:'+re.escape(gateway)+r'@[^;\s]+;transport=TLS(?:;[^\s]*)?', uri, re.I):
            raise RuntimeError('Gateway full TLS URI is not confirmed')
    else:
        uri_match = re.search(re.escape(gateway)+r'/(sip:[^\s]+)\s', gateways[0])
        uri = uri_match[1] if uri_match else ''
    match = re.match(r'sip:'+re.escape(gateway)+r'@(\d+\.\d+\.\d+\.\d+):(\d+)(?:;|$)', uri)
    if not match:
        raise RuntimeError('Gateway transport address is not confirmed')
    address = str(ipaddress.IPv4Address(match[1]))
    port = int(match[2])
    if not 1 <= port <= 65535:
        raise RuntimeError('Invalid contact port')
    return address, port


def read_status(gateway='gsmgateway', observe_live=False):
    if gateway not in ('gsmgateway', 'xiaomi-gateway'):
        raise ValueError('Unknown gateway identity')
    if os.geteuid() != 0:
        raise PermissionError('Run only as root on the project PBX')
    folder = Path('/opt/original-sim-voice/test-authorizations')
    folder.mkdir(mode=0o700, exist_ok=True)
    with open(folder / '.arm.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not observe_live and 'Value: 0' not in cli('database get original-sim live'):
            raise RuntimeError('Call routing is open; no diagnostic started')
        if not cli('core show channels count').startswith('0 active channels\n0 active calls\n'):
            raise RuntimeError('PBX idle state is not confirmed')
        # Do not let this temporary logger persist raw SIP to a file channel.
        for line in cli('logger show channels').splitlines():
            if re.search(r'\bFile\b.*\bEnabled\b', line) and re.search(r'\b(?:VERBOSE|DEBUG)\b', line):
                raise RuntimeError('Persistent SIP-capable file logger is active')
        contacts = cli('pjsip show contacts')
        address, port = gateway_contact(contacts, gateway, cli('database show registrar/contact'))
        unit = 'original-sim-status-' + str(uuid.uuid4())
        subprocess.run(['systemd-run', '--quiet', '--on-active=20s', '--unit=' + unit,
                        AST, '-rx', 'pjsip set logger off'], check=True, timeout=5)
        console = None
        try:
            console = subprocess.Popen([AST, '-rnv'], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            console.stdin.write(('pjsip set logger host ' + address + '\npjsip qualify '+gateway+'\n').encode())
            console.stdin.flush()
            deadline = time.monotonic() + 10
            buffer = b''
            text = ''
            while time.monotonic() < deadline:
                if not select.select([console.stdout], [], [], 0.25)[0]:
                    continue
                chunk = os.read(console.stdout.fileno(), 8192)
                if not chunk:
                    raise RuntimeError('PBX diagnostic console closed')
                buffer += chunk
                if len(buffer) > 65536:
                    raise RuntimeError('PBX diagnostic output exceeded bound')
                text = buffer.decode('utf-8', errors='replace')
                # Require an inbound 200 response from this exact TLS contact,
                # for OPTIONS; an INVITE/MESSAGE header must never be accepted.
                for block in re.split(r'(?=<---)', text):
                    status = parse_response(block, address, port)
                    if status is not None:
                        return status
            summary = {
                'receivedFrames': text.count('<--- Received SIP response'),
                'optionsResponses': len(re.findall(r'^CSeq: \d+ OPTIONS\r?$', text, re.M)),
                'statusHeaderPresent': 'X-Original-SIM-Status:' in text,
                'qualifyFromAsterisk': bool(re.search(r'^From:.*sip:asterisk@', text, re.M)),
                'qualifyFromGateway': bool(re.search(r'^From:.*sip:gsmgateway@', text, re.M)),
                'commandRejected': 'No such command' in text,
            }
            raise RuntimeError('No trusted diagnostic response: ' + json.dumps(summary, sort_keys=True))
        finally:
            try:
                if 'PJSIP Logging disabled' not in cli('pjsip set logger off'):
                    raise RuntimeError('Logger closure unconfirmed; independent guard retained')
            finally:
                if console is not None:
                    console.terminate()
                    try:
                        console.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        console.kill(); console.wait(timeout=2)
                    for stream in (console.stdin, console.stdout):
                        stream.close()
            # A failed logger-off retains the independent guard.
            subprocess.run(['systemctl', 'stop', unit + '.timer'], check=True, timeout=5)


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gateway',choices=('gsmgateway','xiaomi-gateway'),default='gsmgateway')
    parser.add_argument('--observe-live',action='store_true',help='Read only while routing remains open; still requires no active PBX calls')
    args=parser.parse_args()
    print(json.dumps(read_status(args.gateway,args.observe_live), sort_keys=True))
