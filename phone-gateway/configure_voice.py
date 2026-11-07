#!/usr/bin/env python3
"""Configure this project's dedicated Asterisk host; never originate a call.

The native gateway uses TLS + SDES SRTP. Browser clients use nginx WSS + DTLS
SRTP. Both media legs terminate at Asterisk. Live SIM routing remains disabled
until its audio path and call-test authorization have been checked.
"""
import argparse
import grp
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import wave


HOST = 'works.caufo.me'
PUBLIC_IP = '8.138.218.226'


def pjsip(credentials, local_media_ip):
    address = ipaddress.IPv4Address(local_media_ip)
    if not address.is_private or address.is_loopback:
        raise ValueError('Media bind address must be the verified server eth0 IPv4')
    for key in ('gateway', 'remote'):
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,100}', credentials[key]):
            raise ValueError('Invalid SIP secret format')
    return f'''[global]
type=global
endpoint_identifier_order=auth_username,username,ip
default_realm=original-sim

[transport-local]
type=transport
protocol=udp
bind=127.0.0.1:5062

[transport-tls]
type=transport
protocol=tls
bind=0.0.0.0:5061
external_signaling_address={PUBLIC_IP}
external_media_address={PUBLIC_IP}
local_net=172.16.0.0/12
cert_file=/etc/asterisk/keys/original-sim-fullchain.pem
priv_key_file=/etc/asterisk/keys/original-sim-privkey.pem
method=tlsv1_2
allow_reload=yes
verify_client=no
require_client_cert=no

[transport-ws]
type=transport
protocol=ws
bind=127.0.0.1:18888

[gsmgateway]
type=auth
auth_type=userpass
username=gsmgateway
password={credentials['gateway']}

[gsmgateway]
type=aor
max_contacts=1
remove_existing=yes
qualify_frequency=30

[gsmgateway]
type=endpoint
aors=gsmgateway
auth=gsmgateway
outbound_auth=gsmgateway
identify_by=auth_username,username
transport=transport-tls
context=gsm-in
message_context=message-in
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
disallow=all
allow=g722,ulaw,alaw
media_encryption=sdes
rtp_timeout=30
allow_transfer=no

[remote]
type=auth
auth_type=userpass
username=remote
password={credentials['remote']}

[remote]
type=aor
max_contacts=1
remove_existing=yes

[remote]
type=endpoint
aors=remote
auth=remote
identify_by=auth_username,username
transport=transport-ws
context=remote-in
message_context=message-in
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
webrtc=yes
dtls_auto_generate_cert=yes
; The WSS proxy connects on loopback. Bind media to eth0 explicitly.
media_address={address}
bind_rtp_to_media_address=yes
rtp_timeout=30
disallow=all
allow=opus,ulaw,alaw
allow_transfer=no
'''


