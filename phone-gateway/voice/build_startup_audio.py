#!/usr/bin/env python3
"""Build RAM-only startup evaluation, never install, dial or open audio devices."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent
VENDOR = HERE.parents[2] / 'work/phone-gateway/soundtouch'
VENDOR_TREE = '72b471db2aac892f7e750a932ea8380adae5b05e8d52dbaa66d796fe0522de5e'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_vendor():
    items = []
    for path in sorted(VENDOR.rglob('*')):
        if path.is_symlink():
            raise RuntimeError('Vendor symlink: ' + str(path))
        if path.is_file() and path.name != 'SOURCE.json':
            items.append(path.relative_to(VENDOR).as_posix() + '\0' + sha(path) + '\n')
    digest = hashlib.sha256(''.join(sorted(items)).encode()).hexdigest()
    if digest != VENDOR_TREE or len(items) != 37:
        raise RuntimeError('Pinned SoundTouch library source differs')
    return digest


def build(output, harness, target='host', zig=None, sanitizers=False, extra_cflags=()):
    tree = verify_vendor()
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    harness = Path(harness).resolve()
    if target == 'android':
        if not zig or sanitizers:
            raise ValueError('Android evaluation needs Zig; host sanitizers only')
        cc, cxx = [str(Path(zig).resolve()), 'cc'], [str(Path(zig).resolve()), 'c++']
        platform = ['-target', 'aarch64-linux-musl', '-static']
    elif target == 'host':
        cc, cxx, platform = ['cc'], ['c++'], []
    else:
        raise ValueError(target)
    includes = ['-I' + str(HERE), '-I' + str(VENDOR / 'include')]
    # Zig's optimized C build may define NDEBUG. Evaluation assertions contain
    # deliberate API calls; force them on and let the harness reject otherwise.
    common = ['-O2', '-g', '-UNDEBUG'] + platform + includes
    if sanitizers:
        common += ['-fsanitize=address,undefined', '-fno-omit-frame-pointer']
    commands, objects = [], []
    for source in [HERE / 'startup_audio_buffer.c', harness]:
        obj = output / (source.stem + '.o')
        command = cc + common + list(extra_cflags) + ['-std=c11', '-Wall', '-Wextra', '-Werror', '-c', str(source), '-o', str(obj)]
        subprocess.run(command, check=True)
        commands.append(command)
        objects.append(str(obj))
    sources = sorted((VENDOR / 'source/SoundTouch').glob('*.cpp')) + [HERE / 'startup_audio_tempo.cpp']
    # Separate objects permit auditing/relinking against the unmodified LGPL
    # library, and avoid treating the C capture code as C++.
    for source in sources:
        obj = output / (source.stem + '.o')
        command = cxx + common + ['-std=c++17', '-DSOUNDTOUCH_INTEGER_SAMPLES',
                                 '-DSOUNDTOUCH_DISABLE_X86_OPTIMIZATIONS', '-c', str(source), '-o', str(obj)]
        subprocess.run(command, check=True)
        commands.append(command)
        objects.append(str(obj))
    binary = output / 'startup_audio_eval'
    command = cxx + common + objects + ['-o', str(binary)]
    subprocess.run(command, check=True)
    commands.append(command)
    owned_sources = [HERE / name for name in ('startup_audio_buffer.c', 'startup_audio_buffer.h',
                                             'startup_audio_tempo.cpp', 'startup_audio_tempo.h',
                                             'build_startup_audio.py')]
    evidence = dict(target=target, vendorTreeSha256=tree, sourceCommit='0047e0b1ecfceb041348579119bf79b73a322a3a',
                    sourceSha256={str(path): sha(path) for path in owned_sources}, harnessSha256=sha(harness),
                    binarySha256=sha(binary), commands=commands, rawAudioSaved=False, phoneExecuted=False,
                    productionEnabled=False)
    (output / 'build-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    return binary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', type=Path, required=True)
    parser.add_argument('--harness', type=Path, required=True)
    parser.add_argument('--target', choices=['host', 'android'], default='host')
    parser.add_argument('--zig', type=Path)
    parser.add_argument('--sanitizers', action='store_true')
    args = parser.parse_args()
    print(build(args.build_dir, args.harness, args.target, args.zig, args.sanitizers))
