#!/usr/bin/env python3
"""Run only the pinned synthetic computation harness; never open audio or dial."""
import argparse
import datetime
import hashlib
import json
from pathlib import Path
import time
import uuid
from build_startup_audio import HERE, verify_vendor
from test_startup_audio import HARNESS
from run_native_pcm_trial import Device, PRIVATE


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', type=Path, required=True)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--execute-phone', action='store_true')
    args = parser.parse_args()
    directory = args.build_dir.resolve()
    binary = directory / 'startup_audio_eval'
    build = json.loads((directory / 'build-evidence.json').read_text())
    expected = hashlib.sha256(HARNESS.encode()).hexdigest()
    if (binary.is_symlink() or build['target'] != 'android' or build['productionEnabled'] or
            build['binarySha256'] != digest(binary) or build['harnessSha256'] != expected or
            build['vendorTreeSha256'] != verify_vendor()):
        raise RuntimeError('Synthetic harness build does not match reviewed inputs')
    names = {'startup_audio_buffer.c', 'startup_audio_buffer.h', 'startup_audio_tempo.cpp',
             'startup_audio_tempo.h', 'build_startup_audio.py'}
    if len(build['sourceSha256']) != len(names):
        raise RuntimeError('Incomplete build inputs')
    for source, sha in build['sourceSha256'].items():
        source = Path(source)
        if source.parent != HERE or source.name not in names or digest(source) != sha:
            raise RuntimeError('Startup source changed since build')
    if not args.execute_phone:
        print(json.dumps(dict(buildVerified=True, phoneExecuted=False, binarySha256=build['binarySha256'])))
        return
    device = Device(args.serial)
    device.phone.idle()
    backend = device.installed_sha()
    if backend != digest(HERE / 'native_call_gateway.apk'):
        raise RuntimeError('Phone differs from current production APK')
    boot = device.phone.root('cat /proc/sys/kernel/random/boot_id')
    bark = device.phone.root('pidof cn.ppps.forwarder')
    device.phone.root('test ! -d /sys/module/original_sim_call && test ! -e /data/local/tmp/original-sim-call.lock')
    nonce = uuid.uuid4().hex
    remote = '/data/local/tmp/original-sim-startup-eval-' + nonce
    device.phone.root('umask 077; mkdir ' + remote)
    result = dict(attempt=nonce, phoneBoot=boot, backendSha256=backend, binarySha256=build['binarySha256'],
                  build=build, phoneExecuted=False, syntheticOnly=True, callCount=0, audioDevicesOpened=False,
                  rawAudioSaved=False, productionEnabled=False, cleanupVerified=False,
                  checkedAt=datetime.datetime.now().astimezone().isoformat())
    record = PRIVATE / 'startup-audio-device-evaluation.json'
    result['stagingDirectory'] = remote
    try:
        device.upload(remote + '/owner', (nonce + '\n').encode())
        device.upload(remote + '/eval', binary.read_bytes(), executable=True)
        begin = time.monotonic()
        result['phoneExecuted'] = True
        output = device.phone.root('/system/bin/timeout 45 ' + remote + '/eval', timeout=55)
        rows = [json.loads(line) for line in output.splitlines()]
        if len(rows) != 14 or not rows[0]['boundaries'] or rows[0]['audioDevicesOpened']:
            raise RuntimeError('Synthetic harness result incomplete')
        if any(row['decodedFrames'] and row['maxLagFrames'] >= 6000 for row in rows[1:]):
            raise RuntimeError('Measured startup lag exceeded test bound')
        result.update(rows=rows, wallSeconds=time.monotonic() - begin)
    finally:
        # This owns only its nonce directory. Never stop a normal call/App.
        try:
            if device.phone.root('cat /proc/sys/kernel/random/boot_id') != boot:
                raise RuntimeError('Boot changed; require a fresh cleanup audit')
            if device.phone.root('cat ' + remote + '/owner') != nonce:
                raise RuntimeError('Computation staging owner changed')
            device.phone.root('rm -f ' + remote + '/eval ' + remote + '/owner; rmdir ' + remote)
            result.update(cleanupVerified=True, phoneBootAfter=boot,
                          backendUnchanged=device.installed_sha() == backend,
                          barkUnchanged=device.phone.root('pidof cn.ppps.forwarder') == bark)
        finally:
            record.write_text(json.dumps(result, indent=2) + '\n')
            record.chmod(0o600)
    print(json.dumps({key: value for key, value in result.items() if key != 'build'}))


if __name__ == '__main__':
    main()
