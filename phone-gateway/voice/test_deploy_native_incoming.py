"""Exercise actual deployment/rollback code with files and SQLite, mocked PBX."""
import contextlib
import hashlib
import http.client
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import deploy_native_incoming as deployment
import incoming_push


class DeploymentRecoveryChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / 'deployment'
        self.folder.mkdir()
        self.source = deployment.REMOTE
        for name in ('/opt/original-sim-voice', '/etc/asterisk', '/opt/smsgate-private'):
            self.source = self.source.replace(name, str(self.root / name.lstrip('/')))
        self.api = self.root / 'opt/original-sim-voice/incoming_push.py'
        self.route = self.root / 'etc/asterisk/extensions.conf'
        self.db = self.root / 'opt/original-sim-voice/push-state/calls.sqlite3'
        self.db.parent.mkdir(parents=True)
        (self.api.parent / 'test-authorizations').mkdir()
        self.route.parent.mkdir(parents=True)
        self.protected = self.root / 'unchanged'
        self.protected.write_text('credentials placeholder')
        self.config = {'attempt':'owned-attempt','owner':'service-owner','guard':'owned-guard',
                       'old':{},'new':{},'protected':[str(self.protected)]}
        for name, path in [('api',self.api), ('route',self.route)]:
            path.write_text('old '+name)
            (self.folder/(name+'.candidate')).write_text('new '+name)
            self.config['old'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
            self.config['new'][name] = hashlib.sha256(('new '+name).encode()).hexdigest()
        (self.folder/'config.json').write_text(json.dumps(self.config))
        with sqlite3.connect(self.db) as db:
            db.execute('CREATE TABLE subscriptions (id TEXT,payload TEXT)')
            db.execute('CREATE TABLE sessions (token_hash TEXT,payload TEXT)')
            db.execute('CREATE TABLE calls (id TEXT)')
            db.execute("INSERT INTO subscriptions VALUES ('existing','private payload')")
            db.execute("INSERT INTO sessions VALUES ('existing','private session')")
        self.channels = 'Message/ast_msg_queue!default!s'
        self.commands = []

    def command(self, argv, **kwargs):
        self.commands.append(argv)
        if argv[0] == '/usr/sbin/asterisk':
            text = {'database get original-sim service-owner':'Value: service-owner',
                    'database get original-sim live':'Value: 1',
                    'database get original-sim test-attempt':'Database entry not found.',
                    'database get original-sim gateway':'Value: gsmgateway',
                    'core show channels concise':self.channels,
                    'pjsip show contacts':'Contact: gsmgateway/sip:one Avail\nContact: xiaomi-gateway/sip:two Avail',
                    'dialplan reload':'Dialplan reloaded.'}[argv[2]]
        else:
            self.assertIn(argv[0], ('systemctl','systemd-run'))
            text = 'active' if argv[1] == 'is-active' else ''
        return subprocess.CompletedProcess(argv,0,stdout=text,stderr='')

    def run_action(self, action):
        scope = {'FOLDER':str(self.folder),'ACTION':action}
        # CPython on this Mac has no listxattr; production Linux still checks it.
        with patch('subprocess.run',side_effect=self.command), patch('os.listxattr',return_value=[],create=True), contextlib.redirect_stdout(io.StringIO()):
            exec(compile(self.source,'remote-deployment','exec'),scope)

    def test_promotion_and_rollback_preserve_private_rows_and_additive_column(self):
        self.run_action('apply')
        self.assertEqual(self.api.read_text(),'new api')
        with sqlite3.connect(self.db) as db:db.execute('ALTER TABLE calls ADD COLUMN native_ready_contact TEXT')
        self.run_action('rollback')
        self.assertEqual(self.api.read_text(),'old api')
        self.assertEqual(self.route.read_text(),'old route')
        with sqlite3.connect(self.db) as db:
            self.assertIn('native_ready_contact',{r[1] for r in db.execute('PRAGMA table_info(calls)')})
            self.assertEqual(db.execute('SELECT * FROM subscriptions').fetchall(),[('existing','private payload')])
            self.assertEqual(db.execute('SELECT * FROM sessions').fetchall(),[('existing','private session')])
        self.assertTrue((self.folder/'rolled-back').exists())

    def test_partial_installation_restores_only_changed_file(self):
        self.run_action('apply');self.route.write_text('old route')
        self.run_action('rollback')
        self.assertEqual(self.api.read_text(),'old api')
        self.assertEqual(self.route.read_text(),'old route')

    def test_foreign_revision_blocks_entire_rollback(self):
        self.run_action('apply');self.route.write_text('foreign route')
        with self.assertRaisesRegex(AssertionError,'Foreign revision'):self.run_action('rollback')
        self.assertEqual(self.api.read_text(),'new api')
        self.assertFalse((self.folder/'rolled-back').exists())

    def test_commit_cancels_guard_and_late_guard_leaves_new_files(self):
        self.run_action('apply');(self.folder/'verified.json').write_text('{}')
        self.run_action('commit')
        with self.assertRaises(SystemExit) as result:self.run_action('rollback')
        self.assertEqual(result.exception.code,0)
        self.assertEqual(self.api.read_text(),'new api')
        self.assertIn(['systemctl','stop','owned-guard.timer'],self.commands)

    def test_busy_call_prevents_promotion_without_starting_guard(self):
        self.channels += '\nPJSIP/gsmgateway-00000001!gsm-in!s'
        with self.assertRaisesRegex(AssertionError,'Voice call'):self.run_action('apply')
        self.assertEqual(self.api.read_text(),'old api')
        self.assertFalse(any(c[0]=='systemd-run' for c in self.commands))

    def test_http_probe_uses_actual_admission_session_contract_and_owned_logout(self):
        self.db.unlink();self.db.parent.chmod(0o700)
        store=incoming_push.Store(self.db.parent)
        store.contact_registered=lambda _contact:False
        store.native_contact_registered=lambda _contact:False
        store.public_key=lambda:'isolated-test-key'
        credentials=self.root/'opt/smsgate-private/dashboard-state/credentials.json'
        credentials.parent.mkdir(parents=True)
        credentials.write_text(json.dumps({'owner_hash':'a'*64}))
        self.config['attempt']='0d67e2e0-f02b-4fa7-8029-9e7db9f65628'
        (self.folder/'config.json').write_text(json.dumps(self.config))
        server=ThreadingHTTPServer(('127.0.0.1',0),incoming_push.handler(store,'a'*64))
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        class TLSProxyFixture(http.client.HTTPConnection):
            def __init__(inner,host,timeout):
                self.assertEqual(host,'works.caufo.me')
                super().__init__('127.0.0.1',server.server_port,timeout=timeout)
            def request(inner,method,path,body=None,headers=None):
                # Only substitute transport and the real nginx prefix/TLS
                # marker. Keep app headers, cookie and API implementation real.
                super().request(method,path.removeprefix('/sms/api/calls'),body,
                                {**headers,'X-Forwarded-Proto':'https'})
        scope={'FOLDER':str(self.folder)}
        definitions=self.source.split("\nwith Path('"+str(self.api.parent/'test-authorizations/.arm.lock')+"')")[0]
        try:
            exec(compile(definitions,'deployment-http-check','exec'),scope)
            with patch('http.client.HTTPSConnection',TLSProxyFixture):result=scope['probe']()
            self.assertTrue(result['web']['authenticatedHandler'])
            self.assertTrue(result['native']['unregisteredContactRejected'])
            self.assertTrue(result['logoutVerified'])
            with store.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0],0)
        finally:
            server.shutdown();server.server_close();worker.join(2)


if __name__ == '__main__':unittest.main()
