#!/usr/bin/env python3
"""Build the live PCM16 call capture helper; never uploads or opens audio."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from build_voice_pcm_play import export_asound


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('kernel-source','unifdef','zig','build-dir'):
        parser.add_argument('--'+name,required=True,type=Path)
    args=parser.parse_args()
    directory=args.build_dir.resolve();header=directory/'include/sound/asound.h'
    header.parent.mkdir(parents=True,exist_ok=True)
    header.write_text(export_asound(args.kernel_source/'include/uapi/sound/asound.h',args.unifdef))
    source=Path(__file__).with_name('native_dump_capture.c').resolve();output=directory/'voice_call_capture'
    command=[str(args.zig.resolve()),'cc','-target','aarch64-linux-musl','-static','-O2','-g',
             '-Wall','-Wextra','-Werror','-DORIGINAL_SIM_DUMP_IRQ_CAPTURE','-DORIGINAL_SIM_DUMP_STREAM',
             '-DORIGINAL_SIM_CALL_SESSION','-I'+str(directory/'include'),str(source),'-lm','-o',str(output)]
    subprocess.run(command,check=True)
    evidence={'command':command,'sourceSha256':hashlib.sha256(source.read_bytes()).hexdigest(),
              'uapiSha256':hashlib.sha256(header.read_bytes()).hexdigest(),
              'binarySha256':hashlib.sha256(output.read_bytes()).hexdigest(),'phoneExecuted':False}
    (directory/'build-evidence.json').write_text(json.dumps(evidence,indent=2)+'\n')
    print(json.dumps(evidence))


if __name__=='__main__':main()
