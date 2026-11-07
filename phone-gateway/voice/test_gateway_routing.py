import ast
from pathlib import Path
import re
import subprocess
import time
import unittest
from unittest.mock import patch
import uuid
import gateway_routing as route
import configure_voice

ROOT = Path(__file__).resolve().parents[1]


class GatewayRoutingTest(unittest.TestCase):
    def status(self, selected, contacts, endpoint='xiaomi-gateway'):
        source = (ROOT / 'sms_dashboard.py').read_text()
        if 'database get original-sim gateway' not in source:
            source = route.dashboard(source)
        cls = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == 'Gateway')
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'voice_status')
        namespace = dict(re=re, subprocess=subprocess, time=time, uuid=uuid)
        exec(compile(ast.Module(body=[method], type_ignores=[]), '<candidate-status>', 'exec'), namespace)
        values = {'database get original-sim gateway': selected,
                  'pjsip show endpoint ' + endpoint: 'Endpoint: ' + endpoint + ' Not in use',
                  'pjsip show contacts': contacts,
                  'database get original-sim live': 'Value: 0'}
        calls = []
        def run(args, **kwargs):
            calls.append(args[-1])
            return subprocess.CompletedProcess(args, 0, values[args[-1]], '')
        with patch.object(subprocess, 'run', side_effect=run):
            value = namespace['voice_status'](None)
        return value, calls

    def test_selected_gateway_controls_status_not_old_phone(self):
        value, calls = self.status('Value: xiaomi-gateway', 'Contact: gsmgateway/old Avail 1\n')
        self.assertFalse(value['registered'])
        self.assertIn('pjsip show endpoint xiaomi-gateway', calls)
        value, _ = self.status('Value: xiaomi-gateway', 'Contact: xiaomi-gateway/new Avail 1\n')
        self.assertTrue(value['registered'])

    def test_missing_selection_preserves_existing_phone(self):
        value, _ = self.status('Database entry not found.', 'Contact: gsmgateway/old Avail 1', 'gsmgateway')
        self.assertTrue(value['registered'])

    def test_corrupt_selection_never_falls_back_or_executes_command(self):
        for selected in ('Value: bad', 'Value: gsmgateway;danger', 'Value: xiaomi-gateway\nValue: gsmgateway', ''):
            value, calls = self.status(selected, '')
            self.assertFalse(value['available'])
            self.assertEqual(calls, ['database get original-sim gateway'])

    def test_contact_prefix_collision_is_rejected(self):
        value, _ = self.status('Value: xiaomi-gateway', 'Contact: other-xiaomi-gateway/new Avail 1')
        self.assertFalse(value['registered'])

    def test_only_outgoing_target_changes(self):
        original = configure_voice.EXTENSIONS
        changed = route.extensions(original)
        start = original.index('[remote-in]\n')
        end = original.index('\n[', start + 1)
        self.assertEqual(changed[:start], original[:start])
        self.assertTrue(changed.endswith(original[end:]))
        self.assertIn('Dial(PJSIP/${VOICE_GATEWAY},60,', changed)
        self.assertIn('"${EXTEN:0:4}" = "9901"', changed)
        self.assertIn('"${EXTEN:0:4}" = "9902"', changed)
        self.assertIn('${OUTBOUND_NUMBER}', changed)
        self.assertIn('"${VOICE_GATEWAY}" != "xiaomi-gateway"]?closed)', changed)
        with self.assertRaises(ValueError): route.extensions(changed)

    def test_two_devices_have_fixed_uri_routes_and_default_original(self):
        changed = route.extensions(configure_voice.EXTENSIONS)
        self.assertIn('Set(OUTBOUND_NUMBER=${EXTEN})', changed)
        self.assertIn('Set(VOICE_GATEWAY=gsmgateway)', changed)
        self.assertIn('Set(VOICE_GATEWAY=xiaomi-gateway)', changed)
        self.assertIn('Set(OUTBOUND_NUMBER=${EXTEN:4})', changed)
        self.assertNotIn('PJSIP_HEADER(read,X-GSM-GATEWAY)', changed)

    def test_incoming_parent_accepts_only_two_real_endpoint_names(self):
        current = (ROOT / 'voice/incoming_push.py').read_text()
        legacy = current.replace("r'PJSIP/(?:gsmgateway|xiaomi-gateway)-[0-9a-f]{8}'", "r'PJSIP/gsmgateway-[0-9a-f]{8}'")
        source = route.incoming(legacy)
        self.assertEqual(source, current)
        self.assertIn("r'PJSIP/(?:gsmgateway|xiaomi-gateway)-[0-9a-f]{8}'", source)
        pattern = r'PJSIP/(?:gsmgateway|xiaomi-gateway)-[0-9a-f]{8}'
        for value in ('PJSIP/gsmgateway-00000001', 'PJSIP/xiaomi-gateway-0000000a'):
            self.assertIsNotNone(re.fullmatch(pattern, value))
        for value in ('PJSIP/remote-00000001', 'PJSIP/other-xiaomi-gateway-00000001'):
            self.assertIsNone(re.fullmatch(pattern, value))

    def test_incoming_source_is_added_to_each_browser_leg_only(self):
        original=('[remote-in]\nexten => _X.,1,NoOp(outgoing unchanged)\n\n[gsm-in]\n'
                  'exten => _!,1,Ringing()\n'
                  ' same => n,Dial(${REMOTE_CONTACTS},${REMOTE_READY_LEFT})\n'
                  ' same => n,Dial(${REMOTE_CONTACTS},${REMOTE_RING_LEFT})\n'
                  '\n[other]\nexten => s,1,Hangup()\n')
        changed=route.incoming_origin(original)
        self.assertEqual(changed.split('[gsm-in]')[0],original.split('[gsm-in]')[0])
        self.assertEqual(changed.count('b(incoming-origin-header^s^1(${INCOMING_DEVICE}^${INCOMING_SIM}))'),2)
        self.assertIn('${ARG1}" = "original" | "${ARG1}" = "xiaomi"',changed)
        self.assertIn('${ARG2}" = "1" | "${ARG2}" = "2"',changed)
        self.assertNotIn('DB(original-sim/gateway)',changed)
        with self.assertRaises(ValueError):route.incoming_origin(changed)
        with self.assertRaises(ValueError):route.incoming_origin(original.replace('${REMOTE_RING_LEFT}','${OTHER_LEFT}'))


if __name__ == '__main__': unittest.main()
