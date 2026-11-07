#!/usr/bin/env python3
"""Fast contract checks for the SMS -> Web Push notification path.

These checks intentionally inspect the product boundary without creating a
subscription or contacting a push provider.  They can run on a development
Mac where the production crypto and provider dependencies are unavailable.
"""
from pathlib import Path
import base64
import io
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
VOICE = ROOT / "voice"
sys.path.insert(0, str(VOICE))
sys.path.insert(0, str(ROOT))

import incoming_push  # noqa: E402
import asterisk_sms_ingest as ingest  # noqa: E402


class SmsNotificationContractTests(unittest.TestCase):
    def test_agi_evaluates_fields_and_preserves_multiline_unicode_bytes(self):
        value='第一行\r\n第二行, "引号" ) \\ ${NOT_EXECUTED}\n'+'正文'*2000
        incoming=io.BytesIO(b'200 result=1 ('+base64.b64encode(value.encode())+b')\n')
        outgoing=io.BytesIO()
        with mock.patch.object(ingest.sys,'stdin',mock.Mock(buffer=incoming)), \
                mock.patch.object(ingest.sys,'stdout',mock.Mock(buffer=outgoing)):
            self.assertEqual(ingest.command('MESSAGE(body)'),value)
        self.assertEqual(outgoing.getvalue(),b'GET FULL VARIABLE ${RP_SMS_FIELD_B64(MESSAGE(body))}\n')

    def test_agi_rejects_literal_expression_and_missing_response(self):
        for reply in (b'200 result=1 (MESSAGE(body))\n',b'200 result=0\n',b''):
            with self.subTest(reply=reply),mock.patch.object(ingest.sys,'stdin',mock.Mock(buffer=io.BytesIO(reply))), \
                    mock.patch.object(ingest.sys,'stdout',mock.Mock(buffer=io.BytesIO())):
                with self.assertRaises(ValueError): ingest.command('MESSAGE(body)')

    def test_agi_delivery_report_does_not_become_received_sms(self):
        with mock.patch.object(ingest.sys,'argv',['ingest.py','gsmgateway']), \
                mock.patch.object(ingest,'read_agi_headers'),mock.patch.object(ingest,'command',return_value='sent'), \
                mock.patch.object(ingest.syslog,'syslog'), \
                mock.patch.object(ingest.urllib.request,'urlopen') as upload:
            self.assertEqual(ingest.main(),0)
            upload.assert_not_called()

    def test_sms_push_is_disabled_but_history_delivery_is_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            state = incoming_push.Store(folder)
            with state.db() as db:
                db.execute("INSERT INTO subscriptions VALUES (?,?,?)", ("test", '{"endpoint":"https://web.push.apple.com/test","keys":{}}', 0))
            result = state.deliver_sms({"kind": "sms", "id": "sms-contract", "sender": "10010"}, sender=lambda *_: 201)
            self.assertTrue(result["disabled"])
            self.assertEqual(result["sent"], 0)

    def test_worker_only_has_call_notification_branches(self):
        worker = (ROOT / "rp" / "service-worker.js").read_text(encoding="utf-8")
        self.assertIn("if(value.kind!=='incoming' || !callID(value.id)) return;", worker)
        self.assertNotIn("新短信", worker)
        self.assertNotIn("sms-notification", worker)
        self.assertNotIn("notification-test", worker)
        self.assertNotIn("通知测试", worker)
        self.assertNotIn("actions:[{action:'answer'", worker)

        page = (ROOT / "rp" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("sms-notification", page)
        self.assertIn("开启来电通知", page)
        self.assertIn("当前浏览器不支持后台通知", page)
        self.assertIn("系统已禁止通知，请在设置中允许", page)
        self.assertNotIn("testNotifications", page)
        self.assertNotIn("callAPI('test',{})", page)
        self.assertIn("callAPI('notification-status')", page)

    def test_liquid_glass_ui_contract_preserves_title_and_thin_edges(self):
        page = (ROOT / "rp" / "index.html").read_text(encoding="utf-8")
        self.assertIn("#pageTitle{text-shadow:none", page)
        self.assertIn("body>header,#pageTitle,.number-wrap,#number,.conversation-identity,#messageHeading{filter:none", page)
        self.assertIn("--glass-rim-width:.65px", page)
        self.assertIn(".bottom-tabs[data-dragging]::before{transition:none}", page)
        self.assertIn("--tab-progress:0", page)
        self.assertIn("#callStatus{text-align:center;flex:none;min-height:18px", page)
        self.assertIn('.number-menu[data-placement="within"]{top:calc(100% + 8px)', page)
        self.assertIn('function scheduleMessagePolling()', page)
        self.assertIn("function messageRefreshAllowed()", page)
        self.assertIn("['phone','sms'].includes(document.body.dataset.panel)", page)
        self.assertIn('onCallAnswered: currentOnly(() => { stopMessagePolling();', page)
        self.assertIn('if(!notified)restorePhone();', page)
        self.assertIn('messagePollingSuspended=true;clearMessageHistory();', page)
        self.assertIn('messagePollingSuspended=false;', page)
        self.assertIn("localStorage.getItem('activeCallStartedAt')", page)
        self.assertIn("localStorage.removeItem('activeCallStartedAt')", page)
        self.assertIn("const restored=restoreCallView();if(!restored)try{localStorage.removeItem('activeCallStartedAt');}", page)
        self.assertIn('stopIncomingWatch();stopMessagePolling();stopDeviceStatusRefresh()', page)
        self.assertIn('function scheduleReconnect()', page)
        self.assertIn("function phoneRegistered()", page)
        self.assertIn("user?.session&&user.session.state!=='Terminated'", page)
        self.assertIn('const result=await connect(credentials);refreshDeviceStatus();loadMessages(false,true);return result;', page)
        self.assertIn('navigator.onLine===false', page)
        self.assertIn("window.addEventListener('offline'", page)

    def test_default_receiver_route_failure_keeps_audible_fallback_without_error(self):
        page = (ROOT / "rp" / "index.html").read_text(encoding="utf-8")
        self.assertIn("lease.desired==='speaker'?'声音初始化失败，请重试':''", page)
        self.assertIn("outputLease?.desired==='speaker'?'声音切换超时，请重试':''", page)
        self.assertIn("if(explicit||mode==='speaker')$('audioRouteStatus')", page)

    def test_active_sources_do_not_reference_retired_server(self):
        paths = [
            ROOT / "rp" / "index.html",
            ROOT / "rp" / "service-worker.js",
            VOICE / "incoming_push.py",
            ROOT / "ios" / "GatewayAPI.swift",
        ]
        for path in paths:
            self.assertNotIn("8.138.81.18", path.read_text(encoding="utf-8"), str(path))

    def test_agi_uses_owned_notification_socket_and_sms_envelope(self):
        ingest = (ROOT / "asterisk_sms_ingest.py").read_text(encoding="utf-8")
        self.assertNotIn("notify.sock", ingest)
        self.assertNotIn("'action':'sms'", ingest)
        self.assertIn("output = sys.stdout.buffer", ingest)
        self.assertIn("sys.stdin.buffer.readline(90000)", ingest)
        self.assertNotIn("command(sys.stdout.buffer", ingest)

    def test_voice_configuration_installs_agi_for_asterisk(self):
        configure = (ROOT / "configure_voice.py").read_text(encoding="utf-8")
        self.assertIn("os.chmod(voice_root, 0o751)", configure)
        self.assertIn("os.chown(incoming_agi, 0, group)", configure)
        self.assertIn("os.chmod(incoming_agi, 0o750)", configure)
        self.assertIn("private_root.mkdir(mode=0o750", configure)
        self.assertIn("os.chown(private_root, 0, group)", configure)
        self.assertIn("write_private(private_root / 'asterisk_sms_ingest.py'", configure)
        self.assertIn("group, 0o750", configure)
        self.assertIn("os.chmod(intake_token, 0o640)", configure)

    def test_incoming_service_waits_for_network_online(self):
        unit = (VOICE / "original-sim-incoming.service").read_text(encoding="utf-8")
        self.assertIn("After=network-online.target asterisk.service", unit)
        self.assertIn("Wants=network-online.target", unit)
        # A local proxy address from a different host is not a deployable default.
        self.assertNotIn("Environment=ORIGINAL_SIM_PUSH_PROXY=", unit)

    def test_device_status_is_read_only_and_shows_reachable_gateways(self):
        source = (VOICE / "incoming_push.py").read_text(encoding="utf-8")
        page = (ROOT / "rp" / "index.html").read_text(encoding="utf-8")
        self.assertIn("self.path == '/device-status'", source)
        self.assertIn("pjsip show contacts", source)
        self.assertIn("function refreshDeviceStatus()", page)
        self.assertNotIn('class="device-state"', page)
        self.assertIn('scheduleDeviceStatusRefresh()', page)
        self.assertIn("account?.open&&!event.target.closest('.account')", page)
        self.assertIn("if(account)account.open=false", page)

    def test_notification_service_fails_fast_without_vapid_key(self):
        source = (VOICE / "incoming_push.py").read_text(encoding="utf-8")
        self.assertIn("if args.action == 'serve':\n        # Fail at service startup", source)
        self.assertIn("        store.public_key()\n", source)
        self.assertIn("expiry=payload.get('expiresAt')", source)
        self.assertIn("ttl=45 if not isinstance(expiry,(int,float))", source)

    def test_incoming_call_metadata_keeps_authenticated_device_and_sim(self):
        with tempfile.TemporaryDirectory() as folder:
            state = incoming_push.Store(folder)
            call_id = state.start(
                "1234.56",
                "+8619057485769",
                sim_slot=2,
                pbx_channel="PJSIP/xiaomi-gateway-abcdef12",
            )
            with state.db() as db:
                row = db.execute("SELECT sim_slot,device FROM calls WHERE id=?", (call_id,)).fetchone()
            self.assertEqual((row["sim_slot"], row["device"]), (2, "xiaomi"))
            pending = state.listen({"contact": "a" * 32}, timeout=0)
            self.assertEqual(pending["calls"][0]["device"], "xiaomi")
            self.assertEqual(pending["calls"][0]["simSlot"], 2)

if __name__ == "__main__":
    unittest.main()
