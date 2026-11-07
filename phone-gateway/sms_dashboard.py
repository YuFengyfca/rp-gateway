#!/usr/bin/env python3
"""Private SMS console for SMS Gateway 1.77.1, using its USB-forwarded local API.

Python 3.9+. Encrypted inbox needs cryptography. Binds to loopback; remote use needs a protected
reverse proxy. HTTP requires explicit opt-in. Never sends on startup, logs
message bodies or retries sends.
"""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import getpass
import hashlib
import hmac
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_STATE = Path(__file__).resolve().parents[2] / 'work/phone-gateway/dashboard-state'
DEFAULT_ADB = Path(__file__).resolve().parents[2] / 'work/remote-sim-tools/platform-tools/adb'
MAX_RESPONSE = 1024 * 1024
STATES = {'Pending', 'Cancelling', 'Cancelled', 'Processed', 'Sent', 'Delivered', 'Failed'}


class ConsoleError(Exception):
    def __init__(self, message, status=502, not_submitted=False):
        super().__init__(message)
        self.status = status
        self.not_submitted = not_submitted



HISTORY_PAGE_SIZE = 20


def history_time(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ConsoleError('Invalid history time.', 400)
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.year < 1970: raise ValueError()
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError:
        raise ConsoleError('Invalid history time.', 400) from None


def history_cursor(value=None):
    if value is None:
        return {'inbox': 0, 'sent': 0, 'before': datetime.now(timezone.utc).isoformat()}
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,512}', value):
        raise ConsoleError('Invalid history cursor.', 400)
    try:
        state = strict_json(base64.urlsafe_b64decode(value + '=' * (-len(value) % 4)))
        if not isinstance(state, dict) or set(state) != {'inbox', 'sent', 'before'}: raise ValueError()
        for key in ('inbox', 'sent'):
            if state[key] is not None and (type(state[key]) is not int or not 0 <= state[key] <= 1000000): raise ValueError()
        state['before'] = history_time(state['before'])
        return state
    except (ValueError, UnicodeError, ConsoleError):
        raise ConsoleError('Invalid history cursor.', 400) from None


def history_endpoint(path, device_id=None):
    # Internal route grammar, never a caller-supplied host or upstream query.
    match = re.fullmatch(r'/history/(inbox|sent)\?offset=([0-9]{1,7})&before=([^&]{1,100})', path)
    if not match: raise ConsoleError('History endpoint not permitted.', 400)
    kind, offset, before = match.groups()
    if not 0 <= int(offset) <= 1000000: raise ConsoleError('Invalid history offset.', 400)
    query = {'limit': HISTORY_PAGE_SIZE, 'offset': int(offset), 'to': history_time(urllib.parse.unquote(before))}
    if kind == 'inbox': query['type'] = 'SMS'
    else: query.update(includeContent='true', sort='-created_at')
    if device_id is not None: query['deviceId'] = device_id
    return ('/inbox' if kind == 'inbox' else '/messages') + '?' + urllib.parse.urlencode(query)


def history_peer(value):
    compact = re.sub(r'[\s()-]', '', value)
    if re.fullmatch(r'1[3-9][0-9]{9}', compact): return '+86' + compact
    if re.fullmatch(r'\+?[0-9]{3,15}', compact): return compact
    return value


class InboxCipher:
    """Decode the installed Android 1.77.1 inbox format; no plaintext journal.

    The upstream CBC format has no authentication tag. This adapter is for
    interoperability, and does not make an HTTP browser connection confidential.
    """
    def __init__(self, passphrase):
        if not isinstance(passphrase, str) or not 16 <= len(passphrase) <= 200:
            raise ConsoleError('Missing or invalid inbox encryption passphrase.', 400)
        self.passphrase = passphrase.encode('utf-8')

    def decrypt(self, value):
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives import padding
            if not isinstance(value, str) or len(value) > 16384: raise ValueError()
            parts = value.split('$')
            if len(parts) != 6 or parts[:3] != ['', 'aes-256-cbc/pbkdf2-sha1/v2', 'i=300000']:
                raise ValueError()
            iv, salt, ciphertext = (base64.b64decode(x, validate=True) for x in parts[3:])
            if len(iv) != 16 or len(salt) != 16 or not ciphertext or len(ciphertext) % 16:
                raise ValueError()
            key = hashlib.pbkdf2_hmac('sha1', self.passphrase, salt, 300000, 32)
            decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            padded = decryptor.update(ciphertext) + decryptor.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            return (unpadder.update(padded) + unpadder.finalize()).decode('utf-8')
        except ImportError:
            raise ConsoleError('Encrypted inbox requires the cryptography dependency.') from None
        except (ValueError, TypeError, UnicodeError):
            raise ConsoleError('Unable to decrypt inbox; check the shared device passphrase and supported format.') from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ConsoleError('Phone API redirect refused.')


