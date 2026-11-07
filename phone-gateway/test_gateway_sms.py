"""Isolated SMS intake tests: synthetic data, no network or SIM access."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest import mock

from cryptography.exceptions import InvalidTag
import gateway_sms as m


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'inbox.sqlite3'
        self.now = 1792919000
        self.key = b'handset-private-fixture-0123456789'
        self.secret = b'owner-private-fixture-0123456789'
        self.store = m.GatewaySmsStore(self.path, self.secret, {'xiaomi-gateway': self.key}, clock=lambda: self.now)
        self.value = dict(version=1, gateway='xiaomi-gateway', id=str(uuid.uuid4()), sender='10010',
                          text='synthetic-private-body-测试', receivedAtMs=self.now * 1000, parts=1, simNumber=2)

    def tearDown(self): self.temp.cleanup()

    def submit(self, value=None, timestamp=None, secret=None, raw=None):
        raw = m.canonical(self.value if value is None else value) if raw is None else raw
        timestamp = self.now if timestamp is None else timestamp
        auth = 'GatewaySMS xiaomi-gateway:%s:%s' % (timestamp, m.signature(secret or self.key, timestamp, raw))
        return self.store.accept(auth, raw)

    def count(self):
        with self.store.db() as db: return db.execute('SELECT COUNT(*) FROM incoming').fetchone()[0]

    def test_legacy_unevaluated_agi_is_preserved_but_not_readable(self):
        value=dict(self.value,sender='MESSAGE_DATA(X-SMS-From)',text='MESSAGE(body)')
        # Reproduce an encrypted row from the previous broken parser.
        self.store._accept_value('xiaomi-gateway',value)
        self.assertFalse(self.store.history()['items'][0]['contentAvailable'])
        self.assertEqual(self.count(),1)
        with self.assertRaises(m.IntakeError): self.store.accept_sip('xiaomi-gateway',dict(value,id=str(uuid.uuid4())))
        self.assertEqual(self.count(),1)
        # Actual SMS mentioning a function name is still real content.
        self.submit(dict(self.value,id=str(uuid.uuid4()),text='MESSAGE(body)'))
        self.assertEqual(sum(row['contentAvailable'] for row in self.store.history()['items']),1)

    def test_commit_receipt_reopen_and_encrypted_storage(self):
        result = self.submit()
        self.assertEqual(result, dict(version=1, gateway='xiaomi-gateway', id=self.value['id'], stored=True))
        again = m.GatewaySmsStore(self.path, self.secret, {'xiaomi-gateway': self.key})
        page = again.history(); self.assertEqual(page['items'][0]['contentPreview'], self.value['text'])
        self.assertEqual(page['items'][0]['simNumber'], 2); self.assertEqual(page['items'][0]['device'], 'xiaomi')
        for f in Path(self.temp.name).iterdir():
            data = f.read_bytes(); self.assertNotIn(self.value['text'].encode(), data)
            self.assertNotIn(b'"sender":"10010"', data)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_duplicate_response_lost_and_canonical_order(self):
        self.submit(); self.now += 30
        self.submit(raw=json.dumps(dict(reversed(list(self.value.items()))), ensure_ascii=False, indent=2).encode())
        self.assertEqual(self.count(), 1)

    def test_provider_parts_unknown_is_preserved_without_inventing_segment_count(self):
        self.assertTrue(self.submit(dict(self.value,parts=None))['stored'])
        with self.store.db() as db:
            self.assertIsNone(self.store._read_message(db,self.value['id'])['parts'])

    def test_conflicting_identity_never_overwrites(self):
        self.submit()
        with self.assertRaises(m.IntakeError) as error:self.submit(dict(self.value, text='changed'))
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.store.history()['items'][0]['contentPreview'], self.value['text'])

    def test_concurrent_duplicates_commit_once(self):
        with ThreadPoolExecutor(max_workers=8) as pool: replies = list(pool.map(lambda _: self.submit(), range(20)))
        self.assertEqual(self.count(), 1); self.assertTrue(all(x['stored'] for x in replies))

    def test_invalid_auth_and_replay_do_not_store(self):
        for timestamp in [self.now - 301, self.now + 31]:
            with self.assertRaises(m.IntakeError) as error:self.submit(timestamp=timestamp)
            self.assertEqual(error.exception.status, 401)
        with self.assertRaises(m.IntakeError):self.submit(secret=b'other-private-key-0123456789')
        with self.assertRaises(m.IntakeError):self.store.accept('Basic xxx', m.canonical(self.value))
        self.assertEqual(self.count(), 0)

    def test_malformed_envelope_and_unknown_slot_fail(self):
        bad = [dict(self.value, version=True), dict(self.value, simNumber=True), dict(self.value, simNumber=0),
               dict(self.value, gateway='gsmgateway'), dict(self.value, parts=0), dict(self.value, id='not-uuid'),
               dict(self.value, sender='10010\nInjected'), dict(self.value, text=''),
               dict(self.value, receivedAtMs=(self.now+301)*1000), dict(self.value, ownNumber='unwanted')]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(m.IntakeError):self.submit(value)
        with self.assertRaises(m.IntakeError): self.submit(raw=b'{"id":"a","id":"b"}')
        self.assertEqual(self.count(), 0)

    def test_unknown_slot_remains_unknown(self):
        self.submit(dict(self.value, simNumber=None))
        self.assertIsNone(self.store.history()['items'][0]['simNumber'])

    def test_failed_encryption_cannot_acknowledge_or_leave_partial_row(self):
        with mock.patch.object(self.store, 'cipher') as cipher:
            cipher.encrypt.side_effect = OSError('fixture disk / crypto failure')
            with self.assertRaises(OSError):self.submit()
        self.assertEqual(self.count(), 0)
        self.assertTrue(self.submit()['stored'])

    def test_wrong_key_cannot_open_existing_store(self):
        self.submit()
        with self.assertRaises(InvalidTag): m.GatewaySmsStore(self.path, b'wrong-owner-key-0123456789', {'xiaomi-gateway': self.key})
        self.assertEqual(self.count(), 1)

    def test_swapped_index_metadata_fails_authentication(self):
        self.submit()
        with self.store.db() as db:db.execute('UPDATE incoming SET received_ms=received_ms-1')
        with self.assertRaises(InvalidTag):self.store.history()

    def test_private_database_required(self):
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):m.GatewaySmsStore(self.path, self.secret, {'xiaomi-gateway': self.key})

    def test_symlink_database_refused(self):
        link = Path(self.temp.name) / 'link'; link.symlink_to(self.path)
        with self.assertRaises(OSError):m.GatewaySmsStore(link, self.secret, {'xiaomi-gateway': self.key})

    def test_stable_paging_excludes_late_arrival_even_with_old_timestamp(self):
        for i in range(25):self.submit(dict(self.value, id=str(uuid.uuid4()), text='row-%d' % i, receivedAtMs=self.now*1000-i))
        first = self.store.history(); self.assertEqual(len(first['items']), 20)
        late = dict(self.value, id=str(uuid.uuid4()), text='late', receivedAtMs=self.now*1000-21);self.submit(late)
        second = self.store.history(first['snapshot'], first['after'])
        self.assertEqual(len(second['items']), 5); self.assertIsNone(second['after'])
        self.assertEqual(len({x['id'] for x in first['items']+second['items']}), 25)
        self.assertNotIn('late', [x['contentPreview'] for x in second['items']])
        self.assertEqual(len(self.store.history()['items']), 20)

    def test_equal_timestamp_tie_break_and_sim_threads(self):
        self.submit(); self.submit(dict(self.value, id=str(uuid.uuid4()), simNumber=1))
        page = self.store.history(limit=1)
        rest = self.store.history(page['snapshot'], page['after'], limit=1)
        self.assertNotEqual(page['items'][0]['id'], rest['items'][0]['id'])
        self.assertNotEqual(page['items'][0]['threadKey'], rest['items'][0]['threadKey'])

class ConsoleIntegrationTests(unittest.TestCase):
    setUp = IntakeTests.setUp
    tearDown = IntakeTests.tearDown
    submit = IntakeTests.submit
    count = IntakeTests.count

    def test_mi_uses_durable_queue_even_when_the_original_pbx_sender_is_present(self):
        import sms_dashboard as console
        class OriginalOnly:
            def send(self, *args):
                raise AssertionError('MI must not use the original-device SIP submission path')
        with self.store.db() as db:
            db.execute('INSERT INTO handset_health VALUES (?,?,?)',
                       ('xiaomi-gateway', self.now * 1000, '[1]'))
        gateway = console.Gateway(Path(self.temp.name) / 'requests.sqlite3', None,
                                  sms_store=self.store, asterisk_sms=OriginalOnly())
        ident = str(uuid.uuid4())
        result = gateway.send(dict(id=ident, device='xiaomi', phone='10010', text='fixture', sim=1))
        self.assertEqual(result['recipient_state'], 'Pending')
        self.assertEqual(gateway.status(ident)['recipient_state'], 'Pending')

    def console(self):
        import sms_dashboard as console
        class OriginalAPI:
            def call(self, method, path, payload=None):
                if '/inbox?' in path:
                    return [{'id': 'original-row', 'sender': '10010', 'contentPreview': 'original fixture',
                             'createdAt': '2026-10-25T00:00:00Z', 'simNumber': 2}]
                return []
        return console.Gateway(Path(self.temp.name) / 'requests.sqlite3', OriginalAPI(), sms_store=self.store)

    def test_combined_history_paging_preserves_device_and_no_duplicates(self):
        gateway = self.console()
        for i in range(24): self.submit(dict(self.value, id=str(uuid.uuid4()), receivedAtMs=self.now*1000-i))
        first = gateway.history(); self.assertEqual(len(first['items']), 21)
        second = gateway.history(first['nextCursor']); self.assertEqual(len(second['items']), 4)
        self.assertIsNone(second['nextCursor'])
        all_rows = first['items'] + second['items']; self.assertEqual(len({x['id'] for x in all_rows}), 25)
        original = next(x for x in all_rows if x['device'] == 'original')
        xiaomi = next(x for x in all_rows if x['device'] == 'xiaomi')
        self.assertNotEqual(original['threadKey'], xiaomi['threadKey'])

    def test_combined_bad_cursor_rejected(self):
        import base64
        import sms_dashboard as console
        gateway = self.console()
        values = ['!', base64.urlsafe_b64encode(b'{"v":2,"original":null,"xiaomi":{"snapshot":0,"after":null}}').decode().rstrip('=')]
        for value in values:
            with self.assertRaises(console.ConsoleError):gateway.history(value)

    def test_http_auth_is_not_owner_basic_and_success_survives_reopen(self):
        from http.server import ThreadingHTTPServer
        import threading
        import urllib.request
        import urllib.error
        import sms_dashboard as console
        gateway = self.console(); owner_hash = '0'*64
        server = ThreadingHTTPServer(('127.0.0.1', 0), console.handler(gateway, owner_hash, 'https://owner.invalid'))
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
        try:
            endpoint = 'http://127.0.0.1:%d/api/gateway-incoming' % server.server_port
            raw = m.canonical(self.value)
            auth = 'GatewaySMS xiaomi-gateway:%d:%s' % (self.now, m.signature(self.key, self.now, raw))
            def request(headers):
                req = urllib.request.Request(endpoint, data=raw, headers=dict({'Content-Type':'application/json'}, **headers))
                with urllib.request.urlopen(req, timeout=3) as reply:return json.load(reply)
            for headers, expected in [({},403),({'X-Forwarded-Proto':'https','Authorization':'Basic xxx'},401),
                                      ({'X-Forwarded-Proto':'https','Authorization':auth+'x'},401)]:
                with self.assertRaises(urllib.error.HTTPError) as error:request(headers)
                self.assertEqual(error.exception.code, expected)
            receipt = request({'X-Forwarded-Proto':'https','Authorization':auth})
            self.assertTrue(receipt['stored']);self.assertEqual(self.count(),1)
            self.assertEqual(request({'X-Forwarded-Proto':'https','Authorization':auth}),receipt)
        finally:server.shutdown();server.server_close();thread.join(timeout=3)


class OutgoingTests(unittest.TestCase):
    setUp = IntakeTests.setUp
    tearDown = IntakeTests.tearDown

    def sync(self, reports=None, slots=None):
        value = dict(version=1, gateway='xiaomi-gateway', slots=[1, 2] if slots is None else slots, reports=reports or [])
        raw = m.canonical(value)
        return self.store.sync('GatewaySMS xiaomi-gateway:%s:%s' %
                               (self.now, m.signature(self.key, self.now, raw)), raw)

    def enqueue(self, ident=None, sim=2):
        return self.store.enqueue(ident or str(uuid.uuid4()), '10010', 'owner-synthetic-private', sim)

    def test_lifecycle_duplicate_and_encrypted_history(self):
        self.sync(); first = self.enqueue(); ident = first['id']
        self.assertEqual(first['state'], 'Pending'); self.assertEqual(self.enqueue(ident), first)
        command = self.sync()['commands']; self.assertEqual(len(command), 1)
        self.assertEqual(self.sync()['commands'], command)
        for revision, state in enumerate(['Processed', 'unknown', 'Sent', 'Delivered'], 1):
            report = dict(id=ident, revision=revision, state=state)
            result = self.sync([report]); self.assertEqual(result['acknowledgements'], [dict(id=ident, revision=revision)])
            self.assertEqual(result['commands'], []); self.assertEqual(self.store.outgoing_status(ident)['state'], state)
        row = self.store.history()['items'][0]
        self.assertEqual(row['direction'], 'outgoing'); self.assertEqual(row['state'], 'Delivered')
        self.assertEqual(row['simNumber'], 2)
        self.assertNotIn(b'owner-synthetic-private', self.path.read_bytes())

    def test_slot_and_fresh_heartbeat_required_before_queue(self):
        for slots in [None, [], [1]]:
            if slots is not None: self.sync(slots=slots)
            with self.assertRaises(m.IntakeError): self.enqueue()
        self.sync(); self.now += 91
        with self.assertRaises(m.IntakeError): self.enqueue()
        self.assertEqual(self.store.history()['items'], [])

    def test_outgoing_identity_conflict_and_concurrent_retry(self):
        self.sync(); ident = str(uuid.uuid4())
        with ThreadPoolExecutor(max_workers=4) as pool:results=list(pool.map(lambda _:self.enqueue(ident),range(8)))
        self.assertTrue(all(row == results[0] for row in results))
        self.assertEqual(len(self.sync()['commands']), 1)
        with self.assertRaises(m.IntakeError) as error:self.store.enqueue(ident, '10010', 'different', 2)
        self.assertEqual(error.exception.status,409)

    def test_reports_are_transactional_and_revision_conflicts_rejected(self):
        self.sync(); ident=self.enqueue()['id'];self.sync([dict(id=ident,revision=2,state='Sent')])
        older=self.sync([dict(id=ident,revision=1,state='Processed')])
        self.assertEqual(older['acknowledgements'][0]['revision'],2)
        self.assertEqual(self.store.outgoing_status(ident)['state'],'Sent')
        with self.assertRaises(m.IntakeError):self.sync([dict(id=ident,revision=2,state='Failed')])
        with self.assertRaises(m.IntakeError):self.sync([dict(id=ident,revision=3,state='Delivered'),dict(id=str(uuid.uuid4()),revision=1,state='Sent')])
        self.assertEqual(self.store.outgoing_status(ident)['state'],'Sent')

    def test_never_offered_expiry_vs_uncertain_offered_expiry(self):
        self.sync(); offered=self.enqueue()['id'];self.sync();unseen=self.enqueue()['id'];self.now+=301;self.sync()
        self.assertEqual(self.store.outgoing_status(offered)['state'],'unknown')
        self.assertEqual(self.store.outgoing_status(unseen)['state'],'Failed')
        self.assertEqual(self.sync()['commands'],[])

    def test_authenticated_sync_cannot_be_used_as_incoming_sms(self):
        raw=m.canonical(dict(version=1,gateway='xiaomi-gateway',slots=[1],reports=[]))
        authorization='GatewaySMS xiaomi-gateway:%s:%s'%(self.now,m.signature(self.key,self.now,raw))
        with self.assertRaises(m.IntakeError):self.store.accept(authorization,raw)
        self.assertEqual(self.store.history()['items'],[])

    def test_shared_request_reservation_prevents_cross_device_race(self):
        import sms_dashboard as console
        import threading
        class API:
            def __init__(self):self.calls=0;self.lock=threading.Lock()
            def call(self,*args):
                with self.lock:self.calls+=1
                return {}
        self.sync();api=API();gateway=console.Gateway(Path(self.temp.name)/'requests.sqlite3',api,sms_store=self.store)
        value=dict(id=str(uuid.uuid4()),phone='10010',text='fixture',sim=2)
        def submit(device):
            try:return gateway.send(dict(value,device=device))
            except console.ConsoleError as error:return error.status
        with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(submit,['original','xiaomi']))
        with self.store.db() as db: queued=db.execute('SELECT COUNT(*) FROM outgoing').fetchone()[0]
        self.assertEqual(api.calls+queued,1);self.assertIn(409,results)

    def test_unknown_xiaomi_submission_status_never_queries_original(self):
        import sms_dashboard as console
        api=mock.Mock();gateway=console.Gateway(Path(self.temp.name)/'requests.sqlite3',api,sms_store=self.store)
        value=dict(id=str(uuid.uuid4()),phone='10010',text='fixture',sim=2,device='xiaomi')
        with mock.patch.object(self.store,'enqueue',side_effect=OSError('uncertain')): result=gateway.send(value)
        self.assertEqual(result['phase'],'unknown');self.assertEqual(gateway.status(value['id'])['phase'],'unknown')
        api.call.assert_not_called()


if __name__ == '__main__': unittest.main()
