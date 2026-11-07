#!/usr/bin/env python3
"""Build the pinned SMS module without installing it or restarting Asterisk.
Requires matching Ubuntu source/dev headers and configured PJProject headers
in the build directory. See README for provenance and setup.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--build-dir', type=Path, default=Path('/opt/smsgate-private/sms-module-build'))
args = parser.parse_args()
folder = args.build_dir.resolve()
source = folder / 'asterisk-20.6.0/res/res_pjsip_messaging.c'
expected_source = '219da5901bd3d8c5e4d7715e7dd2f328a77a9bd28c27d0d227c6d8a2b1c86f86'
abi = '1fb7f5c06d7a2052e38d021b3d8ca151'
if hashlib.sha256(source.read_bytes()).hexdigest() != expected_source:
    raise RuntimeError('Unexpected Asterisk source; refusing to patch another version')
if ('"' + abi + '"') not in (folder / 'dev/usr/include/asterisk/buildopts.h').read_text():
    raise RuntimeError('Matching packaged Asterisk ABI headers are required')
patch = Path(__file__).with_name('sms_message_body.patch').resolve()
(folder / 'res_pjsip_messaging.c').write_bytes(source.read_bytes())
subprocess.run(['patch', '--quiet', '--batch', '-p2', '-i', str(patch)], cwd=folder, check=True)
command = ['gcc', '-shared', '-fPIC', '-O2', '-D_GNU_SOURCE', '-DPJ_AUTOCONF=1',
           '-DAST_MODULE="res_pjsip_messaging"',
           '-DAST_MODULE_SELF_SYM=__internal_res_pjsip_messaging_self', '-Idev/usr/include']
for name in ('pjlib', 'pjlib-util', 'pjsip', 'pjmedia', 'pjnath'):
    command.append('-Ipjproject-2.13.1/' + name + '/include')
command.extend(['-o', 'res_pjsip_messaging.so', 'res_pjsip_messaging.c'])
subprocess.run(command, cwd=folder, check=True)
print(json.dumps({'sourceSha256': expected_source, 'abi': abi,
                  'patchSha256': hashlib.sha256(patch.read_bytes()).hexdigest(),
                  'moduleSha256': hashlib.sha256((folder / 'res_pjsip_messaging.so').read_bytes()).hexdigest()}))