class USBForward:
    """Maintain only one explicitly selected device's loopback mapping.

    Runs before HTTP; never retries a request after HTTP has begun. Never replaces
    another forwarding rule, restarts ADB, or changes phone permissions.
    """
    def __init__(self, adb, serial, local_port=18084, runner=None):
        if not isinstance(serial, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', serial):
            raise ConsoleError('Invalid USB device selection.', 400, True)
        if type(local_port) is not int or not 1024 <= local_port <= 65535:
            raise ConsoleError('Invalid USB forwarding port.', 400, True)
        self.adb, self.serial = str(adb), serial
        self.source, self.destination = 'tcp:%d' % local_port, 'tcp:8080'
        self.runner = runner or subprocess.run

    def run(self, args):
        try:
            return self.runner([self.adb, '-P', '5038'] + args,
                               capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            raise ConsoleError('USB connection check failed; no phone request attempted.', 503, True) from None

    def mapping(self):
        result = self.run(['forward', '--list'])
        if result.returncode != 0:
            raise ConsoleError('USB forwarding check failed; no phone request attempted.', 503, True)
        rows = [line.split() for line in result.stdout.splitlines()]
        matching = [row for row in rows if len(row) == 3 and row[1] == self.source]
        expected = [self.serial, self.source, self.destination]
        if any(row != expected for row in matching):
            raise ConsoleError('USB port is assigned to another mapping; no phone request attempted.', 409, True)
        return expected in matching

    def ensure(self):
        if self.mapping(): return
        self.run(['-s', self.serial, 'forward', '--no-rebind', self.source, self.destination])
        # Also handles two console workers concurrently restoring the same rule:
        # the second bind may fail, but the final mapping must match exactly.
        if not self.mapping():
            raise ConsoleError('USB forwarding unavailable; no phone request attempted.', 503, True)


def request_id(value):
    try:
        result = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ConsoleError('Invalid request ID.', 400) from None
    if value != result:
        raise ConsoleError('Use a canonical UUID.', 400)
    return result


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result: raise ValueError('Duplicate JSON key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs)


def send_payload(value):
    if not isinstance(value, dict) or set(value) != {'id', 'phone', 'text', 'sim'}:
        raise ConsoleError('Expected id, phone, text and sim.', 400)
    ident = request_id(value['id'])
    phone, text, sim = value['phone'], value['text'], value['sim']
    if not isinstance(phone, str) or (phone != '10010' and not re.fullmatch(r'\+[1-9][0-9]{6,14}', phone)):
        raise ConsoleError('Enter an international number or the permitted service number 10010.', 400)
    try:
        units = len(text.encode('utf-16-be')) // 2 if isinstance(text, str) else 0
    except UnicodeError:
        raise ConsoleError('Invalid text encoding.', 400) from None
    if not 1 <= units <= 70 or not text.strip() or '\x00' in text:
        raise ConsoleError('This test console permits at most 70 UTF-16 units per message.', 400)
    if type(sim) is not int or sim not in (1, 2):
        raise ConsoleError('Select SIM slot 1 or 2.', 400)
    return {'id': ident, 'phoneNumbers': [phone], 'textMessage': {'text': text},
            'simNumber': sim, 'withDeliveryReport': True}


def status_summary(data, ident):
    if not isinstance(data, dict) or data.get('id') != ident or data.get('state') not in STATES:
        raise ConsoleError('Unexpected phone status; query the original request ID.')
    recipients = data.get('recipients', [])
    if not isinstance(recipients, list) or len(recipients) != 1:
        raise ConsoleError('Unexpected recipient count; inspect the original request ID.')
    state = recipients[0].get('state') if isinstance(recipients[0], dict) else None
    if state not in STATES:
        raise ConsoleError('Unexpected recipient status.')
    return {'id': ident, 'state': data['state'], 'recipient_state': state}


class PhoneAPI:
    mode = 'local'

    def __init__(self, username, password, port=18084, opener=None, forwarder=None):
        if not isinstance(username, str) or not username or ':' in username:
            raise ConsoleError('Invalid phone API username.', 400)
        if not isinstance(password, str) or not password:
            raise ConsoleError('Missing phone API password.', 400)
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ConsoleError('Invalid USB forwarding port.', 400)
        self.base = 'http://127.0.0.1:%d' % port
        self.auth = 'Basic ' + base64.b64encode((username + ':' + password).encode()).decode()
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.forwarder = forwarder

    def endpoint(self, method, path, payload):
        # No configurable host, arbitrary URL, proxy forwarding or redirect following.
        if method == 'GET' and path.startswith('/history/'):
            if self.forwarder is not None: self.forwarder.ensure()
            return history_endpoint(path), None
        if path not in ('/', '/health', '/message', '/inbox?type=SMS&limit=20') and not re.fullmatch(
                r'/message/[0-9a-f-]{36}', path):
            raise ConsoleError('Phone endpoint not permitted.', 400)
        if self.forwarder is not None: self.forwarder.ensure()
        return path, payload

    def call(self, method, path, payload=None):
        path, payload = self.endpoint(method, path, payload)
        body = None if payload is None else json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()
        req = urllib.request.Request(self.base + path, data=body, method=method,
                                     headers={'Authorization': self.auth, 'Content-Type': 'application/json'})
        try:
            with self.opener.open(req, timeout=12) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as e:
            raise ConsoleError('Phone API HTTP %d; response body withheld.' % e.code,
                               e.code if e.code in (400, 401, 403, 404, 409, 422) else 502) from None
        except (urllib.error.URLError, OSError, TimeoutError):
            raise ConsoleError('Phone API unreachable or timed out.') from None
        if len(raw) > MAX_RESPONSE:
            raise ConsoleError('Phone response exceeded the size limit.')
        try:
            return strict_json(raw)
        except (ValueError, UnicodeError):
            raise ConsoleError('Invalid phone JSON; response body withheld.') from None


class PrivateAPI(PhoneAPI):
    """Own-server adapter: fixed loopback upstream, explicitly pinned device.

    The authenticated server queues messages; it is not proof that a phone is
    online. Uses the same durable no-retry journal as the USB adapter.
    """
    mode = 'private'

    def __init__(self, username, password, device_id, opener=None):
        if not isinstance(device_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{21}', device_id):
            raise ConsoleError('Private-server device ID must be a 21-character ID.', 400)
        super().__init__(username, password, port=18790, opener=opener)
        self.device_id = device_id

    def endpoint(self, method, path, payload):
        prefix = '/api/3rdparty/v1'
        if method == 'GET' and path.startswith('/history/'):
            return prefix + history_endpoint(path, self.device_id), None
        if method == 'GET' and path == '/health': return '/health', None
        if method == 'GET' and path == '/': return prefix + '/devices', None
        if method == 'POST' and path == '/message' and isinstance(payload, dict):
            # Always override caller-supplied selection; never let the server pick
            # a random registered device when more than one SIM host exists.
            endpoint = prefix + '/messages'
            # The upstream's mobile-number validator rejects service shortcodes.
            # Bypass only for the explicitly permitted operator number.
            if payload.get('phoneNumbers') == ['10010']:
                endpoint += '?skipPhoneValidation=true'
            return endpoint, dict(payload, deviceId=self.device_id)
        if method == 'GET' and re.fullmatch(r'/message/[0-9a-f-]{36}', path):
            request_id(path.rsplit('/', 1)[1])
            return prefix + '/messages/' + path.rsplit('/', 1)[1], None
        if method == 'GET' and path == '/inbox?type=SMS&limit=20':
            query = urllib.parse.urlencode({'type': 'SMS', 'limit': 20, 'deviceId': self.device_id})
            return prefix + '/inbox?' + query, None
        raise ConsoleError('Private-server endpoint not permitted.', 400)


class AsteriskSmsClient:
    """Send an original-device SMS through the local Asterisk AMI.

    The PBX owns the authenticated PJSIP contact.  This client only talks to
    AMI on loopback and uses the dedicated ``rp-sms-out`` dialplan context;
    it never exposes AMI or a caller-controlled destination on the network.
    """
    def __init__(self, username, password, host='127.0.0.1', port=5038, timeout=18):
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', username or ''):
            raise ConsoleError('Invalid local Asterisk SMS identity.', 400)
        if not isinstance(password, str) or not password: raise ConsoleError('Missing local Asterisk SMS secret.', 400)
        self.username, self.password, self.host, self.port, self.timeout = username, password, host, port, timeout
        self._lock = threading.Lock()

    @staticmethod
    def _parse(frame):
        fields = {}
        for line in frame.decode('utf-8', 'replace').split('\r\n'):
            if not line or ':' not in line: continue
            key, value = line.split(':', 1)
            if key not in fields: fields[key] = value.lstrip()
        return fields

    @staticmethod
    def _read_frame(file):
        lines, total = [], 0
        while True:
            line = file.readline()
            if not line: raise ConsoleError('Asterisk AMI closed the local connection.')
            total += len(line)
            if total > 262144: raise ConsoleError('Asterisk AMI response exceeded the size limit.')
            if line in (b'\r\n', b'\n'): return b''.join(lines)
            lines.append(line)

    def _action(self, fields):
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.settimeout(self.timeout)
            file = sock.makefile('rwb', buffering=0)
            banner = file.readline()
            if not banner: raise ConsoleError('Asterisk AMI closed the local connection.')
            login_id = 'rp-login-' + uuid.uuid4().hex
            login = {'Action': 'Login', 'ActionID': login_id, 'Username': self.username,
                     'Secret': self.password, 'Events': 'off'}
            file.write((''.join('%s: %s\r\n' % item for item in login.items()) + '\r\n').encode())
            logged = self._parse(self._read_frame(file))
            if logged.get('Response') != 'Success': raise ConsoleError('Asterisk AMI login failed.', 503)
            action_id = fields.get('ActionID') or 'rp-' + uuid.uuid4().hex
            fields = dict(fields, ActionID=action_id)
            lines = []
            for key, value in fields.items():
                values = value if isinstance(value, (list, tuple)) else (value,)
                lines.extend('%s: %s\r\n' % (key, item) for item in values)
            file.write((''.join(lines) + '\r\n').encode())
            while True:
                result = self._parse(self._read_frame(file))
                if result.get('ActionID') != action_id:
                    continue
                # DBGet emits an initial EventList:start frame followed by
                # DBGetResponse/DBGetComplete events.  The response event is
                # the value-bearing result; returning the start frame makes
                # bounded SMS polling time out even when MessageSend worked.
                if result.get('Event') == 'DBGetResponse':
                    result['Response'] = 'Success'
                    if 'Val' in result:
                        result['Value'] = result['Val']
                    return result
                if result.get('Response') is not None and result.get('EventList') != 'start':
                    return result

    def _database_get(self, key):
        result = self._action({'Action': 'DBGet', 'Family': 'rp-sms-status', 'Key': key})
        return result.get('Value') if result.get('Response') == 'Success' else None

    def _database_del(self, key):
        try: self._action({'Action': 'DBDel', 'Family': 'rp-sms-status', 'Key': key})
        except ConsoleError: pass

    def send(self, gateway, ident, phone, text, sim):
        if gateway not in ('gsmgateway', 'xiaomi-gateway'):
            raise ConsoleError('Invalid original-device SMS gateway.', 400, True)
        if not isinstance(text, str) or '\x00' in text: raise ConsoleError('Invalid original-device SMS text.', 400, True)
        body = base64.b64encode(text.encode('utf-8')).decode('ascii')
        with self._lock:
            result = self._action({
                'Action': 'Originate',
                'Channel': 'Local/s@rp-sms-out/n',
                'Exten': 's', 'Context': 'rp-sms-out', 'Priority': '1',
                # The Local channel is intentionally short-lived.  Async
                # Originate acknowledges creation; the dialplan writes the
                # MessageSend result to AstDB for the bounded poll below.
                'Timeout': '10000', 'Async': 'true',
                'Variable': ['SMS_GATEWAY=' + gateway, 'SMS_ID=' + ident, 'SMS_PHONE=' + phone,
                             'SMS_SIM=' + str(sim), 'SMS_BODY_B64=' + body],
            })
            if result.get('Response') != 'Success':
                raise ConsoleError('Asterisk rejected the original-device SMS.', 503, True)
            status = None
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                status = self._database_get(ident)
                if status: break
                time.sleep(0.08)
            self._database_del(ident)
            if status != 'SUCCESS':
                raise ConsoleError('Original-device SMS was not accepted by its registered PJSIP contact.', 503, True)
        return {'id': ident, 'state': 'Sent', 'recipient_state': 'Sent',
                'phase': 'accepted', 'automatic_retry': False,
                'device': 'original' if gateway == 'gsmgateway' else 'xiaomi'}


def connection_summary(api):
    data = api.call('GET', '/health')
    if not isinstance(data, dict) or data.get('status') not in ('pass', 'warn', 'fail'):
        raise ConsoleError('Unexpected phone health response.')
    authenticated = api.call('GET', '/')
    if getattr(api, 'mode', 'local') == 'private':
        if not isinstance(authenticated, list) or not any(
                isinstance(device, dict) and device.get('id') == api.device_id for device in authenticated):
            raise ConsoleError('Selected device is not registered to this private-server account.')
        return {'gateway_mode': 'private', 'platform_api': 'reachable', 'platform_health': data['status'],
                'platform_authentication': 'verified', 'selected_device_registration': 'verified',
                'phone_online': 'not_verified', 'calls': 'not_verified', 'sms_delivery': 'not_verified'}
    if not isinstance(authenticated, dict) or authenticated.get('status') != 'ok':
        raise ConsoleError('Unexpected authenticated phone response.')
    return {'phone_api': 'reachable', 'phone_health': data['status'], 'phone_authentication': 'verified',
            'calls': 'not_verified', 'sms_delivery': 'not_verified'}


class Gateway:
    def __init__(self, db_path, api, inbox_cipher=None, voice_password=None, native_voice_path=None,
                 sms_store=None, sip_sms_store=None, asterisk_sms=None):
        self.path, self.api = str(db_path), api
        self.inbox_cipher = inbox_cipher
        self.sms_store = sms_store
        self.sip_sms_store = sip_sms_store
        self.asterisk_sms = asterisk_sms
        if voice_password is not None and (not isinstance(voice_password, str) or
                not re.fullmatch(r'[A-Za-z0-9_-]{24,128}', voice_password)):
            raise ConsoleError('Invalid private voice configuration.', 400)
        self.voice_password = voice_password
        self.native_voice_path = native_voice_path
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, digest TEXT NOT NULL, '
                       'phase TEXT NOT NULL, result TEXT, created TEXT NOT NULL)')
        os.chmod(self.path, 0o600)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            with connection: yield connection
        finally: connection.close()

    def send(self, value):
        device = value.get('device', 'original') if isinstance(value, dict) else 'original'
        if device not in ('original', 'xiaomi'): raise ConsoleError('Invalid sending device.', 400, True)
        if isinstance(value, dict): value = {key: item for key, item in value.items() if key != 'device'}
        payload = send_payload(value)
        if device == 'xiaomi' and self.sms_store is None: raise ConsoleError('Selected handset unavailable.', 503, True)
        ident = payload['id']
        bound = payload if device == 'original' else dict(payload, device=device)
        digest = hashlib.sha256(json.dumps(bound, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        reservation = {'id': ident, 'phase': 'unknown', 'device': device, 'automatic_retry': False}
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT digest, phase, result FROM requests WHERE id=?', (ident,)).fetchone()
            if row:
                if not hmac.compare_digest(row[0], digest):
                    raise ConsoleError('Request ID is already bound to another message or device.', 409)
                return json.loads(row[2]) if row[2] else {'id': ident, 'phase': row[1], 'automatic_retry': False}
            db.execute('INSERT INTO requests VALUES (?, ?, ?, ?, ?)',
                       (ident, digest, 'submitting', json.dumps(reservation) if device == 'xiaomi' else None,
                        datetime.now(timezone.utc).isoformat()))
        # One shared durable reservation binds a UUID to a device before any
        # external submission. Unknown outcomes never trigger another send.
        try:
            if device == 'xiaomi':
                from gateway_sms import IntakeError
                try:
                    result = self.sms_store.enqueue(ident, payload['phoneNumbers'][0], payload['textMessage']['text'], payload['simNumber'])
                except IntakeError as error: raise ConsoleError(str(error), error.status, True) from None
            elif self.asterisk_sms is not None and self.sip_sms_store is not None:
                sms_gateway = 'gsmgateway' if device == 'original' else 'xiaomi-gateway'
                result = self.asterisk_sms.send(sms_gateway, ident, payload['phoneNumbers'][0],
                                                payload['textMessage']['text'], payload['simNumber'])
                if self.sip_sms_store is not None:
                    self.sip_sms_store.record_outgoing(sms_gateway, ident,
                                                       payload['phoneNumbers'][0],
                                                       payload['textMessage']['text'],
                                                       payload['simNumber'], state='Sent')
            else:
                summary = status_summary(self.api.call('POST', '/message', payload), ident)
                result = dict(summary, phase='accepted', automatic_retry=False)
        except ConsoleError as e:
            phase = 'rejected' if e.not_submitted or e.status in (400, 401, 403, 422) else 'unknown'
            result = {'id': ident, 'phase': phase, 'automatic_retry': False,
                      'message': str(e) if phase == 'rejected' else 'Query this request ID before deciding to send another message.'}
            if device in ('xiaomi', 'original'): result['device'] = device
        except Exception:
            result = dict(reservation)
        self.save(result)
        return result

    def ingest_sip(self, value):
        if self.sip_sms_store is None:
            from gateway_sms import IntakeError
            raise IntakeError(404, 'Original-device SMS transport is unavailable.')
        from gateway_sms import IntakeError
        gateway = value.get('gateway') if isinstance(value, dict) else None
        if gateway not in ('gsmgateway', 'xiaomi-gateway'):
            raise IntakeError(400, 'Invalid SIP SMS gateway.')
        return self.sip_sms_store.accept_sip(gateway, value)

    def save(self, result):
        with self.db() as db:
            db.execute('UPDATE requests SET phase=?, result=? WHERE id=?',
                       (result['phase'], json.dumps(result), result['id']))

    def status(self, ident):
        ident = request_id(ident)
        with self.db() as db:
            row = db.execute('SELECT phase, result FROM requests WHERE id=?', (ident,)).fetchone()
        if not row:
            raise ConsoleError('Request ID is not in this console.', 404, not_submitted=True)
        stored = json.loads(row[1]) if row[1] else None
        if stored and stored.get('device') == 'xiaomi':
            if self.sms_store is not None:
                actual = self.sms_store.outgoing_status(ident)
                if actual is not None: return actual
            return stored
        if self.asterisk_sms is not None and stored and stored.get('device') in ('original', 'xiaomi'):
            # The PBX is the source of truth for original-device SMS.  Do not
            # fall back to the retired USB-forwarded API on this server.
            return stored
        if row[0] == 'rejected' and stored: return stored
        summary = status_summary(self.api.call('GET', '/message/' + ident), ident)
        result = dict(summary, phase='observed', automatic_retry=False)
        self.save(result)
        return result

    def inbox(self):
        if self.sms_store is not None or self.sip_sms_store is not None:
            rows = []
            for store in (self.sms_store, self.sip_sms_store):
                if store is None: continue
                try:
                    data = store.history()
                except Exception:
                    continue
                for item in data.get('items', []):
                    if item.get('direction') != 'incoming': continue
                    rows.append({'sender': item.get('sender'),
                                 'contentPreview': item.get('contentPreview', ''),
                                 'createdAt': item.get('createdAt'),
                                 'simNumber': item.get('simNumber')})
            rows.sort(key=lambda row: (row.get('createdAt') or '', row.get('sender') or ''), reverse=True)
            return rows[:20]
        data = self.api.call('GET', '/inbox?type=SMS&limit=20')
        if not isinstance(data, list) or len(data) > 20 or any(not isinstance(x, dict) for x in data):
            raise ConsoleError('Unexpected inbox response.')
        fields = ('sender', 'contentPreview', 'createdAt', 'simNumber')
        rows = []
        for item in data:
            row = {k: item[k] for k in fields if k in item and isinstance(item[k], (str, int))}
            if item.get('isEncrypted') is True:
                if self.inbox_cipher is None: raise ConsoleError('Encrypted inbox needs the device passphrase configured locally.')
                for key in ('sender', 'contentPreview'):
                    if key in row: row[key] = self.inbox_cipher.decrypt(row[key])
            rows.append(row)
        return rows

    def history(self, cursor=None):
        if self.sms_store is None and self.sip_sms_store is None: return self._original_history(cursor)
        if cursor is None:
            positions = {'original': None, 'xiaomi': None}
        else:
            try:
                if not isinstance(cursor, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,2048}', cursor): raise ValueError()
                positions = strict_json(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
                if not isinstance(positions, dict) or set(positions) != {'v', 'original', 'xiaomi'} or type(positions['v']) is not int or positions.pop('v') != 2: raise ValueError()
                original = positions['original']
                if self.sip_sms_store is not None:
                    if original is not None and (not isinstance(original, dict) or
                            set(original) != {'snapshot', 'after'} or original['after'] is None): raise ValueError()
                    if original is not None:
                        from gateway_sms import IntakeError
                        try: self.sip_sms_store.validate_position(**original)
                        except IntakeError: raise ValueError() from None
                elif original is not None:
                    history_cursor(original)
                xiaomi = positions['xiaomi']
                if xiaomi is not None and (not isinstance(xiaomi, dict) or set(xiaomi) != {'snapshot', 'after'} or xiaomi['after'] is None): raise ValueError()
                if xiaomi is not None:
                    from gateway_sms import IntakeError
                    try: self.sms_store.validate_position(**xiaomi)
                    except IntakeError: raise ValueError() from None
            except (ValueError, TypeError, UnicodeError, ConsoleError):
                raise ConsoleError('Invalid combined history cursor.', 400) from None
        items, following = [], {'v': 2, 'original': None, 'xiaomi': None}
        if cursor is None or positions['original'] is not None:
            if self.sip_sms_store is not None:
                from gateway_sms import IntakeError
                try: original = self.sip_sms_store.history(**(positions['original'] or {}))
                except IntakeError as error: raise ConsoleError('Invalid original SMS history cursor.', error.status) from None
                items.extend(original['items'])
                if original['after'] is not None:
                    following['original'] = {'snapshot': original['snapshot'], 'after': original['after']}
            else:
                original = self._original_history(positions['original'])
                items.extend(dict(row, device='original') for row in original['items'])
                following['original'] = original['nextCursor']
        if self.sms_store is not None and (cursor is None or positions['xiaomi'] is not None):
            from gateway_sms import IntakeError
            try: xiaomi = self.sms_store.history(**(positions['xiaomi'] or {}))
            except IntakeError as error: raise ConsoleError('Invalid combined history cursor.', error.status) from None
            items.extend(xiaomi['items'])
            if xiaomi['after'] is not None: following['xiaomi'] = {key: xiaomi[key] for key in ('snapshot', 'after')}
        items.sort(key=lambda row: (row['createdAt'], row['id']), reverse=True)
        next_cursor = None
        if following['original'] is not None or following['xiaomi'] is not None:
            next_cursor = base64.urlsafe_b64encode(json.dumps(following, separators=(',', ':')).encode()).decode().rstrip('=')
        return {'items': items, 'nextCursor': next_cursor}

    def _original_history(self, cursor=None):
        state = history_cursor(cursor)
        items, next_state = [], dict(state)
        for kind in ('inbox', 'sent'):
            offset = state[kind]
            if offset is None: continue
            path = '/history/' + kind + '?offset=' + str(offset) + '&before=' + urllib.parse.quote(state['before'], safe='')
            rows = self.api.call('GET', path)
            if not isinstance(rows, list) or len(rows) > HISTORY_PAGE_SIZE or any(not isinstance(row, dict) for row in rows):
                raise ConsoleError('Unexpected message history response.')
            next_state[kind] = offset + len(rows) if len(rows) == HISTORY_PAGE_SIZE else None
            for row in rows:
                if kind == 'sent' and getattr(self.api, 'device_id', None) is not None and row.get('deviceId') != self.api.device_id:
                    raise ConsoleError('Message history device mismatch.')
                ident = row.get('id')
                if not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', ident):
                    raise ConsoleError('Invalid message history identity.')
                try: created = history_time(row.get('createdAt'))
                except ConsoleError: raise ConsoleError('Message history metadata unavailable.', 503) from None
                sim = row.get('simNumber')
                if type(sim) is not int or sim not in (1, 2): sim = None
                encrypted = row.get('isEncrypted') is True
                hashed = row.get('isHashed') is True
                def content(value):
                    if not isinstance(value, str) or len(value) > 16384:
                        raise ConsoleError('Invalid message history text.')
                    if encrypted:
                        if self.inbox_cipher is None: raise ConsoleError('Message history encryption unavailable.')
                        return self.inbox_cipher.decrypt(value)
                    return value
                if kind == 'inbox':
                    peers = [(content(row.get('sender')), None)]
                    text = content(row.get('contentPreview'))
                    available = True
                else:
                    recipients = row.get('recipients')
                    if not isinstance(recipients, list) or not 1 <= len(recipients) <= 100:
                        raise ConsoleError('Invalid message history recipients.')
                    peers = []
                    for recipient in recipients:
                        if not isinstance(recipient, dict): raise ConsoleError('Invalid message history recipient.')
                        peer = '未知号码' if hashed else content(recipient.get('phoneNumber'))
                        status = recipient.get('state', row.get('state'))
                        if status not in STATES: status = 'unknown'
                        peers.append((peer, status))
                    text_data = row.get('textMessage')
                    available = not hashed and isinstance(text_data, dict) and isinstance(text_data.get('text'), str)
                    text = content(text_data['text']) if available else ''
                for peer, status in peers:
                    if not peer or len(peer) > 512: raise ConsoleError('Invalid message history address.')
                    identity = json.dumps([kind, ident, created, peer, sim], ensure_ascii=False)
                    thread = [history_peer(peer), sim]
                    if peer == '未知号码': thread.append(ident)
                    item = {'id': hashlib.sha256(identity.encode()).hexdigest(),
                            'threadKey': hashlib.sha256(json.dumps(thread, ensure_ascii=False).encode()).hexdigest(),
                            'direction': 'incoming' if kind == 'inbox' else 'outgoing',
                            'sender': peer, 'simNumber': sim, 'createdAt': created,
                            'contentPreview': text, 'contentAvailable': available}
                    if status is not None: item['state'] = status
                    items.append(item)
        items.sort(key=lambda row: (row['createdAt'], row['id']), reverse=True)
        next_cursor = None
        if next_state['inbox'] is not None or next_state['sent'] is not None:
            next_cursor = base64.urlsafe_b64encode(json.dumps(next_state, separators=(',', ':')).encode()).decode().rstrip('=')
        return {'items': items, 'nextCursor': next_cursor}

    def health(self):
        if self.sms_store is not None or self.sip_sms_store is not None:
            voice = self.voice_status()
            return {'gateway_mode': 'multi-device-pbx',
                    'phone_health': 'pass' if voice.get('registered') else 'not_verified',
                    'phone_authentication': 'server_pbx',
                    'calls': 'verified' if voice.get('registered') else 'not_verified',
                    'sms_delivery': 'verified' if voice.get('registered') else 'not_verified',
                    'devices': {'TYYH': voice.get('registered') if voice.get('available') else None}}
        return connection_summary(self.api)

    def recent(self):
        with self.db() as db:
            rows = db.execute('SELECT id, phase, created FROM requests ORDER BY rowid DESC LIMIT 20').fetchall()
        return [{'id': row[0], 'phase': row[1], 'created': row[2]} for row in rows]

    def voice_session(self):
        """Owner-only bootstrap; the handler additionally requires trusted HTTPS."""
        if self.voice_password is None:
            raise ConsoleError('Voice connection is not configured.', 503)
        return {'username': 'remote', 'password': self.voice_password,
                'sip_domain': 'works.caufo.me'}

    def native_voice_session(self):
        """Read the independent identity at request time, including after rotation."""
        try:
            if self.native_voice_path is None:
                raise ValueError('not configured')
            fd = os.open(self.native_voice_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or \
                        stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 4096:
                    raise ValueError('private file required')
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError('oversize')
            value = strict_json(raw)
            if not isinstance(value, dict) or set(value) != {
                    'version', 'username', 'password', 'sip_domain', 'wss_path'} or \
                    type(value['version']) is not int or value['version'] != 1 or \
                    value['username'] != 'remote-native' or value['sip_domain'] != 'works.caufo.me' or \
                    value['wss_path'] != '/rp/call/ws' or not isinstance(value['password'], str) or \
                    not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', value['password']):
                raise ValueError('invalid identity')
            return dict(value, wss_host='caufo.me', media_encryption='dtls', ice=True, rtcp_mux=True)
        except (OSError, ValueError, TypeError):
            raise ConsoleError('Native voice connection is not configured.', 503) from None

    def voice_status(self):
        """Read only the local Asterisk registration gate; never originates calls."""
        try:
            cli = '/usr/sbin/asterisk'
            selected = subprocess.run([cli, '-rx', 'database get original-sim gateway'],
                                      capture_output=True, text=True, timeout=3, check=False).stdout.strip()
            if selected == 'Database entry not found.':
                gateway = 'gsmgateway'
            else:
                choice = re.fullmatch(r'Value:\s*(gsmgateway|xiaomi-gateway)', selected)
                if not choice:
                    return {'available': False, 'registered': False, 'live_gate': False}
                gateway = choice[1]
            endpoint = subprocess.run([cli, '-rx', 'pjsip show endpoint ' + gateway],
                                      capture_output=True, text=True, timeout=3,
                                      check=False).stdout
            contact = subprocess.run([cli, '-rx', 'pjsip show contacts'],
                                     capture_output=True, text=True, timeout=3,
                                     check=False).stdout
            live = subprocess.run([cli, '-rx', 'database get original-sim live'],
                                  capture_output=True, text=True, timeout=3,
                                  check=False).stdout
            registered = bool(re.search(r'Endpoint:\s+' + re.escape(gateway) + r'\s+\w+', endpoint) and
                              re.search(r'^\s*Contact:\s+' + re.escape(gateway) + r'/.*\s+(Avail|Reachable)\b', contact, re.M))
            live_gate = bool(re.search(r'Value:\s*1\b', live))
            window = None
            if live_gate:
                attempt = subprocess.run([cli, '-rx', 'database get original-sim test-attempt'],
                                         capture_output=True, text=True, timeout=3, check=False).stdout
                until = subprocess.run([cli, '-rx', 'database get original-sim test-until-ms'],
                                       capture_output=True, text=True, timeout=3, check=False).stdout
                ident = re.fullmatch(r'Value:\s*([a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12})\s*', attempt.strip())
                expires = re.fullmatch(r'Value:\s*(\d{13})\s*', until.strip())
                if ident and expires and str(uuid.UUID(ident[1])) == ident[1]:
                    remaining = int(expires[1]) - int(time.time() * 1000)
                    if 0 < remaining <= 180000:
                        window = {'attempt': ident[1], 'remaining_ms': remaining}
            return {'available': True, 'registered': registered,
                    'live_gate': live_gate, 'test_window': window}
        except (OSError, subprocess.TimeoutExpired):
            return {'available': False, 'registered': False, 'live_gate': False}


PAGE = r'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>短信</title><meta name="apple-mobile-web-app-title" content="短信">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="theme-color" content="#f7f7f8">
<style>
:root{color-scheme:light;--ink:#17181b;--muted:#6b7078;--line:#e2e3e7;--surface:#fff;--soft:#f3f4f6;--accent:#176b57;--danger:#b42318}
*{box-sizing:border-box}body{font:16px/1.5 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;max-width:680px;margin:0 auto;padding:18px 16px calc(92px + env(safe-area-inset-bottom));color:var(--ink);background:#f7f7f8}
header{display:flex;align-items:center;justify-content:space-between;margin:4px 0 22px}h1{font-size:30px;letter-spacing:-.03em;margin:0}h2{font-size:20px;letter-spacing:-.02em;margin:0}p{margin:8px 0}.muted{color:var(--muted)}.section-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
.panel[hidden]{display:none}.panel{min-height:55vh}.quiet,.icon{width:auto;border:0;background:transparent;color:var(--muted);padding:8px;margin:0}.icon{font-size:20px;line-height:1;color:var(--muted);width:36px;height:36px;border-radius:50%}.icon.good{color:var(--accent);background:#e4f2eb}.icon.bad{color:var(--danger);background:#fdecea}
input,textarea,select,button{font:inherit}input,textarea,select{display:block;width:100%;margin-top:7px;border:1px solid var(--line);border-radius:12px;padding:12px;background:var(--surface);color:var(--ink)}textarea{resize:vertical;min-height:108px}label{display:block;margin:16px 0;font-weight:600}label small{font-weight:400}.primary{width:100%;margin-top:12px;border:0;border-radius:12px;padding:13px;background:var(--accent);color:#fff;font-weight:650}.primary a,a.primary{display:block;text-decoration:none;text-align:center}.secondary{width:auto;border:1px solid var(--line);border-radius:10px;padding:9px 12px;background:var(--surface);color:var(--ink)}button{cursor:pointer}button:disabled{opacity:.5;cursor:default}button:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible{outline:3px solid #8bd0bc;outline-offset:2px}
.message{background:var(--surface);border:1px solid var(--line);border-radius:15px;padding:15px;margin:11px 0;overflow-wrap:anywhere}.message-head{display:flex;justify-content:space-between;gap:12px}.sender{font-weight:650}.message time{font-size:12px;color:var(--muted);white-space:nowrap}.message p{white-space:pre-wrap;margin:10px 0 2px}.message button{width:auto;border:1px solid var(--line);border-radius:9px;background:var(--surface);padding:6px 11px;margin-top:9px;color:var(--ink)}
.empty{display:grid;place-items:center;min-height:42vh;color:var(--muted);text-align:center}.empty strong{display:block;color:var(--ink);font-size:18px;margin-bottom:4px}.form-card{background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:16px;margin-top:8px}.form-meta{display:flex;justify-content:space-between;gap:12px;color:var(--muted);font-size:13px}.state{margin:14px 0;color:var(--muted);min-height:24px}.state.error{color:var(--danger)}.state.ok{color:var(--accent)}.state-actions{display:flex;gap:8px}.state-actions button{flex:1}.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
nav{position:fixed;z-index:2;bottom:0;left:0;right:0;max-width:680px;margin:auto;background:color-mix(in srgb,var(--surface) 94%,transparent);backdrop-filter:blur(12px);border-top:1px solid var(--line);display:flex;padding:8px 12px calc(8px + env(safe-area-inset-bottom));gap:7px}nav button{flex:1;border:0;border-radius:10px;background:transparent;color:var(--muted);padding:10px 6px}nav button[aria-selected=true]{background:#e4f2eb;color:var(--accent);font-weight:650}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--ink:#f2f3f5;--muted:#a5a9b2;--line:#35383e;--surface:#1d1f23;--soft:#292c32;--accent:#8dd6bf;--danger:#ff9b8f}body{background:#121315}.icon.good,nav button[aria-selected=true]{background:#21483d}.message, .form-card,input,textarea,select,.secondary{background:var(--surface)}}
</style>
<header><h1>短信</h1><button id="health" class="icon" aria-label="检查连接" title="检查连接">●</button></header>
<main>
<section id="messagesPanel" class="panel">
<div class="section-head"><h2>收件箱</h2><button id="inbox" class="quiet">刷新</button></div>
<p id="inboxStatus" class="muted" role="status" aria-live="polite"></p><div id="inboxResult"></div>
</section>
<section id="composePanel" class="panel" hidden>
<h2>写短信</h2><form id="send" class="form-card">
<label>收件人<input id="phone" placeholder="手机号或 10010" required autocomplete="tel" inputmode="tel"></label>
<label>使用 SIM 卡<select id="sim"><option value="1">SIM 1</option><option value="2">SIM 2</option></select></label>
<label>短信内容<textarea id="text" rows="4" required maxlength="70" autocomplete="off"></textarea></label>
<div class="form-meta"><span id="charCount">0/70</span><span>按运营商资费计费</span></div>
<button id="sendButton" class="primary">发送</button>
</form>
<input id="requestId" type="hidden"><div id="sendResult" class="state" role="status" aria-live="polite"></div>
<div class="state-actions"><button id="checkStatus" class="secondary" hidden>查询状态</button><button id="newRequest" class="secondary" hidden>新短信</button></div>
</section>
<section id="callsPanel" class="panel" hidden><div class="empty"><div><strong>远程电话</strong><p id="voiceStatus" role="status" aria-live="polite">正在检查原卡连接…</p><a class="primary" href="https://caufo.me/rp/">打开电话</a></div></div></section>
</main>
<nav aria-label="主要功能" role="tablist"><button id="messagesTab" role="tab" aria-controls="messagesPanel" aria-selected="true">短信</button><button id="composeTab" role="tab" aria-controls="composePanel" aria-selected="false">写短信</button><button id="callsTab" role="tab" aria-controls="callsPanel" aria-selected="false">电话</button></nav>
<script nonce="__NONCE__">
const el=id=>document.getElementById(id),tabNames=['messages','compose','calls'];let inboxLoaded=true,creatingRequest=false,statusTimer=null;
const statusText={Pending:'正在发送',Cancelling:'正在取消',Cancelled:'已取消',Processed:'已处理',Sent:'已发送',Delivered:'已送达',Failed:'发送失败',accepted:'已提交',submitting:'正在发送',observed:'状态已更新',rejected:'发送失败',unknown:'状态待确认'};
function setState(text,kind=''){const node=el('sendResult');node.textContent=text;node.className='state'+(kind?' '+kind:'');}
function selectTab(name){for(const x of tabNames){el(x+'Panel').hidden=x!==name;el(x+'Tab').setAttribute('aria-selected',String(x===name));}if(name==='messages'&&!inboxLoaded){inboxLoaded=true;loadInbox();}if(name==='compose')el('phone').focus();if(name==='calls')loadVoice();}
for(const name of tabNames)el(name+'Tab').onclick=()=>selectTab(name);
async function api(path,data){const r=await fetch('api/'+path,{method:data?'POST':'GET',headers:data?{'Content-Type':'application/json','X-Phone-Gateway':'1'}:{},body:data?JSON.stringify(data):undefined});let j={};try{j=await r.json();}catch(_){ }if(!r.ok){const e=Error('操作失败');e.status=r.status;e.notSubmitted=j.not_submitted===true;throw e;}return j;}
function label(j){return statusText[j.recipient_state]||statusText[j.phase]||'状态待确认';}
function terminal(j){return ['Sent','Delivered','Failed','Cancelled'].includes(j.recipient_state)||j.phase==='rejected';}
async function checkHealth(){try{const j=await api('health');const ok=(j.gateway_mode==='private'?j.platform_health:j.phone_health)==='pass';el('health').className='icon '+(ok?'good':'bad');el('health').title=ok?'短信服务可用':'短信服务异常';el('health').setAttribute('aria-label',el('health').title);}catch(_){el('health').className='icon bad';el('health').title='连接异常';el('health').setAttribute('aria-label','连接异常');}}
el('health').onclick=checkHealth;
function displayTime(value){if(!value)return '';const date=new Date(value);return Number.isNaN(date.getTime())?String(value):date.toLocaleString([], {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});}
function replyTo(phone,sim){let value=String(phone||'');if(/^1[3-9][0-9]{9}$/.test(value))value='+86'+value;el('phone').value=value;if(Number(sim)===1||Number(sim)===2)el('sim').value=String(sim);selectTab('compose');}
async function loadInbox(){el('inbox').disabled=true;el('inboxStatus').textContent='正在读取';try{const rows=await api('inbox'),result=el('inboxResult');result.replaceChildren();for(const row of rows){const card=document.createElement('article');card.className='message';const head=document.createElement('div');head.className='message-head';const sender=document.createElement('span');sender.className='sender';sender.textContent=row.sender||'未知号码';const time=document.createElement('time');time.textContent=displayTime(row.createdAt);head.append(sender,time);const body=document.createElement('p');body.textContent=row.contentPreview||'';card.append(head,body);const phone=String(row.sender||'');if(phone==='10010'||/^1[3-9][0-9]{9}$/.test(phone)||/^\+[1-9][0-9]{7,14}$/.test(phone)){const button=document.createElement('button');button.textContent='回复';button.onclick=()=>replyTo(phone,row.simNumber);card.append(button);}result.append(card);}el('inboxStatus').textContent=rows.length?'':'暂无短信';}catch(e){el('inboxStatus').textContent='短信读取失败，点击刷新重试';}finally{el('inbox').disabled=false;}}
el('inbox').onclick=loadInbox;
async function loadVoice(){const node=el('voiceStatus');try{const j=await api('voice');if(!j.available){node.textContent='服务器电话状态暂不可用';return;}if(!j.registered){node.textContent='原卡未连接，暂时不能接听或呼出';return;}node.textContent=j.live_gate?'原卡已连接，电话测试开关已开启':'原卡已连接，等待开启电话测试';}catch(_){node.textContent='电话状态读取失败';}}
el('text').oninput=()=>{el('charCount').textContent=el('text').value.length+'/70';};
function normalizedPhone(value){const phone=value.trim().replace(/[\s()-]/g,'');return /^1[3-9][0-9]{9}$/.test(phone)?'+86'+phone:phone;}
function lockComposer(locked){el('sendButton').disabled=locked;for(const id of ['phone','sim','text'])el(id).disabled=locked;}
function unlockComposer(){clearTimeout(statusTimer);localStorage.removeItem('smsRequestId');el('requestId').value='';lockComposer(false);el('checkStatus').hidden=true;el('newRequest').hidden=true;creatingRequest=false;}
function offerRecovery(){el('checkStatus').hidden=false;el('newRequest').hidden=false;el('newRequest').textContent='新建短信（上一条未确认）';}
function applyStatus(j,clearBody=false){if(terminal(j)){unlockComposer();if(clearBody&&['Sent','Delivered'].includes(j.recipient_state)){el('text').value='';el('charCount').textContent='0/70';}setState(label(j),j.recipient_state==='Failed'||j.phase==='rejected'?'error':'ok');}else{setState(label(j));el('checkStatus').hidden=false;}}
async function queryStatus(attempts=0,clearBody=false){const id=el('requestId').value;if(!id)return;let unresolved=false;let pending=false;el('checkStatus').disabled=true;try{const j=await api('status/'+encodeURIComponent(id));if(el('requestId').value!==id)return;pending=!terminal(j);applyStatus(j,clearBody);}catch(e){if(e.notSubmitted){unlockComposer();setState('');}else{unresolved=true;setState('上一条短信状态暂未确认，请查询或新建短信','error');}}finally{el('checkStatus').disabled=false;}if(el('requestId').value===id&&attempts>0)statusTimer=setTimeout(()=>queryStatus(attempts-1,clearBody),2000);else if(el('requestId').value===id&&(unresolved||pending))offerRecovery();}
el('send').onsubmit=async event=>{event.preventDefault();if(creatingRequest)return;const phone=normalizedPhone(el('phone').value),text=el('text').value,sim=Number(el('sim').value);if(phone!=='10010'&&!/^\+[1-9][0-9]{6,14}$/.test(phone)){setState('请填写手机号或带国家区号的号码','error');el('phone').focus();return;}if(!text.trim()||text.length>70){setState('请填写 1–70 字的短信内容','error');el('text').focus();return;}const previous=el('requestId').value;if(previous){localStorage.setItem('smsPreviousRequestId',previous);localStorage.removeItem('smsRequestId');el('requestId').value='';clearTimeout(statusTimer);}creatingRequest=true;lockComposer(true);setState('正在发送');let id;try{id=(await api('new-id')).id;localStorage.setItem('smsRequestId',id);el('requestId').value=id;}catch(e){unlockComposer();setState('未能发送，请重试','error');return;}try{const j=await api('send',{id,phone,text,sim});applyStatus(j,true);if(!terminal(j))statusTimer=setTimeout(()=>queryStatus(14,true),2000);}catch(e){if(e.notSubmitted){unlockComposer();setState('未能发送，请检查号码和内容','error');}else{setState('状态暂未确认，可继续写新短信','error');el('checkStatus').hidden=false;el('newRequest').hidden=false;}}};
el('checkStatus').onclick=()=>{clearTimeout(statusTimer);return queryStatus(0,true);};
el('newRequest').onclick=()=>{unlockComposer();el('text').value='';el('charCount').textContent='0/70';setState('');el('phone').focus();};
async function restorePrior(){const prior=localStorage.getItem('smsRequestId');if(!prior)return;el('requestId').value=prior;lockComposer(false);setState('正在查询上一条短信状态');el('checkStatus').hidden=false;await queryStatus(0);}
checkHealth();loadInbox();restorePrior();
</script></html>'''



def phone_session_valid(cookie, owner_hash, session_db):
    """Share the HTTPS phone login without copying credentials or issuing tokens.

    The incoming service owns and revokes sessions. SMS only reads that store;
    owner rotation and expiry therefore apply to both panels immediately.
    """
    try:
        parsed = SimpleCookie(); parsed.load(cookie)
        token = parsed['__Host-original-card'].value
        if not re.fullmatch(r'[a-f0-9]{64}', token): return False
        with sqlite3.connect(Path(session_db).resolve().as_uri() + '?mode=ro', uri=True, timeout=1) as db:
            row = db.execute('SELECT owner_hash, expires FROM sessions WHERE token_hash=?',
                             (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        return bool(row and hmac.compare_digest(row[0], owner_hash) and row[1] > time.time())
    except (KeyError, ValueError, OSError, sqlite3.Error): return False


def handler(gateway, owner_hash, origin, additional_origins=(),
            session_db='/opt/original-sim-voice/push-state/calls.sqlite3', sip_sms_token=None):
    allowed_origins = frozenset((origin, *additional_origins))
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *args):
            pass

        def reply(self, status, value, html=False, extra=None):
            raw = value.encode() if html else json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'text/html; charset=utf-8' if html else 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            for k, v in (extra or {}).items(): self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def authenticated(self):
            phone_api = (self.path.startswith('/api/') and
                         self.headers.get_all('X-Forwarded-Proto', []) == ['https'] and
                         self.headers.get_all('X-Phone-Gateway', []) == ['1'])
            if phone_api and len(self.headers.get_all('Cookie', [])) == 1 and phone_session_valid(
                    self.headers.get('Cookie', ''), owner_hash, session_db):
                return True
            # A revoked phone cookie must not silently reactivate cached Basic auth.
            has_phone_cookie = '__Host-original-card=' in self.headers.get('Cookie', '')
            value = '' if phone_api and has_phone_cookie else self.headers.get('Authorization', '')
            try:
                if not value.startswith('Basic '): raise ValueError()
                text = base64.b64decode(value[6:], validate=True).decode()
                user, password = text.split(':', 1)
                valid = user == 'owner' and hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), owner_hash)
            except (ValueError, UnicodeError): valid = False
            if not valid:
                self.reply(401, {'error': 'Authentication required.'}, extra={} if self.headers.get('X-Phone-Gateway') == '1' else {'WWW-Authenticate': 'Basic realm="Original SIM", charset="UTF-8"'})
            return valid

        def do_GET(self):
            if not self.authenticated(): return
            try:
                if self.path == '/':
                    nonce = secrets.token_urlsafe(24)
                    csp = "default-src 'none'; script-src 'nonce-%s'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'" % nonce
                    self.reply(200, PAGE.replace('__NONCE__', nonce), True, {'Content-Security-Policy': csp, 'Referrer-Policy': 'no-referrer'})
                elif self.path == '/api/health':
                    self.reply(200, gateway.health())
                elif self.path == '/api/new-id': self.reply(200, {'id': str(uuid.uuid4())})
                elif self.path == '/api/inbox': self.reply(200, gateway.inbox())
                elif self.path == '/api/messages' or self.path.startswith('/api/messages?'):
                    parsed = urllib.parse.urlsplit(self.path)
                    try: query = {} if parsed.query == '' else urllib.parse.parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
                    except ValueError: raise ConsoleError('Invalid message history query.', 400) from None
                    if set(query) - {'cursor'} or any(len(values) != 1 for values in query.values()):
                        raise ConsoleError('Invalid message history query.', 400)
                    self.reply(200, gateway.history(query['cursor'][0] if 'cursor' in query else None))
                elif self.path == '/api/requests': self.reply(200, gateway.recent())
                elif self.path == '/api/voice': self.reply(200, gateway.voice_status())
                elif self.path in ('/api/voice-session', '/api/native-voice-session'):
                    # Loopback-only backend: nginx overwrites this header with
                    # $scheme. HTTP and cross-origin simple requests cannot
                    # receive the separate SIP credential, even with owner auth.
                    if self.headers.get_all('X-Forwarded-Proto', []) != ['https'] or \
                            self.headers.get_all('X-Phone-Gateway', []) != ['1']:
                        raise ConsoleError('Voice setup requires authenticated HTTPS.', 403)
                    self.reply(200, gateway.native_voice_session() if self.path == '/api/native-voice-session'
                               else gateway.voice_session())
                elif self.path.startswith('/api/status/'): self.reply(200, gateway.status(self.path[len('/api/status/'):]))
                else: self.reply(404, {'error': 'Unknown endpoint.'})
            except ConsoleError as e: self.reply(e.status, {'error': str(e), 'not_submitted': e.not_submitted})
            except Exception: self.reply(500, {'error': 'Console failed; private response withheld.'})

        def receive_gateway_sms(self, sync=False):
            if gateway.sms_store is None:
                self.reply(404, {'error': 'Unknown endpoint.'}); return
            from gateway_sms import IntakeError, MAX_BODY
            try:
                if self.headers.get_all('X-Forwarded-Proto', []) != ['https']:
                    raise IntakeError(403, 'HTTPS required.')
                authorizations = self.headers.get_all('Authorization', [])
                lengths = self.headers.get_all('Content-Length', [])
                if len(authorizations) != 1: raise IntakeError(401, 'SMS authentication required.')
                if self.headers.get_all('Content-Type', []) != ['application/json'] or self.headers.get_all('Transfer-Encoding', []):
                    raise IntakeError(400, 'JSON with a content length required.')
                if len(lengths) != 1 or not lengths[0].isdigit() or not 1 <= int(lengths[0]) <= MAX_BODY:
                    raise IntakeError(400, 'Invalid SMS size.')
                self.connection.settimeout(8)
                raw = self.rfile.read(int(lengths[0]))
                if len(raw) != int(lengths[0]): raise IntakeError(400, 'Incomplete SMS request.')
                self.reply(200, (gateway.sms_store.sync if sync else gateway.sms_store.accept)(authorizations[0], raw))
            except IntakeError as error: self.reply(error.status, {'error': str(error)})
            except Exception: self.reply(503, {'error': 'SMS not confirmed stored; retain the same message identity.'})

        def receive_sip_sms(self):
            """Accept a message only from the local PBX AGI bridge.

            The PJSIP endpoint has already authenticated the handset.  The
            second token prevents the public reverse proxy from becoming an
            unauthenticated SMS injection endpoint.
            """
            from gateway_sms import IntakeError, MAX_BODY
            try:
                if gateway.sip_sms_store is None or not sip_sms_token:
                    raise IntakeError(404, 'Unknown endpoint.')
                token = self.headers.get_all('X-Asterisk-Token', [])
                if len(token) != 1 or not hmac.compare_digest(token[0], sip_sms_token):
                    raise IntakeError(401, 'PBX authentication required.')
                if self.headers.get_all('Content-Type', []) != ['application/json'] or self.headers.get_all('Transfer-Encoding', []):
                    raise IntakeError(400, 'JSON with a content length is required.')
                lengths = self.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or not lengths[0].isdigit() or not 1 <= int(lengths[0]) <= MAX_BODY:
                    raise IntakeError(400, 'Invalid SMS size.')
                self.connection.settimeout(8)
                raw = self.rfile.read(int(lengths[0]))
                if len(raw) != int(lengths[0]): raise IntakeError(400, 'Incomplete SMS request.')
                try: value = strict_json(raw)
                except (ValueError, UnicodeError): raise IntakeError(400, 'Invalid SMS JSON.') from None
                self.reply(200, gateway.ingest_sip(value))
            except IntakeError as error: self.reply(error.status, {'error': str(error)})
            except Exception: self.reply(503, {'error': 'SMS not confirmed stored; discard and retry the same message identity.'})

        def do_POST(self):
            if self.path in ('/api/gateway-incoming', '/api/gateway-sync'):
                self.receive_gateway_sms(self.path == '/api/gateway-sync')
                return
            if self.path == '/api/sip-incoming':
                self.receive_sip_sms()
                return
            if not self.authenticated(): return
            try:
                if self.path != '/api/send': raise ConsoleError('Unknown endpoint.', 404)
                origins = self.headers.get_all('Origin', [])
                if len(origins) != 1 or origins[0] not in allowed_origins or self.headers.get('X-Phone-Gateway') != '1':
                    raise ConsoleError('Origin check failed.', 403)
                if self.headers.get('Content-Type') != 'application/json' or self.headers.get('Transfer-Encoding'):
                    raise ConsoleError('JSON with a content length is required.', 400)
                lengths = self.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or not lengths[0].isdigit() or not 1 <= int(lengths[0]) <= 4096:
                    raise ConsoleError('Invalid content length.', 400)
                data = strict_json(self.rfile.read(int(lengths[0])))
                try: send_payload({key: item for key, item in data.items() if key != 'device'} if isinstance(data, dict) else data)
                except ConsoleError as e:
                    self.reply(e.status, {'error': str(e), 'not_submitted': True})
                    return
                self.reply(200, gateway.send(data))
            except ConsoleError as e: self.reply(e.status, {'error': str(e)})
            except (ValueError, UnicodeError): self.reply(400, {'error': 'Invalid JSON.'})
            except Exception: self.reply(500, {'error': 'Console failed; retain the original request ID.'})
    return Handler


def browser_origin(public_origin, port, allow_http=False):
    if public_origin is None: return 'http://127.0.0.1:%d' % port
    scheme = r'https?' if allow_http else r'https'
    if not re.fullmatch(scheme + r'://[A-Za-z0-9.-]+(?::[0-9]+)?', public_origin):
        raise ConsoleError('Public origin must be an origin without a path; HTTP needs --allow-http.', 400)
    return public_origin


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=DEFAULT_STATE)
    sub = parser.add_subparsers(dest='command', required=True)
    setup = sub.add_parser('setup', help='Enter phone credentials and your console password locally')
    selection = setup.add_mutually_exclusive_group()
    selection.add_argument('--adb-serial', help='Explicit USB device for restoring only this console forwarding rule')
    selection.add_argument('--private-device-id', help='Own-server mode with an explicitly selected registered device ID')
    sub.add_parser('check', help='Verify phone connection and authentication without reading or sending messages')
    serve = sub.add_parser('serve', help='Start a loopback-only console; does not send on startup')
    serve.add_argument('--port', type=int, default=18787)
    serve.add_argument('--public-origin', help='HTTPS browser origin when behind your authenticated reverse proxy')
    serve.add_argument('--additional-origin', action='append', default=[], help='Additional exact HTTPS origin; repeat for each owned entry')
    serve.add_argument('--allow-http', action='store_true', help='Explicitly allow a fixed HTTP public origin (unencrypted)')
    args = parser.parse_args()
    try:
        state = args.state_dir.resolve()
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
            raise ConsoleError('State directory must belong to you with mode 700.', 400)
        cfg_path = state / 'credentials.json'
        if args.command == 'setup':
            if cfg_path.exists(): raise ConsoleError('Configuration exists; refusing to overwrite credentials.', 400)
            private = args.private_device_id is not None
            user = input('Private-server API username: ' if private else 'Phone API username [sms]: ').strip()
            if not private: user = user or 'sms'
            password = getpass.getpass('Gateway API password (not printed): ')
            console = getpass.getpass('Choose console password, at least 16 characters: ')
            if len(console) < 16 or console != getpass.getpass('Repeat console password: '):
                raise ConsoleError('Console password is too short or does not match.', 400)
            inbox_passphrase = getpass.getpass('Device inbox encryption passphrase (same as on phone): ') if private else None
            if private: InboxCipher(inbox_passphrase)
            # Validate locally, without a network call.
            if private: PrivateAPI(user, password, args.private_device_id)
            else: PhoneAPI(user, password)
            cfg = {'phone_user': user, 'phone_password': password, 'owner_hash': hashlib.sha256(console.encode()).hexdigest()}
            if args.adb_serial:
                USBForward(DEFAULT_ADB, args.adb_serial)  # Validate selection without contacting ADB.
                cfg['adb_serial'] = args.adb_serial
            if private:
                cfg['gateway_mode'] = 'private'
                cfg['private_device_id'] = args.private_device_id
                cfg['inbox_passphrase'] = inbox_passphrase
            fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as f: json.dump(cfg, f)
            print('Saved private configuration. Console username: owner. No message sent.')
            return 0
        if args.command == 'serve' and not 1024 <= args.port <= 65535:
            raise ConsoleError('Invalid console port.', 400)
        if cfg_path.is_symlink() or cfg_path.stat().st_uid != os.getuid() or cfg_path.stat().st_mode & 0o077:
            raise ConsoleError('Credential file must belong to you with mode 600.', 400)
        cfg = json.loads(cfg_path.read_text())
        mode = cfg.get('gateway_mode', 'local')
        if mode == 'private':
            phone_api = PrivateAPI(cfg['phone_user'], cfg['phone_password'], cfg['private_device_id'])
        elif mode == 'local':
            forwarder = USBForward(DEFAULT_ADB, cfg['adb_serial']) if cfg.get('adb_serial') else None
            phone_api = PhoneAPI(cfg['phone_user'], cfg['phone_password'], forwarder=forwarder)
        else: raise ConsoleError('Unknown gateway mode.', 400)
        if args.command == 'check':
            print(json.dumps(connection_summary(phone_api)))
            return 0
        origin = browser_origin(args.public_origin, args.port, args.allow_http)
        additional_origins = [browser_origin(value, args.port) for value in args.additional_origin]
        inbox_cipher = InboxCipher(cfg['inbox_passphrase']) if cfg.get('inbox_passphrase') else None
        sms_store = None
        if cfg.get('gateway_sms_key'):
            from gateway_sms import GatewaySmsStore
            sms_store = GatewaySmsStore(state / 'gateway-sms.sqlite3', cfg['inbox_passphrase'].encode(),
                                        {'xiaomi-gateway': cfg['gateway_sms_key'].encode()})
        sip_sms_store = None
        asterisk_sms = None
        if cfg.get('sip_sms_key') and cfg.get('ami_user') and cfg.get('ami_password'):
            from gateway_sms import GatewaySmsStore
            sip_sms_store = GatewaySmsStore(state / 'sip-gateway-sms.sqlite3', cfg['inbox_passphrase'].encode(),
                                            {'gsmgateway': cfg['sip_sms_key'].encode(),
                                             'xiaomi-gateway': cfg.get('gateway_sms_key', cfg['sip_sms_key']).encode()})
            asterisk_sms = AsteriskSmsClient(cfg['ami_user'], cfg['ami_password'])
        gateway = Gateway(state / 'requests.sqlite3', phone_api, inbox_cipher=inbox_cipher, sms_store=sms_store,
                          voice_password=cfg.get('voice_password'),
                          native_voice_path='/opt/original-sim-voice/native-client.json',
                          sip_sms_store=sip_sms_store, asterisk_sms=asterisk_sms)
        with ThreadingHTTPServer(('127.0.0.1', args.port), handler(gateway, cfg['owner_hash'], origin, additional_origins,
                                                                     sip_sms_token=cfg.get('sip_sms_token'))) as server:
            server.timeout = 5
            print('Console listening at http://127.0.0.1:%d; no automatic sends.' % args.port, flush=True)
            server.serve_forever()
    except (OSError, ValueError, KeyError, ConsoleError, EOFError):
        print('Connection check or console startup failed; check private configuration, permissions and port.', file=sys.stderr)
        return 1
    except KeyboardInterrupt: return 0


if __name__ == '__main__':
    sys.exit(main())
