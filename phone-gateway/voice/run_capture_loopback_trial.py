#!/usr/bin/env python3
"""Read-only preflight by default. Explicit per-tap approval enables one10010.

No modules, HAL/policy changes, tones, DTMF, recordings or physical Mac mic.
A completed measurement never certifies voice origin, intelligibility or duplex.
"""
import argparse
import datetime
import fcntl
import getpass
import json
import os
import subprocess
import time
from pathlib import Path

from run_native_pcm_trial import (Device, Server, HERE, PRIVATE, NODE, ORIGINAL_APP,
                                  PROBE_SHA, digest, marker, remote_directory,
                                  recovery_script, save)

CANDIDATE_SHA = '4f811c74331ef584df3c772b7f83f1326bd0de193336318a9d8d9a731ee5a6b8'
SCRIPT_SHA = '5e134c217d9f5014f21d46b99912dfc400a733e2d4f054023d59b5c3dce55aec'
MEDIA_SHA = 'ffd2181217157e5a0773696f7c250dac1365ba399e38414f0e3f0bb6e60d1fb9'
STATE_SHA = 'b206e417d49d210ab51612ac9e1d87f1e1ca210d1729c8cb07880dbb48c25822'
SCRIPT_PATH = '/data/local/tmp/phone-capture-loopback.sh'
TAPS = {'DAC0': '--authorized-capture-loopback', 'DAC1': '--authorized-capture-dac1-loopback'}


def artifacts():
    paths = {HERE / 'recognition_capture_gateway.apk': CANDIDATE_SHA,
             HERE / 'capture_loopback.sh': SCRIPT_SHA,
             HERE / 'check_voice_media.mjs': MEDIA_SHA,
             HERE / 'phone_call_state.mjs': STATE_SHA,
             PRIVATE / 'gateway-normal.apk': ORIGINAL_APP}
    for path, sha in paths.items():
        if digest(path) != sha:
            raise RuntimeError('Reviewed artifact changed: ' + path.name)
    return {path.name: sha for path, sha in paths.items()}