EXTENSIONS = r'''[general]
static=yes
writeprotect=yes

; Administrator-only local origination for the owned browser media probe.
[media-incoming-check]
exten => s,1,Set(TIMEOUT(absolute)=30)
 same => n,Dial(PJSIP/remote,10)
 same => n,Hangup()

; The DB gate is persistent. An unset key is also closed. No automatic calls.
[gsm-in]
exten => _!,1,GotoIf($["${DB(original-sim/live)}" != "1"]?closed)
 same => n,GotoIf($["${DB(original-sim/test-attempt)}" != "" & "${DB(original-sim/test-direction)}" != "incoming"]?closed)
 same => n,GotoIf($["${DB(original-sim/test-direction)}" = "incoming" & ${REGEX("^(86)?19057485769$" ${FILTER(0-9,${CALLERID(num)})})} != 1]?closed)
 same => n,ExecIf($["${DB(original-sim/test-attempt)}" != ""]?Set(TIMEOUT(absolute)=60))
 same => n,Gosub(single-sim,s,1)
 same => n,Dial(PJSIP/remote,45)
 same => n,Hangup()
 same => n(closed),Hangup(21)

[remote-in]
; Authenticated internal media check. It never enters a cellular route.
exten => media-check,1,Set(TIMEOUT(absolute)=20)
 same => n,Answer()
 same => n,Echo()
 same => n,Hangup()

exten => _9901.,1,Set(GSM_DEVICE=gsmgateway)
 same => n,Set(GSM_NUMBER=${EXTEN:4})
 same => n,Goto(remote-out,1)
exten => _9902.,1,Set(GSM_DEVICE=xiaomi-gateway)
 same => n,Set(GSM_NUMBER=${EXTEN:4})
 same => n,Goto(remote-out,1)
exten => _!,1,Set(GSM_DEVICE=gsmgateway)
 same => n,Set(GSM_NUMBER=${EXTEN})
 same => n,Goto(remote-out,1)
exten => remote-out,1,GotoIf($["${DB(original-sim/live)}" != "1"]?closed)
 same => n,GotoIf($["${DB(original-sim/test-direction)}" = "incoming"]?closed)
 same => n,GotoIf($[${REGEX("^([+]?[1-9][0-9]{6,14}|10010)$" ${GSM_NUMBER})} != 1]?invalid)
 same => n,GotoIf($["${DB(original-sim/test-number)}" != "" & "${DB(original-sim/test-number)}" != "${GSM_NUMBER}"]?invalid)
 same => n,ExecIf($["${DB(original-sim/test-attempt)}" != ""]?Set(TIMEOUT(absolute)=60))
 same => n,Set(GSM_SIM=${PJSIP_HEADER(read,X-GSM-SIM)})
 same => n,GotoIf($[${REGEX("^[12]?$" ${GSM_SIM})} != 1]?invalid)
 same => n,GotoIf($["${PJSIP_HEADER(read,X-GSM-SIM,2)}" != ""]?invalid)
 same => n,Gosub(single-sim,s,1)
 same => n,Dial(PJSIP/${GSM_DEVICE},60,b(gsm-header^s^1(${GSM_NUMBER}^${GSM_SIM}))U(gsm-test-tone^${DB(original-sim/test-attempt)}))
 same => n,Hangup()
 same => n(invalid),Hangup(28)
 same => n(closed),Hangup(21)

; Serialize the check-and-reserve operation for incoming/outgoing attempts.
; Asterisk releases GROUP membership when the caller channel terminates.
[single-sim]
exten => s,1,GotoIf($["${CHANNEL(channeltype)}" != "PJSIP"]?invalid)
 same => n,Set(HELD=${LOCK(original-sim)})
 same => n,GotoIf($[${GROUP_COUNT(original-sim@voice)} > 0]?busy)
 same => n,GotoIf($["${DB(original-sim/test-attempt)}" != "" & "${DB(original-sim/test-used)}" = "1"]?busy)
 same => n,ExecIf($["${DB(original-sim/test-attempt)}" != ""]?Set(DB(original-sim/test-used)=1))
 same => n,Set(GROUP(voice)=original-sim)
 same => n,Set(RELEASED=${UNLOCK(original-sim)})
 same => n,Return()
 same => n(busy),Set(RELEASED=${UNLOCK(original-sim)})
 same => n,Hangup(17)
 same => n(invalid),Hangup(21)

; Messages use a persistent synthetic channel, never a cellular call slot.
[message-in]
exten => _!,1,Set(GROUP(sim)=)
 same => n,Set(GROUP(voice)=)
 same => n,AGI(/opt/smsgate-private/asterisk_sms_ingest.py,gsmgateway)
 same => n,Hangup()

[message-in-mi]
exten => _!,1,Set(GROUP(sim)=)
 same => n,Set(GROUP(voice)=)
 same => n,AGI(/opt/smsgate-private/asterisk_sms_ingest.py,xiaomi-gateway)
 same => n,Hangup()

[rp-sms-out]
exten => s,1,Set(MESSAGE(body)=${BASE64_DECODE(${SMS_BODY_B64})})
 same => n,Set(MESSAGE_DATA(X-SMS-Id)=${SMS_ID})
 same => n,Set(MESSAGE_DATA(X-SMS-To)=${SMS_PHONE})
 same => n,Set(MESSAGE_DATA(X-SMS-Sim-Slot)=$[${SMS_SIM}-1])
 same => n,Set(MESSAGE_DATA(X-SMS-Parts)=1)
 same => n,Set(SMS_ENDPOINT=${IF($["${SMS_GATEWAY}" = "xiaomi-gateway"]?xiaomi-gateway:gsmgateway)})
 same => n,MessageSend(pjsip:${SMS_ENDPOINT},sip:asterisk@works.caufo.me)
 same => n,Set(DB(rp-sms-status/${SMS_ID})=${MESSAGE_SEND_STATUS})
 same => n,Hangup()

; PJSIP_HEADER must run on the callee channel, not the incoming channel.
[gsm-header]
exten => s,1,Set(PJSIP_HEADER(add,X-GSM-Forward)=${ARG1})
 same => n,ExecIf($["${ARG2}" = "1" | "${ARG2}" = "2"]?Set(PJSIP_HEADER(add,X-GSM-SIM)=${ARG2}))
 same => n,ExecIf($["${DB(original-sim/test-attempt)}" != ""]?Set(PJSIP_HEADER(add,X-Original-Sim-Test)=${DB(original-sim/test-attempt)}))
 same => n,Return()

; Only an explicitly armed test receives the fixed three-second sample.
; Normal calls return immediately and bridge the remote client's media.
[gsm-test-tone]
exten => s,1,GotoIf($["${ARG1}" = "" | "${ARG1}" != "${DB(original-sim/test-attempt)}"]?done)
 same => n,GotoIf($["${DB(original-sim/test-number)}" = "10010"]?done)
 same => n,Wait(2)
 same => n,Playback(original-sim-test-tone)
 same => n(done),Return()

[default]
exten => _!,1,Hangup(21)
'''

