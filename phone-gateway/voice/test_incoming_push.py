"""Call-notification state and HTTP tests; never notify real recipients."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import importlib.util
import io
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from unittest.mock import patch
import incoming_push as m


class Checks(unittest.TestCase):
    def test_turn_credentials_expire_and_do_not_disclose_master_secret(self):
        import hmac
        secret = 's' * 43
        result = m.browser_ice(secret, now=1792948000)
        relay = result['iceServers'][1]
        self.assertEqual(result['iceExpiresAtMs'], (1792948000 + 86400) * 1000)
        self.assertEqual(relay['username'], '1793034400:original-card')
        expected = base64.b64encode(hmac.new(secret.encode(), relay['username'].encode(), hashlib.sha1).digest()).decode()
        self.assertEqual(relay['credential'], expected)
        self.assertEqual(relay['urls'], 'turn:8.138.218.226:19998?transport=tcp')
        self.assertNotIn(secret, json.dumps(result))
        self.assertNotEqual(relay['credential'], m.browser_ice(secret, now=1792948001)['iceServers'][1]['credential'])
        self.assertEqual(m.browser_ice()['iceServers'], [{'urls': 'stun:8.138.218.226:19999'}])
        for bad in ('', 's' * 42, 's' * 129, 'x\n' * 24, False):
            with self.assertRaises(ValueError): m.browser_ice(bad)

    def test_turn_endpoint_requires_owner_https_and_same_origin_header(self):
        secret = 's' * 43
        owner_hash = hashlib.sha256(b'owner-test').hexdigest()
        server = ThreadingHTTPServer(('127.0.0.1', 0), m.handler(self.store, owner_hash, 'v' * 43, secret))
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        auth = 'Basic ' + base64.b64encode(b'owner:owner-test').decode()
        base = {'Authorization': auth, 'X-Forwarded-Proto': 'https', 'X-Phone-Gateway': '1'}
        try:
            def read(headers, path='/ice'):
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                try:
                    conn.request('GET', path, headers=headers); response = conn.getresponse()
                    return response.status, dict(response.headers), json.loads(response.read())
                finally: conn.close()
            self.assertEqual(read({})[0], 403)
            self.assertEqual(read({k:v for k,v in base.items() if k != 'Authorization'})[0], 401)
            self.assertEqual(read({**base, 'X-Forwarded-Proto': 'http'})[0], 403)
            self.assertEqual(read({**base, 'Cookie': '__Host-original-card=revoked'})[0], 401)
            code, headers, data = read(base)
            self.assertEqual(code, 200); self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertEqual(set(data), {'iceServers', 'iceExpiresAtMs'})
            self.assertNotIn(secret, json.dumps(data)); self.assertNotIn('password', data)
            code, headers, data = read(base, '/session')
            self.assertEqual(code, 200); self.assertEqual(len(data['iceServers']), 2)
            self.assertEqual(data['password'], 'v' * 43)
        finally: server.shutdown(); server.server_close(); thread.join(timeout=3)

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.folder=Path(self.temp.name)/'state';m.setup(self.folder);self.store=m.Store(self.folder)
    def tearDown(self): self.temp.cleanup()
    def target(self, suffix='one'):
        return {'endpoint':'https://web.push.apple.com/'+suffix,'keys':{'p256dh':self.store.public_key(),'auth':base64.urlsafe_b64encode(bytes(16)).decode().rstrip('=')}}
    def test_private_key_is_stable_and_never_in_public_result(self):
        self.assertEqual(self.store.public_key(),m.Store(self.folder).public_key())
        self.assertEqual(self.store.key.stat().st_mode & 0o777,0o600)
        with self.assertRaises(FileExistsError):m.setup(self.folder)
    def test_reject_arbitrary_endpoints_and_malformed_keys(self):
        for endpoint in ['https://localhost/x','http://web.push.apple.com/x','https://web.push.apple.com.evil.test/x','https://user@web.push.apple.com/x','https://web.push.apple.com:444/x','https://web.push.apple.com/x#fragment']:
            t=self.target();t['endpoint']=endpoint
            with self.subTest(endpoint=endpoint),self.assertRaises(ValueError):self.store.subscribe(t)
        for name,value in [('auth','bad'),('p256dh',base64.urlsafe_b64encode(bytes(65)).decode())]:
            t=self.target();t['keys'][name]=value
            with self.assertRaises(ValueError):self.store.subscribe(t)
    def test_limit_upsert_and_unsubscribe(self):
        for i in range(8):self.store.subscribe(self.target(str(i)))
        self.store.subscribe(self.target('0'))
        with self.assertRaises(ValueError):self.store.subscribe(self.target('9'))
        self.store.unsubscribe(self.target('0')['endpoint']);self.store.subscribe(self.target('9'))

    def test_declarative_format_requires_explicit_boolean_opt_in(self):
        target=self.target()
        self.assertNotIn('declarative',m.subscription(target))
        self.assertNotIn('declarative',m.subscription({**target,'declarative':False}))
        self.assertIs(m.subscription({**target,'declarative':True})['declarative'],True)
        for bad in (None,0,1,'true',[],{}):
            with self.subTest(value=bad),self.assertRaises(ValueError):m.subscription({**target,'declarative':bad})

    def test_sim_slot_is_persisted_and_only_observed_slots_are_displayed(self):
        for slot in (1,2,None):
            ident=self.store.start('123.'+str(6000+(slot or 0)),'10010',slot)
            self.assertEqual(self.store.call(ident)['simSlot'],slot)
            body=m.declarative_message({'id':ident,'kind':'incoming','caller':'10010','simSlot':slot})['notification']['body']
            self.assertEqual(body,'10010'+(' · SIM '+str(slot) if slot else ''))
            self.assertNotIn('点击',body);self.assertNotIn('接听',body);self.assertNotIn('打开',body)
        for bad in (True,False,0,3,'1','2'):
            with self.subTest(slot=bad),self.assertRaises(ValueError):self.store.start('999.1','10010',bad)

    def test_two_device_origin_survives_store_reload_and_is_not_guessed(self):
        for index,(channel,device) in enumerate((('PJSIP/gsmgateway-00000001','original'),('PJSIP/xiaomi-gateway-00000002','xiaomi'),(None,None),('PJSIP/remote-00000003',None),('PJSIP/other-xiaomi-gateway-00000002',None),('PJSIP/xiaomi-gateway-00000002;other',None))):
            ident=self.store.start('124.'+str(index),'10010',2,channel)
            self.assertEqual(m.Store(self.folder).call(ident)['device'],device)
            call=next(c for c in self.store.listen({'contact':'f'*32},timeout=0)['calls'] if c['id']==ident)
            self.assertEqual(call['device'],device)
            expected='10010'+(' · '+{'original':'TYYH','xiaomi':'MI'}[device] if device else '')+' · SIM 2'
            self.assertEqual(m.declarative_message({'id':ident,'kind':'incoming','caller':'10010','simSlot':2,'device':device})['notification']['body'],expected)
            # A duplicate callback from a different phone cannot rewrite origin.
            self.assertIsNone(self.store.start('124.'+str(index),'10010',1,'PJSIP/gsmgateway-000000ff'))
            self.assertEqual(self.store.call(ident)['device'],device)
            self.store.end('124.'+str(index))

    def test_origin_is_in_legacy_and_declarative_push_without_changing_receipts(self):
        for index,declarative in enumerate((False,True)):
            self.store.subscribe({**self.target(),'declarative':declarative});sent=[]
            ident=self.store.start('125.'+str(index),'10010',1,'PJSIP/xiaomi-gateway-00000001')
            self.store.deliver(ident,lambda target,message,key:sent.append(message) or 201)
            self.assertEqual(sent[0]['device'],'xiaomi')
            self.assertTrue(self.store.receipt_status(sent[0]['receipt'])['active'])
            if declarative:self.assertEqual(sent[0]['notification']['data']['device'],'xiaomi')

    def test_agi_source_uses_the_authenticated_channel_and_resets_unknown_values(self):
        for channel,slot,device in [('PJSIP/gsmgateway-00000001','1','original'),('PJSIP/xiaomi-gateway-00000002','2','xiaomi'),('PJSIP/remote-00000003',None,'unknown')]:
            request='agi_uniqueid: 126.1\nagi_channel: '+channel+'\nagi_callerid: 10010\n\n200 result=1\n200 result=1\n'
            output=io.StringIO();messages=[]
            with patch.object(m.sys,'argv',['incoming_push','agi-start']+([slot] if slot else [])),patch.object(m.sys,'stdin',io.StringIO(request)),patch.object(m.sys,'stdout',output),patch.object(m,'pbx_rpc',side_effect=lambda message:messages.append(message) or {'ok':True}):m.main()
            self.assertEqual(messages[0]['pbxChannel'],channel)
            self.assertEqual(output.getvalue(),'SET VARIABLE INCOMING_DEVICE '+device+'\nSET VARIABLE INCOMING_SIM '+(slot or 'unknown')+'\n')

    def test_origin_column_migration_preserves_existing_calls_subscriptions_and_sessions(self):
        ident=self.store.start('127.1','10010',2)
        self.store.subscribe(self.target());token=self.store.new_session('fixture-owner')
        key=self.store.key.read_bytes()
        with self.store.db() as db:db.execute('ALTER TABLE calls DROP COLUMN device')
        upgraded=m.Store(self.folder)
        self.assertIsNone(upgraded.call(ident)['device'])
        self.assertEqual(upgraded.call(ident)['simSlot'],2)
        self.assertTrue(upgraded.session(token,'fixture-owner'))
        self.assertEqual(upgraded.key.read_bytes(),key)
        with upgraded.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0],1)

    def test_declarative_fallback_and_legacy_delivery_share_identity_without_secrets(self):
        for index,enabled in enumerate((False,True)):
            self.store.subscribe({**self.target(),'declarative':enabled})
            ident=self.store.start('123.'+str(index+5000),'10010',2);sent=[]
            def sender(target,message,key):sent.append((target,message));return 201
            self.assertEqual(self.store.deliver(ident,sender)['sent'],1)
            target,message=sent[0]
            self.assertNotIn('declarative',target)
            self.assertEqual(message['id'],ident)
            self.assertEqual(message['simSlot'],2)
            if not enabled:
                self.assertNotIn('web_push',message);continue
            self.assertEqual(message['web_push'],8030);self.assertIs(message['mutable'],True)
            fallback=message['notification']
            self.assertEqual(fallback['navigate'],m.ORIGIN+'/rp/#incoming='+ident)
            self.assertEqual(fallback['tag'],'original-card-'+ident)
            self.assertEqual(fallback['title'],'有来电')
            self.assertNotIn('接听',fallback['body'])
            self.assertEqual(fallback['data']['receipt'],message['receipt'])
            self.assertEqual(fallback['data']['id'],ident)
            self.assertNotIn('notification',fallback['data'])
            self.assertNotIn('password',json.dumps(message))
            self.assertLess(len(json.dumps(message,ensure_ascii=False).encode()),4096)
            self.assertTrue(self.store.receipt_status(message['receipt'])['active'])
    def test_duplicate_incoming_and_cancellation_never_resurrect(self):
        ident=self.store.start('123.4','19057485769');self.assertTrue(self.store.call(ident)['active'])
        self.assertIsNone(self.store.start('123.4','19057485769'))
        self.store.end('123.4');self.assertFalse(self.store.call(ident)['active'])
        self.assertIsNone(self.store.start('123.4','19057485769'))
        self.assertTrue(self.store.deliver(ident,lambda *args:self.fail('Cancelled notification sent'))['skipped'])
    def test_expired_call_and_stale_uuid_cannot_deliver(self):
        ident=self.store.start('123.5','anonymous')
        with self.store.db() as db:db.execute('UPDATE calls SET expires=0 WHERE id=?',(ident,))
        self.assertFalse(self.store.call(ident)['active']);self.assertFalse(self.store.call(str(uuid.uuid4()))['active'])
        self.assertTrue(self.store.deliver(ident)['skipped'])
        self.assertEqual(self.store.call(ident)['caller'],'未显示号码')
    def test_one_delivery_claim_per_call_and_invalid_subscription_retired(self):
        self.store.subscribe(self.target());ident=self.store.start('123.6','10010');sent=[]
        def sender(*args):sent.append(args);return 410
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:self.store.deliver(ident,sender),range(2)))
        self.assertEqual(len(sent),1);self.assertEqual(sum(r['skipped'] for r in results),1)
        with self.store.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0],0)

    def test_incoming_delivery_persists_provider_outcome(self):
        self.store.subscribe(self.target()); ident=self.store.start('123.601','10010')
        result=self.store.deliver(ident,lambda *args:201)
        self.assertEqual(result, {'sent':1,'failed':0,'skipped':False})
        with self.store.db() as db:
            row=db.execute('SELECT kind,targets,sent,failed FROM notification_events ORDER BY created DESC LIMIT 1').fetchone()
        self.assertEqual(tuple(row),('incoming',1,1,0))
    def delivery(self):
        self.store.subscribe(self.target());ident=self.store.start('123.77','10010');messages=[]
        self.store.deliver(ident,lambda target,message,key:messages.append(message) or 201)
        return messages[0]['receipt']

    def test_transient_failure_retries_once_and_duplicate_worker_cannot_resend(self):
        self.store.subscribe(self.target());ident=self.store.start('123.101','10010');messages=[]
        def sender(target,message,key):
            messages.append(message)
            return 503 if len(messages)==1 else 201
        with patch.object(m.time,'sleep'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(lambda _:self.store.deliver(ident,sender),range(2)))
        self.assertEqual(len(messages),2)
        self.assertEqual(sum(r['sent'] for r in results),1)
        self.assertEqual(sum(r['skipped'] for r in results),1)
        self.assertEqual(messages[0]['id'],messages[1]['id'])
        self.assertNotEqual(messages[0]['receipt'],messages[1]['receipt'])
        with self.store.db() as db:
            self.assertEqual(sorted(r[0] for r in db.execute('SELECT provider_status FROM receipts')),[201,503])

    def test_retry_limit_permanent_failures_and_provider_backoff(self):
        for status,attempts in [(503,3),(403,1),(404,1),(410,1),(429,3)]:
            with self.subTest(status=status):
                self.store.subscribe(self.target());ident=self.store.start('123.'+str(status),'10010');sent=[]
                with patch.object(m.time,'sleep'):
                    result=self.store.deliver(ident,lambda *args:sent.append(args) or status)
                self.assertEqual(len(sent),attempts);self.assertEqual(result['failed'],1)
        for status in (503,429):
            self.store.subscribe(self.target());ident=self.store.start('123.'+str(status+2000),'10010');sent=[]
            result=self.store.deliver(ident,lambda *args:sent.append(args) or m.PushResponse(status,30))
            self.assertEqual(len(sent),1);self.assertEqual(result['failed'],1)

    def test_throttled_delivery_honours_provider_wait_and_keeps_subscription(self):
        self.store.subscribe(self.target());ident=self.store.start('123.203','10010');sent=[]
        def sender(target,message,key):
            sent.append(message)
            return m.PushResponse(429,4) if len(sent)==1 else m.PushResponse(201)
        with patch.object(m.time,'sleep') as sleep:
            self.assertEqual(self.store.deliver(ident,sender)['sent'],1)
        sleep.assert_called_once_with(4)
        self.assertEqual(len(sent),2)
        self.assertEqual(sent[0]['id'],sent[1]['id'])
        self.assertNotEqual(sent[0]['receipt'],sent[1]['receipt'])
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0],1)
            self.assertEqual(sorted(r[0] for r in db.execute('SELECT provider_status FROM receipts')),[201,429])

    def test_cancellation_expiry_or_logout_during_backoff_prevents_retry(self):
        for index,mode in enumerate(['cancel','expire','logout']):
            with self.subTest(mode=mode):
                self.store.subscribe(self.target());channel='123.'+str(index+300);ident=self.store.start(channel,'10010');sent=[]
                def invalidate(delay):
                    if mode=='cancel': self.store.end(channel)
                    elif mode=='expire':
                        with self.store.db() as db:db.execute('UPDATE calls SET expires=0 WHERE id=?',(ident,))
                    else:self.store.unsubscribe(self.target()['endpoint'])
                with patch.object(m.time,'sleep',side_effect=invalidate):
                    result=self.store.deliver(ident,lambda *args:sent.append(args) or 503)
                self.assertEqual(len(sent),1);self.assertEqual(result['failed'],1)

    def test_replaced_subscription_is_not_deleted_by_old_failed_delivery(self):
        self.store.subscribe(self.target());ident=self.store.start('123.201','10010')
        def sender(*args):
            replacement=self.target();replacement['keys']['auth']=base64.urlsafe_b64encode(bytes([1])*16).decode().rstrip('=')
            self.store.subscribe(replacement)
            return 410
        self.assertEqual(self.store.deliver(ident,sender)['failed'],1)
        with self.store.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0],1)

    def test_slow_receiving_device_does_not_block_the_other_device(self):
        for suffix in ['slow','fast']:self.store.subscribe(self.target(suffix))
        ident=self.store.start('123.202','10010');fast=threading.Event()
        def sender(target,*args):
            if target['endpoint'].endswith('/slow'):self.assertTrue(fast.wait(2))
            else:fast.set()
            return 201
        self.assertEqual(self.store.deliver(ident,sender)['sent'],2)

    def test_provider_retry_after_preserves_delta_date_and_nonretryable_status(self):
        from types import SimpleNamespace
        from email.utils import formatdate
        def response(value):return SimpleNamespace(status_code=503,headers={'Retry-After':value})
        self.assertEqual(m.provider_response(response('3')),m.PushResponse(503,3))
        with patch.object(m.time,'time',return_value=1000):
            self.assertEqual(m.provider_response(response(formatdate(1007,usegmt=True))),m.PushResponse(503,7))
        self.assertEqual(m.provider_response(response('invalid')),m.PushResponse(503))
        self.assertEqual(m.provider_response(response('9'*200)).retry_after,float('inf'))

    @unittest.skipUnless(importlib.util.find_spec('pywebpush') is not None,'production sender dependency unavailable locally')
    def test_production_sender_egress_is_explicit_and_defaults_to_direct(self):
        from types import SimpleNamespace
        payload={'id':str(uuid.uuid4()),'expiresAt':m.time.time()*1000+10000}
        def send(proxy):
            def inspect(**kwargs):
                session=kwargs['requests_session']
                self.assertFalse(session.trust_env)
                self.assertEqual(session.proxies,proxy)
                return SimpleNamespace(status_code=201,headers={})
            with patch('pywebpush.webpush',side_effect=inspect):
                self.assertEqual(m.send_push(self.target(),payload,'fixture'),m.PushResponse(201))
        with patch.dict(m.os.environ,{'HTTPS_PROXY':'http://unrelated.invalid:8080'},clear=True):
            send({})
        with patch.dict(m.os.environ,{'ORIGINAL_SIM_PUSH_PROXY':'http://127.0.0.1:7890'},clear=True):
            send({'https':'http://127.0.0.1:7890'})
        with patch.dict(m.os.environ,{'ORIGINAL_SIM_PUSH_PROXY':'http://untrusted.invalid:7890'},clear=True):
            with self.assertRaises(ValueError):send({})

    @unittest.skipUnless(importlib.util.find_spec('pywebpush') is not None,'production sender dependency unavailable locally')
    def test_production_sender_keeps_backoff_and_maps_only_transport_failures(self):
        import requests
        from types import SimpleNamespace
        from pywebpush import WebPushException
        payload={'id':str(uuid.uuid4()),'expiresAt':m.time.time()*1000+10000}
        with patch('pywebpush.webpush',return_value=SimpleNamespace(status_code=503,headers={'Retry-After':'4'})):
            self.assertEqual(m.send_push(self.target(),payload,'fixture'),m.PushResponse(503,4))
        with patch('pywebpush.webpush',side_effect=requests.Timeout()):
            self.assertEqual(m.send_push(self.target(),payload,'fixture'),m.PushResponse(502))
        with patch('pywebpush.webpush',side_effect=WebPushException('fixture',response=SimpleNamespace(status_code=429,headers={'Retry-After':'7'}))):
            self.assertEqual(m.send_push(self.target(),payload,'fixture'),m.PushResponse(429,7))
        with patch('pywebpush.webpush',side_effect=ValueError('configuration')):
            with self.assertRaises(ValueError):m.send_push(self.target(),payload,'fixture')
    def test_delivery_proof_and_idempotent_device_receipts(self):
        proof=self.delivery()
        with self.store.db() as db:
            row=db.execute('SELECT * FROM receipts').fetchone()
            self.assertEqual(row['provider_status'],201);self.assertNotEqual(row['proof_hash'],proof['proof'])
        self.store.receipt({**proof,'phase':'presented'})
        self.store.receipt({**proof,'phase':'opened'})
        with self.store.db() as db:first=dict(db.execute('SELECT * FROM receipts').fetchone())
        self.store.receipt({**proof,'phase':'presented'})
        with self.store.db() as db:self.assertEqual(db.execute('SELECT presented FROM receipts').fetchone()[0],first['presented'])
        with self.assertRaises(PermissionError):self.store.receipt({**proof,'proof':'0'*64,'phase':'presented'})
        with self.store.db() as db:db.execute('UPDATE receipts SET expires=0')
        with self.assertRaises(PermissionError):self.store.receipt({**proof,'phase':'opened'})
        with self.assertRaises(ValueError):self.store.receipt({**proof,'phase':'answered'})

    def test_visible_client_wait_wakeup_readiness_and_cancellation(self):
        contact='a'*32
        ident=self.store.start('123.90','10010')
        self.assertEqual(self.store.route('123.90'),{'mode':'legacy'})
        result=self.store.listen({'contact':contact},timeout=.05)
        self.assertEqual(result['calls'][0]['id'],ident)
        self.assertEqual(self.store.route('123.90'),{'mode':'wait'})
        self.assertTrue(self.store.ready({'id':ident,'contact':contact})['accepted'])
        routed=self.store.route('123.90')
        self.assertEqual({k:v for k,v in routed.items() if k!='left'},{'mode':'ready','contact':contact})
        self.assertTrue(1<=routed['left']<=50)
        self.assertEqual(self.store.listen({'contact':contact},timeout=.01),{'calls':[]})
        # A newly registered page can supersede the old ready contact.
        newer='b'*32
        self.assertEqual(self.store.listen({'contact':newer},timeout=.01)['calls'][0]['id'],ident)
        self.store.ready({'id':ident,'contact':newer})
        self.assertEqual(self.store.route('123.90')['contact'],newer)
        self.store.end('123.90')
        self.assertEqual(self.store.route('123.90'),{'mode':'expired'})
        self.assertFalse(self.store.ready({'id':ident,'contact':newer})['accepted'])
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.store.listen,{'contact':newer},1)
            import time;time.sleep(.05)
            following=self.store.start('123.91','10010')
            self.assertEqual(future.result(timeout=2)['calls'][0]['id'],following)
        for bad in [{'contact':'sip:injection@host'},{'contact':'a'*31},None]:
            with self.assertRaises(ValueError):self.store.listen(bad,timeout=0)

    def test_receipt_status_is_call_bound_and_tracks_end_expiry_without_mutation(self):
        proof=self.delivery()
        status=self.store.receipt_status(proof)
        self.assertTrue(status['active'])
        self.assertEqual(set(status),{'active','callId'})
        with self.store.db() as db:
            before=dict(db.execute('SELECT * FROM receipts').fetchone())
        self.store.end('123.77')
        self.assertEqual(self.store.receipt_status(proof),{'callId':status['callId'],'active':False})
        with self.store.db() as db:
            self.assertEqual(dict(db.execute('SELECT * FROM receipts').fetchone()),before)
            db.execute('UPDATE calls SET ended=0,expires=0')
        self.assertFalse(self.store.receipt_status(proof)['active'])
        with self.assertRaises(PermissionError):self.store.receipt_status({**proof,'proof':'0'*64})
        with self.assertRaises(PermissionError):self.store.receipt_status({**proof,'id':str(uuid.uuid4())})
        with self.store.db() as db:db.execute('UPDATE receipts SET expires=0')
        with self.assertRaises(PermissionError):self.store.receipt_status(proof)

    def test_registration_check_uses_full_uri_not_truncated_table(self):
        from types import SimpleNamespace
        contact='a'*32
        output='    Contact: remote/sip:'+contact[:28]+' truncated-table\n contact              : sip:'+contact+'@127.0.0.1:45086;transport=WS\n'
        with patch.object(m.subprocess,'run',return_value=SimpleNamespace(stdout=output)):
            self.assertTrue(m.registered_remote_contact(contact))
            self.assertFalse(m.registered_remote_contact('b'*32))
        self.assertFalse(m.registered_remote_contact('a@host'))

    def test_stale_or_unregistered_browser_cannot_claim_call(self):
        ident=self.store.start('123.92','10010');self.store.listen({'contact':'a'*32},timeout=0)
        self.store.contact_registered=lambda contact:contact=='b'*32
        self.assertEqual(self.store.ready({'id':ident,'contact':'a'*32}),{'accepted':False,'registered':False})
        self.assertEqual(self.store.route('123.92'),{'mode':'wait'})
        self.assertTrue(self.store.ready({'id':ident,'contact':'b'*32})['accepted'])
        self.assertEqual(self.store.route('123.92')['contact'],'b'*32)
        self.store.contact_registered=lambda _:False
        self.assertEqual(self.store.route('123.92'),{'mode':'wait'})
        with self.store.db() as db:self.assertIsNone(db.execute('SELECT ready_contact FROM calls').fetchone()[0])

    def test_native_and_web_readiness_do_not_replace_each_other(self):
        ident=self.store.start('123.95','10010',2,'PJSIP/xiaomi-gateway-1234abcd')
        web='a'*32;native='remote-native-'+'X'*15;new_native='remote-native-'+'Y'*15
        web_retry=[];native_retry=[]
        self.store.contact_registered=lambda c:c==web
        self.store.native_contact_registered=lambda c:c in (native,new_native)
        self.store.retry_pending=lambda *args:web_retry.append(args)
        self.store.retry_native_pending=lambda *args:native_retry.append(args)
        for client,contact in [('web',web),('native',native)]:
            call=self.store.listen({'contact':contact},timeout=0,client=client)['calls'][0]
            self.assertEqual((call['id'],call['device'],call['simSlot']),(ident,'xiaomi',2))
            self.assertTrue(self.store.ready({'id':ident,'contact':contact},client)['accepted'])
            self.assertEqual(self.store.route('123.95',client)['contact'],contact)
            if client=='native':self.assertEqual(self.store.route('123.95',client)['callId'],ident)
        for client,contact in [('web',web),('native',native)]:
            self.assertEqual(self.store.listen({'contact':contact},timeout=0,client=client),{'calls':[]})
        self.store.ready({'id':ident,'contact':new_native},'native')
        self.assertEqual(self.store.route('123.95')['contact'],web)
        self.assertEqual(web_retry,[('123.95',web)])
        self.assertEqual(native_retry,[('123.95',native),('123.95',new_native)])
        self.assertFalse(self.store.pending_contact('123.95',native,'native'))
        self.store.native_contact_registered=lambda _:False
        self.assertEqual(self.store.route('123.95','native'),{'mode':'wait'})
        self.assertEqual(self.store.route('123.95')['contact'],web)
        self.store.end('123.95')
        for client in ('web','native'):self.assertEqual(self.store.route('123.95',client),{'mode':'expired'})

    def test_native_contact_is_endpoint_specific_and_requires_current_registration(self):
        native='remote-native-'+'Ab3'*5;ident=self.store.start('123.96','10010')
        self.store.native_contact_registered=lambda _:False
        self.assertEqual(self.store.ready({'id':ident,'contact':native},'native'),{'accepted':False,'registered':False})
        for client,contact in [('web',native),('native','a'*32),('native','remote-native'),('native',native+'@evil')]:
            with self.assertRaises(ValueError):self.store.ready({'id':ident,'contact':contact},client)
        from types import SimpleNamespace
        with patch.object(m.subprocess,'run',return_value=SimpleNamespace(stdout=' contact : sip:'+native+'@127.0.0.1;transport=WS\n')) as run:
            self.assertTrue(m.registered_remote_contact(native,'native'))
            self.assertEqual(run.call_args.args[0][-1],'pjsip show aor remote-native')
            self.assertFalse(m.registered_remote_contact(native))
        requests=[]
        def rpc(message):requests.append(message);return {'mode':'ready','contact':native,'left':2,'callId':ident}
        self.assertEqual(m.wait_ready('123.96',rpc=rpc,client='native')['contact'],native)
        self.assertEqual(requests,[{'action':'route','channel':'123.96','client':'native'}])
        with self.assertRaises(ValueError):m.wait_ready('123.96',rpc=rpc)

    def test_native_uuid_is_bound_to_call_and_rejects_ambiguous_agi_values(self):
        ident=self.store.start('123.101','10010',1,'PJSIP/gsmgateway-1234abcd')
        first='remote-native-'+'A'*15;second='remote-native-'+'B'*15
        for contact in (first,second):
            self.store.ready({'id':ident,'contact':contact},'native')
            value=m.wait_ready('123.101',rpc=lambda _:self.store.route('123.101','native'),client='native')
            self.assertEqual((value['contact'],value['callId']),(contact,ident))
        invalid_version='-'.join([*ident.split('-')[:2],'5'+ident.split('-')[2][1:],*ident.split('-')[3:]])
        for invalid in (None,'',ident.upper(),ident+','+ident,invalid_version,'unknown'):
            with self.subTest(identity=invalid),self.assertRaises(ValueError):
                m.wait_ready('123.101',rpc=lambda _:{'mode':'ready','contact':first,'callId':invalid},client='native')
        with patch.object(m.sys,'stdin',io.StringIO('200 result=1\n')),patch.object(m.sys,'stdout',new_callable=io.StringIO) as output:
            m.agi_set('REMOTE_READY_CALL_ID',ident)
            self.assertEqual(output.getvalue(),'SET VARIABLE REMOTE_READY_CALL_ID '+ident+'\n')
        for invalid in (ident+'\nEXEC Hangup',ident+',bad',ident.upper()):
            with self.assertRaises(ValueError):m.agi_set('REMOTE_READY_CALL_ID',invalid)

    def test_wait_ready_is_bounded_and_never_answers_or_dials(self):
        clock=[100.0];requests=[]
        def tick(seconds):clock[0]+=seconds
        def rpc(message):requests.append(message);return {'mode':'wait'}
        result=m.wait_ready('123.9',rpc=rpc,clock=lambda:clock[0],sleep=tick,limit=1)
        self.assertEqual(result,{'mode':'expired','left':0});self.assertEqual(clock[0],101)
        self.assertTrue(all(r=={'action':'route','channel':'123.9'} for r in requests))
        for route in [{'mode':'legacy'},{'mode':'expired'},{'mode':'ready','contact':'a'*32}]:
            self.assertEqual(m.wait_ready('123.9',rpc=lambda _:route)['mode'],route['mode'])
        with self.assertRaises(ValueError):m.wait_ready('123.9',rpc=lambda _:{'mode':'ready','contact':'unsafe'})
        with self.assertRaises(ValueError):m.wait_ready('123.9',rpc=lambda _:{'mode':'answer'})
        self.assertEqual(m.wait_ready('123.9',rpc=lambda _:{'mode':'ready','contact':'a'*32,'left':3})['left'],3)
        for invalid in [0,-1,True,'45']:
            with self.assertRaises(ValueError):m.wait_ready('123.9',rpc=lambda _:{'mode':'ready','contact':'a'*32,'left':invalid})

    def test_persistent_cookie_login_reopen_logout_expiry_and_rotation(self):
        owner=hashlib.sha256(b'private').hexdigest()
        server=ThreadingHTTPServer(('127.0.0.1',0),m.handler(self.store,owner,'v'*32))
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        def request(path,data=None,cookie=None,origin=m.ORIGIN):
            # Each request uses a NEW connection, as on an app reopen. No Basic.
            conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=3)
            headers={'X-Forwarded-Proto':'https','X-Phone-Gateway':'1','Origin':origin,'Content-Type':'application/json'}
            if cookie:headers['Cookie']=cookie
            conn.request('GET' if data is None else 'POST',path,None if data is None else json.dumps(data),headers)
            response=conn.getresponse();result=(response.status,dict(response.getheaders()),json.loads(response.read()));conn.close();return result
        try:
            status,headers,_=request('/session');self.assertEqual(status,401);self.assertNotIn('WWW-Authenticate',headers)
            self.assertEqual(request('/login',{'username':'owner','password':'wrong'})[0],401)
            self.assertEqual(request('/login',{'username':'owner','password':'private'},origin='https://evil.test')[0],403)
            status,headers,_=request('/login',{'username':'owner','password':'private'});self.assertEqual(status,200)
            raw=headers['Set-Cookie'];cookie=raw.split(';')[0];token=cookie.split('=',1)[1]
            for attribute in ['Secure','HttpOnly','SameSite=Strict','Path=/','Max-Age=2592000']:self.assertIn(attribute,raw)
            self.assertNotIn('private',raw)
            self.assertEqual(request('/session',cookie=cookie)[2]['password'],'v'*32)
            self.assertTrue(m.Store(self.folder).session(token,owner))  # service restart
            with self.store.db() as db:self.assertNotEqual(db.execute('SELECT token_hash FROM sessions').fetchone()[0],token)
            self.assertFalse(self.store.session(token,'0'*64))
            self.assertEqual(request('/session',cookie=m.SESSION_COOKIE+'='+'0'*64)[0],401)
            self.assertEqual(request('/logout',{},cookie)[0],200)
            self.assertEqual(request('/session',cookie=cookie)[0],401)
            token=self.store.new_session(owner)
            with self.store.db() as db:db.execute('UPDATE sessions SET expires=0')
            self.assertFalse(self.store.session(token,owner))
        finally:server.shutdown();server.server_close();worker.join()

    def test_http_auth_https_origin_and_request_shape(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),m.handler(self.store,hashlib.sha256(b'private').hexdigest()))
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        def request(path,body=None,headers=None):
            h={'Authorization':'Basic '+base64.b64encode(b'owner:private').decode(),'X-Forwarded-Proto':'https','X-Phone-Gateway':'1','Origin':m.ORIGIN,'Content-Type':'application/json'};h.update(headers or {})
            r=urllib.request.Request('http://127.0.0.1:'+str(server.server_port)+path,data=None if body is None else json.dumps(body).encode(),headers=h)
            try:
                with urllib.request.urlopen(r,timeout=3) as response:return response.status,json.load(response)
            except urllib.error.HTTPError as error:return error.code,None
        try:
            self.assertEqual(request('/key')[0],200)
            self.assertEqual(request('/key',headers={'Authorization':'invalid'})[0],401)
            self.assertEqual(request('/key',headers={'X-Forwarded-Proto':'http'})[0],403)
            self.assertEqual(request('/subscribe',self.target(),{'Origin':'https://evil.test'})[0],403)
            self.assertEqual(request('/subscribe',self.target())[0],200)
            self.assertEqual(request('/test',{}, {'Authorization':'invalid'})[0],401)
            # The user-facing test-notification feature was removed.  Keep
            # authentication behavior, but ensure a valid session cannot
            # resurrect the retired endpoint.
            self.assertEqual(request('/test',{})[0],404)
            self.assertEqual(request('/call/not-a-uuid')[0],400)
            self.assertEqual(request('/unsubscribe',{'endpoint':self.target()['endpoint']})[0],200)
            proof=self.delivery()
            status=request('/receipt-status',proof,{'Authorization':'invalid'})
            self.assertEqual(status[0],200);self.assertTrue(status[1]['active'])
            self.assertEqual(set(status[1]),{'active','callId'})
            self.assertEqual(request('/receipt-status',{**proof,'proof':'0'*64},{'Authorization':'invalid'})[0],403)
            self.assertEqual(request('/receipt-status',proof,{'Origin':'https://evil.test'})[0],403)
            self.assertEqual(request('/receipt-status',proof,{'X-Forwarded-Proto':'http'})[0],403)
            pending=request('/listen',{'contact':'c'*32});self.assertEqual(pending[0],200)
            pending_id=pending[1]['calls'][0]['id']
            self.assertTrue(request('/ready',{'id':pending_id,'contact':'c'*32})[1]['accepted'])
            self.assertEqual(request('/ready',{'id':pending_id,'contact':'c'*32},{'Origin':'https://evil.test'})[0],403)
            native='remote-native-'+'A1b'*5
            self.assertEqual(request('/native/listen',{'contact':native},{'Authorization':'invalid'})[0],401)
            self.assertEqual(request('/native/listen',{'contact':native},{'Origin':'https://evil.test'})[0],403)
            self.assertEqual(request('/native/listen',{'contact':'c'*32})[0],400)
            self.assertEqual(request('/native/listen',{'contact':native})[1]['calls'][0]['id'],pending_id)
            self.assertTrue(request('/native/ready',{'id':pending_id,'contact':native})[1]['accepted'])
            self.assertEqual(self.store.route('123.77')['contact'],'c'*32)
            self.assertEqual(self.store.route('123.77','native')['contact'],native)
            self.assertEqual(request('/receipt',{**proof,'phase':'presented'},{'Authorization':'invalid'})[0],200)
            self.assertEqual(request('/receipt',{**proof,'proof':'0'*64,'phase':'opened'},{'Authorization':'invalid'})[0],403)
            self.assertEqual(request('/receipt',{**proof,'phase':'opened'},{'Origin':'https://evil.test'})[0],403)
        finally:server.shutdown();server.server_close();worker.join()

class PendingRecoveryChecks(unittest.TestCase):
    def fixture(self,change=None):
        channel='123.900';contact='b'*32;name='PJSIP/remote-00000002'
        parent=['PJSIP/gsmgateway-00000001','gsm-in','s','9','Ring','Dial',
                'PJSIP/remote/sip:'+'a'*32+'@127.0.0.1:1234;transport=ws,35','','','','0','1','',channel]
        peer=[name,'gsm-in','s','1','Ringing','AppDial','(Outgoing Line)','','','','0','1','','123.901']
        info={'Name':name,'Type':'PJSIP','UniqueID':'123.901','LinkedID':channel,'State':'Ringing (5)'}
        state={'parent':parent,'peer':peer,'info':info,'commands':[],'lists':0,'details':0}
        if change:change(state)
        def cli(command):
            state['commands'].append(command)
            if command=='core show channels concise':
                state['lists']+=1
                rows=[state['parent'],state['peer'],*state.get('extras',[])]
                if state['lists']>1 and state.get('lateRows'):rows=state['lateRows']
                return '\n'.join('!'.join(row) for row in rows)
            if command.startswith('core show channel '):
                state['details']+=1
                detail=state.get('lateInfo',state['info']) if state['details']>1 else state['info']
                return ' -- General --\n'+''.join(' '+key+': '+value+'\n' for key,value in detail.items())+' --   PBX   --\n'
            if command=='channel request hangup '+name:return 'Requested Hangup'
            self.fail('Unexpected PBX command: '+command)
        return state,lambda registered=lambda _:True,pending=lambda *_:True:m.recover_pending_remote(channel,contact,registered,pending,cli)

    def assert_no_hangup(self,state,check):
        self.assertFalse(check())
        self.assertFalse(any(c.startswith('channel request hangup ') for c in state['commands']))

    def test_only_stale_unanswered_browser_peer_is_cancelled(self):
        state,check=self.fixture()
        self.assertTrue(check())
        self.assertEqual([c for c in state['commands'] if c.startswith('channel request hangup ')],
                         ['channel request hangup PJSIP/remote-00000002'])

    def test_expired_or_unregistered_ownership_does_not_touch_pbx(self):
        for registered,pending in [(lambda _:False,lambda *_:True),(lambda _:True,lambda *_:False)]:
            state,check=self.fixture()
            self.assertFalse(check(registered,pending));self.assertEqual(state['commands'],[])
        for channel,contact in [('123.9;all','b'*32),('123.9','b'*31),('all','b'*32),(None,'b'*32)]:
            with self.subTest(channel=channel),self.assertRaises(ValueError):
                m.recover_pending_remote(channel,contact,lambda _:True,lambda *_:True,lambda _:self.fail('CLI on invalid identity'))

    def test_wrong_parent_state_context_application_or_target_is_refused(self):
        for index,value in [(0,'PJSIP/other-00000001'),(1,'remote-in'),(4,'Up'),(5,'AGI'),
                            (6,'PJSIP/remote/sip:'+'b'*32+'@127.0.0.1,35'),
                            (6,'PJSIP/remote/sip:'+'a'*32+'@127.0.0.1&PJSIP/remote-native,35'),(13,'123.999')]:
            with self.subTest(index=index,value=value):
                state,check=self.fixture(lambda s:s['parent'].__setitem__(index,value))
                self.assert_no_hangup(state,check)

    def test_answered_other_linked_or_native_peer_is_refused(self):
        for key,value in [('Name','PJSIP/other-00000002'),('Type','Local'),('LinkedID','123.999'),('State','Up (6)')]:
            with self.subTest(key=key):
                state,check=self.fixture(lambda s:s['info'].__setitem__(key,value))
                self.assert_no_hangup(state,check)
        for index,value in [(0,'PJSIP/remote-native-00000002'),(4,'Up')]:
            state,check=self.fixture(lambda s:s['peer'].__setitem__(index,value))
            self.assert_no_hangup(state,check)

    def test_ambiguous_peer_or_metadata_is_refused(self):
        for change in [lambda s:s.update(extras=[list(s['peer'])]),
                       lambda s:s['info'].__setitem__('State','Ringing (5)\n State: Up (6)')]:
            state,check=self.fixture(change);self.assert_no_hangup(state,check)

    def test_races_recheck_peer_identity_parent_and_pending_contact(self):
        for change in [lambda s:s.update(lateInfo={**s['info'],'State':'Up (6)'}),
                       lambda s:s.update(lateInfo={**s['info'],'UniqueID':'123.999'}),
                       lambda s:s.update(lateRows=[[*s['parent'][:4],'Up',*s['parent'][5:]],s['peer']])]:
            state,check=self.fixture(change);self.assert_no_hangup(state,check)
        for which in ['registered','pending']:
            state,check=self.fixture();calls=[]
            def current(*_):calls.append(1);return len(calls)==1
            self.assertFalse(check(**{which:current}))
            self.assertFalse(any(c.startswith('channel request hangup ') for c in state['commands']))

    def test_store_queues_only_changed_live_registered_readiness(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'push';m.setup(path);store=m.Store(path);queued=[]
            store.retry_pending=lambda *args:queued.append(args)
            store.contact_registered=lambda c:c in ('a'*32,'b'*32)
            ident=store.start('123.900','10010')
            self.assertFalse(store.ready({'id':ident,'contact':'c'*32})['accepted'])
            self.assertEqual(queued,[])
            self.assertTrue(store.ready({'id':ident,'contact':'a'*32})['accepted'])
            self.assertTrue(store.ready({'id':ident,'contact':'a'*32})['accepted'])
            self.assertTrue(store.ready({'id':ident,'contact':'b'*32})['accepted'])
            self.assertEqual(queued,[('123.900','a'*32),('123.900','b'*32)])
            self.assertFalse(store.pending_contact('123.900','a'*32))
            self.assertTrue(store.pending_contact('123.900','b'*32))
            store.end('123.900')
            self.assertFalse(store.pending_contact('123.900','b'*32))
            self.assertFalse(store.ready({'id':ident,'contact':'a'*32})['accepted'])
            self.assertEqual(len(queued),2)

if __name__=='__main__':unittest.main()
