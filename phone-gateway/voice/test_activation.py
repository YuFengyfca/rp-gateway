"""Run the real provisioning program with an isolated ADB boundary. No device I/O."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

SCRIPT = Path(__file__).with_name('activate_android_gateway.sh')
PROGRAM = SCRIPT.read_text().split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
SECRET = 'a' * 32


def provision(devices='device', model='TYH211U', call_state='0', tunnel='', corrupt=False,
              adb_port='5038', server_name='true'):
    commands = []
    current = '<map><string name="own_number_slot_0">+8613800000000</string><string name="sip_connect_host">127.0.0.1</string><boolean name="use_stun" value="true"/></map>'
    def fake_run(command, input=None, **kwargs):
        nonlocal current
        commands.append((command, input))
        output = ''
        if command[-1] == 'devices':
            output = 'List of devices attached\n' + (f'SERIAL\t{devices}\n' if devices else '')
        elif 'ro.product.model' in command:
            output = model
        elif 'telephony.registry' in command:
            output = 'mCallState=' + call_state if call_state else 'unreadable'
        elif 'install' in command:
            output = 'Success'
        elif 'run-as' in command and 'cat' in command:
            output = 'broken' if corrupt and any(data for _, data in commands) else current
        elif input is not None:
            current = input
        return subprocess.CompletedProcess(command, 0, output, '')
    with tempfile.TemporaryDirectory() as folder:
        state = Path(folder) / 'state'
        state.write_text('Gateway username: gsmgateway\nGateway password: ' + SECRET + '\n')
        state.chmod(0o600)
        apk = Path(folder) / 'apk'
        apk.write_bytes(b'isolated fake apk')
        argv = ['python', str(SCRIPT), 'SERIAL', tunnel] if tunnel else ['python', str(SCRIPT)]
        code = 0
        out = io.StringIO()
        with patch.dict(os.environ, {'APK': str(apk), 'STATE': str(state), 'ADB_PORT': adb_port,
                                    'SIP_SEND_SERVER_NAME': server_name}), patch.object(sys, 'argv', argv), patch.object(subprocess, 'run', side_effect=fake_run), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                exec(compile(PROGRAM, str(SCRIPT), 'exec'), {})
            except SystemExit as error:
                code = error.code
        return code, commands, current, out.getvalue()


class ActivationChecks(unittest.TestCase):
    def test_missing_unauthorized_or_foreign_device_never_installs(self):
        for values in ({'devices': ''}, {'devices': 'unauthorized'}, {'model': 'Other'}):
            code, commands, _, _ = provision(**values)
            self.assertEqual(code, 3)
            self.assertFalse(any('install' in command for command, _ in commands))

    def test_busy_or_unknown_call_state_never_installs(self):
        for state in ('1', '2', ''):
            code, commands, _, _ = provision(call_state=state)
            self.assertEqual(code, 3)
            self.assertFalse(any('install' in command for command, _ in commands))

    def test_direct_connection_clears_old_tunnel_preserves_sim_and_stun(self):
        code, commands, xml, output = provision()
        self.assertEqual(code, 0)
        values = {node.get('name'): node.text or node.get('value', '') for node in ET.fromstring(xml)}
        self.assertEqual(values['sip_connect_host'], '')
        self.assertEqual(values['own_number_slot_0'], '+8613800000000')
        self.assertEqual(values['use_stun'], 'true')
        self.assertEqual(values['sip_tls'], 'true')
        self.assertEqual(values['srtp_enabled'], 'true')
        self.assertNotIn(SECRET, output)
        self.assertFalse(any(SECRET in argument for command, _ in commands for argument in command))
        self.assertTrue(any('am' in command and 'start' in command for command, _ in commands))
        self.assertTrue(any(command[-3:] == ['svc', 'wifi', 'enable'] for command, _ in commands))
        self.assertFalse(any('start-foreground-service' in command for command, _ in commands))

    def test_explicit_tunnel_sets_destination_and_skips_stun(self):
        code, _, xml, _ = provision(tunnel='127.0.0.1')
        self.assertEqual(code, 0)
        values = {node.get('name'): node.text or node.get('value', '') for node in ET.fromstring(xml)}
        self.assertEqual(values['sip_connect_host'], '127.0.0.1')
        self.assertEqual(values['use_stun'], 'false')

    def test_readback_failure_never_starts_activity(self):
        code, commands, _, _ = provision(corrupt=True)
        self.assertEqual(code, 3)
        self.assertFalse(any('am' in command and 'start' in command for command, _ in commands))

    def test_invalid_tunnel_never_touches_adb(self):
        code, commands, _, _ = provision(tunnel='127.0.0.1; injected')
        self.assertEqual(code, 3)
        self.assertEqual(commands, [])

    def test_selected_adb_port_and_server_name_option(self):
        code, commands, xml, _ = provision(adb_port='5037', server_name='false')
        self.assertEqual(code, 0)
        self.assertTrue(all(command[1:3] == ['-P', '5037'] for command, _ in commands))
        values = {node.get('name'): node.text or node.get('value', '') for node in ET.fromstring(xml)}
        self.assertEqual(values['sip_send_server_name'], 'false')
        self.assertEqual(values['sip_tls'], 'true')

    def test_invalid_port_or_server_name_never_touches_device(self):
        for options in ({'adb_port': 'bad'}, {'adb_port': '0'}, {'server_name': 'bad'}):
            code, commands, _, _ = provision(**options)
            self.assertEqual(code, 3)
            self.assertEqual(commands, [])


if __name__ == '__main__':
    unittest.main()
