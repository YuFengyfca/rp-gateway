#!/usr/bin/env python3
"""Add validated IP HTTPS for the dedicated original-SIM server, without calls.

Certbot >=5.4 obtains the certificate separately with the webroot plugin.
This program only prepares HTTP validation or installs an existing IP cert.
"""
import argparse
import os
from pathlib import Path
import subprocess

IP = '8.138.218.226'
CONFIG = Path('/etc/nginx/sites-available/openspeedtest.conf')
IP_CONFIG = Path('/etc/nginx/conf.d/original-sim-ip.conf')
CERT_ROOT = Path('/etc/letsencrypt-original-sim')
LINEAGE = CERT_ROOT / 'live/original-sim-ip'
ACME = '''    location ^~ /.well-known/acme-challenge/ {
        root /var/www/acme;
        default_type text/plain;
    }
'''
HTTPS = f'''# Dedicated original-SIM IP entry. Domain virtual hosts retain their certs.
server {{
    listen 443 ssl default_server;
    listen [::]:443 ssl default_server;
    server_name {IP};
    ssl_certificate {LINEAGE}/fullchain.pem;
    ssl_certificate_key {LINEAGE}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    server_tokens off;
    include /opt/original-sim-voice/call-location.conf;
    include /opt/original-sim-voice/nginx-location.conf;
    location / {{ return 404; }}
}}
'''
HOOK = f'''#!/bin/sh
set -eu
[ "${{RENEWED_LINEAGE:-}}" = {LINEAGE} ] || exit 0
nginx -t
systemctl reload nginx
# Install into Asterisk only after the IP transport has been activated.
if [ -f /opt/original-sim-voice/ip-transport-enabled ]; then
    install -o root -g asterisk -m 640 "$RENEWED_LINEAGE/fullchain.pem" /etc/asterisk/keys/original-sim-fullchain.pem
    install -o root -g asterisk -m 640 "$RENEWED_LINEAGE/privkey.pem" /etc/asterisk/keys/original-sim-privkey.pem
    asterisk -rx 'pjsip reload' >/dev/null
fi
'''
SERVICE = '''[Unit]
Description=Renew original-SIM IP TLS certificate
[Service]
Type=oneshot
Environment=HTTPS_PROXY=http://127.0.0.1:7890
ExecStart=/opt/certbot-ip/bin/certbot renew --config-dir /etc/letsencrypt-original-sim --work-dir /var/lib/letsencrypt-original-sim --logs-dir /var/log/letsencrypt-original-sim --cert-name original-sim-ip --no-random-sleep-on-renew --quiet
'''
TIMER = '''[Unit]
Description=Check original-SIM short-lived certificate twice daily
[Timer]
OnCalendar=*-*-* 03,15:15:00
RandomizedDelaySec=900
Persistent=true
[Install]
WantedBy=timers.target
'''


def prepare(text):
    anchor = '    server_name ' + IP + ';\n'
    if text.count(anchor) != 1:
        raise ValueError('Expected exactly one known HTTP IP virtual host')
    block = text.split(anchor, 1)[1].split('\nserver {', 1)[0]
    if 'location ^~ /.well-known/acme-challenge/' in block:
        return text
    return text.replace(anchor, anchor + '\n' + ACME, 1)


def without_default_tls(text):
    for address in ('443', '[::]:443'):
        text = text.replace('listen ' + address + ' ssl default_server;',
                            'listen ' + address + ' ssl;')
    return text


def write(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.new')
    temp.write_text(content)
    temp.chmod(mode)
    temp.replace(path)


def nginx_change(changes):
    originals = {path: path.read_bytes() if path.exists() else None for path in changes}
    try:
        for path, content in changes.items():
            write(path, content)
        subprocess.run(['nginx', '-t'], check=True)
        subprocess.run(['systemctl', 'reload', 'nginx'], check=True)
    except Exception:
        for path, data in originals.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare-acme', 'install'))
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise PermissionError('Run only on the dedicated server as root')
    current = CONFIG.read_text()
    if args.action == 'prepare-acme':
        nginx_change({CONFIG: prepare(current)})
        print('HTTP validation path enabled; TLS and call routing unchanged.')
        return
    certificate = str(LINEAGE / 'fullchain.pem')
    # x509 -checkip prints a mismatch but still exits zero in OpenSSL 3.
    # verify enforces both IP identity and the system trust chain.
    subprocess.run(['openssl', 'verify', '-purpose', 'sslserver', '-verify_ip', IP,
                    '-untrusted', certificate, certificate], check=True)
    subprocess.run(['openssl', 'x509', '-in', str(LINEAGE / 'fullchain.pem'),
                    '-noout', '-checkend', '86400'], check=True)
    nginx_change({CONFIG: without_default_tls(current), IP_CONFIG: HTTPS})
    write(CERT_ROOT / 'renewal-hooks/deploy/original-sim-ip', HOOK, 0o700)
    write(Path('/etc/systemd/system/original-sim-ip-renew.service'), SERVICE)
    write(Path('/etc/systemd/system/original-sim-ip-renew.timer'), TIMER)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', 'original-sim-ip-renew.timer'], check=True)
    print('IP HTTPS installed with renewal timer. No call routing enabled.')


if __name__ == '__main__':
    main()
