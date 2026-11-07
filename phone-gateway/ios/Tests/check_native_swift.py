#!/usr/bin/env python3
"""Compile and run the actual Swift client against loopback Baresip accounts.

Requires a completed fixed-dependency native SIP build. No production account,
hardware audio, iOS SDK, cellular call, notification, or audio file is used.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from datetime import datetime

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dependencies', type=Path, default=Path('/tmp/esim-build/native-sip'))
    parser.add_argument('--runtime-probe', action='store_true', help='Compile real runtime Swift host; reject empty stdin, never register by default.')
    parser.add_argument('--apple-audio', action='store_true', help='Runtime with production Apple driver; only hardware calls are substituted.')
    args = parser.parse_args()
    if args.apple_audio: args.runtime_probe = True
    root = args.dependencies.resolve()
    prior = json.loads((root / 'native-media-result.json').read_text())
    commands = []

    def run(argv, cwd, name, timeout=240):
        result = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, timeout=timeout)
        (root / (name + '.log')).write_text(result.stdout + result.stderr)
        commands.append({'argv': list(map(str, argv)), 'cwd': str(cwd), 'exitCode': result.returncode})
        if result.returncode:
            raise RuntimeError(name + ' exited ' + str(result.returncode) + '; inspect its synthetic-only log')
        return result.stdout

    # Match current native control source to the actual preceding core proof.
    for name, expected in prior['controlSourceSha256'].items():
        if hashlib.sha256((HERE.parent / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError('Native control changed since its integration proof')
    fixture = 'native_runtime_fixture' if args.runtime_probe else 'native_swift_fixture'
    swift_main = 'NativeRuntimeChecks.swift' if args.runtime_probe else 'NativeCallClientChecks.swift'
    fixture_map = root / ('NativeRuntimeFixture.modulemap' if args.runtime_probe else 'NativeFixture.modulemap')
    fixture_map.write_text('module ' + ('CNativeRuntimeFixture' if args.runtime_probe else 'CNativeFixture') + ' { header "' + str(HERE / (fixture + '.h')) + '" export * }\n')
    objects = []
    sources = [HERE.parent / 'NativeCallControl.c', HERE.parent / 'NativeCallQueue.c',
               HERE.parent / 'NativeGatewayRuntime.c', HERE.parent / 'NativeAppleTrust.c', HERE / (fixture + '.c')]
    if args.apple_audio:
        sources += [HERE.parent / 'NativeAppleAudio.c', HERE / 'native_apple_media_fixture.c']
    for source in sources:
        obj = root / (source.stem + ('-apple-runtime.o' if args.apple_audio else '-swift-check.o'))
        command = [str(source) if arg.endswith('/NativeCallControl.c') else arg
                   for arg in prior['actualControlCompileCommand']
                   if not arg.startswith('-fsanitize=')]
        command[command.index('-o') + 1] = str(obj)
        command += ['-fsanitize=address', '-fno-omit-frame-pointer', '-Werror', '-UNDEBUG']
        if args.apple_audio: command += ['-DOC_APPLE_AUDIO_NETWORK_CHECK']
        run(command, prior['compileDirectory'], source.stem + '-swift-compile')
        objects.append(str(obj))
    helpers = [] if args.runtime_probe else [arg for arg in prior['actualLinkCommand'] if arg.startswith('CMakeFiles/selftest.dir/') and arg.endswith('.o')]
    executable = root / ('native_apple_runtime_checks' if args.apple_audio else 'native_swift_runtime_checks' if args.runtime_probe else 'native_swift_client_checks')
    command = ['xcrun', 'swiftc', '-swift-version', '6', '-strict-concurrency=complete', '-warnings-as-errors',
               '-parse-as-library', '-target', 'x86_64-apple-macos26.0', '-sanitize=address',
               '-module-cache-path', str(root / 'swift-module-cache'),
               '-Xcc', '-fmodule-map-file=' + str(HERE.parent / 'NativeCall.modulemap'),
               '-Xcc', '-fmodule-map-file=' + str(fixture_map),
               str(HERE.parent / 'NativeCallClient.swift'), str(HERE / swift_main),
               *([str(HERE.parent / 'GatewayAPI.swift'), str(HERE.parent / 'NativeGatewayConnection.swift')] if args.runtime_probe else []),
               *(['-D', 'APPLE_AUDIO_RUNTIME', str(HERE.parent / 'NativeAppleAudioDriver.swift'), str(HERE.parent / 'NativeAudioSession.swift'), str(HERE.parent / 'NativeSystemCalls.swift'),str(HERE.parent/'NativePhoneModel.swift')] if args.apple_audio else []),
               *objects, *helpers, str(root / 'baresip-build/libbaresip.a'),
               str(root / 'prefix/lib/libre.a'), str(root / 'prefix/lib/libssl.a'),
               str(root / 'prefix/lib/libcrypto.a'), '-lresolv', '-lz',
               '-framework', 'SystemConfiguration', '-framework', 'CoreFoundation', '-framework', 'Security', '-o', str(executable)]
    run(command, prior['linkDirectory'], 'swift-native-client-link')
    if args.runtime_probe:
        rejected = subprocess.run([str(executable)], cwd=root, input='', text=True, capture_output=True, timeout=10)
        if rejected.returncode != 1 or '"passed":false' not in rejected.stdout or 'code: 22' not in rejected.stdout:
            raise RuntimeError('Runtime probe did not reject empty credentials before registration')
        files = [*sources, HERE.parent / 'NativeCallQueue.h', HERE.parent / 'NativeCallControl.h',
                 HERE.parent / 'NativeGatewayRuntime.h', HERE.parent / 'NativeCallClient.swift',
                 HERE.parent / 'GatewayAPI.swift', HERE.parent / 'NativeGatewayConnection.swift',
                 HERE.parent / 'NativeCall.modulemap', HERE / swift_main, HERE / (fixture + '.h'), Path(__file__).resolve()]
        if args.apple_audio: files += [HERE.parent / 'NativeAppleAudioDriver.swift', HERE.parent / 'NativeAppleAudio.h', HERE.parent / 'NativeAudioSession.swift', HERE.parent / 'NativeSystemCalls.swift',HERE.parent/'NativePhoneModel.swift']
        result = dict(appleAudioDriver=args.apple_audio, hardwareAPIsSubstituted=args.apple_audio, compiled=True, emptyCredentialsRejected=True, actualCommands=commands,
                      sourceSha256={str(p.relative_to(HERE.parent)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                      executableSha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
                      registered=False, iOSCompiled=False, productionChanged=False, completedAt=datetime.now().astimezone().isoformat())
        (root / ('native-apple-runtime-build.json' if args.apple_audio else 'native-runtime-build.json')).write_text(json.dumps(result, indent=2) + '\n')
        print(json.dumps({k:v for k,v in result.items() if k not in ('actualCommands','sourceSha256')}))
        return
    output = run([str(executable)], root, 'swift-native-client-run', timeout=40)
    cases = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
    if {case['case'] for case in cases} != {'swift-incoming-origin', 'swift-close-releases-owner', 'swift-gateway-routing', 'swift-queue-close', 'swift-close-during-traffic', 'swift-native-duplex'}:
        raise RuntimeError('All real Swift bridge scenarios must complete')
    files = [*sources, HERE.parent / 'NativeCallQueue.h', HERE.parent / 'NativeCallControl.h',
             HERE.parent / 'NativeCallClient.swift', HERE.parent / 'NativeCall.modulemap',
             HERE / 'NativeCallClientChecks.swift', HERE / 'native_swift_fixture.h', Path(__file__).resolve()]
    result = {'verified': True, 'cases': cases, 'actualCommands': commands,
              'sourceSha256': {str(p.relative_to(HERE.parent)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
              'executableSha256': hashlib.sha256(executable.read_bytes()).hexdigest(),
              'adapterQueueSwiftFixtureASan': True, 'upstreamDependenciesInstrumented': False,
              'iOSCompiled': False, 'originalCardAppIntegrated': False, 'callKitVerified': False,
              'productionChanged': False, 'completedAt': datetime.now().astimezone().isoformat()}
    (root / 'native-swift-result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k not in ('actualCommands', 'sourceSha256')}))


if __name__ == '__main__':
    main()
