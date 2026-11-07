#!/usr/bin/env python3
"""Check Apple trust policy and optionally send credential-free WSS OPTIONS.

Default mode is offline, using per-object fixture anchors (never installed).
--online additionally checks the fixed owned server and a wrong-name rejection;
it never registers, guesses credentials, calls, or opens hardware audio.
"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dependencies', type=Path, default=Path('/tmp/esim-build/native-sip'))
    parser.add_argument('--online', action='store_true')
    args = parser.parse_args()
    root = args.dependencies.resolve()
    prior = json.loads((root / 'native-media-result.json').read_text())
    patch = HERE.parent / 'NativeSipTransport.patch'
    patch_sha = hashlib.sha256(patch.read_bytes()).hexdigest()
    if prior.get('libreGatewayPatch', {}).get('patchSha256') != patch_sha:
        raise RuntimeError('The actual media proof must first use the fixed gateway patch')
    for name, expected in prior['artifactHashes'].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError('Native dependency artifacts changed after the media proof: ' + name)
    commands = []

    def run(argv, name, cwd=root, timeout=60):
        p = subprocess.run(list(map(str, argv)), cwd=cwd, text=True, capture_output=True, timeout=timeout)
        (root / (name + '.log')).write_text(p.stdout + p.stderr)
        commands.append({'argv': list(map(str, argv)), 'cwd': str(cwd), 'exitCode': p.returncode})
        if p.returncode:
            raise RuntimeError(name + ' exited ' + str(p.returncode) + '; inspect its diagnostic log')
        return p.stdout

    objects = {}
    for fixture in (False, True):
        mode = 'fixture' if fixture else 'product'
        for source in (HERE.parent / 'NativeAppleTrust.c', HERE / 'native_transport_probe.c'):
            obj = root / (source.stem + '-' + mode + '.o')
            command = [str(source) if x.endswith('/NativeCallControl.c') else x
                       for x in prior['actualControlCompileCommand']]
            command[command.index('-o') + 1] = str(obj)
            if fixture: command.append('-DOC_NATIVE_TRUST_TEST')
            run(command, source.stem + '-' + mode + '-compile', cwd=prior['compileDirectory'])
            objects[(source.stem, mode)] = obj
    product_symbols = run(['/usr/bin/nm', objects[('NativeAppleTrust', 'product')]], 'apple-trust-product-symbols')
    if '_oc_native_trust_test_pem' in product_symbols:
        raise RuntimeError('Product trust object unexpectedly exports test anchors')
    executables = {}
    for mode in ('fixture', 'product'):
        executable = root / ('native_apple_trust_unit' if mode == 'fixture' else 'native_wss_probe')
        command = ['/usr/bin/cc', '-mmacosx-version-min=26.0', '-fsanitize=address,undefined',
                   objects[('native_transport_probe', mode)], objects[('NativeAppleTrust', mode)],
                   root / 'baresip-build/libbaresip.a', root / 'prefix/lib/libre.a',
                   root / 'prefix/lib/libssl.a', root / 'prefix/lib/libcrypto.a', '-lresolv', '-lz', '-lm',
                   '-framework', 'Security', '-framework', 'CoreFoundation', '-framework', 'SystemConfiguration',
                   '-o', executable]
        run(command, 'native-transport-' + mode + '-link')
        executables[mode] = executable
    openssl = root / 'prefix/bin/openssl'
    cases = []
    with tempfile.TemporaryDirectory(prefix='apple-trust-fixtures-', dir=root) as temporary:
        temp = Path(temporary)
        for name in ('root', 'other'):
            run([openssl, 'req', '-config', '/dev/null', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                 '-noenc', '-keyout', temp / (name + '.key'), '-out', temp / (name + '.pem'),
                 '-days', '3650', '-subj', '/CN=Native Offline ' + name,
                 '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,keyCertSign,cRLSign'],
                'trust-fixture-' + name)
        run([openssl, 'req', '-config', '/dev/null', '-new', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
             '-noenc', '-keyout', temp / 'leaf.key', '-out', temp / 'leaf.csr', '-subj', '/CN=native.test'], 'trust-fixture-csr')
        (temp / 'extensions.cnf').write_text('subjectAltName=DNS:native.test\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n')
        run([openssl, 'x509', '-req', '-in', temp / 'leaf.csr', '-CA', temp / 'root.pem',
             '-CAkey', temp / 'root.key', '-CAcreateserial', '-out', temp / 'leaf.pem', '-days', '30',
             '-extfile', temp / 'extensions.cnf'], 'trust-fixture-sign')
        output = run([executables['fixture'], temp / 'leaf.pem', temp / 'root.pem', temp / 'other.pem', str(time.time())],
                     'native-apple-trust-unit')
        cases += [json.loads(line) for line in output.splitlines() if line.startswith('{')]
    if args.online:
        for suffix, argv in [('options', []), ('wrong-name', ['--wrong-name']), ('fixed-gateway', ['--gateway-route'])]:
            output = run([executables['product'], *argv], 'native-wss-' + suffix, timeout=30)
            cases += [json.loads(line) for line in output.splitlines() if line.startswith('{')]
    expected = {'apple-trust-offline'} | ({'native-wss-options', 'native-wss-wrong-name', 'native-wss-fixed-gateway'} if args.online else set())
    if {case['case'] for case in cases} != expected:
        raise RuntimeError('Transport cases are incomplete')
    sources = [HERE.parent / 'NativeAppleTrust.c', HERE.parent / 'NativeAppleTrust.h', patch,
               HERE / 'native_transport_probe.c', Path(__file__).resolve()]
    result = {'verified': True, 'online': args.online, 'cases': cases, 'actualCommands': commands,
              'sourceSha256': {str(p.relative_to(HERE.parent)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources},
              'executableSha256': {mode: hashlib.sha256(path.read_bytes()).hexdigest() for mode, path in executables.items()},
              'systemTrustStoreModified': False, 'fixtureAnchorsExportedByProduct': False,
              'adapterProbeSanitized': True, 'upstreamDependenciesInstrumented': False,
              'iOSCompiled': False, 'authenticatedSipRegistered': False, 'phoneCalls': 0,
              'completedAt': datetime.now().astimezone().isoformat()}
    output_name = 'native-transport-live-result.json' if args.online else 'native-transport-offline-result.json'
    (root / output_name).write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k not in ('actualCommands', 'sourceSha256')}))


if __name__ == '__main__':
    main()
