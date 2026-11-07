#!/usr/bin/env python3
"""Mac-only native SIP/media proof using pinned dependencies built separately.

No real SIP account, cellular call, audio device, or audio file. The synthetic
RTP probe binds loopback and checks different markers in both SRTP directions.
This does not build/install iOS or prove CallKit/background/physical audio.
"""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import shlex
import subprocess
import sys

SOURCE = Path(__file__).with_name('native_media_probe.c')
EXPECTED = {
    'openssl.tar.gz': 'f54250b21795bb01240f3f9b42c384868d04460e339e39275aaaf93487f2d903',
    'baresip.tar.gz': 'b213c4bf3fe7085a044bcd36dd2f6cd5b7a5eafd75bd2ddefdea9564a8fe132c',
    'libre.tar.gz': '9498dbb559d9153440ab1e12e19f58ecff3df56a10155b9b3a9bbcc0476cf9da',
}
MODULES = 'g711;srtp;uuid;auresamp;auconv;ausine;dtls_srtp;ice'


def run(argv, cwd):
    result = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError('Native proof command failed: ' + result.stderr[-3000:] + result.stdout[-1000:])
    return result.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dependencies', type=Path, default=Path('/tmp/esim-build/native-sip'))
    parser.add_argument('--sanitize', action='store_true', help='Instrument adapter and probe with ASan/UBSan (dependencies remain uninstrumented).')
    args = parser.parse_args()
    root = args.dependencies.resolve()
    if sys.platform != 'darwin' or platform.machine() != 'x86_64':
        raise RuntimeError('This artifact currently verifies Intel macOS only; iOS requires its own SDK build.')
    for name, digest in EXPECTED.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
            raise RuntimeError('Dependency archive identity mismatch: ' + name)
    provenance = json.loads((root / 'openssl-provenance.json').read_text())
    if not provenance.get('sourceVerified') or not provenance.get('excludedPathsMatchUpstreamGitAttributes'):
        raise RuntimeError('OpenSSL input has not completed source provenance verification.')
    gateway = json.loads((root / 'gateway-patch-provenance.json').read_text())
    patch = SOURCE.parent.parent / 'NativeSipTransport.patch'
    if not gateway.get('sourceTreeVerified') or gateway.get('patchSha256') != hashlib.sha256(patch.read_bytes()).hexdigest():
        raise RuntimeError('Patched native transport source has not completed identity verification.')
    media_patch = json.loads((root / 'ice-patch-provenance.json').read_text())
    if not media_patch.get('sourceTreeVerified') or media_patch['patchSha256'] != hashlib.sha256((SOURCE.parent.parent / 'NativeIceMedia.patch').read_bytes()).hexdigest():
        raise RuntimeError('Native ICE media patch identity is unverified')
    if media_patch.get('metadataPatchSha256') != hashlib.sha256((SOURCE.parent.parent / 'NativeSipMetadata.patch').read_bytes()).hexdigest():
        raise RuntimeError('Native incoming metadata patch identity is unverified')
    for name, expected in media_patch['patchedFiles'].items():
        if hashlib.sha256((root / 'baresip' / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError('Native ICE media source differs from the verified patch')
    build = root / 'baresip-build'
    cache = (build / 'CMakeCache.txt').read_text()
    if 'MODULES:STRING=' + MODULES + '\n' not in cache or 'STATIC:BOOL=ON' not in cache:
        raise RuntimeError('Only the fixed software-only module set is allowed.')
    commands = json.loads((build / 'compile_commands.json').read_text())
    entry = next(command for command in commands if command['file'].endswith('/test/main.c'))
    compile_command = shlex.split(entry['command'])
    compile_command = [arg.replace('-mmacosx-version-min=12.0', '-mmacosx-version-min=26.0')
                       for arg in compile_command if arg != '-DNDEBUG']
    compile_command[compile_command.index(entry['file'])] = str(SOURCE.resolve())
    obj = root / 'native_media_probe.o'
    compile_command[compile_command.index('-o') + 1] = str(obj)
    compile_command += ['-UNDEBUG', '-I' + str(root / 'baresip/test'), '-DOC_TEST_DATA_DIR=' + json.dumps(str(root / 'baresip/test/data'))]
    if args.sanitize:
        compile_command += ['-fsanitize=address,undefined', '-fno-omit-frame-pointer']
    run(compile_command, entry['directory'])
    control_source = SOURCE.parent.parent / 'NativeCallControl.c'
    control_object = root / 'NativeCallControl.o'
    control_compile = [str(control_source.resolve()) if arg == str(SOURCE.resolve()) else arg
                       for arg in compile_command]
    control_compile[control_compile.index('-o') + 1] = str(control_object)
    run(control_compile, entry['directory'])
    link = shlex.split((build / 'test/CMakeFiles/selftest.dir/link.txt').read_text())
    link = [arg.replace('-mmacosx-version-min=12.0', '-mmacosx-version-min=26.0') for arg in link]
    link = [str(obj) if arg.endswith('selftest.dir/main.c.o') else arg for arg in link]
    executable = root / 'native_media_probe'
    link[link.index('-o') + 1] = str(executable)
    link.append(str(control_object))
    if args.sanitize:
        link += ['-fsanitize=address,undefined']
    run(link, build / 'test')
    process = subprocess.run([str(executable)], cwd=root, text=True, capture_output=True, timeout=30)
    (root / 'native-media-raw.log').write_text(process.stdout + process.stderr)
    if process.returncode:
        raise RuntimeError('Native marker probe exited ' + str(process.returncode) +
                           '; inspect native-media-raw.log (synthetic accounts only).')
    output = process.stdout
    cases = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
    if {case['receiveMode'] for case in cases} != {'main', 'thread'}:
        raise RuntimeError('Both actual RTP receive modes must finish.')
    if {(case['receiveMode'], case['mediaEncryption'], case['rtcpMux']) for case in cases} != {
            (mode, encryption, mux) for mode in ('main', 'thread')
            for encryption, mux in [('srtp-mand', False), ('dtls_srtp', True)]} or len(cases) != 4:
        raise RuntimeError('Both SDES and DTLS/RTCP-mux profiles must finish in both receive modes.')
    for case in cases:
        if not case['srtpBothDirections'] or min(case['aMarkerFrames'], case['bMarkerFrames']) < 20:
            raise RuntimeError('Insufficient decoded marker evidence.')
        if not all(case.get(key) for key in ('controlDialAnswerHangup', 'staleTokenRejected', 'rtpDigitReceived', 'secondaryLegRejected', 'wrongThreadRejected')):
            raise RuntimeError('Actual call control evidence is incomplete.')
        if case.get('mutedSilentFrames', 0) < 10 or case.get('unmutedMarkerFrames', 0) < 20 or case.get('mutedRtpPackets', 0) < 10:
            raise RuntimeError('Actual mute and resume evidence is incomplete.')
    if list(root.glob('*.wav')):
        raise RuntimeError('Unexpected audio output in probe directory.')
    artifacts = ['prefix/lib/libcrypto.a', 'prefix/lib/libssl.a', 'prefix/lib/libre.a',
                 'baresip-build/libbaresip.a', 'native_media_probe']
    result = {
        'nativeMacSrtpMarkerVerified': True, 'cases': cases,
        'libreGatewayPatch': gateway,
        'baresipIceMediaPatch': media_patch,
        'phoneCalls': 0, 'physicalMicrophoneRequests': 0, 'audioSaved': False,
        'iOSCompiled': False, 'callKitVerified': False, 'backgroundAnswerVerified': False,
        'macDeploymentTarget': '26.0', 'sourceSha256': hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
        'adapterAndProbeSanitized': args.sanitize, 'dependenciesSanitized': False,
        'controlSourceSha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                               for p in (control_source, control_source.with_suffix('.h'))},
        'artifactHashes': {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in artifacts},
        'actualCompileCommand': compile_command, 'compileDirectory': entry['directory'],
        'actualControlCompileCommand': control_compile,
        'actualLinkCommand': link, 'linkDirectory': str(build / 'test'),
    }
    (root / 'native-media-result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({key: value for key, value in result.items()
                      if key not in ('actualCompileCommand', 'actualLinkCommand', 'compileDirectory', 'linkDirectory')}))


if __name__ == '__main__':
    main()
