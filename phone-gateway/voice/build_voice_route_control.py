#!/usr/bin/env python3
"""Build the bounded ALSA control helper; never uploads or touches a phone."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from build_voice_pcm_play import export_asound


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('kernel-source', 'unifdef', 'zig', 'build-dir'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--timings', action='store_true', help='Diagnostic ioctl timing metadata; no change to control operations')
    args = parser.parse_args()
    directory = args.build_dir.resolve()
    header = directory / 'include/sound/asound.h'
    header.parent.mkdir(parents=True, exist_ok=True)
    header.write_text(export_asound(args.kernel_source / 'include/uapi/sound/asound.h', args.unifdef))
    core = Path(__file__).with_name('voice_route_control.c').resolve()
    source = core.with_name('voice_route_control_timing.c') if args.timings else core
    output = directory / 'voice_route_control'
    command = [str(args.zig.resolve()), 'cc', '-target', 'aarch64-linux-musl', '-static', '-O2',
               '-Wall', '-Wextra', '-Werror', '-I' + str(directory / 'include'), str(source), '-o', str(output)]
    subprocess.run(command, check=True)
    evidence = dict(command=command, timings=args.timings, coreSourceSha256=hashlib.sha256(core.read_bytes()).hexdigest(), sourceSha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                    uapiSha256=hashlib.sha256(header.read_bytes()).hexdigest(),
                    binarySha256=hashlib.sha256(output.read_bytes()).hexdigest(), phoneExecuted=False)
    (directory / 'build-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
    print(json.dumps(evidence))


if __name__ == '__main__':
    main()