class CaptureDevice:
    candidate_sha = CANDIDATE_SHA
    candidate_path = HERE / 'recognition_capture_gateway.apk'
    def __init__(self, serial):
        self.device = Device(serial)
        self.upload_started = False
        self.stage_started = False
        self.guardian_started_at = None

    def mixer(self):
        raw = self.device.phone.root("tinymix VBC_MUX_ADC0; tinymix 'Speaker Function'; tinymix 'SPKL Mixer DACLSPKL Switch'")
        if '>ADC_IN_IIS0_ADC ' not in raw or 'Speaker Function: On' not in raw or 'SPKL Mixer DACLSPKL Switch: On' not in raw:
            raise RuntimeError('Original ADC0 and speaker switches not confirmed')
        return raw

    def preflight(self):
        state = self.device.snapshot()
        self.device.assert_available()
        self.mixer()
        p = self.device.phone
        if p.root('sha256sum /data/local/tmp/phone-vendor-voip-probe.jar').split()[0] != PROBE_SHA:
            raise RuntimeError('Reviewed call-state probe changed')
        if p.root('if [ -e ' + SCRIPT_PATH + ' ] || [ -L ' + SCRIPT_PATH + ' ]; then echo occupied; fi'):
            raise RuntimeError('Fixed diagnostic script path is occupied')
        return state

    def stage_app(self, attempt):
        d = self.device
        d.attempt, d.directory = attempt, remote_directory(attempt)
        self.stage_started = True  # ADB timeout does not imply mkdir failed.
        d.phone.root('set -eu\nparent=/data/local/tmp/original-sim-native-pcm\n'
                     'if [ ! -e "$parent" ]; then mkdir -m 700 "$parent"; fi\n'
                     '[ -d "$parent" ] && [ ! -L "$parent" ] && [ "$(stat -c \'%u:%a\' "$parent")" = 0:700 ]\n'
                     'mkdir -m 700 ' + d.directory + '\nprintf \'%s\\n\' ' + d.owner_token + ' > ' + d.directory + '/owner')
        d.upload(d.directory + '/normal.apk', (PRIVATE / 'gateway-normal.apk').read_bytes())
        d.upload(d.directory + '/recovery.sh', recovery_script(attempt,self.candidate_sha,getattr(self,'guard_seconds',90)).encode(), True)
        pid = d.phone.root('nohup /system/bin/sh ' + d.directory + '/recovery.sh --wait </dev/null >' + d.directory + '/guardian.log 2>&1 & echo $!')
        if not pid.isdecimal() or d.directory + '/recovery.sh' not in d.phone.root('cat /proc/' + pid + '/cmdline'):
            raise RuntimeError('Independent App guardian not confirmed live')
        self.guardian_started_at = time.monotonic()

    def stage(self, attempt):
        self.stage_app(attempt)
        d = self.device
        self.upload_started = True
        d.upload(SCRIPT_PATH, (HERE / 'capture_loopback.sh').read_bytes(), True)

    def install(self):
        d = self.device
        d.phone.idle()
        d.phone.run(['install', '-r', str(self.candidate_path)], 60)
        if d.installed_sha() != self.candidate_sha:
            raise RuntimeError('Installed capture candidate identity differs')
        d.phone.root('am start-foreground-service -n com.callagent.gateway/.service.GatewayService')

    def ready(self):
        self.device.assert_available()
        if self.device.installed_sha() != self.candidate_sha:
            raise RuntimeError('Candidate was restored before admission; no call')
        # Leave most of the90-second guard lifetime for browser startup, the
        # call, and cleanup. Slow preparation never extends the approved guard.
        if self.guardian_started_at is None or time.monotonic() - self.guardian_started_at > getattr(self,'preparation_budget_seconds',25):
            raise RuntimeError('Preparation exceeded App guardian admission budget; no call')

    def restore(self):
        errors = []
        try:
            self.mixer()
            directory = '/data/local/tmp/phone-capture-loopback-' + marker(self.device.attempt)
            p = self.device.phone
            if p.root('if [ -d ' + directory + ' ]; then echo present; fi'):
                deadline = time.monotonic() + 15
                while p.root('if [ -f ' + directory + '/guardian-done ]; then echo done; fi') != 'done':
                    if time.monotonic() >= deadline:
                        raise RuntimeError('Mixer guardian terminal marker missing; preserve evidence')
                    time.sleep(1)
            self.mixer()
        except BaseException as error:
            errors.append(error)
        # App restoration is independent of mixer verification. Its own
        # identity and IDLE guards still apply if the mixer check failed.
        try:
            self.device.recover(self.candidate_sha)
        except BaseException as error:
            errors.append(error)
        if errors:
            raise RuntimeError('Mixer or App restoration unconfirmed; retain recovery copies') from errors[0]

    def final_state(self):
        state = self.device.snapshot()
        state['mixer'] = self.mixer()
        return state

    def cleanup(self):
        self.final_state()
        d = self.device
        if self.upload_started:
            current = d.phone.root('if [ -f ' + SCRIPT_PATH + ' ]; then sha256sum ' + SCRIPT_PATH + '; fi')
            if current and current.split()[0] != SCRIPT_SHA:
                raise RuntimeError('Diagnostic script changed; retain unknown file')
            if current:
                d.phone.root('rm ' + SCRIPT_PATH)
        directory = '/data/local/tmp/phone-capture-loopback-' + marker(d.attempt)
        if d.phone.root('if [ -d ' + directory + ' ]; then echo present; fi'):
            d.phone.root('set -eu\n[ -f ' + directory + '/guardian-done ]\nrm -f ' + directory + '/guardian-started ' + directory + '/guardian-done ' + directory + '/cancelled\nrmdir ' + directory)
        d.cleanup()


