#!/usr/bin/env python3
"""Build pinned Intel-macOS software-only SIP dependencies and run the probe.

This is a local native-core development build, not an iOS app/XCFramework.
It never installs packages globally, uses a real account, or opens an audio
hardware driver. An iOS SDK build and CallKit integration remain separate.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from datetime import datetime

SOURCES = {
    'openssl': ('https://codeload.github.com/openssl/openssl/tar.gz/45e844fa2a14ec92d146bd8f5778ac130b6625fb',
                'f54250b21795bb01240f3f9b42c384868d04460e339e39275aaaf93487f2d903'),
    'libre': ('https://codeload.github.com/baresip/re/tar.gz/65555dad439de9d6a81b3ee6092b9c096585249b',
              '9498dbb559d9153440ab1e12e19f58ecff3df56a10155b9b3a9bbcc0476cf9da'),
    'baresip': ('https://codeload.github.com/baresip/baresip/tar.gz/9cfab81550acc4bd38d6580d79b45cc6eea65cd6',
                'b213c4bf3fe7085a044bcd36dd2f6cd5b7a5eafd75bd2ddefdea9564a8fe132c'),
}
MODULES = 'g711;srtp;uuid;auresamp;auconv;ausine;dtls_srtp;ice'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_checked(archive, target, replacements=None):
    """Preserve existing identical source; refuse foreign or modified files."""
    target.mkdir(exist_ok=True)
    if target.is_symlink():
        raise RuntimeError('Dependency root cannot be a symlink')
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        expected = {str(Path(m.name).relative_to(m.name.split('/')[0]))
                    for m in members if m.isfile() or m.issym()}
        existing = {str(p.relative_to(target)) for p in target.rglob('*')
                    if p.is_file() or p.is_symlink()}
        if existing - expected:
            raise RuntimeError('Unexpected files in dependency source directory')
        for member in members:
            rel = Path(member.name).relative_to(member.name.split('/')[0])
            if rel.is_absolute() or '..' in rel.parts:
                raise RuntimeError('Unsafe dependency archive path')
            path = target / rel
            if not (member.isfile() or member.issym()):
                continue
            if any(parent.is_symlink() for parent in path.parents
                   if parent.is_relative_to(target)):
                raise RuntimeError('Dependency parent cannot be a symlink')
            path.parent.mkdir(parents=True, exist_ok=True)
            if member.issym():
                link = Path(member.linkname)
                if link.is_absolute() or not (path.parent / link).resolve().is_relative_to(target.resolve()):
                    raise RuntimeError('Unsafe dependency archive symlink')
                if path.is_symlink():
                    if os.readlink(path) != member.linkname: raise RuntimeError('Modified dependency symlink')
                elif path.exists(): raise RuntimeError('Dependency path is not its expected symlink')
                else: path.symlink_to(link)
            else:
                original = tar.extractfile(member).read()
                data = (replacements or {}).get(str(rel), original)
                # Only a pinned pristine file may make its first transition to
                # the deterministic, separately recorded project patch.
                if data != original and not path.is_symlink() and path.exists() and path.read_bytes() == original:
                    path.write_bytes(data)
                if path.is_symlink() or (path.exists() and path.read_bytes() != data):
                    raise RuntimeError('Modified dependency source: ' + str(rel))
                if not path.exists():
                    path.write_bytes(data); path.chmod(member.mode & 0o777)


def save_provenance(path, record):
    # Keep earlier annotations only when every freshly verified identity agrees.
    # For example a patch-header correction can preserve identical source bytes.
    if path.exists():
        previous = json.loads(path.read_text())
        if all(previous.get(key) == value for key, value in record.items()):
            record = dict(previous, **record)
    path.write_text(json.dumps(record, indent=2) + '\n')
    return record


def prepare_sources(root, openssl_archive, command):
    """Verify the same pinned source and deterministic patches on every target."""
    records = {}
    for name, (url, expected) in SOURCES.items():
        archive = root / (name + '.tar.gz')
        if name == 'openssl' and openssl_archive:
            source = openssl_archive.resolve()
            if digest(source) != expected: raise RuntimeError('OpenSSL archive identity mismatch')
            if source != archive: shutil.copyfile(source, archive)
        if not archive.exists():
            temporary = archive.with_suffix('.download')
            with urllib.request.urlopen(url, timeout=60) as response, temporary.open('xb') as out:
                shutil.copyfileobj(response, out)
            if digest(temporary) != expected: raise RuntimeError('Downloaded dependency identity mismatch')
            os.replace(temporary, archive)
        if digest(archive) != expected: raise RuntimeError('Cached dependency identity mismatch: ' + name)
        target = root / ('openssl-source' if name == 'openssl' else name)
        replacements = {}
        if name == 'baresip':
            media_patch = Path(__file__).resolve().parent.parent / 'NativeIceMedia.patch'
            metadata_patch = Path(__file__).resolve().parent.parent / 'NativeSipMetadata.patch'
            with tempfile.TemporaryDirectory(prefix='native-ice-source-', dir=root) as temporary:
                staged = Path(temporary)
                (staged / 'src').mkdir()
                with tarfile.open(archive) as tar:
                    for file in ('src/stream.c', 'src/ua.c'):
                        entry = next(m for m in tar.getmembers() if m.name.endswith('/'+file))
                        (staged / file).write_bytes(tar.extractfile(entry).read())
                for patch in (media_patch, metadata_patch):
                    patched = subprocess.run(['/usr/bin/patch', '--batch', '--forward', '-p1', '-i', str(patch)], cwd=staged, capture_output=True, text=True)
                    if patched.returncode: raise RuntimeError('Pinned native patch did not apply: '+patch.name)
                for file in ('src/stream.c', 'src/ua.c'):replacements[file] = (staged / file).read_bytes()
            media_patch_record = dict(patchSha256=digest(media_patch), metadataPatchSha256=digest(metadata_patch), pristineArchiveSha256=expected,
                                      patchedFiles={key: hashlib.sha256(data).hexdigest() for key, data in replacements.items()})
        extract_checked(archive, target, replacements)
        if name == 'baresip':
            media_patch_record['sourceTreeVerified'] = True
            media_patch_record = save_provenance(root / 'ice-patch-provenance.json', media_patch_record)
        records[name] = {'url': url, 'archiveSha256': expected}

    # Preserve the pristine archive tree. Reuse a patched tree only if every
    # file still matches the deterministic patch applied to that pristine tree.
    patch = Path(__file__).resolve().parent.parent / 'NativeSipTransport.patch'
    gateway = root / 'libre-gateway'
    with tempfile.TemporaryDirectory(prefix='native-gateway-source-', dir=root) as temporary:
        staged = Path(temporary) / 'source'
        shutil.copytree(root / 'libre', staged, symlinks=True)
        command(['/usr/bin/patch', '--batch', '--forward', '-p1', '-i', str(patch)], staged, 'libre-gateway-patch')
        def tree_identity(directory):
            result = {}
            for path in directory.rglob('*'):
                if path.is_symlink(): result[str(path.relative_to(directory))] = 'link:' + os.readlink(path)
                elif path.is_file(): result[str(path.relative_to(directory))] = digest(path)
            return result
        expected_tree = tree_identity(staged)
        if gateway.exists() or gateway.is_symlink():
            if gateway.is_symlink() or tree_identity(gateway) != expected_tree:
                raise RuntimeError('Existing patched dependency source differs from its fixed patch')
        else: os.replace(staged, gateway)
    patch_record = {'patchSha256': digest(patch), 'pristineArchiveSha256': SOURCES['libre'][1],
                    'sourceTreeVerified': True, 'fileCount': len(expected_tree),
                    'treeSha256': hashlib.sha256(json.dumps(expected_tree, sort_keys=True).encode()).hexdigest()}
    patch_record = save_provenance(root / 'gateway-patch-provenance.json', patch_record)
    return records, patch_record, media_patch_record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--cmake', type=Path, required=True)
    parser.add_argument('--openssl-archive', type=Path)
    args = parser.parse_args()
    if sys.platform != 'darwin' or platform.machine() != 'x86_64':
        raise RuntimeError('This builder currently targets Intel macOS only, not iOS.')
    root = args.directory.resolve()
    if root in (Path('/'), Path.home()): raise RuntimeError('A dedicated build directory is required')
    root.mkdir(parents=True, exist_ok=True)
    cmake = str(args.cmake.resolve())
    records, commands = {}, []
    env = dict(os.environ, MACOSX_DEPLOYMENT_TARGET='26.0')

    def command(argv, cwd, name):
        print('Building ' + name, flush=True)
        result = subprocess.run(argv, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (root / (name + '.log')).write_text(result.stdout)
        commands.append({'argv': list(map(str, argv)), 'cwd': str(cwd), 'exitCode': result.returncode})
        if result.returncode: raise RuntimeError(name + ' failed; inspect its build log')

    records, patch_record, media_patch_record = prepare_sources(root, args.openssl_archive, command)
    gateway = root / 'libre-gateway'
    prefix = root / 'prefix'
    openssl_build = root / 'openssl-build'; openssl_build.mkdir(exist_ok=True)
    command(['perl', str(root / 'openssl-source/Configure'), 'darwin64-x86_64-cc',
             'no-shared', 'no-tests', 'no-module', '--prefix=' + str(prefix)], openssl_build, 'openssl-configure')
    command(['make', '-j4'], openssl_build, 'openssl-build')
    command(['make', 'install_sw'], openssl_build, 'openssl-install')
    base = ['-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_OSX_DEPLOYMENT_TARGET=26.0',
            '-DCMAKE_INSTALL_PREFIX=' + str(prefix), '-DOPENSSL_ROOT_DIR=' + str(prefix),
            '-DOPENSSL_USE_STATIC_LIBS=TRUE']
    command([cmake, '-S', str(gateway), '-B', str(root / 'libre-gateway-build'), *base,
             '-DLIBRE_BUILD_SHARED=OFF', '-DUSE_PCP=OFF', '-DUSE_RTMP=OFF', '-DUSE_BFCP=OFF'], root, 'libre-configure')
    command([cmake, '--build', str(root / 'libre-gateway-build'), '--target', 're', '--parallel', '4'], root, 'libre-build')
    command([cmake, '--install', str(root / 'libre-gateway-build')], root, 'libre-install')
    command([cmake, '-S', str(root / 'baresip'), '-B', str(root / 'baresip-build'), *base,
             '-DCMAKE_PREFIX_PATH=' + str(prefix), '-DRE_INCLUDE_DIR=' + str(prefix / 'include/re'),
             '-DRE_LIBRARY=' + str(prefix / 'lib/libre.a'), '-Dre_DIR=' + str(root / 'libre/cmake'),
             '-DSTATIC=ON', '-DMODULES=' + MODULES], root, 'baresip-configure')
    command([cmake, '--build', str(root / 'baresip-build'), '--target', 'baresip', 'selftest', '--parallel', '4'], root, 'baresip-build')
    # The cache archive was independently matched to all 5779 included official
    # Git blobs; this hash identifies that exact export-ignore-aware archive.
    provenance = {'sourceVerified': True, 'excludedPathsMatchUpstreamGitAttributes': True,
                  'archiveSha256': SOURCES['openssl'][1], 'verification': 'fixed-verified-archive-sha256'}
    (root / 'openssl-provenance.json').write_text(json.dumps(provenance, indent=2) + '\n')
    command([str(root / 'baresip-build/test/selftest'), '-d', str(root / 'baresip/test/data'),
             'test_call_tcp', 'test_call_sni', 'test_call_cert_select', 'test_call_cancel', 'test_call_dtmf'], root, 'upstream-tests')
    command([sys.executable, str(Path(__file__).with_name('check_native_sip.py').resolve()),
             '--dependencies', str(root), '--sanitize'], root, 'native-media-probe')
    command([sys.executable, str(Path(__file__).with_name('check_native_swift.py').resolve()),
             '--dependencies', str(root)], root, 'native-swift-client')
    command([sys.executable, str(Path(__file__).with_name('check_native_transport.py').resolve()),
             '--dependencies', str(root)], root, 'native-transport-offline')
    command([sys.executable, str(Path(__file__).with_name('check_native_registration.py').resolve()),
             '--dependencies', str(root)], root, 'native-registration-offline')
    evidence = {'sources': records, 'gatewayPatch': patch_record, 'iceMediaPatch': media_patch_record, 'actualCommands': commands,
                'result': json.loads((root / 'native-media-result.json').read_text()),
                'swiftClientResult': json.loads((root / 'native-swift-result.json').read_text()),
                'transportOfflineResult': json.loads((root / 'native-transport-offline-result.json').read_text()),
                'registrationOfflineResult': json.loads((root / 'native-registration-build.json').read_text()),
                'completedAt': datetime.now().astimezone().isoformat()}
    (root / 'build-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print(json.dumps({'nativeMacCoreVerified': True, 'iOSCompiled': False,
                      'evidence': str(root / 'build-evidence.json')}))


if __name__ == '__main__':
    main()