HTTP = '''[general]
enabled=yes
bindaddr=127.0.0.1
bindport=18888
enable_static=no
enable_status=no
sessionlimit=20
'''

NGINX = '''# Included only in the existing HTTPS virtual host.
location = /call/ws {
    proxy_pass http://127.0.0.1:18888/ws;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_read_timeout 90s;
    proxy_send_timeout 90s;
    proxy_buffering off;
}
'''

RENEW_HOOK = '''#!/bin/sh
set -eu
[ "${RENEWED_LINEAGE:-}" = /etc/letsencrypt/live/works.caufo.me ] || exit 0
install -o root -g asterisk -m 640 "$RENEWED_LINEAGE/fullchain.pem" /etc/asterisk/keys/original-sim-fullchain.pem
install -o root -g asterisk -m 640 "$RENEWED_LINEAGE/privkey.pem" /etc/asterisk/keys/original-sim-privkey.pem
asterisk -rx 'pjsip reload' >/dev/null
'''


def rtp_config(local_address):
    # This deployment uses the ECS public IPv4 mapped to its eth0 address.
    # SDP c= alone does not replace the ICE host candidate address.
    address = ipaddress.IPv4Address(local_address)
    if not address.is_private or address.is_loopback:
        raise ValueError('Expected the verified private IPv4 on the server eth0 interface')
    return ('[general]\nrtpstart=10000\nrtpend=20000\nicesupport=yes\nstrictrtp=yes\n'
            '[ice_host_candidates]\n%s => %s\n' % (address, PUBLIC_IP))


