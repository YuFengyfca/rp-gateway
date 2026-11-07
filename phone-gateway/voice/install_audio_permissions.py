#!/usr/bin/env python3
"""Install the gateway as a priv-app using a minimal, removable Magisk overlay.

No global properties, permission controller, mixer or SIM settings are changed.
Reboot is optional and requires a second idle-state check after installation.
"""
import argparse
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[3]
ADB = ROOT / 'work/remote-sim-tools/platform-tools/adb'
APK = ROOT / 'work/phone-gateway/gsm2sip/app/build/outputs/apk/debug/app-debug.apk'
XML = '''<?xml version="1.0" encoding="utf-8"?>
<permissions><privapp-permissions package="com.callagent.gateway">
<permission name="android.permission.CAPTURE_AUDIO_OUTPUT"/>
<permission name="android.permission.MODIFY_PHONE_STATE"/>
</privapp-permissions></permissions>
'''
PROP = '''id=original-sim-permissions
name=Original SIM audio permissions
version=1
versionCode=1
author=Original SIM project
description=Gateway APK and two privileged permissions only. Remove this module to remove the overlay.
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--adb-port', type=int, default=5037)
    parser.add_argument('--reboot', action='store_true')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', args.serial) or not 1024 <= args.adb_port <= 65535:
        raise ValueError('Invalid device or ADB port')
    prefix = [str(ADB), '-P', str(args.adb_port), '-s', args.serial]
    def device(*command):
        return subprocess.check_output(prefix + list(command), text=True, stderr=subprocess.STDOUT, timeout=90)
    def root(command):
        return device('shell', 'su', '-c', shlex.quote(command))
    def idle():
        states = re.findall(r'\bmCallState=(\d+)\b', device('shell', 'dumpsys', 'telephony.registry'))
        if not states or any(value != '0' for value in states):
            raise RuntimeError('Phone idle state is not confirmed')
    if device('shell', 'getprop', 'ro.product.model').strip() != 'TYH211U':
        raise ValueError('Only the project handset is supported')
    idle()
    if root('id -u').strip() != '0':
        raise RuntimeError('Root not available')
    root('magisk -v')
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / 'original-sim-permissions.zip'
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('module.prop', PROP)
            z.writestr('system/etc/permissions/privapp-permissions-original-sim.xml', XML)
            z.write(APK, 'system/priv-app/OriginalSimGateway/OriginalSimGateway.apk')
        remote = '/data/local/tmp/original-sim-permissions.zip'
        device('push', str(archive), remote)
        # Magisk handles module ownership, labels and filesystem mounting.
        print(root('magisk --install-module ' + remote))
        root('rm -f ' + remote)
    saved = root('for base in /data/adb/modules_update /data/adb/modules; do '
                 'file="$base/original-sim-permissions/system/etc/permissions/privapp-permissions-original-sim.xml"; '
                 '[ ! -f "$file" ] || { cat "$file"; break; }; done')
    if saved.strip() != XML.strip():
        raise RuntimeError('Module permission readback differs; no reboot performed')
    if args.reboot:
        idle()
        device('reboot')
        print('Module verified; reboot requested. Privileged grants still require post-boot verification.')
    else:
        print('Module verified. Reboot and verify actual grants before testing calls.')


if __name__ == '__main__':
    main()
