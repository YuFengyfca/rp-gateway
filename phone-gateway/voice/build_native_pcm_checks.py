#!/usr/bin/env python3
"""Build an audio-free instrumentation fixture; never installs or runs it."""
from pathlib import Path
import argparse
import hashlib
import os
import subprocess
import zipfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jdk", type=Path, required=True)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--zig", type=Path, required=True)
    parser.add_argument("--debug-keystore", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = Path(__file__).resolve().parent
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    classes, dex = output / "classes", output / "dex"
    classes.mkdir(exist_ok=True)
    dex.mkdir(exist_ok=True)
    android = args.sdk / "platforms/android-34/android.jar"
    tools = args.sdk / "build-tools/34.0.0"
    env = {**os.environ, "JAVA_HOME": str(args.jdk.resolve())}
    manifest = output / "AndroidManifest.xml"
    manifest.write_text('''<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.callagent.gateway.ipcchecks" android:versionCode="1" android:versionName="ipc-only">
<uses-sdk android:minSdkVersion="26" android:targetSdkVersion="29"/>
<application android:label="Native PCM IPC checks" android:debuggable="true" android:allowBackup="false"/>
<instrumentation android:name="com.callagent.gateway.ipcchecks.NativePcmPipeInstrumentation" android:targetPackage="com.callagent.gateway" android:functionalTest="true"/>
</manifest>
''', encoding="utf-8")
    def run(command):
        subprocess.run([str(x) for x in command], env=env, check=True)
    fixture = output / "voice_pcm_socket_fixture"
    run([args.zig, "cc", "-target", "aarch64-linux-musl", "-static", "-O2", "-s", "-Wall", "-Wextra", "-Werror",
         source / "voice_pcm_socket_fixture.c", "-o", fixture])
    fixture_sha = hashlib.sha256(fixture.read_bytes()).hexdigest()
    if fixture_sha not in (source / "NativePcmPipeChecks.java").read_text():
        raise RuntimeError("Fixture differs from the reviewed instrumentation pin")
    run([args.jdk / "bin/javac", "-source", "8", "-target", "8", "-classpath", android,
         "-d", classes, source / "NativePcmPipeChecks.java", source / "NativePcmPipeInstrumentation.java"])
    # Explicit fixture classes only: do not include unrelated old build outputs.
    names = [classes / "NativePcmPipeChecks.class", classes / "NativePcmPipeChecks$1.class",
             classes / "NativePcmPipeChecks$2.class",
             classes / "com/callagent/gateway/ipcchecks/NativePcmPipeInstrumentation.class"]
    run([tools / "d8", "--min-api", "26", "--lib", android, "--output", dex, *names])
    unsigned, aligned = output / "checks-unsigned.apk", output / "checks-aligned.apk"
    run([tools / "aapt2", "link", "-o", unsigned, "--manifest", manifest, "-I", android])
    with zipfile.ZipFile(unsigned, "a") as archive:
        archive.write(dex / "classes.dex", "classes.dex")
    run([tools / "zipalign", "-f", "4", unsigned, aligned])
    apk = output / "native-pcm-ipc-checks.apk"
    run([tools / "apksigner", "sign", "--ks", args.debug_keystore,
         "--ks-pass", "pass:android", "--out", apk, aligned])
    print("IPC-only fixture SHA256:", hashlib.sha256(apk.read_bytes()).hexdigest())
    print("SHA-only socket receiver SHA256:", fixture_sha)


if __name__ == "__main__":
    main()
