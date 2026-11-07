"""Offline tests. Fake phone transport only; never contacts a SIM or sends SMS."""
import base64
from contextlib import redirect_stdout
import hashlib
from http.server import ThreadingHTTPServer
import io
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from unittest import mock

import sms_dashboard as m

ENCRYPTED_SENDER = '$aes-256-cbc/pbkdf2-sha1/v2$i=300000$/+7dzLuqmYh3ZlVEMyIRAA==$ABEiM0RVZneImaq7zN3u/w==$plTIDz1yk5d6CEud4jBMkw=='
ENCRYPTED_TEXT = '$aes-256-cbc/pbkdf2-sha1/v2$i=300000$/+7dzLuqmYh3ZlVEMyIRAA==$ABEiM0RVZneImaq7zN3u/w==$/TLHWPHAqjts3laShvsXkmnHE9iEWRnWOVK6Chkg1uE='


def message():
    return {'id': str(uuid.uuid4()), 'phone': '+8613800000000', 'text': 'TEST', 'sim': 1}


def reply(ident, state='Pending'):
    return {'id': ident, 'state': state, 'recipients': [{'state': state, 'phoneNumber': 'PRIVATE'}],
            'textMessage': {'text': 'PRIVATE'}}


class FakeAPI:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def call(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if self.fail: raise m.ConsoleError('Connection failed.')
        if path == '/health': return {'status': 'pass'}
        if path == '/': return {'status': 'ok', 'model': 'PRIVATE'}
        if path.startswith('/inbox'):
            return [{'sender': 'OWNER', 'contentPreview': 'preview', 'ac': 'PRIVATE', 'createdAt': 'date'}]
        return reply(payload['id'] if payload else path.split('/')[-1], 'Pending' if payload else 'Sent')


class Transport:
    def __init__(self, raw): self.raw, self.calls = raw, []
    def open(self, request, timeout):
        self.calls.append(request)
        return io.BytesIO(self.raw)


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'requests.sqlite3'
        self.api = FakeAPI()
        self.gateway = m.Gateway(self.db, self.api)

    def tearDown(self): self.tmp.cleanup()

    def test_history_reads_all_pages_and_never_retries_or_persists_bodies(self):
        from urllib.parse import urlsplit, parse_qs
        incoming = [{'id':'in'+str(i), 'sender':'13800000000', 'contentPreview':'incoming body '+str(i),
                     'createdAt':'2026-10-17T00:00:00Z', 'simNumber':1} for i in range(43)]
        sent = [{'id':str(uuid.uuid4()), 'createdAt':'2026-10-16T00:00:00Z', 'simNumber':1,
                 'recipients':[{'phoneNumber':'+8613800000000','state':'Sent'}],
                 'textMessage':{'text':'outgoing body '+str(i)},'state':'Sent'} for i in range(23)]
        calls=[]
        def api(method,path,payload=None):
            self.assertEqual(method,'GET');self.assertIsNone(payload)
            kind=urlsplit(path).path.split('/')[-1];query=parse_qs(urlsplit(path).query);calls.append((kind,query))
            rows=incoming if kind=='inbox' else sent;offset=int(query['offset'][0]);return rows[offset:offset+20]
        self.api.call=api;result=self.gateway.history();all_rows=list(result['items'])
        while result['nextCursor']:
            result=self.gateway.history(result['nextCursor']);all_rows+=result['items']
        self.assertEqual(len(all_rows),66);self.assertEqual(len({row['id'] for row in all_rows}),66)
        self.assertEqual(len({q['before'][0] for _,q in calls}),1)
        self.assertEqual([kind for kind,_ in calls],['inbox','sent','inbox','sent','inbox'])
        self.assertEqual(len({row['threadKey'] for row in all_rows}),1)
        self.assertNotIn(b'incoming body',self.db.read_bytes());self.assertNotIn(b'outgoing body',self.db.read_bytes())
        self.assertEqual(self.gateway.recent(),[])

    def test_history_keeps_sim_identity_unknown_slots_and_unavailable_content(self):
        def api(method,path,payload=None):
            if '/inbox?' in path:
                return [{'id':'in1','sender':'10010','contentPreview':'hello','createdAt':'2026-10-16T00:00:00Z','simNumber':1},
                        {'id':'in2','sender':'10010','contentPreview':'other slot','createdAt':'2026-10-16T00:00:00Z','simNumber':2}]
            return [{'id':str(uuid.uuid4()),'createdAt':'2026-10-17T00:00:00Z','isHashed':True,'recipients':[{'phoneNumber':'hashed','state':'Sent'}]},
                    {'id':str(uuid.uuid4()),'createdAt':'2026-10-17T00:00:00Z','recipients':[{'phoneNumber':'10010','state':'Failed'}], 'textMessage':{'text':'unknown SIM'}}]
        self.api.call=api;rows=self.gateway.history()['items']
        self.assertEqual(len({row['threadKey'] for row in rows}),4)
        missing=next(row for row in rows if row['contentAvailable'] is False)
        self.assertEqual(missing['sender'],'未知号码');self.assertEqual(missing['contentPreview'],'');self.assertIsNone(missing['simNumber'])
        self.assertIsNone(next(row for row in rows if row['contentPreview']=='unknown SIM')['simNumber'])
        self.assertNotIn('hashed',json.dumps(rows))

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'Encrypted history needs cryptography')
    def test_history_decrypts_received_and_sent_without_plaintext_journal(self):
        def api(method,path,payload=None):
            common={'id':'fixture','createdAt':'2026-10-17T00:00:00Z','isEncrypted':True,'simNumber':2}
            if '/inbox?' in path:return [dict(common,sender=ENCRYPTED_SENDER,contentPreview=ENCRYPTED_TEXT)]
            return [dict(common,recipients=[{'phoneNumber':ENCRYPTED_SENDER,'state':'Delivered'}],textMessage={'text':ENCRYPTED_TEXT})]
        self.api.call=api
        gateway=m.Gateway(self.db,self.api,inbox_cipher=m.InboxCipher('test-only-inbox-passphrase'))
        rows=gateway.history()['items'];self.assertEqual({row['sender'] for row in rows},{'10010'})
        self.assertEqual({row['contentPreview'] for row in rows},{'余额测试😀'})
        self.assertEqual(len({row['threadKey'] for row in rows}),1)
        self.assertNotIn('余额测试'.encode(),self.db.read_bytes())

    def test_history_rejects_bad_cursors_before_any_transport(self):
        def cursor(value):return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
        for value in ['', '!', 'a'*513, cursor({'inbox':True,'sent':0,'before':'2026-10-17T00:00:00Z'}),
                      cursor({'inbox':-1,'sent':0,'before':'2026-10-17T00:00:00Z'}),
                      cursor({'inbox':0,'sent':0,'before':'2026-10-17'}),
                      cursor({'inbox':0,'sent':0,'before':'2026-10-17T00:00:00Z','device':'foreign'})]:
            with self.subTest(value=value),self.assertRaises(m.ConsoleError) as error:self.gateway.history(value)
            self.assertEqual(error.exception.status,400)
        self.assertEqual(self.api.calls,[])

    def test_history_transport_is_read_only_pinned_and_rejects_injection(self):
        from urllib.parse import urlsplit,parse_qs,quote
        api=m.PrivateAPI('user','fixture','abcdefghijklmnopqrstu',opener=Transport(b'[]'))
        path='/history/sent?offset=20&before='+quote('2026-10-17T00:00:00+00:00',safe='')
        endpoint,payload=api.endpoint('GET',path,None);q=parse_qs(urlsplit(endpoint).query)
        self.assertEqual(urlsplit(endpoint).path,'/api/3rdparty/v1/messages');self.assertIsNone(payload)
        self.assertEqual(q['deviceId'],['abcdefghijklmnopqrstu']);self.assertEqual(q['offset'],['20']);self.assertEqual(q['includeContent'],['true'])
        for method,invalid in [('POST',path),('GET',path+'&deviceId=foreign'),('GET',path.replace('20','1000001',1)),('GET','/history/sent?offset=0&before=https://evil.test')]:
            with self.subTest(path=invalid),self.assertRaises(m.ConsoleError):api.endpoint(method,invalid,None)

    def test_history_recipient_order_does_not_change_message_identity(self):
        recipients=[{'phoneNumber':'10010','state':'Sent'},{'phoneNumber':'+8613800000000','state':'Failed'}]
        record={'id':'fixed','createdAt':'2026-10-17T00:00:00Z','simNumber':1,'recipients':recipients,'textMessage':{'text':'fixture'}}
        self.api.call=lambda method,path,payload=None:[] if '/inbox?' in path else [record]
        before={row['sender']:row['id'] for row in self.gateway.history()['items']}
        recipients.reverse()
        self.assertEqual(before,{row['sender']:row['id'] for row in self.gateway.history()['items']})

    def test_history_rejects_wrong_device_even_after_pinned_upstream_query(self):
        self.api.device_id='abcdefghijklmnopqrstu'
        self.api.call=lambda method,path,payload=None:[] if '/inbox?' in path else [{'id':'other','deviceId':'foreign'}]
        with self.assertRaises(m.ConsoleError):self.gateway.history()

    def test_history_http_requires_auth_and_rejects_duplicate_or_foreign_query(self):
        import http.client
        self.api.call=lambda *args:[]
        server=ThreadingHTTPServer(('127.0.0.1',0),m.handler(self.gateway,hashlib.sha256(b'fixture').hexdigest(),'http://phone.invalid'))
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=3)
        auth={'Authorization':'Basic '+base64.b64encode(b'owner:fixture').decode()}
        try:
            for path,headers,status in [('/api/messages',{},401),('/api/messages',auth,200),('/api/messages?cursor=a&cursor=b',auth,400),('/api/messages?deviceId=other',auth,400)]:
                conn.request('GET',path,headers=headers);res=conn.getresponse();raw=res.read();self.assertEqual(res.status,status)
                self.assertEqual(res.getheader('Cache-Control'),'no-store')
                if status==200:self.assertEqual(json.loads(raw),{'items':[],'nextCursor':None})
        finally:conn.close();server.shutdown();server.server_close();thread.join(3)

    def test_history_missing_metadata_is_not_fabricated_from_other_fields(self):
        self.api.call=lambda *args:[{'id':'old','sender':'10010','contentPreview':'old'}]
        with self.assertRaises(m.ConsoleError) as error:self.gateway.history()
        self.assertEqual(error.exception.status,503)

    def test_phone_cookie_is_shared_revocable_and_https_only(self):
        import sqlite3, time, http.client
        owner = hashlib.sha256(b'owner-test').hexdigest(); token = 'a'*64
        sessions = Path(self.tmp.name)/'sessions.sqlite3'
        with sqlite3.connect(sessions) as db:
            db.execute('CREATE TABLE sessions(token_hash TEXT PRIMARY KEY, owner_hash TEXT, expires REAL)')
            db.execute('INSERT INTO sessions VALUES(?,?,?)', (hashlib.sha256(token.encode()).hexdigest(),owner,time.time()+60))
        self.assertTrue(m.phone_session_valid('__Host-original-card='+token,owner,sessions))
        self.assertFalse(m.phone_session_valid('__Host-original-card='+'b'*64,owner,sessions))
        self.assertFalse(m.phone_session_valid('__Host-original-card='+token,'0'*64,sessions))
        server=ThreadingHTTPServer(('127.0.0.1',0),m.handler(self.gateway,owner,'https://phone.invalid',session_db=sessions))
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        connection=http.client.HTTPConnection('127.0.0.1',server.server_address[1],timeout=3)
        try:
            for proto,marker,expected in [('https','1',200),('http','1',401),('https','',401)]:
                connection.request('GET','/api/new-id',headers={'Cookie':'__Host-original-card='+token,'X-Forwarded-Proto':proto,'X-Phone-Gateway':marker})
                response=connection.getresponse();response.read();self.assertEqual(response.status,expected)
                if marker=='1':self.assertIsNone(response.getheader('WWW-Authenticate'))
            connection.request('GET','/api/new-id',headers={'Cookie':'__Host-original-card=logged-out','X-Forwarded-Proto':'https','X-Phone-Gateway':'1','Authorization':'Basic '+base64.b64encode(b'owner:owner-test').decode()})
            response=connection.getresponse();response.read();self.assertEqual(response.status,401)
            with sqlite3.connect(sessions) as db:db.execute('UPDATE sessions SET expires=0')
            self.assertFalse(m.phone_session_valid('__Host-original-card='+token,owner,sessions))
            with sqlite3.connect(sessions) as db:db.execute('DELETE FROM sessions')
            self.assertFalse(m.phone_session_valid('__Host-original-card='+token,owner,sessions))
            self.assertEqual(self.api.calls,[])
        finally:
            connection.close();server.shutdown();server.server_close();thread.join(3)

    def test_duplicate_after_restart_never_sends_twice(self):
        msg = message()
        first = self.gateway.send(msg)
        again = m.Gateway(self.db, self.api).send(msg)
        self.assertEqual(first, again)
        self.assertEqual(len(self.api.calls), 1)
        self.assertNotIn('PRIVATE', json.dumps(first))
        self.assertNotIn('TEST', self.db.read_bytes().decode(errors='ignore'))

    def test_id_conflict_does_not_send(self):
        msg = message()
        self.gateway.send(msg)
        msg['text'] = 'other'
        with self.assertRaises(m.ConsoleError) as caught: self.gateway.send(msg)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.api.calls), 1)

    def test_timeout_stays_unknown_and_reconciles_without_retry(self):
        msg = message()
        self.api.fail = True
        self.assertEqual(self.gateway.send(msg)['phase'], 'unknown')
        self.api.fail = False
        self.assertEqual(self.gateway.send(msg)['phase'], 'unknown')
        self.assertEqual(len(self.api.calls), 1)
        self.assertEqual(self.gateway.status(msg['id'])['recipient_state'], 'Sent')
        self.assertEqual([x[0] for x in self.api.calls], ['POST', 'GET'])

    def test_durable_reservation_survives_lost_result(self):
        msg = message()
        payload = m.send_payload(msg)
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with self.gateway.db() as db:
            db.execute('INSERT INTO requests VALUES (?, ?, ?, NULL, ?)', (msg['id'], digest, 'submitting', 'date'))
        self.assertEqual(self.gateway.send(msg)['phase'], 'submitting')
        self.assertEqual(self.api.calls, [])

    def test_concurrent_same_id_reserves_one_rpc(self):
        entered, release = threading.Event(), threading.Event()
        original = self.api.call
        def delayed(*args):
            entered.set()
            if not release.wait(3): raise AssertionError('test synchronization failed')
            return original(*args)
        self.api.call = delayed
        msg = message()
        results = []
        thread = threading.Thread(target=lambda: results.append(self.gateway.send(msg)))
        thread.start()
        self.assertTrue(entered.wait(2))
        try:
            duplicate = m.Gateway(self.db, self.api).send(msg)
            self.assertEqual(duplicate['phase'], 'submitting')
        finally:
            release.set(); thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.api.calls), 1)

    def test_invalid_inputs_never_reserve_or_send(self):
        for patch in ({'phone': '10086'}, {'text': '😀' * 36}, {'text': ''}, {'sim': True},
                      {'id': '../bad'}, {'extra': 'field'}, {'text': '\ud800'}):
            msg = dict(message(), **patch)
            with self.assertRaises(m.ConsoleError): self.gateway.send(msg)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.gateway.recent(), [])

    def test_inbox_filters_non_ui_fields(self):
        result = self.gateway.inbox()
        self.assertNotIn('PRIVATE', json.dumps(result))

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'Encrypted inbox needs cryptography')
    def test_inbox_decrypts_independent_node_vectors_without_persisting_plaintext(self):
        cipher = m.InboxCipher('test-only-inbox-passphrase')
        self.api.call = lambda *args: [{'sender':ENCRYPTED_SENDER, 'contentPreview':ENCRYPTED_TEXT,
                                      'isEncrypted':True, 'createdAt':'date', 'private':'PRIVATE'}]
        gateway = m.Gateway(self.db, self.api, inbox_cipher=cipher)
        self.assertEqual(gateway.inbox(), [{'sender':'10010', 'contentPreview':'余额测试😀', 'createdAt':'date'}])
        self.assertNotIn('余额测试'.encode(), self.db.read_bytes())

    def test_encrypted_inbox_requires_configured_key_and_never_displays_ciphertext(self):
        self.api.call = lambda *args: [{'sender':ENCRYPTED_SENDER,'isEncrypted':True}]
        with self.assertRaises(m.ConsoleError) as caught: self.gateway.inbox()
        self.assertNotIn(ENCRYPTED_SENDER, str(caught.exception))

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'Encrypted inbox needs cryptography')
    def test_inbox_wrong_key_malformed_formats_and_work_factors_fail_closed(self):
        cipher = m.InboxCipher('test-only-inbox-passphrase')
        for value in (ENCRYPTED_SENDER.replace('300000', '999999999'),
                      ENCRYPTED_SENDER.replace('v2', 'v3'), ENCRYPTED_SENDER+'$extra',
                      '$aes-256-cbc/pbkdf2-sha1/v2$i=300000$AA==$AA==$AA==',
                      ENCRYPTED_SENDER[:-3]+'!!!'):
            with self.assertRaises(m.ConsoleError) as caught: cipher.decrypt(value)
            self.assertNotIn(value, str(caught.exception))
        with self.assertRaises(m.ConsoleError): m.InboxCipher('wrong-test-passphrase').decrypt(ENCRYPTED_SENDER)

    def test_only_authorized_service_shortcode_is_permitted(self):
        msg = dict(message(), phone='10010')
        self.assertEqual(m.send_payload(msg)['phoneNumbers'], ['10010'])
        for number in ('10086', '10001', '10690000', '10010 ', '+10010', '010010'):
            with self.assertRaises(m.ConsoleError): m.send_payload(dict(msg, phone=number))
        self.assertEqual(self.api.calls, [])

    def test_health_preserves_warning_and_does_not_claim_delivery(self):
        for status in ('pass', 'warn', 'fail'):
            self.api.call = lambda method, path, status=status: {'status': status if path == '/health' else 'ok', 'private': 'PRIVATE'}
            result = self.gateway.health()
            self.assertEqual(result['phone_health'], status)
            self.assertEqual(result['sms_delivery'], 'not_verified')
            self.assertEqual(result['phone_authentication'], 'verified')
            self.assertNotIn('PRIVATE', json.dumps(result))

    def test_invalid_health_response_is_not_reported_as_healthy(self):
        for value in ({'status': 'ok'}, [], None):
            self.api.call = lambda *args, value=value: value
            with self.assertRaises(m.ConsoleError): self.gateway.health()

    def test_health_requires_authenticated_endpoint(self):
        def unauthenticated(method, path):
            if path == '/health': return {'status': 'pass'}
            raise m.ConsoleError('Phone API HTTP 401; response body withheld.', 401)
        self.api.call = unauthenticated
        with self.assertRaises(m.ConsoleError) as caught: self.gateway.health()
        self.assertEqual(caught.exception.status, 401)

    def test_health_rejects_invalid_authenticated_response(self):
        for value in ({'status': 'pass'}, [], None):
            self.api.call = lambda method, path, value=value: {'status': 'pass'} if path == '/health' else value
            with self.assertRaises(m.ConsoleError): self.gateway.health()

    def test_check_cli_authenticates_without_messages_or_journal(self):
        state = Path(self.tmp.name) / 'private-state'
        state.mkdir(mode=0o700)
        credentials = state / 'credentials.json'
        credentials.write_text(json.dumps({'phone_user':'sms', 'phone_password':'FAKE', 'owner_hash':'FAKE'}))
        credentials.chmod(0o600)
        output = io.StringIO()
        args = ['sms_dashboard.py', '--state-dir', str(state), 'check']
        with mock.patch.object(m, 'PhoneAPI', return_value=self.api), mock.patch.object(m.sys, 'argv', args), redirect_stdout(output):
            self.assertEqual(m.main(), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['phone_authentication'], 'verified')
        self.assertEqual(self.api.calls, [('GET','/health',None), ('GET','/',None)])
        self.assertFalse((state/'requests.sqlite3').exists())
        self.assertNotIn('FAKE', output.getvalue())

    def test_unknown_ids_are_not_queried(self):
        with self.assertRaises(m.ConsoleError) as caught: self.gateway.status(str(uuid.uuid4()))
        self.assertTrue(caught.exception.not_submitted)
        self.assertEqual(self.api.calls, [])

    def test_upstream_missing_status_is_not_proof_of_non_submission(self):
        msg = message()
        self.gateway.send(msg)
        def unavailable(*args): raise m.ConsoleError('Phone API HTTP 404.', 404)
        self.api.call = unavailable
        with self.assertRaises(m.ConsoleError) as caught: self.gateway.status(msg['id'])
        self.assertFalse(caught.exception.not_submitted)
        self.assertEqual(self.gateway.recent()[0]['phase'], 'accepted')

    def test_transport_is_local_and_does_not_follow_redirects(self):
        transport = Transport(b'{"status":"pass"}')
        api = m.PhoneAPI('sms', 'secret', opener=transport)
        api.call('GET', '/health')
        self.assertEqual(transport.calls[0].full_url, 'http://127.0.0.1:18084/health')
        with self.assertRaises(m.ConsoleError): api.call('POST', 'https://evil.example/', {})
        with self.assertRaises(m.ConsoleError): m.NoRedirect().redirect_request(None)
        self.assertEqual(len(transport.calls), 1)

    def test_usb_restore_precedes_http_and_targets_one_device(self):
        mapping = 'test-device tcp:18084 tcp:8080\n'
        responses = [subprocess.CompletedProcess([], 0, ''),
                     subprocess.CompletedProcess([], 0, ''),
                     subprocess.CompletedProcess([], 0, mapping)]
        events = []
        def run(command, **kwargs):
            events.append(('adb', command))
            return responses.pop(0)
        transport = Transport(b'{"status":"pass"}')
        original = transport.open
        def open_http(*args, **kwargs):
            events.append(('http', None))
            return original(*args, **kwargs)
        transport.open = open_http
        api = m.PhoneAPI('sms', 'FAKE', opener=transport,
                         forwarder=m.USBForward('/fake/adb', 'test-device', runner=run))
        self.assertEqual(api.call('GET', '/health')['status'], 'pass')
        self.assertEqual([e[0] for e in events], ['adb', 'adb', 'adb', 'http'])
        self.assertEqual(events[1][1], ['/fake/adb', '-P', '5038', '-s', 'test-device',
                                      'forward', '--no-rebind', 'tcp:18084', 'tcp:8080'])

    def test_usb_existing_rule_is_preserved_and_restore_race_is_accepted(self):
        mapping = 'test-device tcp:18084 tcp:8080\n'
        complete = lambda stdout='', code=0: subprocess.CompletedProcess([], code, stdout)
        for responses, count in (([complete(mapping)], 1),
                                 ([complete(), complete(code=1), complete(mapping)], 3)):
            run = mock.Mock(side_effect=responses)
            transport = Transport(b'{"status":"pass"}')
            api = m.PhoneAPI('sms', 'FAKE', opener=transport,
                             forwarder=m.USBForward('/fake/adb', 'test-device', runner=run))
            api.call('GET', '/health')
            self.assertEqual(run.call_count, count)
            self.assertEqual(len(transport.calls), 1)

    def test_usb_foreign_mapping_rejects_before_http_and_survives_restart(self):
        for mapping in ('other-device tcp:18084 tcp:8080\n', 'test-device tcp:18084 tcp:9999\n'):
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, mapping))
            transport = Transport(b'{}')
            api = m.PhoneAPI('sms', 'FAKE', opener=transport,
                             forwarder=m.USBForward('/fake/adb', 'test-device', runner=run))
            gateway = m.Gateway(self.db, api)
            msg = message()
            first = gateway.send(msg)
            self.assertEqual(first['phase'], 'rejected')
            reopened = m.Gateway(self.db, api)
            self.assertEqual(reopened.status(msg['id']), first)
            self.assertEqual(reopened.send(msg), first)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(transport.calls, [])

    def test_usb_timeout_or_missing_device_is_safe_before_http(self):
        for effect in (subprocess.TimeoutExpired('adb', 5),
                       [subprocess.CompletedProcess([], 0, ''),
                        subprocess.CompletedProcess([], 1, ''),
                        subprocess.CompletedProcess([], 0, '')]):
            run = mock.Mock(side_effect=effect)
            transport = Transport(b'{}')
            api = m.PhoneAPI('sms', 'FAKE', opener=transport,
                             forwarder=m.USBForward('/fake/adb', 'test-device', runner=run))
            self.assertEqual(m.Gateway(self.db, api).send(message())['phase'], 'rejected')
            self.assertEqual(transport.calls, [])

    def test_http_timeout_after_usb_check_is_unknown_without_resend(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, 'test-device tcp:18084 tcp:8080\n'))
        transport = mock.Mock()
        transport.open.side_effect = TimeoutError('FAKE')
        api = m.PhoneAPI('sms', 'FAKE', opener=transport,
                         forwarder=m.USBForward('/fake/adb', 'test-device', runner=run))
        gateway = m.Gateway(self.db, api)
        msg = message()
        self.assertEqual(gateway.send(msg)['phase'], 'unknown')
        self.assertEqual(m.Gateway(self.db, api).send(msg)['phase'], 'unknown')
        self.assertEqual(transport.open.call_count, 1)
        self.assertEqual(run.call_count, 1)

    def test_private_server_pins_device_and_uses_only_own_loopback(self):
        device = 'abcdefghijklmnopqrstu'
        msg = message()
        payload = dict(m.send_payload(msg), deviceId='untrusted-selection')
        transport = Transport(json.dumps(reply(msg['id'])).encode())
        api = m.PrivateAPI('account', 'FAKE', device, opener=transport)
        api.call('POST', '/message', payload)
        request = transport.calls[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:18790/api/3rdparty/v1/messages')
        self.assertEqual(json.loads(request.data)['deviceId'], device)
        self.assertEqual(payload['deviceId'], 'untrusted-selection')
        api.call('GET', '/message/' + msg['id'])
        self.assertTrue(transport.calls[1].full_url.endswith('/messages/' + msg['id']))
        api.call('GET', '/inbox?type=SMS&limit=20')
        query = m.urllib.parse.parse_qs(m.urllib.parse.urlsplit(transport.calls[2].full_url).query)
        self.assertEqual(query, {'type':['SMS'], 'limit':['20'], 'deviceId':[device]})
        with self.assertRaises(m.ConsoleError): api.call('GET', 'https://other.example/', None)
        with self.assertRaises(m.ConsoleError): api.call('POST', '/health', {})
        self.assertEqual(len(transport.calls), 3)

    def test_private_health_verifies_account_registration_without_claiming_phone_online(self):
        device = 'abcdefghijklmnopqrstu'
        responses = [io.BytesIO(b'{"status":"pass"}'),
                     io.BytesIO(json.dumps([{'id':device, 'lastSeen':'2000-01-01', 'private':'PRIVATE'}]).encode())]
        transport = mock.Mock()
        transport.open.side_effect = responses
        api = m.PrivateAPI('account', 'FAKE', device, opener=transport)
        result = m.connection_summary(api)
        self.assertEqual(result['platform_authentication'], 'verified')
        self.assertEqual(result['selected_device_registration'], 'verified')
        self.assertEqual(result['phone_online'], 'not_verified')
        self.assertEqual(result['sms_delivery'], 'not_verified')
        self.assertNotIn('phone_authentication', result)
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual([c.args[0].full_url for c in transport.open.call_args_list],
                         ['http://127.0.0.1:18790/health', 'http://127.0.0.1:18790/api/3rdparty/v1/devices'])

    def test_private_service_number_bypasses_only_mobile_number_validation(self):
        transport = Transport(json.dumps(reply(message()['id'])).encode())
        api = m.PrivateAPI('account', 'FAKE', 'abcdefghijklmnopqrstu', opener=transport)
        payload = m.send_payload(dict(message(), phone='10010'))
        api.call('POST', '/message', payload)
        self.assertTrue(transport.calls[0].full_url.endswith('/messages?skipPhoneValidation=true'))
        self.assertEqual(json.loads(transport.calls[0].data)['phoneNumbers'], ['10010'])
        api.call('POST', '/message', m.send_payload(message()))
        self.assertTrue(transport.calls[1].full_url.endswith('/messages'))

    def test_private_health_rejects_other_account_device(self):
        device = 'abcdefghijklmnopqrstu'
        transport = mock.Mock()
        transport.open.side_effect = [io.BytesIO(b'{"status":"pass"}'), io.BytesIO(b'[{"id":"other-device"}]')]
        with self.assertRaises(m.ConsoleError):
            m.connection_summary(m.PrivateAPI('account', 'FAKE', device, opener=transport))

    def test_private_queue_timeout_is_unknown_and_never_retried(self):
        transport = mock.Mock()
        transport.open.side_effect = TimeoutError('PRIVATE')
        api = m.PrivateAPI('account', 'FAKE', 'abcdefghijklmnopqrstu', opener=transport)
        gateway = m.Gateway(self.db, api)
        msg = message()
        self.assertEqual(gateway.send(msg)['phase'], 'unknown')
        self.assertEqual(m.Gateway(self.db, api).send(msg)['phase'], 'unknown')
        self.assertEqual(transport.open.call_count, 1)

    def test_private_setup_is_local_and_keeps_credentials_private(self):
        state = Path(self.tmp.name) / 'private-cloud'
        output = io.StringIO()
        args = ['sms_dashboard.py', '--state-dir', str(state), 'setup',
                '--private-device-id', 'abcdefghijklmnopqrstu']
        password = 'temporary-console-password'
        with mock.patch.object(m.sys, 'argv', args), mock.patch('builtins.input', return_value='account'), \
                mock.patch.object(m.getpass, 'getpass', side_effect=['PRIVATE',password,password,'test-only-inbox-passphrase']), redirect_stdout(output):
            self.assertEqual(m.main(), 0)
        cfg = json.loads((state/'credentials.json').read_text())
        self.assertEqual(cfg['gateway_mode'], 'private')
        self.assertEqual(cfg['private_device_id'], 'abcdefghijklmnopqrstu')
        self.assertEqual(cfg['inbox_passphrase'], 'test-only-inbox-passphrase')
        self.assertNotIn('adb_serial', cfg)
        self.assertEqual((state/'credentials.json').stat().st_mode & 0o777, 0o600)
        self.assertFalse((state/'requests.sqlite3').exists())
        self.assertNotIn('PRIVATE', output.getvalue())
        self.assertNotIn('test-only-inbox-passphrase', output.getvalue())

    def test_transport_size_and_json_failures_withhold_private_content(self):
        for raw in (b'PRIVATE', b'{"a":1,"a":2}', b'x' * (m.MAX_RESPONSE + 1)):
            with self.assertRaises(m.ConsoleError) as caught:
                m.PhoneAPI('sms', 'secret', opener=Transport(raw)).call('GET', '/health')
            self.assertNotIn('PRIVATE', str(caught.exception))

    def test_bad_success_response_stays_unknown(self):
        self.api.call = lambda *args: {'id': 'wrong', 'state': 'Delivered'}
        self.assertEqual(self.gateway.send(message())['phase'], 'unknown')

    def test_voice_bootstrap_requires_owner_and_trusted_https(self):
        owner = 'temporary-console-password'
        voice = 'fixture_voice_password_1234567890'
        gateway = m.Gateway(self.db, self.api, voice_password=voice)
        server = ThreadingHTTPServer(('127.0.0.1', 0), m.handler(gateway,
            hashlib.sha256(owner.encode()).hexdigest(), 'https://8.138.218.226'))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        auth = 'Basic ' + base64.b64encode(('owner:' + owner).encode()).decode()
        url = 'http://127.0.0.1:%d/api/voice-session' % server.server_address[1]
        try:
            for headers, code in [({}, 401),
                    ({'Authorization': auth}, 403),
                    ({'Authorization': auth, 'X-Forwarded-Proto': 'http', 'X-Phone-Gateway': '1'}, 403),
                    ({'Authorization': auth, 'X-Forwarded-Proto': 'https'}, 403),
                    ({'Authorization': auth, 'X-Forwarded-Proto': 'https,http', 'X-Phone-Gateway': '1'}, 403)]:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=3)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn(voice, caught.exception.read().decode())
            with urllib.request.urlopen(urllib.request.Request(url, headers={
                    'Authorization': auth, 'X-Forwarded-Proto': 'https', 'X-Phone-Gateway': '1'}), timeout=3) as response:
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertEqual(json.load(response), {'username': 'remote', 'password': voice,
                                                     'sip_domain': 'works.caufo.me'})
            self.assertEqual(self.api.calls, [])
            self.assertEqual(gateway.recent(), [])
            with self.assertRaises(m.ConsoleError): self.gateway.voice_session()
            self.assertNotIn(voice, m.PAGE)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=3)

    def test_native_identity_private_file_rotation_and_rejection(self):
        path = Path(self.db).parent / 'native.json'
        value = dict(version=1, username='remote-native', password='a' * 43,
                     sip_domain='works.caufo.me', wss_path='/rp/call/ws')
        gateway = m.Gateway(self.db, self.api, native_voice_path=path)
        with self.assertRaises(m.ConsoleError): gateway.native_voice_session()
        def write(data):
            path.write_text(json.dumps(data)); path.chmod(0o600)
        write(value)
        self.assertEqual(gateway.native_voice_session(), dict(value, wss_host='caufo.me', media_encryption='dtls', ice=True, rtcp_mux=True))
        value['password'] = 'b' * 43
        write(value)
        self.assertEqual(gateway.native_voice_session()['password'], 'b' * 43)
        for key, bad in [('version', True), ('username', 'remote'), ('sip_domain', 'other.example'),
                         ('wss_path', '/other'), ('password', 'short'), ('unexpected', 1)]:
            write(dict(value, **{key: bad}))
            with self.assertRaises(m.ConsoleError) as caught: gateway.native_voice_session()
            self.assertEqual(caught.exception.status, 503)
            self.assertNotIn(value['password'], str(caught.exception))
        write(value); path.chmod(0o644)
        with self.assertRaises(m.ConsoleError): gateway.native_voice_session()
        path.chmod(0o600); path.unlink()
        target = path.with_name('target.json'); target.write_text(json.dumps(value)); target.chmod(0o600)
        path.symlink_to(target)
        with self.assertRaises(m.ConsoleError): gateway.native_voice_session()
        path.unlink(); path.mkdir()
        with self.assertRaises(m.ConsoleError): gateway.native_voice_session()
        path.rmdir(); path.write_bytes(b'x' * 4097); path.chmod(0o600)
        with self.assertRaises(m.ConsoleError): gateway.native_voice_session()
        path.write_text('{"version":1,"version":1}')
        with self.assertRaises(m.ConsoleError): gateway.native_voice_session()
        self.assertEqual(self.api.calls, [])

    def test_native_bootstrap_owner_https_and_browser_identity_separation(self):
        path = Path(self.db).parent / 'native.json'
        value = dict(version=1, username='remote-native', password='a' * 43,
                     sip_domain='works.caufo.me', wss_path='/rp/call/ws')
        path.write_text(json.dumps(value)); path.chmod(0o600)
        gateway = m.Gateway(self.db, self.api, native_voice_path=path, voice_password='b' * 43)
        owner = 'fixture-console-owner'
        server = ThreadingHTTPServer(('127.0.0.1', 0), m.handler(gateway,
            hashlib.sha256(owner.encode()).hexdigest(), 'https://works.caufo.me'))
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        headers = {'Authorization': 'Basic ' + base64.b64encode(('owner:' + owner).encode()).decode(),
                   'X-Forwarded-Proto': 'https', 'X-Phone-Gateway': '1'}
        url = 'http://127.0.0.1:%d/api/native-voice-session' % server.server_address[1]
        try:
            for changes, code in [({'Authorization': ''}, 401), ({'X-Forwarded-Proto': 'http'}, 403),
                                  ({'X-Phone-Gateway': ''}, 403)]:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(urllib.request.Request(url, headers=dict(headers, **changes)), timeout=3)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn(value['password'], caught.exception.read().decode())
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=3) as response:
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertEqual(json.load(response)['username'], 'remote-native')
            with urllib.request.urlopen(urllib.request.Request(url.replace('native-voice-session', 'voice-session'), headers=headers), timeout=3) as response:
                self.assertEqual(json.load(response)['username'], 'remote')
            self.assertEqual(self.api.calls, [])
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=3)

    def test_voice_window_reports_only_canonical_unexpired_attempt(self):
        attempt='00000000-0000-4000-8000-000000000001'
        now=1700000000000
        values={'database get original-sim gateway':'Database entry not found.',
            'pjsip show endpoint gsmgateway':'Endpoint: gsmgateway Not in use',
            'pjsip show contacts':'Contact: gsmgateway/example Avail 1',
            'database get original-sim live':'Value: 1',
            'database get original-sim test-attempt':'Value: '+attempt,
            'database get original-sim test-until-ms':'Value: '+str(now+170000)}
        def fake_run(args,**kwargs):return subprocess.CompletedProcess(args,0,values[args[-1]],'')
        with mock.patch.object(m.subprocess,'run',side_effect=fake_run), mock.patch.object(m.time,'time',return_value=now/1000):
            self.assertEqual(self.gateway.voice_status()['test_window'],{'attempt':attempt,'remaining_ms':170000})
            for until in [now,now-1,now+180001]:
                values['database get original-sim test-until-ms']='Value: '+str(until)
                self.assertIsNone(self.gateway.voice_status()['test_window'])
            values['database get original-sim test-until-ms']='Value: '+str(now+170000)
            values['database get original-sim test-attempt']='Value: '+('-'*36)
            self.assertIsNone(self.gateway.voice_status()['test_window'])

    def test_loopback_http_auth_origin_and_duplicate_submit(self):
        password = 'temporary-console-password'
        origin = m.browser_origin('http://8.138.218.226', 18789, allow_http=True)
        handler = m.handler(self.gateway, hashlib.sha256(password.encode()).hexdigest(), origin)
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = 'http://127.0.0.1:%d' % server.server_address[1]
        auth = 'Basic ' + base64.b64encode(('owner:' + password).encode()).decode()
        def request(path, body=None, authorized=True, supplied_origin=origin):
            headers = {'Authorization': auth} if authorized else {}
            if body is not None:
                headers.update({'Content-Type': 'application/json', 'Origin': supplied_origin, 'X-Phone-Gateway': '1'})
            return urllib.request.urlopen(urllib.request.Request(base + path,
                data=body, headers=headers), timeout=3)
        try:
            with self.assertRaises(urllib.error.HTTPError) as caught: request('/', authorized=False)
            self.assertEqual(caught.exception.code, 401)
            with self.assertRaises(urllib.error.HTTPError) as caught: request('/api/new-id', authorized=False)
            self.assertEqual(caught.exception.code, 401)
            with request('/api/new-id') as result:
                first = json.load(result)['id']
                self.assertEqual(m.request_id(first), first)
            with request('/api/new-id') as result: self.assertNotEqual(json.load(result)['id'], first)
            self.assertEqual(self.api.calls, [])
            self.assertEqual(self.gateway.recent(), [])
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request('/api/status/' + str(uuid.uuid4()))
            self.assertEqual(caught.exception.code, 404)
            self.assertTrue(json.load(caught.exception)['not_submitted'])
            with request('/') as result:
                html = result.read().decode()
                self.assertNotIn('__NONCE__', html)
                self.assertIn('no-store', result.headers['Cache-Control'])
            msg = message()
            raw = json.dumps(msg).encode()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request('/api/send', raw, supplied_origin='https://evil.example')
            self.assertEqual(caught.exception.code, 403)
            self.assertEqual(self.api.calls, [])
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request('/api/send', raw, supplied_origin='https://8.138.218.226')
            self.assertEqual(caught.exception.code, 403)
            for _ in range(2):
                with request('/api/send', raw) as result: self.assertEqual(result.status, 200)
            self.assertEqual(len(self.api.calls), 1)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                request('/api/send', b'{"id":"one","id":"two"}')
            self.assertEqual(caught.exception.code, 400)
        finally:
            server.shutdown(); server.server_close(); thread.join(3)

    def test_public_http_requires_opt_in_and_exact_origin(self):
        self.assertEqual(m.browser_origin(None, 18787), 'http://127.0.0.1:18787')
        self.assertEqual(m.browser_origin('https://console.example', 18789), 'https://console.example')
        with self.assertRaises(m.ConsoleError): m.browser_origin('http://8.138.218.226', 18789)
        for invalid in ('http://8.138.218.226/sms/', 'http://owner:secret@8.138.218.226', 'http://8.138.218.226#x', 'ftp://8.138.218.226'):
            with self.assertRaises(m.ConsoleError): m.browser_origin(invalid, 18789, allow_http=True)

    def test_explicit_https_origins_preserve_auth_and_http_send(self):
        password = 'fixture'
        primary = 'http://8.138.218.226'
        extras = ('https://8.138.218.226', 'https://works.caufo.me')
        server = ThreadingHTTPServer(('127.0.0.1', 0), m.handler(
            self.gateway, hashlib.sha256(password.encode()).hexdigest(), primary, extras))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = 'http://127.0.0.1:%d' % server.server_address[1]
        auth = 'Basic ' + base64.b64encode(('owner:' + password).encode()).decode()
        try:
            for origin in (primary, *extras):
                payload = message()
                headers = {'Authorization': auth, 'Content-Type': 'application/json',
                           'Origin': origin, 'X-Phone-Gateway': '1'}
                with urllib.request.urlopen(urllib.request.Request(
                        base + '/api/send', data=json.dumps(payload).encode(), headers=headers), timeout=3) as response:
                    self.assertEqual(response.status, 200)
            self.assertEqual(len(self.api.calls), 3)
            for origin in ('https://8.138.218.226.evil.example', 'https://works.caufo.me:8443',
                           'http://works.caufo.me', 'https://8.138.218.226, https://evil.example'):
                headers = {'Authorization': auth, 'Content-Type': 'application/json',
                           'Origin': origin, 'X-Phone-Gateway': '1'}
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(urllib.request.Request(
                        base + '/api/send', data=json.dumps(message()).encode(), headers=headers), timeout=3)
                self.assertEqual(caught.exception.code, 403)
            self.assertEqual(len(self.api.calls), 3)
        finally:
            server.shutdown(); server.server_close(); thread.join(3)

    def test_duplicate_origin_headers_are_rejected_before_send(self):
        import http.client
        password = 'fixture'
        server = ThreadingHTTPServer(('127.0.0.1', 0), m.handler(
            self.gateway, hashlib.sha256(password.encode()).hexdigest(), 'https://8.138.218.226'))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=3)
        payload = json.dumps(message()).encode()
        try:
            connection.putrequest('POST', '/api/send')
            connection.putheader('Authorization', 'Basic ' + base64.b64encode(('owner:' + password).encode()).decode())
            connection.putheader('Origin', 'https://8.138.218.226')
            connection.putheader('Origin', 'https://evil.example')
            connection.putheader('X-Phone-Gateway', '1')
            connection.putheader('Content-Type', 'application/json')
            connection.putheader('Content-Length', str(len(payload)))
            connection.endheaders(payload)
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
            self.assertEqual(self.api.calls, [])
        finally:
            connection.close(); server.shutdown(); server.server_close(); thread.join(3)


if __name__ == '__main__': unittest.main()
