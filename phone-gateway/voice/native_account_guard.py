#!/usr/bin/env python3
"""Owned server-side rollback/commit for the independent native SIP identity."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace(path, data, metadata):
    temporary = path.with_name(path.name + '.native-account-restore')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(data); out.flush(); os.fchown(out.fileno(), metadata['uid'], metadata['gid'])
        os.fchmod(out.fileno(), metadata['mode']); os.fsync(out.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(directory)
    finally: os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', type=Path)
    parser.add_argument('--commit', action='store_true')
    args = parser.parse_args()
    stage = args.stage
    if stage.is_symlink() or not stage.is_dir() or stage.stat().st_uid != 0 or stat.S_IMODE(stage.stat().st_mode) != 0o700:
        raise RuntimeError('Unowned native account stage')
    manifest = json.loads((stage / 'manifest.json').read_text())
    if stage.name != 'native-account-' + manifest['nonce']:
        raise RuntimeError('Native account stage identity differs')
    expected = {key: manifest[key] for key in ['nonce','candidateSha256','credentialSha256']}
    sys.path.insert(0, '/opt/original-sim-voice')
    from arm_call_test import cli, value
    config = Path('/etc/asterisk/pjsip.conf')
    credential = Path('/opt/original-sim-voice/native-client.json')
    while True:
        with Path('/opt/original-sim-voice/test-authorizations/.arm.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if (stage / 'committed').exists():
                if json.loads((stage / 'committed').read_text()) != expected: raise RuntimeError('Commit identity differs')
                return
            if (stage / 'rolled-back').exists():
                if sha(config) != manifest['previousSha256'] or credential.exists(): raise RuntimeError('Rollback terminal differs')
                return
            if value('service-owner') != manifest['owner'] or value('test-attempt'):
                raise RuntimeError('Normal service ownership changed')
            if not cli('core show channels count').startswith('0 active channels\n0 active calls\n'):
                if args.commit: raise RuntimeError('Wait for the active call before commit')
            else:
                if sha(config) != manifest['candidateSha256'] or sha(credential) != manifest['credentialSha256']:
                    raise RuntimeError('Candidate files differ; refusing to overwrite')
                if config.is_symlink() or credential.is_symlink():
                    raise RuntimeError('Candidate paths changed to symlinks')
                if args.commit:
                    validation = json.loads((stage / 'validation.json').read_text())
                    required = {'registered200':True,'nativeContactObserved':True,'nativeContactRemoved':True,'browserContactsPreserved':True}
                    if any(validation.get(key) != value for key,value in required.items()) or validation.get('candidateSha256') != manifest['candidateSha256']:
                        raise RuntimeError('Native registration validation is incomplete')
                    if any('remote-native/' in line for line in cli('pjsip show contacts').splitlines()):
                        raise RuntimeError('Native test contact is still registered')
                    temporary = stage / 'committed.pending'
                    with temporary.open('x') as out:
                        json.dump(expected,out);out.write('\n');out.flush();os.fsync(out.fileno())
                    os.replace(temporary, stage / 'committed')
                    print(json.dumps({'committed':True,'stage':str(stage),'candidateSha256':manifest['candidateSha256']}))
                    return
                cli('database put original-sim live 0')
                try:
                    replace(config, (stage / 'pjsip.rollback').read_bytes(), manifest['metadata'])
                    credential.unlink()
                    cli('pjsip reload')
                    if sha(config) != manifest['previousSha256']: raise RuntimeError('Restore digest differs')
                    (stage / 'rolled-back').write_text(json.dumps({'restoredSha256':manifest['previousSha256']})+'\n')
                finally:
                    cli('database put original-sim live 1')
                return
        time.sleep(2)


if __name__ == '__main__':
    main()
