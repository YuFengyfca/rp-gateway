#!/usr/bin/env python3
"""Bridge an authenticated PJSIP MESSAGE into the encrypted SMS inbox.

This is intentionally a tiny AGI adapter.  Asterisk has already authenticated
the registered handset before this context runs; the local intake token then
prevents the public HTTP proxy from injecting messages.  Message bodies are
never written to stdout or a log.
"""
import base64
import binascii
import datetime as dt
import json
import os
import sys
import syslog
import time
import urllib.error
import urllib.request
import uuid


INTAKE = 'http://127.0.0.1:18787/api/sip-incoming'
TOKEN_PATH = '/opt/smsgate-private/sip-intake-token'


class FieldReadError(ValueError):
    def __init__(self, field, reason, size=0):
        super().__init__(field)
        self.reason, self.size = reason, size


def read_agi_headers(stream):
    headers = {}
    while True:
        line = stream.readline()
        if not line or line in (b'\r\n', b'\n'):
            return headers
        try:
            key, value = line.decode('utf-8', 'replace').rstrip('\r\n').split(':', 1)
        except ValueError:
            continue
        headers[key.strip().lower()] = value.strip()


def command(name):
    # AGI is a two-stream protocol: commands go to Asterisk on stdout, while
    # command results come back on stdin. Reading stdout here made every
    # inbound SMS fail after the executable-permission issue was fixed.
    output = sys.stdout.buffer
    # Evaluate real fields, preserve CR/LF, and avoid the old BASE64_ENCODE
    # allocation rounding that truncates certain UTF-8 byte lengths. The
    # paired module permits only these fixed SMS fields and bounds all reads.
    output.write(('GET FULL VARIABLE ${RP_SMS_FIELD_B64(%s)}\n' % name).encode('ascii'))
    output.flush()
    try:
        line = sys.stdin.buffer.readline(90000).decode('ascii').rstrip('\r\n')
        prefix = '200 result=1 ('
        if line.startswith(prefix) and line.endswith(')'):
            raw = base64.b64decode(line[len(prefix):-1], validate=True)
            try: return raw.decode('utf-8')
            except UnicodeDecodeError: raise FieldReadError(name,'invalid-utf8',len(raw)) from None
    except FieldReadError:
        raise
    except (ValueError, UnicodeError, binascii.Error):
        raise FieldReadError(name,'invalid-encoding') from None
    raise FieldReadError(name,'invalid-reply')


def timestamp(value):
    if value:
        try:
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            if parsed.tzinfo is not None:
                return int(parsed.timestamp() * 1000)
        except (TypeError, ValueError, OverflowError):
            pass
    return int(time.time() * 1000)


def integer(value, default=None):
    try:
        result = int(value)
        return result
    except (TypeError, ValueError):
        return default


def main():
    read_agi_headers(sys.stdin.buffer)
    syslog.openlog('rp-sms', syslog.LOG_PID, syslog.LOG_DAEMON)
    gateway = sys.argv[1] if len(sys.argv) == 2 and sys.argv[1] in ('gsmgateway', 'xiaomi-gateway') else None
    if gateway is None: return 1
    def audit(outcome, **metadata):
        # Operational metadata only: never log sender, body or credentials.
        syslog.syslog(syslog.LOG_INFO, 'rp-sms '+json.dumps(dict(gateway=gateway,outcome=outcome,**metadata),separators=(',', ':')))
    # Asterisk exposes message fields through the MESSAGE() and MESSAGE_DATA()
    # functions.  The custom headers are the stable gateway contract.
    try:
        # Delivery reports are not received SMS and must not create threads.
        event = command('MESSAGE_DATA(X-SMS-Event)')
        if event in ('sent', 'delivered', 'failed', 'submitted'):
            status = command('MESSAGE_DATA(X-SMS-Status)')
            audit('report', event=event, status=status if status in ('sent','delivered','failed','sending','pending') else 'other')
            return 0
        body = command('MESSAGE(body)')
        sender = command('MESSAGE_DATA(X-SMS-From)')
        ident = command('MESSAGE_DATA(X-SMS-Id)')
        received = command('MESSAGE_DATA(X-SMS-Received)')
        parts = integer(command('MESSAGE_DATA(X-SMS-Parts)'), 1)
        sim = integer(command('MESSAGE_DATA(X-SMS-Sim-Slot)'))
        identity = uuid.UUID(ident)
        if str(identity) != ident or identity.version != 4 or not sender or not body:
            audit('invalid-fields', bodyBytes=len(body.encode('utf-8')), senderPresent=bool(sender))
            return 1
    except FieldReadError as error:
        audit('field-read-failed', field=str(error), reason=error.reason, bytes=error.size)
        return 1
    except (ValueError, UnicodeError, binascii.Error):
        audit('invalid-identity')
        return 1
    if parts is None or not 1 <= parts <= 255:
        parts = 1
    # The Android gateway sends SubscriptionInfo.simSlotIndex (zero based).
    # The web inbox contract labels slots SIM 1 and SIM 2.
    sim = sim + 1 if sim in (0, 1) else None
    value = {'version': 1, 'gateway': gateway, 'id': ident,
             'sender': sender, 'text': body, 'receivedAtMs': timestamp(received),
             'parts': parts, 'simNumber': sim}
    try:
        with open(TOKEN_PATH, 'r', encoding='ascii') as stream:
            token = stream.read().strip()
        raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        request = urllib.request.Request(INTAKE, data=raw, method='POST', headers={
            'Content-Type': 'application/json', 'Content-Length': str(len(raw)),
            'X-Asterisk-Token': token})
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.status not in (200, 201):
                return 1
            receipt = json.loads(response.read(4097))
            if receipt != {'version':1,'gateway':gateway,'id':ident,'stored':True}:
                raise ValueError('SMS receipt mismatch')
        audit('stored', bodyBytes=len(body.encode('utf-8')), sim=sim)
        # SMS remains available in the web history.  Push notifications are
        # intentionally limited to incoming calls, so this bridge never emits
        # an SMS notification event.
    except (OSError, ValueError, urllib.error.URLError, TimeoutError):
        audit('storage-unconfirmed')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
