#!/usr/bin/env python3
"""Build the call-specific probe variant without replacing the frozen probe."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for option in ('jdk','sdk','build-dir'):
        parser.add_argument('--'+option,type=Path,required=True)
    args=parser.parse_args();directory=args.build_dir.resolve()
    classes=directory/'classes';dex=directory/'dex'
    classes.mkdir(parents=True,exist_ok=True);dex.mkdir(exist_ok=True)
    for file in classes.glob('VendorVoipProbe*.class'):file.unlink()
    source=Path(__file__).resolve().parent.parent/'VendorVoipProbe.java'
    env={**os.environ,'JAVA_HOME':str(args.jdk.resolve())}
    subprocess.run([str(args.jdk/'bin/javac'),'-source','8','-target','8','-d',str(classes),str(source)],env=env,check=True)
    subprocess.run([str(args.sdk/'build-tools/34.0.0/d8'),'--min-api','26','--lib',
                    str(args.sdk/'platforms/android-34/android.jar'),'--output',str(dex),
                    *[str(p) for p in sorted(classes.glob('VendorVoipProbe*.class'))]],env=env,check=True)
    jar=directory/'call-state-probe.jar';entry=zipfile.ZipInfo('classes.dex',(1980,1,1,0,0,0));entry.compress_type=zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(jar,'w') as archive:archive.writestr(entry,(dex/'classes.dex').read_bytes())
    evidence={'sourceSha256':hashlib.sha256(source.read_bytes()).hexdigest(),
              'jarSha256':hashlib.sha256(jar.read_bytes()).hexdigest(),'phoneExecuted':False}
    (directory/'build-evidence.json').write_text(json.dumps(evidence,indent=2)+'\n');print(json.dumps(evidence))


if __name__=='__main__':main()