def write_private(path, text, group=None, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.fchmod(fd, mode)
        if group is not None:
            os.fchown(fd, 0, group)
        with os.fdopen(fd, 'wb' if isinstance(text, bytes) else 'w') as stream:
            fd = None
            stream.write(text)
    finally:
        if fd is not None:
            os.close(fd)


def apply(credentials, local_media_ip):
    if os.geteuid() != 0:
        raise PermissionError('Apply requires root on the dedicated voice server')
    functions = subprocess.check_output(['asterisk', '-rx', 'core show functions like RP_SMS_FIELD_B64'], text=True)
    if not re.search(r'^RP_SMS_FIELD_B64\s*$', functions, re.MULTILINE):
        raise RuntimeError('Install and verify the paired SMS module before applying the SMS AGI')
    channels = subprocess.check_output(['asterisk', '-rx', 'core show channels count'], text=True)
    if not channels.startswith('0 active channels\n0 active calls\n'):
        raise RuntimeError('Calls may be active; configuration was not changed')
    cert_dir = Path('/etc/letsencrypt/live') / HOST
    certificate = (cert_dir / 'fullchain.pem').read_text()
    private_key = (cert_dir / 'privkey.pem').read_text()
    rtp = rtp_config(local_media_ip)
    group = grp.getgrnam('asterisk').gr_gid
    # Asterisk invokes the incoming-call AGI through the push virtualenv. The
    # service directory is otherwise private to turnserver, so grant only
    # directory traversal and read/execute access to this one non-secret AGI.
    voice_root = Path('/opt/original-sim-voice')
    if voice_root.is_dir():
        os.chmod(voice_root, 0o751)
        incoming_agi = voice_root / 'incoming_push.py'
        if incoming_agi.exists():
            os.chown(incoming_agi, 0, group)
            os.chmod(incoming_agi, 0o750)
    # The SMS MESSAGE dialplan executes this file as the asterisk user.  Keep
    # the private root traversable by that group and install the AGI with an
    # explicit executable mode; relying on a previous copy's mode can make
    # Asterisk report the misleading "File does not exist" error when the
    # directory or script is root-only.
    private_root = Path('/opt/smsgate-private')
    private_root.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chown(private_root, 0, group)
    os.chmod(private_root, 0o750)
    agi_source = Path(__file__).resolve().with_name('asterisk_sms_ingest.py')
    if not agi_source.is_file():
        raise RuntimeError('SMS AGI source is missing: %s' % agi_source)
    write_private(private_root / 'asterisk_sms_ingest.py', agi_source.read_bytes(), group, 0o750)
    intake_token = private_root / 'sip-intake-token'
    dashboard_config = private_root / 'dashboard-state' / 'credentials.json'
    if dashboard_config.is_file():
        token = json.loads(dashboard_config.read_text()).get('sip_sms_token')
        if token is not None:
            if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
                raise ValueError('Invalid SMS intake token configuration')
            pending_token = private_root / ('.sip-intake-token.' + secrets.token_hex(8))
            try:
                write_private(pending_token, token + '\n', group, 0o640)
                os.replace(pending_token, intake_token)
            finally:
                pending_token.unlink(missing_ok=True)
    if intake_token.exists():
        os.chown(intake_token, 0, group)
        os.chmod(intake_token, 0o640)
    # Asterisk looks under its Data directory, not necessarily VarLib.
    settings = subprocess.check_output(['asterisk', '-rx', 'core show settings'], text=True)
    match = re.search(r'^\s*Data directory:\s*(/[^\r\n]+)', settings, re.MULTILINE)
    if not match or not Path(match[1].strip()).is_dir():
        raise RuntimeError('Asterisk sound directory is not confirmed')
    tone_source = Path(__file__).parent / 'voice' / 'test-tone.wav'
    with wave.open(str(tone_source), 'rb') as tone:
        if (tone.getnchannels(), tone.getsampwidth(), tone.getframerate(), tone.getnframes()) != (1, 2, 8000, 24000):
            raise ValueError('Expected the three-second 8 kHz PCM test sample')
    write_private(Path(match[1].strip()) / 'sounds' / 'original-sim-test-tone.wav',
                  tone_source.read_bytes(), group, 0o644)
    cfg = Path('/etc/asterisk')
    write_private(cfg / 'pjsip.conf', pjsip(credentials, local_media_ip), group, 0o640)
    write_private(cfg / 'extensions.conf', EXTENSIONS, group, 0o640)
    write_private(cfg / 'http.conf', HTTP, group, 0o640)
    write_private(cfg / 'rtp.conf', rtp, group, 0o640)
    write_private(cfg / 'manager.conf', '[general]\nenabled=no\n', group, 0o640)
    write_private(cfg / 'ari.conf', '[general]\nenabled=no\n', group, 0o640)
    modules = cfg / 'modules.conf'
    text = modules.read_text()
    if 'noload => chan_sip.so' not in text:
        # Place in [modules], before a later [global] section if present.
        text = text.replace('[modules]', '[modules]\nnoload => chan_sip.so', 1)
        write_private(modules, text, group, 0o640)
    for text, target in [(certificate, 'original-sim-fullchain.pem'),
                         (private_key, 'original-sim-privkey.pem')]:
        write_private(cfg / 'keys' / target, text, group, 0o640)
    write_private('/etc/letsencrypt/renewal-hooks/deploy/original-sim-voice', RENEW_HOOK, mode=0o700)
    write_private('/opt/original-sim-voice/nginx-location.conf', NGINX, mode=0o644)
    # Always close the live-SIM gate on a configuration deployment.
    subprocess.run(['asterisk', '-rx', 'database put original-sim live 0'], check=True)
    subprocess.run(['systemctl', 'restart', 'asterisk'], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--credentials', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--apply-to-dedicated-server', action='store_true')
    parser.add_argument('--local-media-ip', required=True, help='Verified eth0 IPv4 under the ECS public IPv4 mapping')
    args = parser.parse_args()
    if not args.credentials.exists():
        write_private(args.credentials, json.dumps({key: secrets.token_urlsafe(24)
                                                    for key in ('gateway', 'remote')}) + '\n')
    if args.credentials.stat().st_mode & 0o077:
        raise PermissionError('Credentials must have mode 600')
    credentials = json.loads(args.credentials.read_text())
    rendered = pjsip(credentials, args.local_media_ip)
    if args.output_dir:
        for name, text in [('pjsip.conf', rendered), ('extensions.conf', EXTENSIONS),
                           ('http.conf', HTTP), ('nginx-location.conf', NGINX)]:
            write_private(args.output_dir / name, text)
    if args.apply_to_dedicated_server:
        if not args.local_media_ip:
            parser.error('--apply-to-dedicated-server requires --local-media-ip')
        apply(credentials, args.local_media_ip)
    print('Configuration ready. Live SIM routing remains disabled.')


if __name__ == '__main__':
    main()
