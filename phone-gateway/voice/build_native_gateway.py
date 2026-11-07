#!/usr/bin/env python3
"""Build a candidate APK from verified capture inputs without changing production assets.

No installation, phone calls or server writes. Native source/API tests are run
separately; this checks the actual packaged hashes, manifest and build flags.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile
from build_continuous_capture import derive, derive_startup_buffer
from build_startup_audio import verify_vendor

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build(capture_directory, output):
    directory, output = Path(capture_directory).resolve(), Path(output).resolve()
    if output == HERE/'native_call_gateway.apk':
        raise ValueError('Build a candidate; production publication is a separate step')
    evidence = json.loads((directory/'build-evidence.json').read_text())
    capture = directory/'voice_call_capture'
    source = derive_startup_buffer(derive((HERE/'native_dump_capture.c').read_text(),
                                         (HERE/'preparing_capture.c').read_text()))
    if (not evidence['startupBufferEnabled'] or evidence['experimentalDmaRearm'] or
            sha(capture.read_bytes()) != evidence['binarySha256'] or
            sha(source.encode()) != evidence['sourceSha256']):
        raise ValueError('Capture does not match current reviewed source/features')
    required = {'native_marker_publish.c','voice_session_limits.h','voice_pcm_socket.h',
                'startup_media_release.h','startup_audio_buffer.h','startup_audio_buffer.c',
                'startup_audio_tempo.h','startup_audio_tempo.cpp'}
    if set(evidence['sourceIncludesSha256']) != required:
        raise ValueError('Incomplete capture provenance')
    for name,digest in evidence['sourceIncludesSha256'].items():
        if sha((HERE/name).read_bytes()) != digest:
            raise ValueError('Capture input changed: '+name)
    verify_vendor()
    template = (HERE/'native_call_audio.sh').read_text()
    controller_text,count = re.subn(r'(?m)^capture_sha=[0-9a-f]{64}$',
                                   'capture_sha='+evidence['binarySha256'],template)
    if count != 1:
        raise ValueError('Unique capture fingerprint required')
    controller = directory/'gateway-controller.sh'
    controller.write_text(controller_text)
    original = {name:sha((HERE/name).read_bytes()) for name in
                ('native_call_audio.sh','voice_call_capture','native_call_gateway.apk')}
    properties = ['-PoriginalSimNativeSession=true','-PoriginalSimNativeDuplexTrial=true',
                  '-PoriginalSimNativePcmTrial=true','-PoriginalSimNativeDialRoutes=true',
                  '-PoriginalSimStartupBuffer=true','-PoriginalSimCaptureBinary='+str(capture),
                  '-PoriginalSimControllerScript='+str(controller)]
    command = [str(ROOT/'work/phone-gateway/gsm2sip/gradlew'),'--offline','-p',
               str(ROOT/'work/phone-gateway/gsm2sip')]+properties+['assembleDebug']
    env=dict(os.environ,JAVA_HOME=str(ROOT/'work/remote-sim-tools/jdk'))
    subprocess.run(command,env=env,check=True)
    artifact=ROOT/'work/phone-gateway/gsm2sip/app/build/outputs/apk/debug/app-debug.apk'
    with zipfile.ZipFile(artifact) as archive:
        manifest=archive.read('assets/native-call/sha256.txt').decode().splitlines()
        expected={'native_call_audio.sh','original_sim_call.ko','voice_call_play','voice_call_capture',
                  'voice_route_control','vendor-voip-probe.jar','preparing-call-probe.jar'}
        entries=[line.split('  ',1) for line in manifest]
        if len(entries)!=7 or {item[1] for item in entries}!=expected:
            raise ValueError('Packaged manifest differs')
        payloads={name:archive.read('assets/native-call/'+name) for _,name in entries}
        for digest,name in entries:
            if sha(payloads[name])!=digest:raise ValueError('Packaged digest differs: '+name)
        if payloads['voice_call_capture']!=capture.read_bytes() or payloads['native_call_audio.sh']!=controller.read_bytes():
            raise ValueError('Gradle did not package the selected inputs')
        pinned={'module_sha':'original_sim_call.ko','play_sha':'voice_call_play','capture_sha':'voice_call_capture',
                'probe_sha':'vendor-voip-probe.jar','route_sha':'voice_route_control','preparing_probe_sha':'preparing-call-probe.jar'}
        for variable,name in pinned.items():
            if (variable+'='+sha(payloads[name])+'\n').encode() not in payloads['native_call_audio.sh']:
                raise ValueError('Controller would reject packaged asset: '+name)
    config=ROOT/'work/phone-gateway/gsm2sip/app/build/generated/source/buildConfig/debug/com/callagent/gateway/BuildConfig.java'
    if 'ORIGINAL_SIM_STARTUP_BUFFER = true;' not in config.read_text():
        raise ValueError('App lacks media-release protocol')
    for name,digest in original.items():
        if sha((HERE/name).read_bytes())!=digest:raise ValueError('Production asset changed during build')
    output.parent.mkdir(parents=True,exist_ok=True)
    temporary=output.with_name(output.name+'.pending')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(artifact.read_bytes());stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,output)
    finally:
        temporary.unlink(missing_ok=True)
    result=dict(apkSha256=sha(output.read_bytes()),captureSha256=evidence['binarySha256'],
                controllerSha256=sha(controller.read_bytes()),manifestEntries=7,command=command,
                productionAssetsUnchanged=True,phoneInstalled=False,productionCommitted=False)
    (directory/'gateway-apk-build.json').write_text(json.dumps(result,indent=2)+'\n')
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture-build-dir',type=Path,required=True)
    parser.add_argument('--output-apk',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(build(args.capture_build_dir,args.output_apk)))
