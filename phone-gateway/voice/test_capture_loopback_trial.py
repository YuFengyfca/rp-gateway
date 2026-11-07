"""Fault injection for the capture coordinator; no phone, SSH or real calls."""
import copy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_capture_loopback_trial as trial

ATTEMPT = 'ded1f316-1beb-4d7b-bafe-4dc56f270c46'


def measurement():
    return {'experimentCompleted': True, 'cellularActiveVerified': True, 'clientGeneratedTone': False,
            'realMicrophone': False, 'recordingSaved': False, 'independentCellularDownlinkVerified': False,
            'intelligibleVoiceVerified': False, 'fullDuplexVerified': False, 'realSimCalls': 1, 'dialActions': 1,
            'captureLoopbackTap': 'DAC1', 'measuredSamples': 140,
            'captureAssessment': {'status': 'energy-measured', 'tap': 'DAC1',
                                 'independentCellularDownlinkVerified': False,
                                 'intelligibleVoiceVerified': False, 'fullDuplexVerified': False},
            'hangupVerification': {'cellularIdleVerified': True, 'sipTerminationConfirmed': True}}


class Fake:
    def __init__(self, failures=(), value=None):
        self.events = []
        self.failures = set(failures)
        self.value = value if value is not None else measurement()
        self.closed = False

    def event(self, name, value=None):
        self.events.append(name)
        if name in self.failures:
            raise subprocess.TimeoutExpired([name], 1)
        return value

    def preflight(self): return self.event('preflight', {'bootId': 'same', 'originalCards': 'one'})
    def inspect(self): return self.event('inspect')
    def stage(self, _): return self.event('stage')
    def install(self): return self.event('install')
    def wait_gateway(self): return self.event('gateway')
    def ready(self): return self.event('ready')
    def arm(self, _): return self.event('arm')
    def close_window(self, _): return self.event('window-close')
    def restore(self): return self.event('restore')
    def final_state(self): return self.event('final', {'bootId': 'same', 'originalCards': 'one'})
    def cleanup(self): return self.event('clean')
    def __call__(self, _): return self.event('media', self.value)
    def rows(self): return self.event('rows', [{'phase': 'retained'}])
    def close(self): return self.event('media-close', 'terminal-false' not in self.failures)
    def release_lock(self): return self.event('release-lock')


