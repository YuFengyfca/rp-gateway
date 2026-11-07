#!/bin/sh
# The debug APK uses run-as to provision its own preferences. Root am cannot
# reliably start an unexported service on this vendor image. Launch the normal
# activity instead; its existing autoconnect path starts the internal service.
exec python3 - "$0" "$@" <<'PY'
import ipaddress
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET

def main():
    root = Path(sys.argv[1]).resolve().parents[3]
    args = sys.argv[2:]
    if len(args) > 2:
        raise ValueError('Usage: activate_android_gateway.sh [serial] [tunnel IP]')
    selected = args[0] if args else None
    tunnel = args[1] if len(args) == 2 else ''
    send_server_name = os.environ.get('SIP_SEND_SERVER_NAME', 'true')
    if send_server_name not in ('true', 'false'):
        raise ValueError('SIP_SEND_SERVER_NAME must be true or false')
    if tunnel:
        ipaddress.ip_address(tunnel)
    adb = Path(os.environ.get('ADB', root / 'work/remote-sim-tools/platform-tools/adb'))
    adb_port = os.environ.get('ADB_PORT', '5038')
    if not adb_port.isdigit() or not 1024 <= int(adb_port) <= 65535:
        raise ValueError('Invalid ADB server port')
    apk = Path(os.environ.get('APK', root / 'work/phone-gateway/gsm2sip/app/build/outputs/apk/debug/app-debug.apk'))
    state = Path(os.environ.get('STATE', root / 'work/phone-gateway/private-dashboard-state/voice-access.txt'))
    def run(command, data=None):
        result = subprocess.run(command, input=data, text=True, capture_output=True, timeout=90)
        if result.returncode:
            raise RuntimeError('ADB operation failed; no success reported')
        return result.stdout
    devices = run([str(adb), '-P', adb_port, 'devices'])
    available = [line.split()[0] for line in devices.splitlines()[1:]
                 if len(line.split()) >= 2 and line.split()[1] == 'device']
    if selected not in available and selected is not None:
        raise ValueError('Selected ADB device is unavailable')
    if selected is None:
        if len(available) != 1:
            raise ValueError('Expected one authorized ADB device; found %d' % len(available))
        selected = available[0]
    prefix = [str(adb), '-P', adb_port, '-s', selected]
    def device(*command, data=None):
        return run(prefix + list(command), data)
    if device('shell', 'getprop', 'ro.product.model').strip() != 'TYH211U':
        raise ValueError('This deployment is limited to the project TYH211U')
    registry = device('shell', 'dumpsys', 'telephony.registry')
    states = re.findall(r'\bmCallState=(\d+)\b', registry)
    if not states or any(value != '0' for value in states):
        raise ValueError('Phone idle state is not confirmed; nothing installed or stopped')
    if not apk.is_file() or not state.is_file():
        raise ValueError('APK or private voice credentials are missing')
    if state.stat().st_mode & 0o077 or state.stat().st_uid != os.getuid():
        raise ValueError('Voice credentials require owner-only file access')
    values = dict(line.split(': ', 1) for line in state.read_text().splitlines() if ': ' in line)
    secret = values.get('Gateway password', '')
    if values.get('Gateway username') != 'gsmgateway' or not re.fullmatch(r'[A-Za-z0-9_-]{32,100}', secret):
        raise ValueError('Invalid gateway credentials')
    # Restore the saved Wi-Fi profile before starting SIP. This only enables
    # the radio; Android still chooses the saved network and no credentials
    # are created or changed here.
    device('shell', 'svc', 'wifi', 'enable')
    installed = device('install', '--no-streaming', '-r', str(apk))
    if 'Success' not in installed:
        raise RuntimeError('APK installation was not acknowledged')
    package = 'com.callagent.gateway'
    # ActivityManager is allowed to stop this package even though its service
    # is unexported. run-as writes under the application UID/SELinux context.
    device('shell', 'am', 'force-stop', package)
    old = device('shell', 'run-as', package, 'cat', 'shared_prefs/gateway.xml')
    prefs = ET.fromstring(old)
    if prefs.tag != 'map':
        raise ValueError('Unexpected preferences format')
    updates = [('string', 'server', 'works.caufo.me'), ('int', 'port', '5061'),
               ('string', 'user', 'gsmgateway'), ('string', 'pass', secret),
               ('string', 'sip_connect_host', tunnel), ('boolean', 'autoconnect', 'true'),
               ('boolean', 'sip_tls', 'true'), ('boolean', 'srtp_enabled', 'true')]
    updates.append(('boolean', 'sip_send_server_name', send_server_name))
    if tunnel:
        updates.append(('boolean', 'use_stun', 'false'))
    for kind, name, value in updates:
        for child in list(prefs):
            if child.get('name') == name:
                prefs.remove(child)
        element = ET.SubElement(prefs, kind, name=name)
        if kind == 'string':
            element.text = value
        else:
            element.set('value', value)
    xml = ET.tostring(prefs, encoding='unicode')
    script = 'umask 077; cat > shared_prefs/gateway.xml.tmp && mv shared_prefs/gateway.xml.tmp shared_prefs/gateway.xml'
    device('shell', 'run-as', package, 'sh', '-c', shlex.quote(script), data=xml)
    # SharedPreferences backups take precedence if left over from a write.
    device('shell', 'run-as', package, 'sh', '-c', shlex.quote('test ! -f shared_prefs/gateway.xml.bak || rm shared_prefs/gateway.xml.bak'))
    if device('shell', 'run-as', package, 'cat', 'shared_prefs/gateway.xml').strip() != xml:
        raise RuntimeError('Configuration readback failed; activity not started')
    device('shell', 'am', 'start', '-n', package + '/.MainActivity')
    print('TLS/SRTP configuration verified and activity started. SIP registration still requires verification. No call placed.')

try:
    main()
except (ValueError, OSError, RuntimeError, ET.ParseError, subprocess.TimeoutExpired) as error:
    print(str(error), file=sys.stderr)
    sys.exit(3)
PY
