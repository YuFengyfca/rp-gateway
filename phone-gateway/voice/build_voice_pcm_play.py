#!/usr/bin/env python3
"""Build the finite root PCM client locally; never contacts a phone.

Requires the reviewed UD710 source, its host scripts/unifdef, and Zig cc.
Exports only asound.h using the kernel script's qualifier removals/unifdef.
Standard fixed-width Linux userspace types come from the compiler sysroot.
"""
from pathlib import Path
import argparse
import hashlib
import json
import re
import subprocess

ASOUND_SHA256 = "8026f5bbec26fb3f3eefccf105a91b5d4d92b04e2f80f3df628ab42df06da0eb"


def export_asound(source, unifdef):
    if hashlib.sha256(source.read_bytes()).hexdigest() != ASOUND_SHA256:
        raise ValueError("Unreviewed ALSA UAPI input")
    text = re.sub(r"\b(?:__user|__force|__iomem)\b", "", source.read_text())
    result = subprocess.run([str(unifdef), "-U__KERNEL__", "-D__EXPORTED_HEADERS__"],
                            input=text, text=True, capture_output=True)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr)
    return result.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-source", required=True, type=Path)
    parser.add_argument("--unifdef", required=True, type=Path)
    parser.add_argument("--zig", required=True, type=Path)
    parser.add_argument("--build-dir", required=True, type=Path)
    parser.add_argument("--call-session", action="store_true", help="Build the per-call streaming profile separately from the frozen diagnostic")
    args = parser.parse_args()
    directory = args.build_dir.resolve()
    header = directory / "include/sound/asound.h"
    header.parent.mkdir(parents=True, exist_ok=True)
    header.write_text(export_asound(args.kernel_source / "include/uapi/sound/asound.h", args.unifdef))
    source = Path(__file__).resolve().with_name("voice_pcm_play.c")
    output = directory / ("voice_call_play" if args.call_session else "voice_pcm_play")
    command = [str(args.zig), "cc", "-target", "aarch64-linux-musl", "-static", "-O2", "-g",
               "-Wall", "-Wextra", "-Werror", "-I" + str(directory / "include"), str(source), "-o", str(output)]
    if args.call_session:command.insert(2,"-DORIGINAL_SIM_CALL_SESSION")
    subprocess.run(command, check=True)
    evidence = {"command": command, "profile":"call-session" if args.call_session else "finite-diagnostic", "sourceSha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "limitsHeaderSha256": hashlib.sha256(source.with_name("voice_session_limits.h").read_bytes()).hexdigest(),
                "socketHeaderSha256": hashlib.sha256(source.with_name("voice_pcm_socket.h").read_bytes()).hexdigest(),
                "asoundInputSha256": ASOUND_SHA256, "asoundExportSha256": hashlib.sha256(header.read_bytes()).hexdigest(),
                "binarySha256": hashlib.sha256(output.read_bytes()).hexdigest(), "bytes": output.stat().st_size,
                "phoneUploaded": False, "phoneExecuted": False}
    (directory / "build-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps(evidence))


if __name__ == "__main__":
    main()