class CaptureMedia:
    modes = TAPS
    result_key = 'serviceDownlinkCheck'
    def __init__(self, tap):
        if tap not in self.modes:
            raise ValueError('Unknown tap')
        self.tap, self.process, self.offset = tap, None, None
        self.path = PRIVATE / 'capture-loopback-media.jsonl'
        self.attempt = None

    def __call__(self, attempt):
        self.attempt = attempt
        with self.path.open('a', encoding='utf-8') as output:
            self.path.chmod(0o600)
            output.write(json.dumps({'phase': 'attempt-start', 'attempt': attempt, 'tap': self.tap}) + '\n')
            output.flush()
            self.offset = output.tell()
            self.process = subprocess.Popen([NODE, str(HERE / 'check_voice_media.mjs'), self.modes[self.tap], attempt],
                env={**os.environ, **getattr(self,'environment',{}), 'VOICE_URL': 'https://works.caufo.me:18463/call/'}, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT)
            try:
                code = self.process.wait(timeout=getattr(self,'timeout_seconds',85))
            except subprocess.TimeoutExpired:
                self.close()
                raise RuntimeError('Media observation deadline exceeded; no automatic retry')
        if code:
            raise RuntimeError('Media process failed; metadata retained')
        values = [row for row in self.rows() if row.get(self.result_key) is True]
        if len(values) != 1:
            raise RuntimeError('Exactly one completed service measurement required')
        return values[0]

    def rows(self):
        if self.offset is None:
            return []
        with self.path.open(encoding='utf-8') as source:
            source.seek(self.offset)
            data = source.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise RuntimeError('Media metadata exceeds diagnostic bound; full file retained')
        rows = []
        for line in data.splitlines():
            try:
                row = json.loads(line)
                if isinstance(row, dict):
                    rows.append(row)
            except json.JSONDecodeError:
                pass
        return rows

    def close(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=12)  # No force-kill or mutation retry.
        return self.process is None or self.process.poll() is not None

    def release_lock(self):
        path = PRIVATE / 'voice-call.lock'
        if path.exists():
            if path.is_symlink() or path.read_text() != self.attempt:
                raise RuntimeError('Foreign browser lock; preserve it')
            path.unlink()


def valid_measurement(value, tap):
    if not isinstance(value, dict):
        return False
    flags = {'experimentCompleted': True, 'cellularActiveVerified': True, 'clientGeneratedTone': False,
             'realMicrophone': False, 'recordingSaved': False, 'independentCellularDownlinkVerified': False,
             'intelligibleVoiceVerified': False, 'fullDuplexVerified': False}
    assessment = value.get('captureAssessment')
    hangup = value.get('hangupVerification')
    if not isinstance(assessment, dict) or not isinstance(hangup, dict):
        return False
    return all(value.get(key) is expected for key, expected in flags.items()) and \
        type(value.get('realSimCalls')) is int and value['realSimCalls'] == 1 and \
        type(value.get('dialActions')) is int and value['dialActions'] == 1 and \
        value.get('captureLoopbackTap') == tap and type(value.get('measuredSamples')) is int and value['measuredSamples'] == 140 and \
        assessment.get('status') == 'energy-measured' and assessment.get('tap') == tap and \
        all(assessment.get(key) is False for key in ('independentCellularDownlinkVerified', 'intelligibleVoiceVerified', 'fullDuplexVerified')) and \
        hangup.get('cellularIdleVerified') is True and hangup.get('sipTerminationConfirmed') is True


def require_fresh_attempt(attempt):
    marker(attempt)
    # Include histories written before this runner existed. A new file name
    # must never turn an old authorization into a reusable physical attempt.
    for name in ('capture-loopback-execution.jsonl', 'capture-loopback-trial-result.json',
                 'voice-call-attempts.jsonl', 'native-pcm-trial-result.json', 'native-dump-execution.jsonl'):
        path = PRIVATE / name
        if path.is_symlink():
            raise RuntimeError('History path is a symlink; inspect before proceeding')
        if path.exists() and attempt in path.read_text():
            raise RuntimeError('Attempt already reserved; no repeat')
    lock = PRIVATE / 'voice-call.lock'
    if lock.exists() or lock.is_symlink():
        raise RuntimeError('Existing browser lock must be resolved before proceeding')


