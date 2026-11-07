#!/usr/bin/env python3
"""Build the fixed-host registration probe; default execution has empty stdin.

This never loads credentials or registers. Authorized live checks must explicitly
supply the private identity via stdin, hold stdin open while checking both AORs,
then close it and verify graceful unregistration plus the preserved browser AOR.
"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import shlex

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--media-build', action='store_true', help='Build the fixed media-check probe; default check still supplies no credentials.')
    parser.add_argument('--ice-trace', action='store_true', help='Link a diagnostic ICE-check object without modifying the verified dependency archive.')
    parser.add_argument('--dependencies', type=Path, default=Path('/tmp/esim-build/native-sip'))
    args = parser.parse_args()
    if args.ice_trace and not args.media_build:
        parser.error('ICE diagnostics require --media-build')
    root = args.dependencies.resolve()
    prior = json.loads((root / 'native-media-result.json').read_text())
    for name, expected in prior['artifactHashes'].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError('Dependency identity changed: ' + name)
    if prior['libreGatewayPatch']['patchSha256'] != hashlib.sha256((HERE.parent / 'NativeSipTransport.patch').read_bytes()).hexdigest():
        raise RuntimeError('Gateway transport patch identity changed')
    media_patch=prior['baresipIceMediaPatch']
    if not media_patch['sourceTreeVerified'] or media_patch['patchSha256']!=hashlib.sha256((HERE.parent/'NativeIceMedia.patch').read_bytes()).hexdigest():
        raise RuntimeError('Native ICE media patch identity changed')
    commands = []

    def run(argv, name, cwd=root):
        argv = list(map(str, argv))
        result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=90)
        (root / (name + '.log')).write_text(result.stdout + result.stderr)
        commands.append(dict(argv=argv, cwd=str(cwd), exitCode=result.returncode))
        if result.returncode:
            raise RuntimeError(name + ' failed; inspect the local build log')
        return result.stdout

    probe_name = 'native_gateway_media_probe' if args.media_build else 'native_registration_probe'
    build_suffix = 'gateway-media' if args.media_build else 'registration'
    objects = []
    for source in [HERE.parent / 'NativeAppleTrust.c', HERE / (probe_name + '.c')]:
        obj = root / (source.stem + '-' + build_suffix + '.o')
        argv = [str(source) if item.endswith('/NativeCallControl.c') else item
                for item in prior['actualControlCompileCommand']]
        argv[argv.index('-o') + 1] = str(obj)
        run(argv, source.stem + '-' + build_suffix + '-compile', cwd=prior['compileDirectory'])
        objects.append(obj)
    if args.ice_trace:
        commands_db=json.loads((root/'libre-gateway-build/compile_commands.json').read_text())
        entries=[entry for entry in commands_db if entry['file'].endswith('/src/ice/connchk.c')]
        if len(entries)!=1:raise RuntimeError('One pinned ICE connectivity-check compile command required')
        entry=entries[0];argv=entry.get('arguments') or shlex.split(entry['command'])
        obj=root/'native-ice-connchk-trace.o';argv[argv.index('-o')+1]=str(obj)
        argv.append('-DICE_TRACE=1')
        run(argv,'native-ice-trace-compile',cwd=entry['directory']);objects.append(obj)
    symbols = run(['/usr/bin/nm', objects[0]], 'registration-trust-symbols')
    if '_oc_native_trust_test_pem' in symbols:
        raise RuntimeError('Product trust object exposes fixture entry point')
    executable = root / probe_name
    run(['/usr/bin/cc', '-mmacosx-version-min=26.0', '-fsanitize=address,undefined', *objects,
         root / 'baresip-build/libbaresip.a', root / 'prefix/lib/libre.a',
         root / 'prefix/lib/libssl.a', root / 'prefix/lib/libcrypto.a', '-lresolv', '-lz', '-lm',
         '-framework', 'Security', '-framework', 'CoreFoundation', '-framework', 'SystemConfiguration',
         '-o', executable], 'native-' + build_suffix + '-link')
    rejected = subprocess.run([str(executable)], input=b'', capture_output=True, timeout=5)
    if rejected.returncode != 22 or rejected.stdout or rejected.stderr:
        raise RuntimeError('Empty credential was not rejected before native initialization')
    result = dict(compiled=True, authenticatedRegistrationRun=False, gatewayMediaRun=False, iceTraceDiagnostic=args.ice_trace, dependencyArchivesUnchanged=True, emptyCredentialRejectedBeforeInitialization=True,
                  actualCommands=commands, executableSha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
                  recordedAt=datetime.now().astimezone().isoformat(), callsPlaced=0, audioHardware=False)
    (root / ('native-' + build_suffix + '-build.json')).write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({key: value for key, value in result.items() if key != 'actualCommands'}))


if __name__ == '__main__':
    main()
