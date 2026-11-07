#!/usr/bin/env python3
"""Owner-authenticated Web Push for pending original-SIM calls.

No SMS/Bark changes, automatic answering, media capture, or dialling. AGI starts
an independent bounded delivery worker; late notifications cannot answer calls.
Runtime keys, subscriptions and caller metadata stay in the private state dir.
Requires pywebpush==2.5.0 for delivery; setup also uses cryptography.
"""
import argparse
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Optional
import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import socket
import struct
import pwd
import grp
import threading
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

DEFAULT_STATE = Path('/opt/original-sim-voice/push-state')


@dataclass(frozen=True)
class PushResponse:
    status: int
    retry_after: Optional[float] = None


def provider_response(response):
    """Retain only status and retry timing, never a provider body or endpoint."""
    value = response.headers.get('Retry-After', '')
    delay = None
    if isinstance(value, str) and value:
        if re.fullmatch(r'[0-9]+', value):
            delay = float(value) if len(value) <= 10 else float('inf')
        elif len(value) <= 128:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is not None: delay = max(0.0, date.timestamp() - time.time())
            except (ValueError, TypeError, OverflowError): pass
    return PushResponse(response.status_code, delay)
ORIGIN = 'https://caufo.me'
ALLOWED_ORIGINS = frozenset((ORIGIN, 'https://works.caufo.me', 'https://works.caufo.me:19998', 'https://caufo.me:19998'))
SESSION_COOKIE = '__Host-original-card'
SESSION_TTL = 30 * 86400


def decode_key(value, length):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}={0,2}', value):
        raise ValueError('Invalid subscription key')
    raw = base64.urlsafe_b64decode(value.rstrip('=') + '=' * (-len(value.rstrip('=')) % 4))
    if len(raw) != length: raise ValueError('Invalid subscription key size')
    return raw


def subscription(value):
    if not isinstance(value, dict): raise ValueError('Invalid subscription')
    endpoint = value.get('endpoint')
    if not isinstance(endpoint, str) or not 1 <= len(endpoint) <= 4096: raise ValueError('Invalid endpoint')
    u = urlsplit(endpoint)
    allowed = u.hostname in ('web.push.apple.com', 'fcm.googleapis.com', 'updates.push.services.mozilla.com') or \
        bool(u.hostname and u.hostname.endswith('.notify.windows.com'))
    if not allowed or u.scheme != 'https' or u.port not in (None, 443) or u.username or u.password or u.fragment or \
            not u.path.startswith('/') or re.search(r'[\x00-\x20\\]', endpoint): raise ValueError('Unsupported push endpoint')
    keys = value.get('keys', {})
    if not isinstance(keys, dict): raise ValueError('Invalid subscription keys')
    point = decode_key(keys.get('p256dh'), 65); decode_key(keys.get('auth'), 16)
    from cryptography.hazmat.primitives.asymmetric import ec
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    declarative=value.get('declarative',False)
    if type(declarative) is not bool:raise ValueError('Invalid notification format')
    result={'endpoint': endpoint, 'keys': {k: keys[k] for k in ('p256dh', 'auth')}}
    if declarative:result['declarative']=True
    return result


def incoming_device(pbx_channel):
    """Use the authenticated PBX leg, never a phone-supplied device label."""
    if not isinstance(pbx_channel, str):return None
    match=re.fullmatch(r'PJSIP/(gsmgateway|xiaomi-gateway)-[0-9a-f]{8}',pbx_channel)
    return {'gsmgateway':'original','xiaomi-gateway':'xiaomi'}.get(match[1]) if match else None


def notification_body(caller, sim_slot, device=None):
    label={'original':'TYYH','xiaomi':'MI'}.get(device)
    return caller + (' · '+label if label else '') + (' · SIM '+str(sim_slot) if type(sim_slot) is int and sim_slot in (1,2) else '')

def sms_notification_body(sender, sim_slot, device=None, preview=''):
    label={'original':'TYYH','xiaomi':'MI'}.get(device)
    prefix=(sender or '未知号码') + (' · '+label if label else '') + (' · SIM '+str(sim_slot) if type(sim_slot) is int and sim_slot in (1,2) else '')
    return prefix + (('\n'+preview[:70]) if preview else '')


def declarative_message(message):
    # Generic fallback never promises the caller is still ringing. Mutable
    # workers can check current state; without JS the click still opens safely.
    if message.get('kind')!='incoming': raise ValueError('Unsupported notification kind')
    title='有来电';body=notification_body(message['caller'],message.get('simSlot'),message.get('device'));navigate=ORIGIN+'/rp/#incoming='+message['id']
    return {**message,'web_push':8030,'mutable':True,'notification':{
        'title':title,'lang':'zh-CN','body':body,
        'navigate':navigate,
        'icon':ORIGIN+'/rp/icon.svg','tag':'original-card-'+message['id'],
        'silent':False,'renotify':False,'data':dict(message)}}


def client_profile(client):
    # These values select fixed DB columns and PBX endpoints, never user text.
    if client == 'web':return ('ready_contact',r'[0-9a-f]{32}','remote')
    if client == 'native':return ('native_ready_contact',r'remote-native-[A-Za-z0-9]{15}','remote-native')
    raise ValueError('Invalid receiving client')


def valid_contact(contact,client='web'):
    return isinstance(contact,str) and re.fullmatch(client_profile(client)[1],contact) is not None


def valid_call_identity(value):
    return isinstance(value,str) and re.fullmatch(
        r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}',value) is not None