def coordinate(device, server, attempt, tap, media, record, validate=valid_measurement):
    marker(attempt)
    if tap not in getattr(device,'supported_taps',TAPS):
        raise ValueError('Unknown tap')
    before = device.preflight()
    server.inspect()
    staged = armed = media_started = False
    failure, errors, evidence = None, [], None
    try:
        record('capture-trial-start', tap=tap, before=before, realCalls=0)
        staged = True
        device.stage(attempt)
        record('capture-app-guardian-live')
        device.install()
        server.wait_gateway()
        if callable(getattr(media,'prepare',None)):
            media_started = True
            media.prepare(attempt)
            record('incoming-client-prepared-before-window', **server.verify_browser_contact(media.contact))
        device.ready()
        record('capture-candidate-ready', candidateSha256=getattr(device, 'candidate_sha', CANDIDATE_SHA))
        armed = True
        server.arm(attempt)
        record('single-incoming-window-armed' if getattr(media,'direction',None)=='incoming' else 'single-10010-window-armed', autoRedial=False)
        media_started = True
        evidence = media(attempt)
        if not validate(evidence, tap):
            raise RuntimeError('Incomplete or overclaimed capture measurement')
        record('capture-energy-measured', evidence=evidence)
    except BaseException as error:
        failure = error
    finally:
        def cleanup(name, action):
            try:
                value = action()
            except BaseException as error:
                errors.append((name, type(error).__name__))
                return False
            try:
                record(name, result=value)
            except BaseException as error:
                errors.append((name + '-record', type(error).__name__))
            return True
        closed = cleanup('server-window-closed', lambda: server.close_window(attempt)) if armed else True
        def close_media():
            if media.close() is not True:
                raise RuntimeError('Media child terminal state not confirmed')
            return True
        terminal = cleanup('owned-media-terminal', close_media) if media_started else True
        if media_started:
            cleanup('capture-media-evidence', media.rows)
        restored = cleanup('ordinary-device-restored', device.restore) if staged else True
        def final_state():
            after = device.final_state()
            if after.get('bootId') != before.get('bootId') or after.get('originalCards') != before.get('originalCards'):
                raise RuntimeError('Boot/card identity changed')
            server.inspect()
            return after
        final_ok = cleanup('final-state-confirmed', final_state)
        if staged and restored and terminal and closed and final_ok:
            cleanup('owned-stage-cleaned', device.cleanup)
        if media_started and terminal and closed and final_ok:
            cleanup('owned-browser-lock-released', media.release_lock)
    if failure or errors:
        record('capture-trial-failed', failure=type(failure).__name__ if failure else None, cleanupErrors=errors,
               fullDuplexVerified=False)
        raise RuntimeError('Capture trial or restoration failed; no retry') from failure
    record('capture-trial-finished', experimentCompleted=True, independentCellularDownlinkVerified=False,
           intelligibleVoiceVerified=False, fullDuplexVerified=False)
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tap', choices=list(TAPS), default='DAC0')
    parser.add_argument('--execute', action='store_true', help='Requires explicit human approval for this tap')
    parser.add_argument('--server-preflight', action='store_true')
    parser.add_argument('--attempt', help='Fresh single-use UUID4')
    args = parser.parse_args()
    if args.execute:
        if os.environ.get('ORIGINAL_SIM_CAPTURE_' + args.tap + '_AUTHORIZED') != 'yes' or not args.attempt:
            parser.error('Explicit per-tap human authorization flag and fresh --attempt required')
        marker(args.attempt)
    with (PRIVATE / 'native-voip-trial.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reviewed = artifacts()
        device = CaptureDevice('S8090S00402142011746')
        before = device.preflight()
        if not args.execute and not args.server_preflight:
            print(json.dumps({'executed': False, 'phone': before, 'artifacts': reviewed}))
            return
        journal = PRIVATE / 'capture-loopback-execution.jsonl'
        if args.execute:
            require_fresh_attempt(args.attempt)
        def record(phase, **fields):
            row = {'time': datetime.datetime.now().astimezone().isoformat(), 'attempt': args.attempt,
                   'phase': phase, 'tap': args.tap, **fields}
            with journal.open('a', encoding='utf-8') as output:
                journal.chmod(0o600)
                output.write(json.dumps(row, ensure_ascii=False) + '\n')
                output.flush()
                os.fsync(output.fileno())
            print(json.dumps({key: value for key, value in row.items() if key not in ('evidence', 'result')}), flush=True)
        if args.execute:
            record('authorization-reserved', artifacts=reviewed)
        password = getpass.getpass('SSH password (not stored): ')
        with Server(password) as server:
            password = None
            if args.execute:
                coordinate(device, server, args.attempt, args.tap, CaptureMedia(args.tap), record)
            else:
                print(json.dumps({'executed': False, 'phone': before, 'server': server.inspect(), 'artifacts': reviewed}))


if __name__ == '__main__':
    main()
