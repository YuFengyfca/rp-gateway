"""Authenticated handset SMS intake and encrypted history; no sending or logs.

Transport acceptance is separate from SIP's asynchronous 202. A receipt is
returned only after an idempotent SQLite commit. The existing owner inbox
secret derives this store's independent key; handset keys authenticate intake.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAX_BODY = 65536
PURPOSE = b'original-card-sms/v1'


class IntakeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def unread_agi_expression(value):
    """Recognize only the exact historical parser failure, never guess text."""
    return value.get('sender') == 'MESSAGE_DATA(X-SMS-From)' and value.get('text') == 'MESSAGE(body)'


def strict_json(raw):
    def pairs(rows):
        result = {}
        for key, value in rows:
            if key in result: raise ValueError('duplicate key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs)


def signature(secret, timestamp, raw):
    signed = PURPOSE + b'\n' + str(timestamp).encode('ascii') + b'\n' + hashlib.sha256(raw).hexdigest().encode('ascii')
    return hmac.new(secret, signed, hashlib.sha256).hexdigest()


def validate(value, gateway, now):
    fields = {'version', 'gateway', 'id', 'sender', 'text', 'receivedAtMs', 'parts', 'simNumber'}
    if not isinstance(value, dict) or set(value) != fields: raise IntakeError(400, 'Invalid SMS envelope.')
    if type(value['version']) is not int or value['version'] != 1 or value['gateway'] != gateway:
        raise IntakeError(400, 'SMS identity mismatch.')
    try:
        ident = uuid.UUID(value['id'])
        if str(ident) != value['id'] or ident.version != 4: raise ValueError()
    except (ValueError, TypeError, AttributeError): raise IntakeError(400, 'Invalid SMS identity.') from None
    sender, text = value['sender'], value['text']
    if not isinstance(sender, str) or not 1 <= len(sender) <= 512 or any(ord(c) < 32 for c in sender):
        raise IntakeError(400, 'Invalid SMS sender.')
    try:
        size = len(text.encode('utf-8')) if isinstance(text, str) else 0
        sender.encode('utf-8')
    except UnicodeError: raise IntakeError(400, 'Invalid SMS encoding.') from None
    if not 1 <= size <= 16384 or '\x00' in text: raise IntakeError(400, 'Invalid SMS content.')
    at, parts, sim = value['receivedAtMs'], value['parts'], value['simNumber']
    if type(at) is not int or not 0 <= at <= int((now + 300) * 1000):
        raise IntakeError(400, 'Invalid SMS time.')
    if parts is not None and (type(parts) is not int or not 1 <= parts <= 255): raise IntakeError(400, 'Invalid SMS parts.')
    if sim is not None and (type(sim) is not int or sim not in (1, 2)):
        raise IntakeError(400, 'Invalid SMS slot.')
    return value


class GatewaySmsStore:
    def __init__(self, path, encryption_secret, handset_keys, clock=time.time):
        if not isinstance(encryption_secret, bytes) or len(encryption_secret) < 16:
            raise ValueError('Private inbox secret required')
        if not isinstance(handset_keys, dict) or not handset_keys or \
                not set(handset_keys).issubset({'xiaomi-gateway', 'gsmgateway'}):
            raise ValueError('Explicit handset intake identities required')
        if any(not isinstance(key, bytes) or len(key) < 24 for key in handset_keys.values()):
            raise ValueError('Private handset intake key required')
        self.path, self.keys, self.clock = Path(path), dict(handset_keys), clock
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError('Private regular inbox database required')
        finally: os.close(fd)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value BLOB NOT NULL)')
            row = db.execute("SELECT value FROM meta WHERE name='salt'").fetchone()
            salt = row[0] if row else os.urandom(16)
            if len(salt) != 16: raise ValueError('Invalid inbox salt')
            self.key = hashlib.pbkdf2_hmac('sha256', encryption_secret, PURPOSE + salt, 300000, 32)
            self.cipher = AESGCM(self.key)
            check = db.execute("SELECT value FROM meta WHERE name='key-check'").fetchone()
            if check:
                data = check[0]
                if self.cipher.decrypt(data[:12], data[12:], PURPOSE) != b'private-inbox-key-v1':
                    raise ValueError('Inbox key mismatch')
            else:
                if row: raise ValueError('Incomplete inbox key metadata')
                nonce = os.urandom(12)
                db.executemany('INSERT INTO meta VALUES (?,?)', [('salt', salt), ('key-check', nonce + self.cipher.encrypt(nonce, b'private-inbox-key-v1', PURPOSE))])
            db.execute('CREATE TABLE IF NOT EXISTS incoming (seq INTEGER PRIMARY KEY AUTOINCREMENT, '
                       'gateway TEXT NOT NULL, id TEXT NOT NULL, received_ms INTEGER NOT NULL, '
                       'digest BLOB NOT NULL, nonce BLOB NOT NULL, content BLOB NOT NULL, UNIQUE(gateway,id))')
            db.execute('CREATE INDEX IF NOT EXISTS incoming_time ON incoming(received_ms DESC,id DESC)')
            db.execute('CREATE TABLE IF NOT EXISTS outgoing (id TEXT PRIMARY KEY, digest BLOB NOT NULL, '
                       'state TEXT NOT NULL, phone_revision INTEGER NOT NULL DEFAULT 0, '
                       'offered INTEGER NOT NULL DEFAULT 0, expires_ms INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS handset_health (gateway TEXT PRIMARY KEY, '
                       'seen_ms INTEGER NOT NULL, slots TEXT NOT NULL)')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute('PRAGMA synchronous=FULL')
            with db: yield db
        finally: db.close()

    def authenticated(self, authorization, raw):
        if not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_BODY: raise IntakeError(400, 'Invalid SMS size.')
        match = re.fullmatch(r'GatewaySMS (xiaomi-gateway):([0-9]{10}):([0-9a-f]{64})', authorization or '')
        if not match: raise IntakeError(401, 'SMS authentication required.')
        gateway, timestamp, mac = match.groups(); now = self.clock()
        if not -30 <= now - int(timestamp) <= 300 or not hmac.compare_digest(mac, signature(self.keys[gateway], timestamp, raw)):
            raise IntakeError(401, 'SMS authentication failed.')
        return gateway, now

    def accept(self, authorization, raw):
        gateway, now = self.authenticated(authorization, raw)
        try: value = validate(strict_json(raw), gateway, now)
        except (ValueError, UnicodeError): raise IntakeError(400, 'Invalid SMS JSON.') from None
        return self._accept_value(gateway, value)

    def _accept_value(self, gateway, value):
        """Durably store an already authenticated value.

        SIP MESSAGE intake is authenticated by the PJSIP endpoint and the
        local PBX, so it does not carry the handset HMAC envelope used by the
        Xiaomi HTTPS path.  It still goes through the same encrypted,
        idempotent store and identity checks.
        """
        if gateway not in self.keys:
            raise IntakeError(401, 'SMS gateway identity is not configured.')
        # Transport metadata used by the local outgoing journal is kept in
        # the encrypted record, but is not part of the handset envelope.
        # Validate the wire fields separately so outgoing records cannot
        # bypass the same identity/content checks as incoming SMS.
        try:
            envelope = {key: value[key] for key in
                        ('version', 'gateway', 'id', 'sender', 'text',
                         'receivedAtMs', 'parts', 'simNumber')}
            validate(envelope, gateway, self.clock())
        except (ValueError, UnicodeError): raise IntakeError(400, 'Invalid SMS JSON.') from None
        except KeyError: raise IntakeError(400, 'Invalid SMS JSON.') from None
        content = canonical(value)
        digest = hmac.new(self.key, b'content\n' + content, hashlib.sha256).digest()
        aad = canonical([1, gateway, value['id'], value['receivedAtMs']])
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT digest FROM incoming WHERE gateway=? AND id=?', (gateway, value['id'])).fetchone()
            if row:
                if not hmac.compare_digest(row[0], digest): raise IntakeError(409, 'SMS identity already bound.')
            else:
                nonce = os.urandom(12)
                db.execute('INSERT INTO incoming(gateway,id,received_ms,digest,nonce,content) VALUES (?,?,?,?,?,?)',
                           (gateway, value['id'], value['receivedAtMs'], digest, nonce, self.cipher.encrypt(nonce, content, aad)))
        # Returning from this method is the durable application acknowledgement.
        return {'version': 1, 'gateway': gateway, 'id': value['id'], 'stored': True}

    def accept_sip(self, gateway, value):
        """Store a SIP MESSAGE after the PBX has authenticated its endpoint."""
        if not isinstance(value, dict): raise IntakeError(400, 'Invalid SIP SMS envelope.')
        if unread_agi_expression(value): raise IntakeError(400, 'SMS fields were not evaluated.')
        return self._accept_value(gateway, dict(value, gateway=gateway))

    def record_outgoing(self, gateway, ident, phone, text, sim, now=None, state='Sent'):
        """Record a PBX-originated outgoing message in the encrypted history."""
        if gateway not in self.keys: raise IntakeError(401, 'SMS gateway identity is not configured.')
        now = int(self.clock() * 1000) if now is None else int(now)
        value = {'version': 1, 'gateway': gateway, 'id': ident, 'sender': phone,
                 'text': text, 'receivedAtMs': now, 'parts': 1, 'simNumber': sim,
                 '_direction': 'outgoing', '_state': state}
        return self._accept_value(gateway, value)

    def _read_message(self, db, ident):
        gateways = tuple(self.keys)
        row = db.execute('SELECT gateway,received_ms,nonce,content FROM incoming WHERE id=? AND gateway IN (%s)' %
                         ','.join('?' for _ in gateways), (ident, *gateways)).fetchone()
        if row is None: raise IntakeError(404, 'SMS request absent.')
        gateway, received_ms, nonce, ciphertext = row
        value = strict_json(self.cipher.decrypt(nonce, ciphertext, canonical([1, gateway, ident, received_ms])))
        if value.get('id') != ident or value.get('gateway') != gateway or value.get('receivedAtMs') != received_ms:
            raise ValueError('SMS identity mismatch')
        return value

    def _write_message(self, db, value):
        nonce = os.urandom(12); raw = canonical(value)
        gateway = value['gateway']
        db.execute('UPDATE incoming SET nonce=?,content=?,digest=? WHERE gateway=? AND id=?',
                   (nonce, self.cipher.encrypt(nonce, raw, canonical([1, gateway, value['id'], value['receivedAtMs']])),
                    hmac.new(self.key, b'content\n' + raw, hashlib.sha256).digest(), gateway, value['id']))

    def enqueue(self, ident, phone, text, sim):
        """The caller validates the same owner payload as the original route."""
        now = int(self.clock() * 1000)
        body = {'id': ident, 'phone': phone, 'text': text, 'sim': sim}
        digest = hmac.new(self.key, b'outgoing\n' + canonical(body), hashlib.sha256).digest()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT digest FROM outgoing WHERE id=?', (ident,)).fetchone()
            if row:
                if not hmac.compare_digest(row[0], digest): raise IntakeError(409, 'SMS request identity conflict.')
            else:
                health = db.execute('SELECT seen_ms,slots FROM handset_health WHERE gateway=?', ('xiaomi-gateway',)).fetchone()
                if health is None or not 0 <= now - health[0] <= 90000 or sim not in strict_json(health[1]):
                    raise IntakeError(503, 'Selected handset SIM is unavailable; nothing queued.')
                if db.execute('SELECT 1 FROM incoming WHERE gateway=? AND id=?', ('xiaomi-gateway', ident)).fetchone():
                    raise IntakeError(409, 'SMS identity already bound.')
                value = dict(version=1, gateway='xiaomi-gateway', id=ident, sender=phone, text=text,
                             receivedAtMs=now, parts=1, simNumber=sim, _direction='outgoing',
                             _state='Pending', _expiresAtMs=now + 300000)
                nonce = os.urandom(12); raw = canonical(value)
                db.execute('INSERT INTO incoming(gateway,id,received_ms,digest,nonce,content) VALUES (?,?,?,?,?,?)',
                           ('xiaomi-gateway', ident, now, hmac.new(self.key, b'content\n' + raw, hashlib.sha256).digest(),
                            nonce, self.cipher.encrypt(nonce, raw, canonical([1, 'xiaomi-gateway', ident, now]))))
                db.execute('INSERT INTO outgoing(id,digest,state,expires_ms) VALUES (?,?,?,?)',
                           (ident, digest, 'Pending', now + 300000))
        return self.outgoing_status(ident)

    def outgoing_status(self, ident):
        with self.db() as db:
            row = db.execute('SELECT state FROM outgoing WHERE id=?', (ident,)).fetchone()
            if row is None: return None
            value = self._read_message(db, ident)
            if row[0] != value['_state']: raise ValueError('SMS state mismatch')
        return {'id': ident, 'state': row[0], 'recipient_state': row[0],
                'phase': 'accepted', 'automatic_retry': False, 'device': 'xiaomi'}

    def sync(self, authorization, raw):
        gateway, now = self.authenticated(authorization, raw)
        try: value = strict_json(raw)
        except (ValueError, UnicodeError): raise IntakeError(400, 'Invalid sync JSON.') from None
        if not isinstance(value, dict) or set(value) != {'version', 'gateway', 'slots', 'reports'} or \
                type(value['version']) is not int or value['version'] != 1 or value['gateway'] != gateway:
            raise IntakeError(400, 'Invalid sync envelope.')
        slots, reports = value['slots'], value['reports']
        if not isinstance(slots, list) or len(slots) > 2 or any(type(x) is not int or x not in (1, 2) for x in slots) or len(set(slots)) != len(slots):
            raise IntakeError(400, 'Invalid active SIM slots.')
        if not isinstance(reports, list) or len(reports) > 50: raise IntakeError(400, 'Invalid SMS reports.')
        seen = set()
        for report in reports:
            if not isinstance(report, dict) or set(report) != {'id', 'revision', 'state'} or \
                    not isinstance(report['id'], str) or not re.fullmatch(r'[0-9a-f-]{36}', report['id']) or \
                    type(report['revision']) is not int or not 1 <= report['revision'] <= 2147483647 or \
                    report['state'] not in ('Processed', 'unknown', 'Sent', 'Delivered', 'Failed') or report['id'] in seen:
                raise IntakeError(400, 'Invalid SMS report.')
            seen.add(report['id'])
        commands, acknowledgements = [], []
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            for report in reports:
                row = db.execute('SELECT state,phone_revision FROM outgoing WHERE id=?', (report['id'],)).fetchone()
                if row is None: raise IntakeError(409, 'Unknown SMS report identity.')
                if report['revision'] == row[1] and report['state'] != row[0]:
                    raise IntakeError(409, 'Conflicting SMS report revision.')
                if report['revision'] > row[1]:
                    message = self._read_message(db, report['id']); message['_state'] = report['state']
                    self._write_message(db, message)
                    db.execute('UPDATE outgoing SET state=?,phone_revision=? WHERE id=?',
                               (report['state'], report['revision'], report['id']))
                acknowledgements.append({'id': report['id'], 'revision': max(row[1], report['revision'])})
            db.execute('INSERT INTO handset_health VALUES (?,?,?) ON CONFLICT(gateway) DO UPDATE SET seen_ms=excluded.seen_ms,slots=excluded.slots',
                       (gateway, int(now * 1000), json.dumps(slots)))
            for ident, offered in db.execute("SELECT id,offered FROM outgoing WHERE state='Pending' AND expires_ms<=?", (int(now * 1000),)).fetchall():
                state = 'unknown' if offered else 'Failed'
                message = self._read_message(db, ident); message['_state'] = state; self._write_message(db, message)
                db.execute('UPDATE outgoing SET state=? WHERE id=?', (state, ident))
            rows = db.execute("SELECT id FROM outgoing WHERE state='Pending' AND expires_ms>? ORDER BY expires_ms,id LIMIT 20", (int(now * 1000),)).fetchall()
            for (ident,) in rows:
                message = self._read_message(db, ident)
                commands.append({'id': ident, 'phone': message['sender'], 'text': message['text'],
                                 'sim': message['simNumber'], 'expiresAtMs': message['_expiresAtMs']})
                db.execute('UPDATE outgoing SET offered=1 WHERE id=?', (ident,))
        return {'version': 1, 'gateway': gateway, 'commands': commands, 'acknowledgements': acknowledgements}

    @staticmethod
    def validate_position(snapshot, after):
        if snapshot is not None and (type(snapshot) is not int or snapshot < 0): raise IntakeError(400, 'Invalid history snapshot.')
        if after is not None and (not isinstance(after, list) or len(after) != 2 or type(after[0]) is not int or not 0 <= after[0] <= 253402300799999 or not isinstance(after[1], str) or not re.fullmatch(r'[0-9a-f-]{36}', after[1])):
            raise IntakeError(400, 'Invalid history position.')

    def history(self, snapshot=None, after=None, limit=20):
        if type(limit) is not int or not 1 <= limit <= 20: raise IntakeError(400, 'Invalid history limit.')
        self.validate_position(snapshot, after)
        with self.db() as db:
            if snapshot is None: snapshot = db.execute('SELECT COALESCE(MAX(seq),0) FROM incoming').fetchone()[0]
            sql = 'SELECT gateway,id,received_ms,nonce,content FROM incoming WHERE seq<=?'; args = [snapshot]
            if after is not None:
                sql += ' AND (received_ms<? OR (received_ms=? AND id<?))'; args += [after[0], after[0], after[1]]
            rows = db.execute(sql + ' ORDER BY received_ms DESC,id DESC LIMIT ?', args + [limit + 1]).fetchall()
        items = []
        for gateway, ident, at, nonce, ciphertext in rows[:limit]:
            value = strict_json(self.cipher.decrypt(nonce, ciphertext, canonical([1, gateway, ident, at])))
            # Both body metadata and indexed identity must agree after decryption.
            if value['id'] != ident or value['gateway'] != gateway or value['receivedAtMs'] != at:
                raise ValueError('Inbox identity mismatch')
            peer = re.sub(r'[\s()-]', '', value['sender'])
            if re.fullmatch(r'1[3-9][0-9]{9}', peer): peer = '+86' + peer
            items.append({'id': hashlib.sha256(canonical([gateway, ident])).hexdigest(),
                          'threadKey': hashlib.sha256(canonical([gateway, peer, value['simNumber']])).hexdigest(),
                          'device': 'xiaomi' if gateway == 'xiaomi-gateway' else 'original',
                          'direction': value.get('_direction', 'incoming'), 'sender': value['sender'],
                          'simNumber': value['simNumber'], 'createdAt': datetime.fromtimestamp(at / 1000, timezone.utc).isoformat(),
                          'contentPreview': value['text'], 'contentAvailable': not unread_agi_expression(value),
                          **({'state': value['_state']} if value.get('_direction') == 'outgoing' else {})})
        return {'items': items, 'snapshot': snapshot,
                'after': [rows[limit-1][2], rows[limit-1][1]] if len(rows) > limit else None}
