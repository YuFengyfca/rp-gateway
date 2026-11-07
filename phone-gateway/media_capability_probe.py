#!/usr/bin/env python3
"""Read-only capability probe for the rooted Android gateway phone.

The probe intentionally never opens AudioRecord/AudioTrack, starts a call, or
writes a mixer/DSP/USB setting.  It answers a narrower question first: does
the current vendor image expose VOIP/voice PCM candidates and a reverse
USB audio function that could carry remote call audio?

It is kept host-side so it can be run with the existing adb binary and does
not need to be installed as an Android app.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import subprocess
from typing import Callable, Dict, List, Mapping, Optional


Command = Callable[[str], str]


def _shell_value(run: Command, command: str) -> str:
    return run(command).strip()


def _readable_file(run: Command, path: str) -> tuple[str, bool]:
    """Read a remote file and preserve the difference between empty/denied."""
    marker = "__CAPABILITY_PROBE_UNREADABLE__"
    value = _shell_value(run, f"if [ -r '{path}' ]; then cat '{path}'; else echo {marker}; fi")
    if marker in value:
        return "", False
    return value, True


def _pcm_devices(proc_pcm: str) -> List[Dict[str, object]]:
    devices: List[Dict[str, object]] = []
    # /proc/asound/pcm uses e.g. "00-05: FE_ST_VOICE : ... : playback 1 :"
    line_re = re.compile(r"^\s*(\d+)-(\d+):\s*([^:]+):.*?:(.*)$")
    for line in proc_pcm.splitlines():
        match = line_re.match(line)
        if not match:
            continue
        card, device, name, tail = match.groups()
        devices.append({
            "card": int(card),
            "device": int(device),
            "name": name.strip(),
            "playback": "playback" in tail,
            "capture": "capture" in tail,
            "raw": line.strip(),
        })
    return devices


def _xml_features(*xml_values: str) -> Mapping[str, bool]:
    text = "\n".join(xml_values)
    lowered = text.lower()
    return {
        "voice_tx_port": "voice_tx" in lowered or "telephony tx" in lowered,
        "voice_rx_port": "voice_rx" in lowered or "telephony rx" in lowered,
        "voip_port": "voip" in lowered,
        "modem_ul": "modem_ul" in lowered,
        "modem_dl": "modem_dl" in lowered,
    }


def _device_tree_value(run: Command, path: str) -> str:
    # Flattened-device-tree integer properties are big-endian cells. Do not
    # decode them as text: zero is still a valid value, not a missing field.
    value = _shell_value(run, f"od -An -tx1 '{path}' 2>/dev/null || echo unreadable")
    cells = value.split()
    if len(cells) != 4 or any(not re.fullmatch(r'[0-9a-fA-F]{2}', cell) for cell in cells):
        return "unknown"
    return str(int.from_bytes(bytes(int(cell, 16) for cell in cells), 'big'))


def _snd_nodes(value: str) -> List[Dict[str, object]]:
    nodes: Dict[tuple, Dict[str, object]] = {}
    for line in value.splitlines():
        match = re.fullmatch(r'pcmC([0-9]+)D([0-9]+)([pc])', line.strip())
        if not match:
            continue
        card, device, direction = match.groups()
        key = (int(card), int(device))
        node = nodes.setdefault(key, {'card': key[0], 'device': key[1],
                                     'name': 'unknown', 'playback': False, 'capture': False})
        node['playback' if direction == 'p' else 'capture'] = True
    return sorted(nodes.values(), key=lambda node: (node['card'], node['device']))


def _mixer_state(value: str) -> Dict[str, str]:
    """Keep route controls only, never arbitrary device fields or log lines.

    Vendor codec getters may return driver caches, so these values describe
    control readback rather than proving DSP acceptance or audible routing.
    """
    names = {
        'VBC_MUX_ADC2', 'VBC_MUX_ADC2_SOURCE', 'VBC_MUX_AP01_DSP_PLY',
        'VBC_MUX_AP01_DSP_RCD', 'VBC DAC0 DSP MDG Set', 'VBC DAC1 DSP MDG Set',
        'VBC_DAC0_DP_EN', 'VBC_DAC1_DP_EN', 'VBC_ADC2_DP_EN',
        'S_VOICE_P_CODEC SWITCH', 'S_VOICE_C_CODEC SWITCH',
        'S_VOIP_P_CODEC SWITCH', 'S_VOIP_C_CODEC SWITCH', 'S_VOICE_CAP_C SWITCH',
    }
    result = {}
    for line in value.splitlines():
        match = re.fullmatch(r'\s*\d+\s+\S+\s+\d+\s+(.+?)\s{2,}(.*?)\s*', line)
        if match and match[1] in names:
            result[match[1]] = match[2]
    return result


def _voice_capture_control(value: str) -> Dict[str, object]:
    """Separate a missing selector from failed or empty mixer enumeration."""
    name = 'VBC_DSP_VOICE_CAPTURE_TYPE'
    rows = []
    for line in value.splitlines():
        match = re.fullmatch(r'\s*\d+\s+(?:INT|BOOL|ENUM|BYTE|IEC958)\s+\d+\s+(.+?)\s{2,}(.*?)\s*', line)
        if match:
            rows.append(match[1])
    return {'name': name, 'status': 'present' if name in rows else 'absent' if rows else 'unknown',
            'selection_verified': False, 'call_audio_verified': False}


def collect(run: Command) -> Dict[str, object]:
    proc_pcm, proc_pcm_readable = _readable_file(run, "/proc/asound/pcm")
    pcm = _pcm_devices(proc_pcm)
    nodes = _shell_value(run, "ls -1 /dev/snd 2>/dev/null || echo __CAPABILITY_PROBE_UNREADABLE__")
    nodes_readable = '__CAPABILITY_PROBE_UNREADABLE__' not in nodes
    if not proc_pcm_readable and nodes_readable:
        pcm = _snd_nodes(nodes)
    pcm_numbers = {int(item["device"]) for item in pcm}

    pcm_xml, pcm_xml_readable = _readable_file(run, "/vendor/etc/audio_pcm.xml")
    policy_xml, policy_xml_readable = _readable_file(run, "/vendor/etc/audio_policy_configuration.xml")
    primary_policy, primary_policy_readable = _readable_file(run, "/vendor/etc/primary_audio_policy_configuration.xml")
    route_xml, route_xml_readable = _readable_file(run, "/vendor/etc/audio_route.xml")
    mixer_raw = _shell_value(run, "if [ -x /system/bin/tinymix ]; then /system/bin/tinymix 2>/dev/null; fi")
    mixer = _mixer_state(mixer_raw)

    usb_config = _shell_value(run, "getprop sys.usb.config")
    usb_state = _shell_value(run, "getprop sys.usb.state")
    gadget_audio = _shell_value(run, "test -e /sys/class/android_usb/f_audio && echo present || echo absent")
    audio_source = _shell_value(run, "getprop sys.usb.configfs 2>/dev/null; ls /config/usb_gadget 2>/dev/null")

    pipe_exists = _shell_value(run, "test -e /dev/audio_pipe_voice && echo present || echo absent")
    pipe_channel = _device_tree_value(run, "/sys/firmware/devicetree/base/audio_pipe_voice/sprd,channel")
    pipe_sync = _device_tree_value(run, "/sys/firmware/devicetree/base/audio_pipe_voice/sprd,writesync")
    pipe_max = _device_tree_value(run, "/sys/firmware/devicetree/base/audio_pipe_voice/sprd,maxuserwritebufsize")

    features = dict(_xml_features(pcm_xml, policy_xml, primary_policy, route_xml))
    has_voice_playback = any(bool(item["playback"]) and item["device"] == 53 for item in pcm)
    has_voip_pcm = 6 in pcm_numbers
    has_voice_capture = any(bool(item["capture"]) and item["device"] in (5, 9) for item in pcm)

    # This is a capability conclusion, not a call test.  A VOIP PCM node by
    # itself does not prove that the modem uplink/downlink is connected.
    blockers: List[str] = []
    if not proc_pcm_readable and not nodes_readable:
        blockers.append("pcm_inventory_unreadable")
    elif not has_voice_playback:
        blockers.append("no_runtime_voice_tx_pcm_53")
    if not features["modem_ul"] or not features["modem_dl"]:
        blockers.append("policy_does_not_declare_modem_ul_dl")
    if gadget_audio != "present":
        blockers.append("no_legacy_usb_audio_source_gadget")
    conclusion = "candidate_requires_runtime_route_test" if has_voip_pcm and not blockers else "no_verified_reverse_media_path"

    raw = "\n".join((proc_pcm, nodes, pcm_xml, policy_xml, primary_policy, route_xml, usb_config, usb_state,
                      gadget_audio, audio_source, pipe_exists, pipe_channel, pipe_sync, pipe_max, mixer_raw))
    return {
        "status": "ok",
        "read_only": True,
        "audio_pcm": {"devices": pcm, "readable": proc_pcm_readable,
                       "device_nodes_readable": nodes_readable,
                       "source": "proc_asound" if proc_pcm_readable else "dev_snd" if nodes_readable else "unknown",
                       "has_runtime_voice_tx_pcm_53": has_voice_playback,
                       "has_voip_pcm_6": has_voip_pcm, "has_voice_capture_5_or_9": has_voice_capture},
        "vendor_files_readable": {"audio_pcm.xml": pcm_xml_readable,
                                   "audio_policy_configuration.xml": policy_xml_readable,
                                   "primary_audio_policy_configuration.xml": primary_policy_readable,
                                   "audio_route.xml": route_xml_readable},
        "xml_features": features,
        "route_readback": {"controls": mixer, "available": bool(mixer),
                           "dsp_acceptance_verified": False, "call_audio_verified": False},
        "voice_capture_selector": _voice_capture_control(mixer_raw),
        "usb": {"config": usb_config, "state": usb_state, "legacy_audio_source": gadget_audio,
                "configfs_probe": audio_source},
        "audio_pipe_voice": {"exists": pipe_exists == "present", "channel": pipe_channel,
                              "writesync": pipe_sync, "max_user_write_buf_size": pipe_max,
                              "is_pcm": False},
        "conclusion": conclusion,
        "blockers": blockers,
        "observability_limited": not proc_pcm_readable,
        "raw_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "audio_objects_created": False,
        "calls_placed": 0,
        "settings_written": False,
    }


def _adb_runner(adb: str, serial: Optional[str], root: bool = False, port: int = 5037) -> Command:
    prefix = [adb, '-P', str(port)]
    if serial:
        prefix += ["-s", serial]

    def run(command: str) -> str:
        if root:
            command = 'su -c ' + shlex.quote(command)
        result = subprocess.run(prefix + ["shell", command], check=True, timeout=8,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True)
        return result.stdout

    return run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--serial")
    parser.add_argument("--root", action="store_true", help="Use existing su authorization; never changes SELinux")
    parser.add_argument("--adb-port", type=int, default=5037)
    args = parser.parse_args()
    if not 1 <= args.adb_port <= 65535:
        parser.error('ADB port must be between 1 and 65535')
    try:
        result = collect(_adb_runner(args.adb, args.serial, args.root, args.adb_port))
    except (OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "error": type(exc).__name__}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
