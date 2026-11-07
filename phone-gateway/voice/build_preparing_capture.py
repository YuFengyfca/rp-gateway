#!/usr/bin/env python3
"""Build isolated DIALING diagnostics; never replace production assets or run them."""
import argparse,hashlib,json,os,subprocess,zipfile
from pathlib import Path
from build_voice_pcm_play import export_asound
CORE_SHA='18ef4e8d4653c60d4fa4d82ef8426dd26165ff71547f5a3125dd38eddfcc5fda'
VENDOR_SHA='616d8035da6414fe351f2fc89c147e74f797d2c77f2f8d20ee32a4e42b98b66c'
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def main():
 p=argparse.ArgumentParser(description=__doc__)
 for name in ('jdk','sdk','kernel-source','unifdef','zig','build-dir'):p.add_argument('--'+name,type=Path,required=True)
 a=p.parse_args();root=Path(__file__).resolve().parent;out=a.build_dir.resolve();out.mkdir(parents=True,exist_ok=True)
 core=root/'native_dump_capture.c';vendor=root.parent/'VendorVoipProbe.java'
 assert sha(core)==CORE_SHA and sha(vendor)==VENDOR_SHA,'Reviewed production sources changed; re-audit diagnostic derivation'
 prefix=core.read_text().split('\nint main(',1)[0]
 assert 'int main(' not in prefix
 anchor='#define DUMP_BINS (DUMP_CAPTURE_MS/1000U)';assert prefix.count(anchor)==1
 prefix=prefix.replace(anchor,'#undef DUMP_CAPTURE_MS\n#undef DUMP_TOTAL_MS\n#undef DUMP_FRAMES\n#define DUMP_CAPTURE_MS 1000U\n#define DUMP_TOTAL_MS 3500U\n#define DUMP_FRAMES (DUMP_RATE*2U)\n#define write preparing_forbid_audio_write\n'+anchor)
 (out/'preparing_capture_core.c').write_text(prefix)
 header=out/'include/sound/asound.h';header.parent.mkdir(parents=True,exist_ok=True);header.write_text(export_asound(a.kernel_source/'include/uapi/sound/asound.h',a.unifdef))
 binary=out/'preparing_capture';command=[str(a.zig.resolve()),'cc','-target','aarch64-linux-musl','-static','-O2','-g','-Wall','-Wextra','-Werror','-Wno-unused-function','-DORIGINAL_SIM_DUMP_IRQ_CAPTURE','-I'+str(out),'-I'+str(out/'include'),'-I'+str(root),str(root/'preparing_capture.c'),'-lm','-o',str(binary)]
 subprocess.run(command,check=True)
 classes=out/'classes';dex=out/'dex';classes.mkdir(exist_ok=True);dex.mkdir(exist_ok=True)
 for file in classes.glob('*.class'):file.unlink()
 env={**os.environ,'JAVA_HOME':str(a.jdk.resolve())}
 subprocess.run([str(a.jdk/'bin/javac'),'-source','8','-target','8','-d',str(classes),str(vendor),str(root/'PreparingCallProbe.java')],env=env,check=True)
 subprocess.run([str(a.sdk/'build-tools/34.0.0/d8'),'--min-api','26','--lib',str(a.sdk/'platforms/android-34/android.jar'),'--output',str(dex),*[str(f) for f in sorted(classes.glob('*.class'))]],env=env,check=True)
 jar=out/'preparing-call-probe.jar';entry=zipfile.ZipInfo('classes.dex',(1980,1,1,0,0,0));entry.compress_type=zipfile.ZIP_DEFLATED
 with zipfile.ZipFile(jar,'w') as z:z.writestr(entry,(dex/'classes.dex').read_bytes())
 evidence=dict(command=command,productionCoreSha256=sha(core),vendorSourceSha256=sha(vendor),derivedCoreSha256=sha(out/'preparing_capture_core.c'),sourceSha256=sha(root/'preparing_capture.c'),javaSourceSha256=sha(root/'PreparingCallProbe.java'),uapiSha256=sha(header),binarySha256=sha(binary),jarSha256=sha(jar),captureMs=1000,productionAssetsReplaced=False,phoneExecuted=False)
 (out/'build-evidence.json').write_text(json.dumps(evidence,indent=2)+'\n');print(json.dumps(evidence))
if __name__=='__main__':main()
