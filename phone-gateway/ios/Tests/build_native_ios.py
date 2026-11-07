#!/usr/bin/env python3
"""Build the pinned native voice core for an actual Apple iOS SDK.

Device and simulator builds use separate directories. This compiles the real
audio driver, type-checks the iOS-only audio/CallKit adapters, and builds the
unsigned application. It does not sign, install, launch, register an account
or open an audio device. A successful build is not an iPhone call verification.
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys

from build_native_sip import MODULES, SOURCES, digest, prepare_sources

HERE = Path(__file__).resolve().parent
C_SOURCES = ('NativeCallControl.c', 'NativeCallQueue.c', 'NativeGatewayRuntime.c',
             'NativeAppleTrust.c', 'NativeAppleAudio.c')
SWIFT_SOURCES = ('GatewayAPI.swift', 'NativeCallClient.swift', 'NativeGatewayConnection.swift',
                 'NativeAppleAudioDriver.swift', 'NativeAudioSession.swift',
                 'NativeSystemCalls.swift', 'NativeCallKitProvider.swift', 'NativePhoneModel.swift')


def target_settings(sdk, arch, minimum):
    if not re.fullmatch(r'[0-9]{2}\.[0-9]+', minimum) or float(minimum) < 16:
        raise ValueError('The deployment target must be iOS 16.0 or later')
    if sdk not in ('iphoneos', 'iphonesimulator') or arch not in ('arm64', 'x86_64'):
        raise ValueError('Unsupported SDK or architecture')
    if sdk == 'iphoneos' and arch != 'arm64':
        raise ValueError('iPhone device builds require arm64')
    simulator = sdk == 'iphonesimulator'
    return dict(sdk=sdk, architecture=arch, minimumOS=minimum,
                triple=arch + '-apple-ios' + minimum + ('-simulator' if simulator else ''),
                opensslTarget='iossimulator-' + arch + '-xcrun' if simulator else 'ios64-xcrun',
                deploymentFlag=('-mios-simulator-version-min=' if simulator else '-miphoneos-version-min=') + minimum,
                machPlatform='IOSSIMULATOR' if simulator else 'IOS')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--source-cache', type=Path)
    parser.add_argument('--cmake', type=Path, required=True)
    parser.add_argument('--sdk', choices=('iphoneos', 'iphonesimulator'), default='iphoneos')
    parser.add_argument('--architecture', choices=('arm64', 'x86_64'))
    parser.add_argument('--minimum-os', default='16.0')
    parser.add_argument('--developer-dir', type=Path)
    parser.add_argument('--core-only', action='store_true', help='Build/type-check the native core only; do not claim an app build.')
    args = parser.parse_args()
    if sys.platform != 'darwin':
        raise RuntimeError('An Apple host and installed iOS SDK are required')
    arch = args.architecture or ('arm64' if args.sdk == 'iphoneos' else platform.machine())
    target = target_settings(args.sdk, arch, args.minimum_os)
    root = args.directory.resolve()
    cache = args.source_cache.resolve() if args.source_cache else None
    if root in (Path('/'), Path.home()) or root == cache or args.directory.is_symlink():
        raise RuntimeError('Use a separate, dedicated iOS build directory')
    root.mkdir(parents=True, exist_ok=True)
    stamp = root / 'target.json'
    if stamp.exists() and json.loads(stamp.read_text()) != target:
        raise RuntimeError('This build directory belongs to a different SDK, architecture or deployment target')
    if not stamp.exists() and any(root.iterdir()):
        raise RuntimeError('Refusing to mix an existing unowned build with the iOS target')
    stamp.write_text(json.dumps(target, indent=2) + '\n')
    env = dict(os.environ)
    for key in ('MACOSX_DEPLOYMENT_TARGET', 'SDKROOT', 'CPATH', 'C_INCLUDE_PATH',
                'CPLUS_INCLUDE_PATH', 'LIBRARY_PATH', 'CFLAGS', 'CPPFLAGS', 'LDFLAGS', 'CC', 'CXX'):
        env.pop(key, None)
    if args.developer_dir:
        env['DEVELOPER_DIR'] = str(args.developer_dir.resolve())
    evidence = dict(target=target, passed=False, iOSCoreCompiled=False, iOSAdaptersTypeChecked=False,
                    applicationCompiled=False, installed=False, physicalAudioVerified=False,
                    actualCommands=[], sourceSha256={})
    evidence_path = root / 'native-ios-build.json'

    def save(stage):
        evidence['stage'] = stage
        evidence['updatedAt'] = datetime.now().astimezone().isoformat()
        temporary = evidence_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(evidence, indent=2) + '\n')
        os.replace(temporary, evidence_path)

    def run(argv, cwd, name, timeout=900):
        save(name)
        result = subprocess.run(list(map(str, argv)), cwd=cwd, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        (root / (name + '.log')).write_text(result.stdout)
        evidence['actualCommands'].append(dict(argv=list(map(str, argv)), cwd=str(cwd), exitCode=result.returncode))
        if result.returncode:
            raise RuntimeError(name + ' failed; see ' + str(root / (name + '.log')))
        return result.stdout.strip()

    try:
        sdk_path = Path(run(['xcrun', '--sdk', args.sdk, '--show-sdk-path'], root, 'sdk-preflight', 15))
        settings = sdk_path / 'SDKSettings.json'
        identity = json.loads(settings.read_text())
        canonical = identity.get('CanonicalName', '')
        if not canonical.startswith(args.sdk) or not sdk_path.is_dir():
            raise RuntimeError('xcrun did not resolve the requested Apple iOS SDK')
        evidence['sdk'] = dict(path=str(sdk_path), canonicalName=canonical, settingsSha256=digest(settings))
        env['SDKROOT'] = str(sdk_path)
        cmake = args.cmake.resolve()
        if not cmake.is_file(): raise RuntimeError('CMake executable is missing')
        if cache:
            for name, (_, expected) in SOURCES.items():
                source = cache / (name + '.tar.gz')
                if digest(source) != expected: raise RuntimeError('Source cache identity mismatch: ' + name)
                dest = root / source.name
                if not dest.exists(): shutil.copyfile(source, dest)
        records, transport_patch, media_patch = prepare_sources(root, None, run)
        evidence.update(sources=records, gatewayPatch=transport_patch, mediaPatch=media_patch)
        prefix = root / 'prefix'
        openssl = root / 'openssl-build'; openssl.mkdir(exist_ok=True)
        run(['perl', root / 'openssl-source/Configure', target['opensslTarget'],
             target['deploymentFlag'], 'no-shared', 'no-tests', 'no-module', '--prefix=' + str(prefix)],
            openssl, 'openssl-configure')
        run(['make', '-j4'], openssl, 'openssl-build')
        run(['make', 'install_sw'], openssl, 'openssl-install')
        base = ['-DCMAKE_SYSTEM_NAME=iOS', '-DCMAKE_OSX_SYSROOT=' + str(sdk_path),
                '-DCMAKE_OSX_ARCHITECTURES=' + arch, '-DCMAKE_OSX_DEPLOYMENT_TARGET=' + args.minimum_os,
                '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY',
                '-DCMAKE_INSTALL_PREFIX=' + str(prefix), '-DOPENSSL_ROOT_DIR=' + str(prefix),
                '-DOPENSSL_USE_STATIC_LIBS=TRUE']
        run([cmake, '-S', root / 'libre-gateway', '-B', root / 'libre-gateway-build', *base,
             '-DLIBRE_BUILD_SHARED=OFF', '-DUSE_PCP=OFF', '-DUSE_RTMP=OFF', '-DUSE_BFCP=OFF'], root, 'libre-configure')
        run([cmake, '--build', root / 'libre-gateway-build', '--target', 're', '--parallel', '4'], root, 'libre-build')
        run([cmake, '--install', root / 'libre-gateway-build'], root, 'libre-install')
        build = root / 'baresip-build'
        run([cmake, '-S', root / 'baresip', '-B', build, *base,
             '-DCMAKE_PREFIX_PATH=' + str(prefix), '-DRE_INCLUDE_DIR=' + str(prefix / 'include/re'),
             '-DRE_LIBRARY=' + str(prefix / 'lib/libre.a'), '-Dre_DIR=' + str(root / 'libre/cmake'),
             '-DSTATIC=ON', '-DMODULES=' + MODULES], root, 'baresip-configure')
        run([cmake, '--build', build, '--target', 'baresip', '--parallel', '4'], root, 'baresip-build')

        # Derive headers/feature definitions from this target's CMake output,
        # never from the earlier macOS probe or its HAVE_* feature results.
        commands = json.loads((build / 'compile_commands.json').read_text())
        entries = [entry for entry in commands if Path(entry['file']).resolve() == root / 'baresip/src/call.c']
        if len(entries) != 1: raise RuntimeError('Unique iOS C compilation recipe was not generated')
        entry = entries[0]
        original = entry.get('arguments') or shlex.split(entry['command'])
        template = list(original)
        out_index = template.index('-o')
        source_index = template.index('-c') + 1
        objects = []
        for name in C_SOURCES:
            source = HERE.parent / name; obj = root / (source.stem + '.o')
            argv = list(template); argv[out_index + 1] = str(obj); argv[source_index] = str(source)
            run([*argv, '-Werror', '-UNDEBUG'], Path(entry['directory']), source.stem + '-compile')
            platform_info = run(['xcrun', 'vtool', '-show-build', obj], root, source.stem + '-platform', 15)
            if not re.search(r'\bplatform\s+' + target['machPlatform'] + r'\b', platform_info):
                raise RuntimeError('Object is not built for the requested iOS platform')
            architecture = run(['xcrun', 'lipo', '-archs', obj], root, source.stem + '-architecture', 15)
            if architecture != arch: raise RuntimeError('Unexpected object architecture')
            objects.append(obj); evidence['sourceSha256'][name] = digest(source)
        library = root / 'libOriginalCardNative.a'
        run(['xcrun', 'libtool', '-static', '-o', library, *objects, build / 'libbaresip.a',
             prefix / 'lib/libre.a', prefix / 'lib/libssl.a', prefix / 'lib/libcrypto.a'], root, 'native-archive')
        frameworks = ['-framework', 'AudioToolbox', '-framework', 'AVFAudio', '-framework', 'CallKit',
                      '-framework', 'SystemConfiguration', '-framework', 'CoreFoundation', '-framework', 'Security']
        # Force every archive member into a link-only dylib to detect unresolved
        # platform symbols now. This unsigned diagnostic is never installed.
        run(['xcrun', '--sdk', args.sdk, 'clang', '-target', target['triple'], '-isysroot', sdk_path,
             '-dynamiclib', '-Wl,-all_load', library, '-lresolv', '-lz', *frameworks,
             '-o', root / 'native-linkcheck.dylib'], root, 'native-platform-link')
        evidence['iOSCoreCompiled'] = True
        swift = [HERE.parent / name for name in SWIFT_SOURCES]
        run(['xcrun', '--sdk', args.sdk, 'swiftc', '-swift-version', '6', '-strict-concurrency=complete',
             '-warnings-as-errors', '-typecheck', '-parse-as-library', '-target', target['triple'],
             '-sdk', sdk_path, '-module-cache-path', root / 'swift-module-cache',
             '-Xcc', '-fmodule-map-file=' + str(HERE.parent / 'NativeCall.modulemap'), *swift], root, 'ios-adapters-typecheck')
        evidence['iOSAdaptersTypeChecked'] = True
        evidence['sourceSha256'].update({path.name: digest(path) for path in swift})
        evidence['sourceSha256']['Tests/build_native_ios.py'] = digest(Path(__file__))
        evidence['sourceSha256']['Tests/build_native_sip.py'] = digest(HERE / 'build_native_sip.py')
        evidence['library'] = dict(path=str(library), sha256=digest(library))
        if not args.core_only:
            run(['xcrun', 'xcodebuild', '-project', HERE.parent / 'OriginalCard.xcodeproj',
                 '-target', 'OriginalCard', '-configuration', 'Debug', '-sdk', args.sdk,
                 'ARCHS=' + arch, 'ONLY_ACTIVE_ARCH=NO', 'IPHONEOS_DEPLOYMENT_TARGET=' + args.minimum_os,
                 'CODE_SIGNING_ALLOWED=NO', 'NATIVE_LIBRARY_DIR=' + str(root),
                 'CONFIGURATION_BUILD_DIR=' + str(root / 'app'),
                 'OBJROOT=' + str(root / 'app-objects'), 'SYMROOT=' + str(root / 'app-symbols'), 'build'],
                root, 'ios-application-build')
            application = root / 'app/OriginalCard.app/OriginalCard'
            if not application.is_file(): raise RuntimeError('Application executable missing after Xcode build')
            evidence['applicationCompiled'] = True
            evidence['application'] = dict(path=str(application.parent), executableSha256=digest(application))
            for name in ('OriginalCardApp.swift', 'NativePhoneView.swift', 'Info.plist', 'OriginalCard.xcodeproj/project.pbxproj'):
                evidence['sourceSha256'][name] = digest(HERE.parent / name)
        evidence['passed'] = True
        save('complete')
    except Exception as error:
        evidence['failure'] = str(error)
        save(evidence.get('stage', 'preflight'))
        raise
    print(json.dumps({key: evidence[key] for key in ('passed', 'iOSCoreCompiled',
                     'iOSAdaptersTypeChecked', 'applicationCompiled', 'physicalAudioVerified', 'library')}))


if __name__ == '__main__':
    main()