class CaptureCoordinatorChecks(unittest.TestCase):
    def run_fixture(self, failures=(), value=None, journal_failure=None):
        f = Fake(failures, value)
        rows = []
        def record(phase, **fields):
            if phase == journal_failure:
                raise OSError('Fixture journal failure')
            rows.append({'phase': phase, **fields})
        error = None
        try:
            trial.coordinate(f, f, ATTEMPT, 'DAC1', f, record)
        except (RuntimeError, subprocess.SubprocessError, OSError) as caught:
            error = caught
        return f.events, rows, error

    def test_one_fixed_attempt_restores_every_owner_without_voice_claim(self):
        events, rows, error = self.run_fixture()
        self.assertIsNone(error)
        for phase in ['stage', 'install', 'arm', 'media', 'window-close', 'media-close', 'restore', 'clean', 'release-lock']:
            self.assertEqual(events.count(phase), 1)
        self.assertLess(events.index('window-close'), events.index('restore'))
        self.assertLess(events.index('media-close'), events.index('restore'))
        self.assertFalse(rows[-1]['fullDuplexVerified'])
        self.assertFalse(rows[-1]['independentCellularDownlinkVerified'])

    def test_preflight_and_initial_journal_failure_cannot_install_or_arm(self):
        for failures, journal in [(['preflight'], None), (['inspect'], None), ([], 'capture-trial-start')]:
            events, rows, error = self.run_fixture(failures, journal_failure=journal)
            self.assertIsNotNone(error)
            for forbidden in ['stage', 'install', 'arm', 'media']:
                self.assertNotIn(forbidden, events)

    def test_partial_stage_and_install_are_recovered_once_without_redial(self):
        for failure in ['stage', 'install', 'gateway', 'ready', 'arm', 'media']:
            events, rows, error = self.run_fixture([failure])
            self.assertIsNotNone(error)
            self.assertEqual(events.count('restore'), 1)
            self.assertLessEqual(events.count('arm'), 1)
            self.assertLessEqual(events.count('media'), 1)
            if failure in ['arm', 'media']:
                self.assertEqual(events.count('window-close'), 1)
            if failure == 'media':
                self.assertIn('media-close', events)
                self.assertIn('rows', events)

    def test_all_cleanup_owners_attempted_when_window_close_or_journal_fails(self):
        for failures, journal in [(['window-close'], None), ([], 'server-window-closed'), (['media-close'], None), (['rows'], None)]:
            events, rows, error = self.run_fixture(failures, journal_failure=journal)
            self.assertIsNotNone(error)
            self.assertIn('restore', events)
            self.assertIn('final', events)
            if 'window-close' in failures or 'media-close' in failures:
                self.assertNotIn('clean', events)
                self.assertNotIn('release-lock', events)

    def test_nonterminal_child_or_failed_restore_preserves_recovery_copies(self):
        for failure in ['terminal-false', 'restore', 'final']:
            events, rows, error = self.run_fixture([failure])
            self.assertIsNotNone(error)
            self.assertNotIn('clean', events)
            if failure == 'terminal-false': self.assertNotIn('release-lock', events)

    def test_measurement_cannot_overclaim_or_hide_wrong_tap_and_incomplete_hangup(self):
        self.assertTrue(trial.valid_measurement(measurement(), 'DAC1'))
        changes = [{'fullDuplexVerified': True}, {'independentCellularDownlinkVerified': True},
                   {'clientGeneratedTone': True}, {'recordingSaved': True}, {'realMicrophone': True},
                   {'realSimCalls': True}, {'realSimCalls': 2}, {'dialActions': 2}, {'dialActions': True}, {'measuredSamples': 140.0},
                   {'captureLoopbackTap': 'DAC0'}, {'captureAssessment': None}, {'hangupVerification': None}]
        for changeset in changes:
            value = measurement(); value.update(changeset)
            self.assertFalse(trial.valid_measurement(value, 'DAC1'))
            events, rows, error = self.run_fixture(value=value)
            self.assertIsNotNone(error); self.assertIn('restore', events)
        for key in ['independentCellularDownlinkVerified', 'intelligibleVoiceVerified', 'fullDuplexVerified']:
            value = measurement(); value['captureAssessment'][key] = True
            self.assertFalse(trial.valid_measurement(value, 'DAC1'))

    def test_mixer_failure_does_not_prevent_independent_app_recovery(self):
        device = trial.CaptureDevice('fixture')
        calls = []
        device.device.attempt = ATTEMPT
        with patch.object(device, 'mixer', side_effect=RuntimeError('mixer unknown')), \
             patch.object(device.device, 'recover', side_effect=lambda sha: calls.append(sha)):
            with self.assertRaises(RuntimeError): device.restore()
        self.assertEqual(calls, [trial.CANDIDATE_SHA])

    def test_slow_preparation_cannot_arm_after_guardian_admission_budget(self):
        device = trial.CaptureDevice('fixture')
        device.guardian_started_at = 10
        with patch.object(device.device, 'assert_available'), \
             patch.object(device.device, 'installed_sha', return_value=trial.CANDIDATE_SHA), \
             patch.object(trial.time, 'monotonic', return_value=36):
            with self.assertRaisesRegex(RuntimeError, 'admission budget'): device.ready()

    def test_unknown_tap_refused_before_any_preflight(self):
        f = Fake()
        with self.assertRaises(ValueError): trial.coordinate(f, f, ATTEMPT, 'arbitrary', f, lambda *a, **k: None)
        self.assertEqual(f.events, [])

    def test_old_histories_and_dangling_lock_cannot_reuse_authorization(self):
        for name in ['capture-loopback-execution.jsonl', 'capture-loopback-trial-result.json',
                     'voice-call-attempts.jsonl', 'native-pcm-trial-result.json']:
            with tempfile.TemporaryDirectory() as directory, patch.object(trial, 'PRIVATE', Path(directory)):
                Path(directory, name).write_text(ATTEMPT)
                with self.assertRaisesRegex(RuntimeError, 'already reserved'): trial.require_fresh_attempt(ATTEMPT)
        with tempfile.TemporaryDirectory() as directory, patch.object(trial, 'PRIVATE', Path(directory)):
            Path(directory, 'voice-call.lock').symlink_to(Path(directory, 'missing-target'))
            with self.assertRaisesRegex(RuntimeError, 'browser lock'): trial.require_fresh_attempt(ATTEMPT)

    def test_execution_without_tap_approval_stops_before_phone_or_server_access(self):
        with patch.dict(trial.os.environ, {}, clear=True), \
             patch('sys.argv', ['runner', '--execute', '--tap', 'DAC1', '--attempt', ATTEMPT]), \
             patch.object(trial, 'CaptureDevice') as device, patch.object(trial, 'Server') as server:
            with self.assertRaises(SystemExit) as error: trial.main()
            self.assertEqual(error.exception.code, 2)
            device.assert_not_called(); server.assert_not_called()


if __name__ == '__main__': unittest.main()
