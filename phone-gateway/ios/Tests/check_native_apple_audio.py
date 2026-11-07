#!/usr/bin/env python3
"""Compile the production Apple driver; substitute only hardware API calls.

Uses the pinned Baresip build. No account, network, physical microphone,
AudioUnit component, iOS SDK, or recording. Each fault has its own process.
"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dependencies', type=Path, default=Path('/tmp/esim-build/native-sip'))
    args = parser.parse_args()
    root = args.dependencies.resolve()
    prior = json.loads((root / 'native-media-result.json').read_text())
    commands, objects = [], []
    sources = [HERE.parent / 'NativeAppleAudio.c', HERE / 'native_apple_audio_checks.c']

    def run(argv, timeout=60):
        result = subprocess.run(argv, cwd=prior['compileDirectory'], text=True,
                                capture_output=True, timeout=timeout)
        commands.append(dict(argv=list(map(str, argv)), exitCode=result.returncode))
        if result.returncode:
            (root / 'native-apple-audio-failure.log').write_text(result.stdout + result.stderr)
            raise RuntimeError('Apple audio check failed; inspect synthetic-only failure log')
        return result.stdout

    for source in sources:
        obj = root / (source.stem + '-check.o')
        command = [str(source) if x.endswith('/NativeCallControl.c') else x
                   for x in prior['actualControlCompileCommand'] if not x.startswith('-fsanitize=')]
        command[command.index('-o') + 1] = str(obj)
        run(command + ['-fsanitize=address', '-fno-omit-frame-pointer', '-Werror', '-UNDEBUG'])
        objects.append(str(obj))
    executable = root / 'native_apple_audio_checks'
    # The fixture defines AudioUnit's external calls; do not link AudioToolbox
    # into this executable and accidentally initialize real hardware.
    command = ['xcrun', 'clang', '-fsanitize=address', *objects,
               str(root / 'baresip-build/libbaresip.a'), str(root / 'prefix/lib/libre.a'),
               str(root / 'prefix/lib/libssl.a'), str(root / 'prefix/lib/libcrypto.a'),
               '-lresolv', '-lz', '-framework', 'SystemConfiguration', '-framework', 'CoreFoundation',
               '-framework', 'Security', '-o', str(executable)]
    run(command)
    cases = []
    for fault in [None, *map(str, range(1, 12)), 'stop', 'dispose']:
        output = run([str(executable), *([fault] if fault else [])], timeout=15)
        results = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
        if len(results) != 1 or results[0].get('passed') is not True:
            raise RuntimeError('Missing actual driver terminal result')
        cases.extend(results)
    # Compile the actual public Swift driver and connection contract against
    # the same hardware substitute. No separate Swift imitation is exercised.
    swift_objects = [objects[0]]
    swift_c = [HERE.parent / name for name in ('NativeCallControl.c', 'NativeCallQueue.c',
                                               'NativeGatewayRuntime.c', 'NativeAppleTrust.c')]
    swift_c.append(sources[1])
    for source in swift_c:
        obj = root / (source.stem + '-apple-swift.o')
        command = [str(source) if x.endswith('/NativeCallControl.c') else x
                   for x in prior['actualControlCompileCommand'] if not x.startswith('-fsanitize=')]
        command[command.index('-o') + 1] = str(obj)
        extra = ['-DOC_APPLE_AUDIO_SWIFT_CHECK', '-Wno-unused-function'] if source == sources[1] else []
        run(command + ['-fsanitize=address', '-fno-omit-frame-pointer', '-Werror', '-UNDEBUG', *extra])
        swift_objects.append(str(obj))
    module = root / 'NativeAppleAudioFixture.modulemap'
    module.write_text('module CNativeAppleAudioFixture { header "' + str(HERE / 'native_apple_audio_checks.h') + '" export * }\n')
    swift_sources = [HERE.parent / name for name in ('GatewayAPI.swift', 'NativeCallClient.swift',
                                                     'NativeGatewayConnection.swift', 'NativeAppleAudioDriver.swift', 'NativeAudioSession.swift', 'NativeSystemCalls.swift', 'NativePhoneModel.swift')]
    swift_sources += [HERE / 'NativeAppleAudioChecks.swift', HERE / 'NativeSystemCallsChecks.swift', HERE / 'NativePhoneModelChecks.swift']
    swift_executable = root / 'native_apple_audio_swift_checks'
    run(['xcrun', 'swiftc', '-swift-version', '6', '-strict-concurrency=complete', '-warnings-as-errors',
         '-parse-as-library', '-target', 'x86_64-apple-macos26.0', '-sanitize=address',
         '-module-cache-path', str(root / 'swift-module-cache'),
         '-Xcc', '-fmodule-map-file=' + str(HERE.parent / 'NativeCall.modulemap'),
         '-Xcc', '-fmodule-map-file=' + str(module),
         *map(str, swift_sources), *swift_objects,
         str(root / 'baresip-build/libbaresip.a'), str(root / 'prefix/lib/libre.a'),
         str(root / 'prefix/lib/libssl.a'), str(root / 'prefix/lib/libcrypto.a'),
         '-lresolv', '-lz', '-framework', 'SystemConfiguration', '-framework', 'CoreFoundation',
         '-framework', 'Security', '-o', str(swift_executable)])
    for fault in (None, 'dispose', 'session', 'systemcalls', 'appmodel', 'incomingwatch'):
        output = run([str(swift_executable), *([fault] if fault else [])], timeout=15)
        results = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
        if len(results) != 1 or results[0].get('passed') is not True:
            raise RuntimeError('Missing actual Swift audio driver terminal result')
        cases.extend(results)
    files = [*sources, *swift_c, *swift_sources, HERE.parent / 'NativeAppleAudio.h',
             HERE / 'native_apple_audio_checks.h', HERE.parent / 'NativeCall.modulemap', Path(__file__).resolve()]
    result = dict(passed=True, cases=cases, actualCommands=commands,
                  sourceSha256={str(p.relative_to(HERE.parent)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                  executableSha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
                  swiftExecutableSha256=hashlib.sha256(swift_executable.read_bytes()).hexdigest(),
                  hardwareAPIsSubstituted=True, productionDriverCompiled=True,
                  adapterAndFixtureASan=True, dependenciesASan=False,
                  physicalAudioVerified=False, iOSCompiled=False, platformSessionSubstituted=True, iOSSessionAdapterCompiled=False, productionChanged=False,
                  completedAt=datetime.now().astimezone().isoformat())
    (root / 'native-apple-audio-result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k not in ('actualCommands', 'sourceSha256')}))


if __name__ == '__main__':
    main()