class Store:
    def __init__(self, folder):
        self.folder = Path(folder)
        if self.folder.is_symlink() or not self.folder.is_dir() or self.folder.stat().st_mode & 0o077:
            raise ValueError('Private push state required')
        self.changed=threading.Condition()
        self.contact_registered=None
        self.retry_pending=None
        self.native_contact_registered=None
        self.retry_native_pending=None
        self.key = self.folder / 'vapid.pem'
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS subscriptions (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, channel TEXT UNIQUE NOT NULL, caller TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, ended INTEGER NOT NULL DEFAULT 0, notified INTEGER NOT NULL DEFAULT 0)')
            columns={r[1] for r in db.execute('PRAGMA table_info(calls)')}
            if 'ready_contact' not in columns:db.execute('ALTER TABLE calls ADD COLUMN ready_contact TEXT')
            if 'native_ready_contact' not in columns:db.execute('ALTER TABLE calls ADD COLUMN native_ready_contact TEXT')
            if 'sim_slot' not in columns:db.execute('ALTER TABLE calls ADD COLUMN sim_slot INTEGER')
            if 'device' not in columns:db.execute('ALTER TABLE calls ADD COLUMN device TEXT')
            db.execute('CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, owner_hash TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, call_id TEXT NOT NULL, subscriber TEXT NOT NULL, proof_hash TEXT NOT NULL, expires REAL NOT NULL, provider_status INTEGER, presented REAL, opened REAL)')
            # Delivery telemetry deliberately stores no SMS body, sender or
            # phone number. It only explains whether the notification worker
            # had a target and whether the provider accepted the payload.
            db.execute('CREATE TABLE IF NOT EXISTS notification_events (id TEXT PRIMARY KEY, kind TEXT NOT NULL, created REAL NOT NULL, targets INTEGER NOT NULL, sent INTEGER NOT NULL, failed INTEGER NOT NULL)')

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.folder / 'calls.sqlite3', timeout=3)
        connection.row_factory = sqlite3.Row
        try:
            with connection: yield connection
        finally: connection.close()

    def receiving_callbacks(self,client):
        client_profile(client)
        return (self.contact_registered,self.retry_pending) if client=='web' else (self.native_contact_registered,self.retry_native_pending)

    def listen(self,value,timeout=5,client='web'):
        column,_,_=client_profile(client)
        contact=value.get('contact') if isinstance(value,dict) else None
        if not valid_contact(contact,client):raise ValueError('Invalid client')
        if client=='web':
            with self.db() as db:db.execute("INSERT OR IGNORE INTO settings VALUES ('readiness','1')")
        deadline=time.monotonic()+timeout
        with self.changed:
            while True:
                with self.db() as db:
                    rows=db.execute(f'SELECT id,caller,expires,sim_slot,device FROM calls WHERE ended=0 AND expires>? AND ({column} IS NULL OR {column}!=?) ORDER BY created DESC LIMIT 4',(time.time(),contact)).fetchall()
                if rows:return {'calls':[{'id':r['id'],'caller':r['caller'],'simSlot':r['sim_slot'],'device':r['device'],'expiresAt':int(r['expires']*1000)} for r in rows]}
                remaining=deadline-time.monotonic()
                if remaining<=0:return {'calls':[]}
                self.changed.wait(remaining)

    def ready(self,value,client='web'):
        column,_,_=client_profile(client)
        registered,retry=self.receiving_callbacks(client)
        if not isinstance(value,dict):raise ValueError('Invalid readiness')
        ident=value.get('id');contact=value.get('contact')
        if not isinstance(ident,str) or str(uuid.UUID(ident))!=ident or not valid_contact(contact,client):raise ValueError('Invalid readiness')
        if registered and not registered(contact):return {'accepted':False,'registered':False}
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous=db.execute(f'SELECT channel,{column} FROM calls WHERE id=? AND ended=0 AND expires>?',(ident,time.time())).fetchone()
            changed=db.execute(f'UPDATE calls SET {column}=? WHERE id=? AND ended=0 AND expires>?',(contact,ident,time.time())).rowcount
        with self.changed:self.changed.notify_all()
        if changed and previous and previous[column]!=contact and retry:
            retry(previous['channel'],contact)
        return {'accepted':bool(changed)}

    def pending_contact(self,channel,contact,client='web'):
        column,_,_=client_profile(client)
        if not valid_contact(contact,client):return False
        with self.db() as db:
            return db.execute(f'SELECT 1 FROM calls WHERE channel=? AND {column}=? AND ended=0 AND expires>?',
                              (channel,contact,time.time())).fetchone() is not None

    def route(self,channel,client='web'):
        column,_,_=client_profile(client)
        registered,_=self.receiving_callbacks(client)
        if not isinstance(channel,str) or not re.fullmatch(r'[0-9]{1,20}\.[0-9]{1,20}',channel):raise ValueError('Invalid channel')
        with self.db() as db:
            enabled=db.execute("SELECT 1 FROM settings WHERE name='readiness'").fetchone()
            row=db.execute(f'SELECT id,{column},ended,expires FROM calls WHERE channel=?',(channel,)).fetchone()
        if client=='web' and (not enabled or row is None):return {'mode':'legacy'}
        if row is None or row['ended'] or row['expires']<=time.time():return {'mode':'expired'}
        if row[column]:
            contact=row[column]
            if not valid_contact(contact,client) or (registered and not registered(contact)):
                with self.db() as db:db.execute(f'UPDATE calls SET {column}=NULL WHERE channel=? AND {column}=?',(channel,contact))
                return {'mode':'wait'}
            return {'mode':'ready','contact':contact,'left':max(1,int(row['expires']-time.time())),
                    **({'callId':row['id']} if client=='native' else {})}
        return {'mode':'wait'}

    def new_session(self, owner_hash):
        token=secrets.token_hex(32);now=time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM sessions WHERE expires<=? OR owner_hash!=?',(now,owner_hash))
            db.execute('INSERT INTO sessions VALUES (?,?,?,?)',(hashlib.sha256(token.encode()).hexdigest(),owner_hash,now,now+SESSION_TTL))
            db.execute('DELETE FROM sessions WHERE token_hash IN (SELECT token_hash FROM sessions ORDER BY created DESC LIMIT -1 OFFSET 32)')
        return token

    def session(self, token, owner_hash):
        if not isinstance(token,str) or not re.fullmatch(r'[0-9a-f]{64}',token):return False
        with self.db() as db:
            row=db.execute('SELECT owner_hash,expires FROM sessions WHERE token_hash=?',(hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        return bool(row and row['expires']>time.time() and hmac.compare_digest(row['owner_hash'],owner_hash))

    def logout(self,token):
        if isinstance(token,str):
            with self.db() as db:db.execute('DELETE FROM sessions WHERE token_hash=?',(hashlib.sha256(token.encode()).hexdigest(),))

    def public_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = serialization.load_pem_private_key(self.key.read_bytes(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1): raise ValueError('Wrong VAPID key')
        return base64.urlsafe_b64encode(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode().rstrip('=')

    def subscribe(self, value):
        value = subscription(value)
        ident = hashlib.sha256(value['endpoint'].encode()).hexdigest()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM subscriptions WHERE id=?', (ident,)).fetchone() and \
                    db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0] >= 8: raise ValueError('Too many receiving devices')
            db.execute('INSERT INTO subscriptions VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated=excluded.updated', (ident, json.dumps(value), time.time()))
        return {'enabled': True}

    def unsubscribe(self, endpoint):
        if not isinstance(endpoint, str) or len(endpoint) > 4096: raise ValueError('Invalid endpoint')
        with self.db() as db: db.execute('DELETE FROM subscriptions WHERE id=?', (hashlib.sha256(endpoint.encode()).hexdigest(),))
        return {'enabled': False}

    def _record_notification_event(self, kind, targets, sent, failed):
        if kind != 'incoming':
            raise ValueError('Invalid notification kind')
        try:
            with self.db() as db:
                db.execute('INSERT INTO notification_events VALUES (?,?,?,?,?,?)',
                           (str(uuid.uuid4()), kind, time.time(), int(targets), int(sent), int(failed)))
        except (OSError, sqlite3.Error):
            # Telemetry must never turn a successfully accepted SMS into a
            # retryable AGI failure. The delivery result remains authoritative.
            pass

    def notification_status(self):
        with self.db() as db:
            subscriptions = db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0]
            rows = db.execute('SELECT kind,created,targets,sent,failed FROM notification_events ORDER BY created DESC LIMIT 20').fetchall()
        latest = {}
        for row in rows:
            latest.setdefault(row['kind'], {
                'created': int(row['created'] * 1000), 'targets': row['targets'],
                'sent': row['sent'], 'failed': row['failed']})
        return {'subscriptions': subscriptions, 'latest': latest}

    def device_status(self):
        """Return only authenticated gateway reachability, never contact URIs."""
        result = {'original': 'unknown', 'xiaomi': 'unknown'}
        try:
            text = pbx_command('pjsip show contacts')
        except Exception:
            return result
        for endpoint, key in (('gsmgateway', 'original'), ('xiaomi-gateway', 'xiaomi')):
            lines = [line for line in text.splitlines()
                     if re.search(r'^\s*Contact:\s+' + re.escape(endpoint) + r'/', line)]
            if len(lines) == 1:
                result[key] = 'online' if re.search(r'\sAvail\s', lines[0]) else 'offline'
        return result

    def start(self, channel, caller, sim_slot=None, pbx_channel=None):
        if sim_slot is not None and (type(sim_slot) is not int or sim_slot not in (1,2)):raise ValueError('Invalid SIM slot')
        if not re.fullmatch(r'[0-9]{1,20}\.[0-9]{1,20}', channel): raise ValueError('Invalid channel identity')
        caller = caller if re.fullmatch(r'\+?[0-9]{3,15}', caller) else '未显示号码'
        ident = str(uuid.uuid4()); now = time.time()
        with self.db() as db:
            db.execute('DELETE FROM calls WHERE created < ?', (now - 86400,))
            changed = db.execute('INSERT OR IGNORE INTO calls(id,channel,caller,created,expires,sim_slot,device) VALUES (?,?,?,?,?,?,?)', (ident, channel, caller, now, now + 50, sim_slot, incoming_device(pbx_channel))).rowcount
        with self.changed:self.changed.notify_all()
        return ident if changed else None

    def end(self, channel):
        if not re.fullmatch(r'[0-9]{1,20}\.[0-9]{1,20}', channel): raise ValueError('Invalid channel identity')
        with self.db() as db: db.execute('UPDATE calls SET ended=1 WHERE channel=?', (channel,))
        with self.changed:self.changed.notify_all()

    def call(self, ident):
        if str(uuid.UUID(ident)) != ident: raise ValueError('Invalid call identity')
        with self.db() as db: row = db.execute('SELECT * FROM calls WHERE id=?', (ident,)).fetchone()
        if row is None: return {'active': False}
        return {'id': ident, 'caller': row['caller'], 'simSlot': row['sim_slot'], 'device': row['device'], 'active': not row['ended'] and row['expires'] > time.time(), 'expiresAt': int(row['expires'] * 1000)}

    def send_one(self, call_id, target, payload, sender):
        ident=str(uuid.uuid4());proof=secrets.token_hex(32)
        with self.db() as db:
            db.execute('DELETE FROM receipts WHERE expires < ?', (time.time()-86400,))
            db.execute('INSERT INTO receipts(id,call_id,subscriber,proof_hash,expires) VALUES (?,?,?,?,?)',
                (ident,call_id,target['id'],hashlib.sha256(proof.encode()).hexdigest(),time.time()+180))
        message={**payload,'receipt':{'id':ident,'proof':proof}}
        status=502
        try:
            destination=json.loads(target['payload'])
            # Existing clients retain the legacy envelope until their actual
            # active worker has advertised support, including null PushEvent.data.
            if destination.pop('declarative',False) is True:message=declarative_message(message)
            result=sender(destination,message,str(self.key))
            if type(result) is int: result=PushResponse(result)
            if not isinstance(result,PushResponse) or type(result.status) is not int or not 100 <= result.status <= 599:
                raise ValueError('Invalid provider status')
            status=result.status
            return result
        finally:
            with self.db() as db:db.execute('UPDATE receipts SET provider_status=? WHERE id=?',(status,ident))

    def receipt_record(self, db, value):
        """Delivery-specific capability; no owner cookie or caller data needed."""
        if not isinstance(value,dict):raise ValueError('Invalid receipt')
        ident=value.get('id');proof=value.get('proof')
        if not isinstance(ident,str) or str(uuid.UUID(ident))!=ident or not isinstance(proof,str) or not re.fullmatch(r'[0-9a-f]{64}',proof):raise ValueError('Invalid receipt')
        row=db.execute('SELECT r.proof_hash,r.expires AS receipt_expires,c.id AS call_id,c.ended,c.expires AS call_expires FROM receipts r JOIN calls c ON c.id=r.call_id WHERE r.id=?',(ident,)).fetchone()
        candidate=hashlib.sha256(proof.encode()).hexdigest()
        valid=hmac.compare_digest(candidate,row['proof_hash'] if row else '0'*64)
        if row is None or not valid or row['receipt_expires']<time.time():raise PermissionError('Invalid receipt')
        return row

    def receipt_status(self, value):
        with self.db() as db:row=self.receipt_record(db,value)
        return {'callId':row['call_id'],'active':not row['ended'] and row['call_expires']>time.time()}

    def receipt(self, value):
        if not isinstance(value,dict) or value.get('phase') not in ('presented','opened'):raise ValueError('Invalid receipt')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self.receipt_record(db,value)
            field=value['phase']  # restricted above; never interpolate arbitrary input
            db.execute(f'UPDATE receipts SET {field}=COALESCE({field},?) WHERE id=?',(time.time(),value['id']))
        return {'accepted':True}

    def deliver(self, ident, sender=None):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM calls WHERE id=? AND ended=0 AND notified=0 AND expires>?', (ident, time.time())).fetchone()
            if row is None: return {'sent': 0, 'failed': 0, 'skipped': True}
            db.execute('UPDATE calls SET notified=1 WHERE id=?', (ident,))
            targets = db.execute('SELECT id,payload FROM subscriptions').fetchall()
        if sender is None: sender = send_push
        payload = {'kind': 'incoming', 'id': ident, 'caller': row['caller'], 'simSlot': row['sim_slot'], 'device': row['device'], 'expiresAt': int(row['expires'] * 1000)}
        result = {'sent': 0, 'failed': 0, 'skipped': False}
        # One process claims the call, while a slow target must not delay all
        # other receiving devices. Each target has at most three attempts; no
        # new attempt starts after the retry budget or the real call expires.
        deadline=time.monotonic()+min(12.0,max(0.0,row['expires']-time.time()))
        def deliver_target(target):
            attempted=False
            delay=0.0
            for index in range(3):
                if delay:
                    if delay >= deadline-time.monotonic(): break
                    time.sleep(delay)
                if time.monotonic() >= deadline or not self.call(ident)['active']: break
                # Do not send a stale subscription after logout or replacement.
                with self.db() as db:
                    current=db.execute('SELECT payload FROM subscriptions WHERE id=?',(target['id'],)).fetchone()
                if current is None or current['payload'] != target['payload']: break
                attempted=True
                try: response=self.send_one(ident,target,payload,sender)
                except Exception: return 'failed'  # Configuration/unknown errors are not retried.
                status=response.status
                if 200 <= status < 300: return 'sent'
                if status in (404,410):
                    with self.db() as db:
                        db.execute('DELETE FROM subscriptions WHERE id=? AND payload=?',(target['id'],target['payload']))
                    return 'failed'
                if status not in (429,500,502,503,504): return 'failed'
                # RFC 8030 §8.4: throttling may be temporary. Honour the
                # provider's wait without outliving this call/retry budget.
                base_delay=1.0 if status==429 else 0.5
                delay=max(base_delay*(2**index),response.retry_after or 0.0)
            return 'failed' if attempted else None
        if targets:
            with ThreadPoolExecutor(max_workers=min(4,len(targets))) as pool:
                for outcome in pool.map(deliver_target,targets):
                    if outcome is not None: result[outcome]+=1
        # Persist the provider-facing outcome separately from the call row.
        # A call being claimed (notified=1) only proves ownership; this record
        # lets the status endpoint and later diagnosis distinguish zero targets,
        # successful provider acceptance, and delivery failures.
        self._record_notification_event('incoming', len(targets), result['sent'], result['failed'])
        return result

    def deliver_sms(self, message, sender=None):
        if not isinstance(message,dict) or message.get('kind')!='sms': raise ValueError('Invalid SMS notification')
        with self.db() as db: targets=db.execute('SELECT id,payload FROM subscriptions').fetchall()
        # SMS remains in the web history; Push is reserved for incoming calls.
        return {'sent':0,'failed':0,'subscriptions':len(targets),'disabled':True}

def send_push(target, payload, private_key):
    import requests
    from pywebpush import webpush, WebPushException
    class NoRedirects(requests.Session):
        def request(self, method, url, **kwargs):
            kwargs['allow_redirects'] = False
            return super().request(method, url, **kwargs)
    with NoRedirects() as session:
        # Direct egress is the default. A host-specific local proxy is optional
        # and must be verified on that host, never inherited from a migration
        # or unrelated process proxy settings.
        session.trust_env=False
        proxy=os.environ.get('ORIGINAL_SIM_PUSH_PROXY')
        if proxy:
            parsed=urlsplit(proxy)
            if parsed.scheme!='http' or parsed.hostname!='127.0.0.1' or not parsed.port or parsed.username or parsed.password or parsed.path not in ('','/') or parsed.query or parsed.fragment:raise ValueError('Invalid local push proxy')
            session.proxies={'https':proxy}
        try:
            expiry=payload.get('expiresAt')
            ttl=45 if not isinstance(expiry,(int,float)) else max(0,min(45,int(expiry / 1000 - time.time())))
            response = webpush(subscription_info=target, data=json.dumps(payload, ensure_ascii=False),
                vapid_private_key=private_key, vapid_claims={'sub': ORIGIN},
                ttl=ttl,
                headers={'Urgency': 'high', 'Topic': payload['id'].replace('-', '')}, timeout=3,
                requests_session=session)
            return provider_response(response)
        except WebPushException as error:
            return provider_response(error.response) if error.response is not None else PushResponse(502)
        except requests.RequestException:
            return PushResponse(502)


def browser_ice(turn_secret=None, now=None):
    """Owner-only, expiring coturn REST credentials; never return its master key.

    The relay can reach only the PBX, whose media remains DTLS-SRTP encrypted.
    Existing deployments without a relay keep their known STUN configuration.
    """
    result = {'iceServers': [{'urls': 'stun:8.138.218.226:19999'}], 'iceExpiresAtMs': 0}
    if turn_secret is None:
        return result
    if not isinstance(turn_secret, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', turn_secret):
        raise ValueError('Invalid private TURN configuration')
    expires = int(time.time() if now is None else now) + 86400
    username = str(expires) + ':original-card'
    credential = base64.b64encode(hmac.new(turn_secret.encode(), username.encode(), hashlib.sha1).digest()).decode()
    result['iceServers'].append({'urls': 'turn:8.138.218.226:19998?transport=tcp',
                                 'username': username, 'credential': credential})
    result['iceExpiresAtMs'] = expires * 1000
    return result


def handler(store, owner_hash, voice_password=None, turn_secret=None):
    attempts=[];attempt_lock=threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def setup(self):
            super().setup(); self.connection.settimeout(5)
        def reply(self, status, data, cookie=None):
            raw = json.dumps(data, ensure_ascii=False).encode();self.send_response(status)
            self.send_header('Content-Type', 'application/json');self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store');self.send_header('X-Content-Type-Options', 'nosniff')
            if cookie is not None:self.send_header('Set-Cookie',f'{SESSION_COOKIE}={cookie}; Path=/; Max-Age={SESSION_TTL}; Secure; HttpOnly; SameSite=Strict')
            try:
                self.end_headers();self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                # A browser closing an SSE/request connection is a normal
                # client lifecycle event; do not turn it into a service error
                # or attempt a second response after the socket is gone.
                return
        def cookie(self):
            try:
                values=self.headers.get_all('Cookie',[])
                if len(values)>1:return 'invalid'
                cookies=SimpleCookie();cookies.load(values[0] if values else '')
                return cookies[SESSION_COOKIE].value if SESSION_COOKIE in cookies else None
            except Exception:return 'invalid'
        def secure(self):
            if self.headers.get_all('X-Forwarded-Proto',[])!=['https'] or self.headers.get_all('X-Phone-Gateway',[])!=['1']:
                self.reply(403,{'error':'需要安全连接'});return False
            return True
        def authenticated(self):
            if not self.secure():return False
            self.session_token=self.cookie()
            if store.session(self.session_token,owner_hash):return True
            # An explicit invalid/logged-out cookie must not silently fall back
            # to browser-cached Basic credentials.
            if self.session_token is not None:self.reply(401,{'error':'请登录电话'});return False
            try:
                values=self.headers.get_all('Authorization',[])
                if len(values)!=1 or not values[0].startswith('Basic '):raise ValueError()
                user,password=base64.b64decode(values[0][6:],validate=True).decode().split(':',1)
                if user!='owner' or not hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(),owner_hash):raise ValueError()
                return True
            except (ValueError,UnicodeError):self.reply(401,{'error':'请登录电话'});return False
        def do_GET(self):
            if not self.authenticated(): return
            try:
                if self.path == '/session':
                    if not voice_password:self.reply(503,{});return
                    token=self.session_token or store.new_session(owner_hash)
                    self.reply(200,dict(username='remote',password=voice_password,sip_domain='works.caufo.me',
                                        **browser_ice(turn_secret)),cookie=token if not self.session_token else None);return
                elif self.path == '/ice': result = browser_ice(turn_secret)
                elif self.path == '/key': result = {'publicKey': store.public_key()}
                elif self.path == '/notification-status': result = store.notification_status()
                elif self.path == '/device-status': result = store.device_status()
                elif self.path.startswith('/call/'): result = store.call(self.path[len('/call/'):])
                else: self.reply(404, {});return
                self.reply(200, result)
            except ValueError: self.reply(400, {'error': '请求无效'})
            except Exception: self.reply(503, {'error': '来电提醒暂不可用'})
        def do_POST(self):
            if self.path in ('/receipt','/receipt-status','/login'):
                if not self.secure():return
            elif not self.authenticated():return
            try:
                if len(self.headers.get_all('Origin', [])) != 1 or self.headers.get_all('Origin', [])[0] not in ALLOWED_ORIGINS: self.reply(403, {});return
                lengths = self.headers.get_all('Content-Length', [])
                if self.headers.get_all('Content-Type', []) != ['application/json'] or self.headers.get('Transfer-Encoding') or \
                        len(lengths) != 1 or not lengths[0].isdigit() or not 1 <= int(lengths[0]) <= 8192: raise ValueError()
                data = json.loads(self.rfile.read(int(lengths[0])))
                if self.path == '/login':
                    with attempt_lock:
                        now=time.monotonic();attempts[:]=[t for t in attempts if t>now-60]
                        if len(attempts)>=10:self.reply(429,{'error':'尝试过于频繁，请稍后重试'});return
                        attempts.append(now)
                    if not isinstance(data,dict):raise ValueError()
                    password=data.get('password');user=data.get('username')
                    if user!='owner' or not isinstance(password,str) or len(password)>512 or not hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(),owner_hash):
                        self.reply(401,{'error':'账号或密码不正确'});return
                    self.reply(200,{'loggedIn':True},cookie=store.new_session(owner_hash));return
                elif self.path == '/logout':
                    store.logout(self.cookie())
                    if isinstance(data,dict) and data.get('endpoint'):store.unsubscribe(data['endpoint'])
                    self.reply(200,{'loggedIn':False},cookie='logged-out');return
                elif self.path == '/receipt': result = store.receipt(data)
                elif self.path == '/receipt-status': result = store.receipt_status(data)
                elif self.path == '/listen': result = store.listen(data)
                elif self.path == '/ready': result = store.ready(data)
                elif self.path == '/native/listen': result = store.listen(data,client='native')
                elif self.path == '/native/ready': result = store.ready(data,client='native')
                elif self.path == '/subscribe': result = store.subscribe(data)
                elif self.path == '/unsubscribe' and isinstance(data, dict): result = store.unsubscribe(data.get('endpoint'))
                else: self.reply(404, {});return
                self.reply(200, result)
            except PermissionError: self.reply(403, {'error': '请求无效'})
            except (ValueError, UnicodeError): self.reply(400, {'error': '请求无效'})
            except Exception: self.reply(503, {'error': '来电提醒暂不可用'})
    return Handler


def setup(folder):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    folder.mkdir(mode=0o700)
    key = ec.generate_private_key(ec.SECP256R1())
    data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    fd = os.open(folder / 'vapid.pem', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as out: out.write(data)
    Store(folder).public_key()


SOCKET = '/run/original-sim-incoming/notify.sock'


def notify_socket(store, path=SOCKET):
    """Only the local PBX UID/root can signal a call; no key sharing with PBX."""
    uid = pwd.getpwnam('asterisk').pw_uid
    listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
    listener.bind(path);os.chown(path,0,grp.getgrnam('asterisk').gr_gid);os.chmod(path,0o660);listener.listen(8)
    def run():
        while True:
            connection,_=listener.accept()
            try:
                connection.settimeout(2)
                _,peer_uid,_=struct.unpack('3i',connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                if peer_uid not in (0,uid): continue
                raw=b''
                while b'\n' not in raw and len(raw)<=1024:
                    chunk=connection.recv(1025-len(raw))
                    if not chunk: break
                    raw+=chunk
                if len(raw)>1024 or not raw.endswith(b'\n'): continue
                message=json.loads(raw)
                if message['action']=='route':
                    connection.sendall(json.dumps(store.route(message['channel'],message.get('client','web'))).encode()+b'\n');continue
                if message['action']=='end': store.end(message['channel'])
                elif message['action']=='sms':
                    # Kept as an explicit no-op for older AGI senders. SMS
                    # notifications are disabled; incoming-call Push remains.
                    connection.sendall(b'{"sent":0,"failed":0,"disabled":true}\n');continue
                elif message['action']=='start':
                    ident=store.start(message['channel'],message['caller'],message.get('simSlot'),message.get('pbxChannel'))
                    if ident:
                        subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'--state',str(store.folder),'deliver',ident],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True,start_new_session=True)
                else: continue
                connection.sendall(b'{"ok":true}\n')
            except Exception: pass
            finally: connection.close()
    threading.Thread(target=run,daemon=True,name='PBXNotify').start()
    return listener


def registered_remote_contact(contact,client='web'):
    if not valid_contact(contact,client):return False
    endpoint=client_profile(client)[2]
    result=subprocess.run(['/usr/sbin/asterisk','-rx','pjsip show aor '+endpoint],capture_output=True,text=True,timeout=2,check=True)
    return len(re.findall(r'^\s*contact\s*:\s*sip:'+re.escape(contact)+r'@',result.stdout,re.M))==1


def pbx_command(command):
    return subprocess.run(['/usr/sbin/asterisk','-rx',command],capture_output=True,
                          text=True,timeout=2,check=True).stdout


def recover_pending_remote(channel,contact,registered,pending,cli=pbx_command,client='web'):
    """Cancel only the stale unanswered client leg of this pending SIM call.

    Asterisk 20 concise output has 14 fields, with the unique ID last. Channel
    names come from that output, never an HTTP parameter. Refuse the SIM leg,
    observed answered calls and a different linked call or client branch. The
    final state/ownership checks and CLI request are consecutive, not an atomic
    PBX transaction. Dial() then uses the bounded incoming recovery route.
    """
    _,pattern,endpoint=client_profile(client)
    if not isinstance(channel,str) or not re.fullmatch(r'[0-9]{1,20}\.[0-9]{1,20}',channel) or \
            not valid_contact(contact,client):
        raise ValueError('Invalid pending ownership')
    if not pending(channel,contact) or not registered(contact):return False
    def channels():
        return [parts for line in cli('core show channels concise').splitlines()
                if len(parts:=line.split('!'))==14]
    def parent(rows):
        found=[r for r in rows if r[13]==channel and re.fullmatch(r'PJSIP/(?:gsmgateway|xiaomi-gateway)-[0-9a-f]{8}',r[0])]
        if len(found)!=1:return None
        row=found[0]
        return row if row[1]=='gsm-in' and row[4] in ('Ring','Ringing','Down') and row[5]=='Dial' else None
    def details(name):
        text=cli('core show channel '+name).split(' --   PBX   --',1)[0]
        values={}
        for key in ('Name','Type','UniqueID','LinkedID','State'):
            matches=re.findall(r'^\s*'+key+r':\s*([^\r\n]+)',text,re.M)
            if len(matches)!=1:return None
            values[key]=matches[0].strip()
        return values
    rows=channels();original=parent(rows)
    if original is None:return False
    target_pattern=r'PJSIP/'+re.escape(endpoint)+r'/sip:('+pattern+r')@[^\s&,]+,[0-9]+(?:,.*)?'
    def dial_owner(root,rows):
        target=re.fullmatch(target_pattern,root[6])
        if target:return root,target[1]  # Existing production single-web route.
        if root[6]!='Local/web@original-sim-client/n&Local/native@original-sim-client/n,45':return None
        owners=[]
        for row in rows:
            if not re.fullmatch(r'Local/'+client+r'@original-sim-client-[0-9a-f]{8};2',row[0]):continue
            target=re.fullmatch(target_pattern,row[6])
            if row[1]!='original-sim-client' or row[5]!='Dial' or not target or row[4] not in ('Ring','Ringing','Down'):continue
            info=details(row[0])
            if info and info['Name']==row[0] and info['Type']=='Local' and info['LinkedID']==channel and info['UniqueID']==row[13]:
                owners.append((row,target[1]))
        return owners[0] if len(owners)==1 else None
    owned=dial_owner(original,rows)
    if owned is None or owned[1]==contact:return False
    owner=owned[0]
    peers=[]
    for row in rows:
        if not re.fullmatch(r'PJSIP/'+re.escape(endpoint)+r'-[0-9a-f]{8}',row[0]):continue
        info=details(row[0])
        if info and info['Name']==row[0] and info['Type']=='PJSIP' and info['LinkedID']==channel:
            if row[4] not in ('Ring','Ringing','Down') or not re.fullmatch(r'(?:Ring|Ringing|Down) \([0-9]+\)',info['State']):return False
            peers.append((row,info))
    if len(peers)!=1:return False
    peer,identity=peers[0]
    latest=channels();current=parent(latest)
    if current is None or current[0]!=original[0] or current[6]!=original[6]:return False
    fresh_owner=dial_owner(current,latest)
    if fresh_owner is None or fresh_owner[0][0]!=owner[0] or fresh_owner[0][13]!=owner[13] or fresh_owner[0][6]!=owner[6]:return False
    if not any(r[0]==peer[0] and r[13]==peer[13] and r[4] in ('Ring','Ringing','Down') for r in latest):return False
    fresh=details(peer[0])
    if fresh!=identity or not pending(channel,contact) or not registered(contact):return False
    cli('channel request hangup '+peer[0])
    return True


def recover_pending_safely(store,channel,contact,client='web'):
    try:
        registered,_=store.receiving_callbacks(client)
        recover_pending_remote(channel,contact,registered,lambda ch,c:store.pending_contact(ch,c,client),client=client)
    except Exception as error:
        # No caller, contact, credential or CLI output in the service log.
        print(json.dumps({'phase':'incoming-recovery-check-failed','errorType':type(error).__name__}),file=sys.stderr)


def pbx_rpc(message):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(2);client.connect(SOCKET);client.sendall(json.dumps(message).encode()+b'\n')
        raw=b''
        while not raw.endswith(b'\n') and len(raw)<1024:
            chunk=client.recv(1024-len(raw))
            if not chunk:break
            raw+=chunk
        if not raw.endswith(b'\n'):raise ValueError('Incomplete PBX response')
        return json.loads(raw)


def wait_ready(channel,rpc=pbx_rpc,clock=time.monotonic,sleep=time.sleep,limit=45,client='web'):
    client_profile(client)
    deadline=clock()+limit
    while True:
        result=rpc({'action':'route','channel':channel,**({'client':client} if client!='web' else {})});mode=result.get('mode')
        if mode not in ('legacy','expired','ready','wait'):raise ValueError('Unknown routing state')
        remaining=deadline-clock()
        if remaining<=0:return {'mode':'expired','left':0}
        if mode!='wait':
            if mode=='ready' and not valid_contact(result.get('contact'),client):raise ValueError('Invalid contact')
            if mode=='ready' and client=='native' and not valid_call_identity(result.get('callId')):
                raise ValueError('Invalid incoming call identity')
            left=result.get('left',int(remaining))
            if type(left) is not int or left<1:raise ValueError('Invalid remaining ringing time')
            return {**result,'left':max(1,min(left,int(remaining)))}
        sleep(min(.25,remaining))


def agi_set(name,value):
    allowed=re.fullmatch(r'[a-z0-9]+',str(value)) or (name=='REMOTE_READY_CONTACT' and valid_contact(value,'native')) or \
            (name=='REMOTE_READY_CALL_ID' and valid_call_identity(value))
    if not re.fullmatch(r'[A-Z_]+',name) or not allowed:raise ValueError('Invalid AGI variable')
    print('SET VARIABLE '+name+' '+str(value),flush=True)
    if not sys.stdin.readline(4097).startswith('200 result=1'):raise ValueError('AGI variable rejected')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=DEFAULT_STATE)
    parser.add_argument('action', choices=['setup', 'serve', 'agi-start', 'agi-end', 'agi-await', 'deliver'])
    parser.add_argument('identity', nargs='?')
    parser.add_argument('--client',choices=['web','native'],default='web')
    parser.add_argument('--credentials', type=Path, default=Path('/opt/smsgate-private/dashboard-state/credentials.json'))
    args = parser.parse_args()
    if args.action == 'setup': setup(args.state);return
    if args.action in ('agi-start','agi-end','agi-await'):
        env={}
        for i in range(128):
            line=sys.stdin.readline(4097)
            if len(line)>4096: raise ValueError('AGI input too long')
            if line in ('\n','\r\n',''): break
            key,_,value=line.strip().partition(': ');env[key]=value
        else: raise ValueError('AGI input limit')
        if args.action=='agi-await':
            result=wait_ready(args.identity,client=args.client)
            if result.get('contact'):agi_set('REMOTE_READY_CONTACT',result['contact'])
            if result.get('callId'):agi_set('REMOTE_READY_CALL_ID',result['callId'])
            agi_set('REMOTE_READY_LEFT',result['left'])
            agi_set('REMOTE_READY_MODE',result['mode'])
        else:
            message={'action':'end','channel':args.identity} if args.action=='agi-end' else {'action':'start','channel':env.get('agi_uniqueid',''),'caller':env.get('agi_callerid',''),'pbxChannel':env.get('agi_channel',''),'simSlot':int(args.identity) if args.identity in ('1','2') else None}
            if pbx_rpc(message)!={'ok':True}:raise ValueError('PBX notification not accepted')
            if args.action=='agi-start':
                # These variables belong to this incoming channel. They survive
                # browser-leg retries without reading the outgoing selector.
                device=incoming_device(message['pbxChannel'])
                agi_set('INCOMING_DEVICE',device or 'unknown')
                agi_set('INCOMING_SIM',message['simSlot'] or 'unknown')
        return
    store = Store(args.state)
    if args.action == 'serve':
        # Fail at service startup when the durable VAPID key is missing or
        # malformed.  Otherwise the daemon appears healthy while /key returns
        # a generic notification error only after a user presses the button.
        store.public_key()
        store.contact_registered=registered_remote_contact
        store.native_contact_registered=lambda contact:registered_remote_contact(contact,'native')
        p = args.credentials
        if p.is_symlink() or p.stat().st_mode & 0o077 or p.stat().st_uid != os.getuid(): raise ValueError('Private credentials required')
        credentials=json.loads(p.read_text());owner_hash=credentials['owner_hash']
        listener=notify_socket(store)
        try:
            with ThreadPoolExecutor(max_workers=1,thread_name_prefix='PendingRecovery') as recovery:
                store.retry_pending=lambda channel,contact:recovery.submit(recover_pending_safely,store,channel,contact)
                store.retry_native_pending=lambda channel,contact:recovery.submit(recover_pending_safely,store,channel,contact,'native')
                with ThreadingHTTPServer(('127.0.0.1', 18903), handler(store, owner_hash, credentials['voice_password'], credentials.get('turn_secret'))) as server: server.serve_forever()
        finally: listener.close()
    elif args.action == 'deliver':
        result = store.deliver(args.identity)
        print(json.dumps(result))



if __name__ == '__main__':
    try: main()
    except Exception as error:
        # Error identity only; never expose keys, endpoints or caller metadata.
        print(json.dumps({"phase":"incoming-service-failed","errorType":type(error).__name__,"errno":getattr(error,"errno",None)}),file=sys.stderr)
        sys.exit(1)
