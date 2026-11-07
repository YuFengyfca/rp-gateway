"""Offline call-window boundaries. No server, phone, network or call I/O."""
import importlib.util
import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('call_guard', Path(__file__).with_name('arm_call_test.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
ATTEMPT = '00000000-0000-4000-8000-000000000001'


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.state = {'live':'0'}
        self.commands = []
        self.channels = '0 active channels\n0 active calls\n'
        self.contacts = 'Contact: gsmgateway/sip:gsmgateway@example Avail 25.0\n'
        def fake_cli(command):
            self.commands.append(command)
            words = command.split()
            if command == 'core show channels count': return self.channels
            if command == 'pjsip show contacts': return self.contacts
            if words[:2] == ['database','get']: return 'Value: ' + self.state.get(words[3], '')
            if words[:2] == ['database','put']: self.state[words[3]] = words[4]; return ''
            if words[:2] == ['database','del']: self.state.pop(words[3], None); return ''
            raise AssertionError('Unexpected operation')
        self.cli_patch = patch.object(m, 'cli', side_effect=fake_cli)
        self.cli_patch.start(); self.addCleanup(self.cli_patch.stop)
        self.runner_patch = patch.object(m.subprocess, 'run')
        self.runner = self.runner_patch.start(); self.addCleanup(self.runner_patch.stop)

    def arm(self):
        with contextlib.redirect_stdout(io.StringIO()):
            m.arm(ATTEMPT, Path(self.folder.name))

    def test_arm_is_number_limited_and_guard_precedes_opening(self):
        self.arm()
        self.assertEqual(self.state['live'], '1')
        self.assertEqual(self.state['test-number'], m.NUMBER)
        self.assertEqual(self.state['test-attempt'], ATTEMPT)
        self.assertIn('--on-active=70s', self.runner.call_args.args[0])
        self.assertEqual(self.commands[-1], 'database put original-sim live 1')

    def test_guard_creation_failure_restores_closed_state(self):
        self.runner.side_effect = subprocess.CalledProcessError(1, 'simulated systemd')
        with self.assertRaises(subprocess.CalledProcessError): self.arm()
        self.assertEqual(self.state, {'live':'0'})

    def test_busy_or_unreachable_state_never_opens(self):
        for condition in ('busy', 'unavailable', 'remote-only'):
            self.channels = '1 active channels\n1 active calls\n' if condition == 'busy' else '0 active channels\n0 active calls\n'
            self.contacts = 'Contact: remote/example Avail 1\n' if condition == 'remote-only' else 'Contact: gsmgateway/example Unavail nan\n'
            with self.assertRaises(RuntimeError): self.arm()
            self.assertEqual(self.state, {'live':'0'})
            self.runner.assert_not_called()

    def test_consumed_authorization_cannot_rearm(self):
        self.arm(); m.close(ATTEMPT)
        with self.assertRaises(FileExistsError): self.arm()
        self.assertEqual(self.state, {'live':'0'})

    def test_old_guard_cannot_close_another_attempt(self):
        self.state = {'live':'1', 'test-attempt':'different', 'test-number':m.NUMBER}
        m.close(ATTEMPT)
        self.assertEqual(self.state['live'], '1')

    def test_matching_close_clears_consumed_attempt(self):
        self.arm()
        self.state['test-used'] = '1'
        m.close(ATTEMPT)
        self.assertEqual(self.state, {'live':'0'})

    def test_incoming_window_is_explicit_and_time_bounded(self):
        with contextlib.redirect_stdout(io.StringIO()):
            m.arm(ATTEMPT, Path(self.folder.name), direction='incoming')
        self.assertEqual(self.state['test-direction'], 'incoming')
        self.assertIn('--on-active=180s', self.runner.call_args.args[0])
        m.close(ATTEMPT)
        self.assertEqual(self.state, {'live':'0'})

    def test_unknown_direction_never_touches_server(self):
        with self.assertRaises(ValueError):
            m.arm(ATTEMPT, Path(self.folder.name), direction='both')
        self.assertEqual(self.commands, [])

    def test_service_check_is_fixed_number_single_outbound_attempt(self):
        with contextlib.redirect_stdout(io.StringIO()):
            m.arm(ATTEMPT, Path(self.folder.name), service_check=True)
        self.assertEqual(self.state['test-number'], '10010')
        self.assertEqual(self.state['test-direction'], 'outgoing')
        self.assertIn('--on-active=70s', self.runner.call_args.args[0])
        m.close(ATTEMPT)
        with self.assertRaises(FileExistsError):
            m.arm(ATTEMPT, Path(self.folder.name), service_check=True)
        self.assertEqual(self.state, {'live': '0'})

    def test_service_check_cannot_open_an_inbound_window(self):
        with self.assertRaises(ValueError):
            m.arm(ATTEMPT, Path(self.folder.name), direction='incoming', service_check=True)
        self.assertEqual(self.commands, [])
        self.runner.assert_not_called()


if __name__ == '__main__': unittest.main()
