"""Metadata boundaries only; no SIP server, phone or network I/O."""
import importlib.util
import json
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('gateway_status', Path(__file__).with_name('read_gateway_status.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class GatewayStatusTests(unittest.TestCase):
    def test_truncated_cli_uses_full_registrar_identity(self):
        summary='Contact: xiaomi-gateway/sip:xiaomi-gateway@192.0.2.2 0123456789 Avail 1.0\n'
        record={'endpoint':'xiaomi-gateway','uri':'sip:xiaomi-gateway@192.0.2.251:62042;transport=TLS;x-ast-orig-host=10.0.0.2:36000'}
        def registry(value=record, ident='0123456789abcdef0123456789abcdef'):
            return '/registrar/contact/xiaomi-gateway;@'+ident+': '+json.dumps(value)
        self.assertEqual(m.gateway_contact(summary,'xiaomi-gateway',registry()),('192.0.2.251',62042))
        for rows in ('',registry(ident='a'*32),registry()+ '\n'+registry(),
                     registry({**record,'endpoint':'gsmgateway'}),
                     registry({**record,'uri':record['uri'].replace('TLS','UDP')}),
                     registry({**record,'uri':record['uri'].replace('sip:xiaomi-gateway@','sip:gsmgateway@')})):
            with self.assertRaises(RuntimeError):m.gateway_contact(summary,'xiaomi-gateway',rows)

    def test_two_devices_are_selected_independently_without_fallback(self):
        old='Contact: gsmgateway/sip:gsmgateway@192.0.2.1:5061 hash Unavail nan\n'
        new='Contact: xiaomi-gateway/sip:xiaomi-gateway@192.0.2.2:5062 hash Avail 1.0\n'
        self.assertEqual(m.gateway_contact(old+new,'xiaomi-gateway'),('192.0.2.2',5062))
        with self.assertRaises(RuntimeError):m.gateway_contact(old+new,'gsmgateway')
        with self.assertRaises(RuntimeError):m.gateway_contact(old+new+new,'xiaomi-gateway')
        for value in ('xiaomi-gateway;cmd','xiaomi-gateway-other','remote'):
            with self.assertRaises(ValueError):m.gateway_contact(old+new,value)

    def test_receive_stages_remain_separate(self):
        self.assertEqual(m.parse_status('v=1;rxDatagrams=10;rxAuthFailures=2;rxMalformed=1;rxUnexpectedPt=3;rxAudioPackets=4')['rxAuthFailures'],'2')
    def test_capture_policy_distinguishes_unknown_from_not_silenced(self):
        for value in ('true', 'false', 'unknown'):
            self.assertEqual(m.parse_status('v=1;captureSilenced='+value)['captureSilenced'], value)
        self.assertNotIn('captureSilenced', m.parse_status('v=1;state=IDLE'))
        for value in ('0', '1', 'True', 'unavailable', 'caller'):
            with self.assertRaises(ValueError): m.parse_status('v=1;captureSilenced='+value)

    def test_owned_browser_contact_does_not_block_gateway_status(self):
        contacts = ('Contact: gsmgateway/sip:gsmgateway@192.0.2.1:5061 hash Avail 2.0\n' +
                    'Contact: remote/sip:remote@127.0.0.1:1234 hash Avail 1.0\n')
        self.assertEqual(m.gateway_contact(contacts), ('192.0.2.1', 5061))
        native = 'Contact: remote-native/sip:remote-native@127.0.0.1:2345 hash Avail 1.0\n'
        self.assertEqual(m.gateway_contact(contacts + native), ('192.0.2.1', 5061))
        for name in ('remote-native-other', 'remote-native2'):
            with self.assertRaises(RuntimeError): m.gateway_contact(contacts + native.replace('remote-native/', name + '/'))

    def test_unreachable_or_ambiguous_gateway_is_rejected(self):
        contact = 'Contact: gsmgateway/sip:gsmgateway@192.0.2.1:5061 hash Avail 2.0\n'
        for contacts in ('',contact.replace(' Avail ',' Unavail '), contact+contact):
            with self.assertRaises(RuntimeError): m.gateway_contact(contacts)

    def test_unrelated_contact_is_rejected(self):
        contacts = ('Contact: gsmgateway/sip:gsmgateway@192.0.2.1:5061 hash Avail 2.0\n'+
                    'Contact: unrelated/sip:unrelated@192.0.2.2:5061 hash Avail 1.0\n')
        with self.assertRaises(RuntimeError): m.gateway_contact(contacts)

    def block(self, method='OPTIONS', transport='TLS', header=True):
        return ('<--- Received SIP response (300 bytes) from '+transport+':192.0.2.1:5061 --->\n' +
                'SIP/2.0 200 OK\r\nCSeq: 1 '+method+'\r\n'+
                ('X-Original-SIM-Status: v=1;state=IDLE\r\n' if header else '') +
                'Content-Length: 0\r\n\r\n')

    def test_matching_tls_options_response(self):
        self.assertEqual(m.parse_response(self.block(), '192.0.2.1', 5061)['state'], 'IDLE')

    def test_wrong_peer_transport_or_transaction_rejected(self):
        for block, ip, port in ((self.block('MESSAGE'),'192.0.2.1',5061),
                                (self.block(transport='UDP'),'192.0.2.1',5061),
                                (self.block(),'192.0.2.2',5061),(self.block(),'192.0.2.1',5062)):
            self.assertIsNone(m.parse_response(block,ip,port))

    def test_body_cannot_forge_status_header(self):
        block = self.block(header=False)+'X-Original-SIM-Status: v=1;state=BRIDGED\r\n'
        self.assertIsNone(m.parse_response(block,'192.0.2.1',5061))

    def test_partial_header_waits_for_terminator(self):
        self.assertIsNone(m.parse_response(self.block().rstrip('\r\n'),'192.0.2.1',5061))

    def test_known_status_and_explicit_preflight_age(self):
        result = m.parse_status('v=1;healthAtMs=100;elapsedMs=250;state=IDLE;head32=4294967295')
        self.assertEqual(result['preflightAgeMs'], 150)
        self.assertEqual(result['head32'], '4294967295')

    def test_unknown_or_sensitive_fields_rejected(self):
        for key in ('password','caller','number','command'):
            with self.assertRaises(ValueError): m.parse_status('v=1;' + key + '=secret')

    def test_duplicates_and_wrong_schema_rejected(self):
        for value in ('v=1;v=1', 'v=2;state=IDLE', 'state=IDLE', 'v=1;state=IDLE;state=BRIDGED'):
            with self.assertRaises(ValueError): m.parse_status(value)

    def test_header_injection_and_oversize_rejected(self):
        for value in ('v=1;state=IDLE\r\nSecret: secret', 'v=1;state='+'a'*65, 'v=1;'+'a'*1024):
            with self.assertRaises(ValueError): m.parse_status(value)

    def test_invalid_or_reversed_clock_rejected(self):
        for value in ('v=1;healthAtMs=250;elapsedMs=100', 'v=1;healthAtMs=unknown;elapsedMs=100'):
            with self.assertRaises(ValueError): m.parse_status(value)


if __name__ == '__main__': unittest.main()
