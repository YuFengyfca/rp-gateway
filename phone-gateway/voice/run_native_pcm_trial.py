#!/usr/bin/env python3
"""Default read-only preflight; project-authorized execution is explicit.

One fixed 10010 call and five-second native sink, without test tones or saved
recording. A separate incoming mode coordinates the human caller's timing.
A passing local result never proves remote audibility or duplex.
"""
from pathlib import Path
import argparse
import datetime
import fcntl
import getpass
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import tempfile
import time
import uuid

from run_voice_pcm_registration import Phone, EXPECTED_SHA256 as MODULE_SHA
from run_voice_module_probe import PRIVATE, ORIGINAL_APP, ORIGINAL_HAL, ORIGINAL_POLICY, save

HERE = Path(__file__).resolve().parent
CANDIDATE_SHA = "a646566979678dc9141714dcf37a68cb18a9526271623d2f15d72c14388456e7"
HELPER_SHA = "89c819f59d890258b4fa565b660d7f1b44f1233198a00322b99cf15fbb2f1e1a"
PROBE_SHA = "9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42"
SERVER_SHA = "42c9b2ac5d2c09afa82c006859436017d2e06ecd1bf7c92f45181ba3a30d2f96"
PATCHED_SERVER_SHA = "2eb797bf7a76ef43f9d312fec187b0cf4e6913b2142be5199c5ec0c9802359b2"
ARM_SHA = "a54859991572a3eebbb90035d2a5d4428768f7ce0c7e8d5bb6d6665a4f86a1cd"
NODE = "/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node"
MODULE = "original_sim_voice"
FILES = "/data/user/0/com.callagent.gateway/files"
HEADER_ANCHOR = "exten => s,1,Set(PJSIP_HEADER(add,X-GSM-Forward)=${ARG1})\n"
HEADER_LINE = ' same => n,ExecIf($["${DB(original-sim/test-attempt)}" != ""]?Set(PJSIP_HEADER(add,X-Original-Sim-Test)=${DB(original-sim/test-attempt)}))\n'


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def marker(attempt):
    parsed = uuid.UUID(attempt)
    if str(parsed) != attempt or parsed.version != 4:
        raise ValueError("Fresh canonical UUID4 required")
    return parsed.hex


def remote_directory(attempt):
    return "/data/local/tmp/original-sim-native-pcm/" + marker(attempt)


def recovery_script(attempt, candidate_sha=CANDIDATE_SHA, guard_seconds=90):
    """No force-unload, kill, reboot, phone-control or mixer commands."""
    if not isinstance(candidate_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", candidate_sha):
        raise ValueError("Invalid recovery candidate identity")
    if type(guard_seconds) is not int or guard_seconds not in (90,120,360):
        raise ValueError('Unsupported recovery guard delay')
    directory = remote_directory(attempt)
    return f'''#!/system/bin/sh
set -eu
directory={directory}
case "${{1:-}}" in --wait) sleep {guard_seconds};; --recover-now) :;; *) exit 2;; esac
[ -d "$directory" ] || exit 0
[ ! -e "$directory/guardian-cancelled" ] || exit 0
mkdir "$directory/recovery.lock" 2>/dev/null || exit 75
trap 'rmdir "$directory/recovery.lock"' EXIT
echo $$ > "$directory/recovery.pid"
status() {{ printf 'phase=%s\nvoice_proven=false\n' "$1" > "$directory/recovery.properties"; }}
require_sha() {{
    if [ "$(sha256sum "$1" | cut -d ' ' -f 1)" != "$2" ]; then status identity-mismatch; exit 1; fi
}}
status waiting-for-idle
require_sha /data/local/tmp/phone-vendor-voip-probe.jar {PROBE_SHA}
require_sha "$directory/normal.apk" {ORIGINAL_APP}
count=0
while ! CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar app_process /system/bin VendorVoipProbe --call-state | grep -Eq '"current_call_state"[ ]*:[ ]*"IDLE"'; do
    count=$((count+1))
    if [ "$count" -ge 18 ]; then status deferred-busy; exit 1; fi
    sleep 5
done
require_sha /vendor/lib/hw/audio.primary.ud710.so {ORIGINAL_HAL}
require_sha /vendor/etc/primary_audio_policy_configuration.xml {ORIGINAL_POLICY}
if [ -d /sys/module/{MODULE} ]; then
    [ "$(cat /sys/module/{MODULE}/parameters/attempt_id)" = {marker(attempt)} ] || {{ status foreign-module; exit 1; }}
    [ "$(cat /sys/module/{MODULE}/refcnt)" = 0 ] || {{ status retained-module-reference; exit 1; }}
    if ! rmmod {MODULE}; then status normal-unload-failed; exit 1; fi
fi
[ ! -d /sys/module/{MODULE} ]
apk=$(pm path com.callagent.gateway)
case "$apk" in package:*) apk=${{apk#package:}};; *) status unknown-app; exit 1;; esac
sha=$(sha256sum "$apk" | cut -d ' ' -f 1)
if [ "$sha" = {candidate_sha} ]; then
    size=$(wc -c < "$directory/normal.apk" | tr -d '[:space:]')
    case "$size" in ''|*[!0-9]*) status invalid-app-size; exit 1;; esac
    if ! cat "$directory/normal.apk" | pm install -r -S "$size" > "$directory/app-restore.log" 2>&1; then status app-restore-failed; exit 1; fi
elif [ "$sha" != {ORIGINAL_APP} ]; then status foreign-app; exit 1; fi
apk=$(pm path com.callagent.gateway); apk=${{apk#package:}}
require_sha "$apk" {ORIGINAL_APP}
for name in native-pcm-route.properties native-pcm-route.claimed native-pcm-result.properties native-capture-route.properties native-capture-route.claimed; do
    path={FILES}/$name
    if [ -f "$path" ] && grep -q '^attempt={marker(attempt)}$' "$path"; then rm "$path"; fi
done
am start-foreground-service -n com.callagent.gateway/.service.GatewayService > "$directory/app-start.log" 2>&1
status ordinary-app-restored
'''


class Server:
    """Owned loopback SSH master; password stays in process memory."""
    def __init__(self, password=None):
        self.password = password
        self.folder = self.control = None
        self.owner_token = uuid.uuid4().hex

    def __enter__(self):
        with socket.socket() as check:
            check.bind(("127.0.0.1", 18463))
        self.folder = tempfile.TemporaryDirectory(prefix="native-pcm-ssh-")
        self.control = str(Path(self.folder.name) / "control")
        command = ["/usr/bin/ssh", "-M", "-S", self.control, "-fN", "-o", "StrictHostKeyChecking=yes",
                   "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=8",
                   "-L", "127.0.0.1:18463:127.0.0.1:443", "root@8.138.218.226"]
        try:
            if self.password is None:
                subprocess.run(command[:1] + ["-o", "BatchMode=yes"] + command[1:], check=True, capture_output=True, timeout=15)
            else:
                if "\n" in self.password or "\r" in self.password:
                    raise ValueError("Invalid SSH credential")
                script = '''set timeout 15
log_user 0
set password $env(NATIVE_PCM_SSH_PASSWORD)
unset env(NATIVE_PCM_SSH_PASSWORD)
unset -nocomplain env(ORIGINAL_SIM_TRIAL_PASSWORD)
spawn {*}$env(NATIVE_PCM_SSH_COMMAND)
expect {
    -re {(?i)password:} {send -- "$password\\r"}
    eof {set result [wait]; exit [lindex $result 3]}
    timeout {exit 124}
}
expect {
    eof {set result [wait]; exit [lindex $result 3]}
    timeout {exit 124}
}
'''
                # Tcl-list quoting, never shell interpolation of the password.
                tcl_list = " ".join("{" + value + "}" for value in command)
                env = {**os.environ, "NATIVE_PCM_SSH_COMMAND": tcl_list, "NATIVE_PCM_SSH_PASSWORD": self.password}
                subprocess.run(["/usr/bin/expect"], input=script, text=True, capture_output=True, env=env, timeout=20, check=True)
            self.root("true")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def root(self, command):
        result = subprocess.run(["/usr/bin/ssh", "-S", self.control, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                                 "root@8.138.218.226", command], capture_output=True, text=True, timeout=25)
        if result.returncode:
            raise RuntimeError("Owned server command failed (no retry)")
        return result.stdout.strip()

    def inspect(self, expected_sha=SERVER_SHA):
        result = self.root("asterisk -rx 'core show channels count'; asterisk -rx 'database get original-sim live'; "
                           "asterisk -rx 'database get original-sim test-attempt'; "
                           "asterisk -rx 'pjsip show contacts' | awk '/gsmgateway\\// && /Avail/ {print \"gateway_contact_available=1\"}'; "
                           "sha256sum /etc/asterisk/extensions.conf /opt/original-sim-voice/arm_call_test.py")
        checks={
            'zero-active-calls':result.startswith("0 active channels\n0 active calls\n"),
            'routing-closed':"Value: 0\n" in result,
            'no-test-window':"Database entry not found." in result,
            'gateway-reachable':"gateway_contact_available=1" in result,
            'dialplan-identity':expected_sha + "  /etc/asterisk/extensions.conf" in result,
            'arm-tool-identity':ARM_SHA + "  /opt/original-sim-voice/arm_call_test.py" in result,
        }
        if not all(checks.values()):
            raise RuntimeError("Server check failed: "+','.join(name for name,ok in checks.items() if not ok))
        return {"idle": True, "routingClosed": True, "gatewayReachable": True, "configSha256": expected_sha}

    def patch_header(self, attempt):
        token = marker(attempt)
        # The only content mutation is this header in the existing callee hook.
        script = f'''from pathlib import Path
import hashlib,json,os,stat
path=Path('/etc/asterisk/extensions.conf')
assert path.is_file() and not path.is_symlink(), 'Unexpected configuration file kind'
original=path.read_bytes()
assert hashlib.sha256(original).hexdigest()=={SERVER_SHA!r}
assert not os.listxattr(path), 'Unexpected extended file metadata; preserve and review before patching'
assert not Path('/opt/original-sim-voice/test-authorizations/{attempt}').exists(), 'Server authorization already consumed'
assert original.count({HEADER_ANCHOR.encode()!r})==1
changed=original.replace({HEADER_ANCHOR.encode()!r},{(HEADER_ANCHOR+HEADER_LINE).encode()!r})
assert hashlib.sha256(changed).hexdigest()=={PATCHED_SERVER_SHA!r}
directory=Path('/opt/original-sim-voice/native-pcm-{token}')
directory.mkdir(mode=0o700)
(directory/'owner').write_text({self.owner_token!r})
(directory/'patch-process.json').write_text(json.dumps(dict(pid=os.getpid(),start=Path('/proc/self/stat').read_text().rpartition(')')[2].split()[19],boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip())))
identity=path.stat()
(directory/'extensions.conf').write_bytes(original)
(directory/'extensions.conf').chmod(0o600)
(directory/'metadata.json').write_text(json.dumps(dict(uid=identity.st_uid,gid=identity.st_gid,mode=stat.S_IMODE(identity.st_mode))))
temporary=path.with_name('.native-pcm-{token}')
fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
with os.fdopen(fd,'wb') as stream:
 stream.write(changed);stream.flush();os.fchown(stream.fileno(),identity.st_uid,identity.st_gid);os.fchmod(stream.fileno(),stat.S_IMODE(identity.st_mode));os.fsync(stream.fileno())
os.replace(temporary,path)
print('header_file_patched=1')
'''
        self.root("python3 - <<'NATIVE_PCM_PY'\n" + script + "\nNATIVE_PCM_PY")
        self.root("asterisk -rx 'dialplan reload'")
        if "X-Original-Sim-Test" not in self.root("asterisk -rx 'dialplan show gsm-header'"):
            raise RuntimeError("Test header is not loaded")

    def restore_header(self, attempt):
        token = marker(attempt)
        channels = self.root("asterisk -rx 'core show channels count'")
        if not channels.startswith("0 active channels\n0 active calls\n"):
            raise RuntimeError("Server restoration deferred while channels are active")
        script = f'''from pathlib import Path
import hashlib,json,os,stat
path=Path('/etc/asterisk/extensions.conf');current=hashlib.sha256(path.read_bytes()).hexdigest()
assert path.is_file() and not path.is_symlink() and not os.listxattr(path), 'Foreign file metadata; do not overwrite'
directory=Path('/opt/original-sim-voice/native-pcm-{token}')
assert current in ({SERVER_SHA!r},{PATCHED_SERVER_SHA!r}), 'Foreign server configuration; do not overwrite'
if directory.exists():assert (directory/'owner').read_text()=={self.owner_token!r}, 'Foreign restore owner'
if (directory/'patch-process.json').exists():
 process=json.loads((directory/'patch-process.json').read_text());live=Path('/proc')/str(process['pid'])/'stat'
 assert not (live.exists() and Path('/proc/sys/kernel/random/boot_id').read_text().strip()==process['boot'] and live.read_text().rpartition(')')[2].split()[19]==process['start']), 'Patch process still live; do not race restoration'
temporary=path.with_name('.native-pcm-{token}')
if current=={PATCHED_SERVER_SHA!r}:
 original=(directory/'extensions.conf').read_bytes();assert hashlib.sha256(original).hexdigest()=={SERVER_SHA!r}
 metadata=json.loads((directory/'metadata.json').read_text())
 identity=path.stat()
 assert (identity.st_uid,identity.st_gid,stat.S_IMODE(identity.st_mode))==(metadata['uid'],metadata['gid'],metadata['mode']), 'Foreign permission change; do not overwrite'
 if temporary.exists():temporary.unlink()
 fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
 with os.fdopen(fd,'wb') as stream:
  stream.write(original);stream.flush();os.fchown(stream.fileno(),metadata['uid'],metadata['gid']);os.fchmod(stream.fileno(),metadata['mode']);os.fsync(stream.fileno())
 os.replace(temporary,path)
assert hashlib.sha256(path.read_bytes()).hexdigest()=={SERVER_SHA!r}
if directory.exists():
 for name in ('extensions.conf','metadata.json','owner','patch-process.json'):
  item=directory/name
  if item.exists():item.unlink()
 directory.rmdir()
if temporary.exists():temporary.unlink()
print('server_header_restored=1')
'''
        self.root("python3 - <<'NATIVE_PCM_PY'\n" + script + "\nNATIVE_PCM_PY")
        self.root("asterisk -rx 'dialplan reload'")

    def wait_gateway(self):
        deadline = time.monotonic() + 25
        while True:
            # Replacing the App briefly invalidates its old SIP contact. Only
            # this read-only OPTIONS query may repeat; mutations never retry.
            try:
                status = json.loads(self.root("python3 /opt/original-sim-voice/read_gateway_status.py"))
            except (RuntimeError, json.JSONDecodeError):
                status = {}
            if status.get("state") == "IDLE" and status.get("defaultDialer") == "true" and \
               status.get("captureGranted") == "true" and 0 <= status.get("preflightAgeMs", -1) <= 60000:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("Candidate gateway did not become freshly reachable")
            time.sleep(1)

    def verify_browser_contact(self, contact):
        if not re.fullmatch(r"mc[a-f0-9]{8}", contact):
            raise ValueError("Invalid owned browser contact")
        contacts = self.root("asterisk -rx 'pjsip show contacts'")
        remote = [line.strip() for line in contacts.splitlines()
                  if re.match(r"\s*Contact:\s+remote/sip:", line)]
        if len(remote) != 1 or not re.match(r"Contact:\s+remote/sip:" + re.escape(contact) + "@", remote[0]):
            raise RuntimeError("Server contact does not identify this owned incoming browser")
        return {"ownedBrowserContact": contact, "serverContactMatched": True}

    def arm(self, attempt):
        marker(attempt)
        self.root("python3 /opt/original-sim-voice/arm_call_test.py arm " + attempt + " --direction outgoing --service-check")

    def arm_incoming(self, attempt):
        marker(attempt)
        # Keep the module's existing absolute 60-second lifetime. The normal
        # incoming gate has a 180-second fallback; add an independent 30-second
        # closure and shorten its published deadline before announcing ready.
        script = f'''import contextlib,importlib.util,io,subprocess,time
spec=importlib.util.spec_from_file_location('arm','/opt/original-sim-voice/arm_call_test.py')
arm=importlib.util.module_from_spec(spec);spec.loader.exec_module(arm)
with contextlib.redirect_stdout(io.StringIO()):arm.arm({attempt!r},direction='incoming')
try:
    unit='native-pcm-incoming-{attempt}'
    subprocess.run(['systemd-run','--quiet','--on-active=30s','--unit='+unit,'/usr/bin/python3','/opt/original-sim-voice/arm_call_test.py','close',{attempt!r}],check=True,timeout=5)
    assert subprocess.check_output(['systemctl','is-active',unit+'.timer'],text=True,timeout=5).strip()=='active'
    arm.cli('database put original-sim test-until-ms '+str(int(time.time()*1000)+29000))
except BaseException:
    arm.close({attempt!r});raise
'''
        self.root("python3 - <<'NATIVE_PCM_PY'\n" + script + "\nNATIVE_PCM_PY")

    def close_window(self, attempt):
        marker(attempt)
        self.root("python3 /opt/original-sim-voice/arm_call_test.py close " + attempt)

    def __exit__(self, *_):
        if self.control:
            subprocess.run(["/usr/bin/ssh", "-S", self.control, "-O", "exit", "root@8.138.218.226"],
                           capture_output=True, timeout=10)
        if self.folder:
            self.folder.cleanup()


class Device:
    def __init__(self, serial):
        self.phone = Phone(serial)
        self.attempt = None
        self.registered = False
        self.directory = None
        self.owner_token = uuid.uuid4().hex
        self.module_load_requested = False
        self.module_registered = False
        self.app_pid = None

    def owns_stage(self):
        return bool(self.directory) and self.phone.root("if [ -f " + self.directory + "/owner ]; then cat " + self.directory + "/owner; fi") == self.owner_token

    def snapshot(self):
        return self.phone.snapshot()

    def installed_sha(self):
        path = self.phone.root("pm path com.callagent.gateway")
        if not path.startswith("package:") or "\n" in path:
            raise RuntimeError("Unique App path not confirmed")
        return self.phone.root("sha256sum " + shlex.quote(path[8:])).split()[0]

    def upload(self, path, data, executable=False):
        command = "set -eu; set -C; umask 077; cat > " + shlex.quote(path) + "; chmod " + ("700" if executable else "600") + " " + shlex.quote(path)
        subprocess.run(self.phone.adb + ["shell", "-T", "su", "--mount-master", "-c", shlex.quote(command)],
                       input=data, capture_output=True, timeout=30, check=True)
        if self.phone.root("sha256sum " + shlex.quote(path)).split()[0] != hashlib.sha256(data).hexdigest():
            raise RuntimeError("Staged artifact digest differs")

    def publish_marker(self, path, data):
        """Publish complete small metadata in an owned root-private directory.

        Consumers must never observe the empty destination created by a
        streaming upload. Hard-link the verified sibling only after its write
        finishes; preserve the existing no-overwrite behavior.
        """
        if not isinstance(data, bytes) or not 1 <= len(data) <= 256 or not path.startswith("/"):
            raise ValueError("Invalid marker")
        parent = str(Path(path).parent)
        pending = path + ".pending-" + uuid.uuid4().hex
        q = shlex.quote
        self.phone.root("test \"$(stat -c '%u:%a' " + q(parent) + ")\" = 0:700")
        self.upload(pending, data)
        try:
            self.phone.root(
                "set -eu; test ! -e " + q(path) + "; test ! -L " + q(path) +
                "; test \"$(stat -c '%u:%a' " + q(pending) + ")\" = 0:600; " +
                "ln -n " + q(pending) + " " + q(path) +
                "; test -f " + q(path) + "; test ! -L " + q(path) +
                "; test \"$(stat -c '%d:%i' " + q(path) + ")\" = " +
                "\"$(stat -c '%d:%i' " + q(pending) + ")\"; rm " + q(pending))
        except Exception:
            # This random sibling was created by this invocation. Leave any
            # unexpected replacement untouched for ownership inspection.
            digest = hashlib.sha256(data).hexdigest()
            try:
                self.phone.root("if [ -f " + q(pending) + " ] && [ ! -L " + q(pending) +
                                " ] && [ \"$(sha256sum " + q(pending) +
                                " | cut -d' ' -f1)\" = " + q(digest) + " ];then rm " + q(pending) + ";fi")
            except Exception:
                pass
            raise

    def assert_available(self):
        self.phone.idle()
        raw = self.phone.root("dumpsys telephony.registry")
        states = [line for line in raw.splitlines() if "mServiceState=" in line]
        sim = self.phone.root("getprop gsm.sim.state").split(",")
        volte = self.phone.root("getprop gsm.sys.volte.state").split(",")
        if len(states) != 2 or "mVoiceRegState=0(IN_SERVICE)" not in states[0] or len(sim) != 2 or \
           sim[0] not in ("READY", "LOADED", "ICCID_LOADED", "IMSI") or sim[1] != "ABSENT" or not volte or volte[0] != "1":
            raise RuntimeError("Fixed original SIM voice registration unavailable; no refresh/retry")

    def stage(self, attempt):
        self.attempt, self.directory = attempt, remote_directory(attempt)
        self.assert_available()
        if self.phone.root(f"stat -c %u {FILES}") != "10145":
            raise RuntimeError("Fixed gateway UID changed")
        present = self.phone.root(f"for name in native-pcm-route.properties native-pcm-route.claimed native-pcm-result.properties; do if [ -e {FILES}/$name ] || [ -L {FILES}/$name ]; then echo present; fi; done")
        if present:
            raise RuntimeError("Another native diagnostic configuration exists")
        self.phone.root(f'''set -eu
parent=/data/local/tmp/original-sim-native-pcm
if [ ! -e "$parent" ]; then mkdir -m 700 "$parent"; fi
[ -d "$parent" ] && [ ! -L "$parent" ] && [ "$(stat -c '%u:%a' "$parent")" = 0:700 ]
mkdir -m 700 {self.directory}
printf '%s\\n' {self.owner_token} > {self.directory}/owner
''')
        for name, source, executable in [("normal.apk", PRIVATE / "gateway-normal.apk", False),
            ("voice.ko", HERE / "original_sim_voice.ko", False), ("voice_pcm_play", HERE / "voice_pcm_play", True)]:
            self.upload(self.directory + "/" + name, source.read_bytes(), executable)
        script = recovery_script(attempt).encode()
        self.upload(self.directory + "/recovery.sh", script, True)
        output = self.phone.root(f"nohup /system/bin/sh {self.directory}/recovery.sh --wait </dev/null >{self.directory}/guardian.log 2>&1 & echo $!")
        if not output.isdecimal():
            raise RuntimeError("Device recovery guardian identity unavailable")
        identity = self.phone.root(f"cat /proc/{output}/cmdline")
        if self.directory + "/recovery.sh" not in identity:
            raise RuntimeError("Recovery guardian not confirmed live")

    def install_candidate(self):
        self.phone.idle()
        self.phone.run(["install", "-r", str(HERE / "native_pcm_gateway.apk")], 60)
        if self.installed_sha() != CANDIDATE_SHA:
            raise RuntimeError("Installed candidate identity differs")
        self.phone.root("am start-foreground-service -n com.callagent.gateway/.service.GatewayService")
        self.app_pid = self.phone.root("pidof com.callagent.gateway")
        if not self.app_pid.isdecimal():
            raise RuntimeError("Unique candidate App process not confirmed")

    def register(self, attempt):
        self.assert_available()
        token = marker(attempt)
        self.module_load_requested = True
        self.phone.root(f'''set -eu
[ ! -d /sys/module/{MODULE} ]
[ ! -e {self.directory}/recovery.properties ]
[ "$(sha256sum {self.directory}/voice.ko | cut -d ' ' -f 1)" = {MODULE_SHA} ]
insmod {self.directory}/voice.ko register_pcm=1 hal_verified=1 duration_s=60 attempt_id={token}
[ "$(cat /sys/module/{MODULE}/parameters/attempt_id)" = {token} ]
[ "$(cat /sys/module/{MODULE}/initstate)" = live ]
''', 20)
        self.module_registered = True
        cards = self.phone.root('for id in /proc/asound/card[0-9]*/id; do if [ "$(cat "$id")" = RemoteSIMVoice ]; then value=${id#/proc/asound/card}; echo "${value%/id}"; fi; done').splitlines()
        if len(cards) != 1 or not cards[0].isdecimal() or not 1 <= int(cards[0]) <= 31:
            raise RuntimeError("One dedicated playback card not confirmed")
        card = int(cards[0])
        device = self.phone.root(f"cat /sys/class/sound/pcmC{card}D0p/dev")
        if not re.fullmatch(r"116:[0-9]+", device):
            raise RuntimeError("Dedicated playback minor invalid")
        self.phone.root(f"test -c /dev/snd/pcmC{card}D0p && test ! -e /sys/class/sound/pcmC{card}D0c")
        return card

    def provision(self, attempt, card, incoming=False, candidate_sha=CANDIDATE_SHA):
        if self.installed_sha() != candidate_sha:
            raise RuntimeError("Candidate changed before configuration")
        self.assert_available()
        data = f"card={card}\nattempt={marker(attempt)}\nhelper_sha256={HELPER_SHA}\nframes=80000\n".encode()
        if incoming:
            data += b"incoming_caller=19057485769\n"
        self.upload(FILES + "/native-pcm-route.properties", data)
        self.phone.root(f"chown 10145:10145 {FILES}/native-pcm-route.properties; restorecon -F {FILES}/native-pcm-route.properties")
        if self.phone.root(f"stat -c '%u:%a' {FILES}/native-pcm-route.properties") != "10145:600":
            raise RuntimeError("Private native route ownership not confirmed")

    def collect(self):
        if not self.directory:
            return {}
        result = self.phone.root(f"if [ -f {FILES}/native-pcm-result.properties ]; then cat {FILES}/native-pcm-result.properties; fi")
        logs = self.phone.root("dmesg | grep -F 'original_sim_voice:' | tail -100")
        evidence = {"nativeResult": result, "kernelLines": [line for line in logs.splitlines() if "run_id=" + marker(self.attempt) in line]}
        if self.app_pid and self.phone.root("pidof com.callagent.gateway") == self.app_pid:
            # RMS/progress metadata only, before ordinary-App replacement.
            # A positive level is not independent downlink or remote audibility.
            app = self.phone.root(f"logcat -d --pid={self.app_pid} -t 400 -s RtpSession:I")
            evidence["candidateSignalLevels"] = [dict(peakCaptureRms=int(match.group(1)), peakPlaybackRms=int(match.group(2)))
                for line in app.splitlines() if "Final audio progress:" in line
                for match in [re.search(r"peakRawCapRMS=(\d+) peakPlayRMS=(\d+)", line)] if match][-4:]
        return evidence

    def recover(self, candidate_sha=CANDIDATE_SHA):
        if not self.owns_stage():
            self.snapshot()
            return
        script = self.directory + "/recovery.sh"
        exists = self.phone.root("if [ -f " + script + " ]; then echo present; fi")
        if exists:
            if self.phone.root("sha256sum " + script).split()[0] != hashlib.sha256(recovery_script(self.attempt, candidate_sha,getattr(self,'recovery_wait_seconds',90)).encode()).hexdigest():
                raise RuntimeError("Recovery script changed; do not execute unknown recovery")
            try:
                self.phone.root("/system/bin/sh " + script + " --recover-now", 110)
            except subprocess.CalledProcessError as error:
                if error.returncode != 75:
                    raise
                # Only wait on the confirmed live recovery PID, not a lock.
                pid = self.phone.root("cat " + self.directory + "/recovery.pid")
                if not pid.isdecimal() or script not in self.phone.root(f"cat /proc/{pid}/cmdline"):
                    raise RuntimeError("Recovery lock has no confirmed live owner")
                deadline = time.monotonic() + 100
                while True:
                    state = self.phone.root("cat " + self.directory + "/recovery.properties")
                    if "phase=ordinary-app-restored" in state:
                        break
                    if time.monotonic() >= deadline or "waiting-for-idle" not in state:
                        raise RuntimeError("Device guardian did not confirm restoration")
                    if script not in self.phone.root(f"cat /proc/{pid}/cmdline"):
                        raise RuntimeError("Recovery process no longer owns the observed PID")
                    time.sleep(1)
        self.snapshot()  # also handles a staging failure before guard creation
        if self.module_load_requested:
            lines = self.collect()["kernelLines"]
            refused = any("initialization_refused=" in line for line in lines)
            unloaded = any("unloaded local_cleanup_error=0" in line for line in lines)
            if (self.module_registered and not unloaded) or (not refused and not unloaded):
                raise RuntimeError("Matching terminal kernel cleanup evidence missing")
            if any(re.search(r"local_cleanup_error=-?[1-9]", line) for line in lines):
                raise RuntimeError("Kernel reports incomplete resource cleanup")

    def cleanup(self):
        self.snapshot()
        if not self.owns_stage():
            return
        if self.phone.root("if [ -d " + self.directory + "/recovery.lock ]; then echo busy; fi"):
            raise RuntimeError("Recovery still owns its lock; preserve evidence")
        self.phone.root("touch " + self.directory + "/guardian-cancelled")
        names = ("normal.apk", "voice.ko", "voice_pcm_play", "recovery.sh", "guardian.log", "recovery.pid",
                 "recovery.properties", "app-restore.log", "app-start.log", "guardian-cancelled", "owner")
        self.phone.root("rm -f " + " ".join(self.directory + "/" + name for name in names) + "\nrmdir " + self.directory)


def coordinate(device, server, attempt, media, record, incoming=False):
    """One attempt, with independent cleanup of every possibly touched owner.

    Transport timeouts do not justify re-running a mutation. Cleanup reads
    identities and handles the uncertain outcome instead of retrying a call.
    """
    marker(attempt)
    before = device.snapshot()
    server.inspect()
    device.assert_available()
    header_started = device_started = arm_started = media_started = False
    failure = None
    cleanup_errors = []
    evidence = {}
    try:
        record("trial-start", before=before, callsPlaced=0, remoteVoiceVerified=False,
               direction="incoming" if incoming else "outgoing",
               serverRestoreOwner=getattr(server, "owner_token", None), deviceRestoreOwner=getattr(device, "owner_token", None))
        if not incoming:
            header_started = True
            server.patch_header(attempt)
            record("test-header-loaded", serverSha256=PATCHED_SERVER_SHA)
        device_started = True
        device.stage(attempt)
        record("device-guardian-confirmed-live", callsPlaced=0)
        device.install_candidate()
        server.wait_gateway()
        record("candidate-freshly-reachable", candidateSha256=CANDIDATE_SHA)
        if incoming:
            media_started = True
            media.prepare(attempt)
            contact = server.verify_browser_contact(media.contact)
            record("incoming-client-prepared-before-window", callsPlaced=0, **contact)
        # Persist before the one kernel mutation; never consume it twice.
        record("native-module-load-attempt", authorizationConsumed=True, moduleSha256=MODULE_SHA)
        card = device.register(attempt)
        if type(card) is not int or not 1 <= card <= 31:
            raise RuntimeError("Invalid dedicated sound card")
        record("dedicated-card-registered", card=card)
        if incoming:
            device.provision(attempt, card, incoming=True)
        else:
            device.provision(attempt, card)
        arm_started = True
        if incoming:
            server.arm_incoming(attempt)
            record("single-incoming-window-armed", caller="19057485769", windowSeconds=30, autoRedial=False)
        else:
            server.arm(attempt)
            record("single-10010-window-armed", target="10010", autoRedial=False)
        evidence = media(attempt)
        native = evidence.get("nativePcm", {})
        hangup = evidence.get("hangupVerification", {})
        if evidence.get("nativePcmDiagnostic") is not True or evidence.get("remoteVoiceVerified") is not False or \
           evidence.get("cellularActiveVerified") is not True or type(evidence.get("realSimCalls")) is not int or evidence.get("realSimCalls") != 1 or type(evidence.get("dialActions")) is not int or evidence.get("dialActions") != (0 if incoming else 1) or \
           native.get("attempt") != attempt or native.get("localExecutionPassed") is not True or native.get("rtpInputVerified") is not True or \
           native.get("voiceProven") is not False or hangup.get("cellularIdleVerified") is not True or hangup.get("sipTerminationConfirmed") is not True:
            raise RuntimeError("Native media result is missing its bounded local-execution proof")
        if incoming and (evidence.get("direction") != "incoming" or type(evidence.get("receivedCalls")) is not int or
                         evidence.get("receivedCalls") != 1 or evidence.get("clientGeneratedTone") is not True):
            raise RuntimeError("Native incoming result lacks its single-call direction/tone evidence")
        record("local-native-execution-observed", evidence=evidence)
    except BaseException as error:
        failure = error
    finally:
        def cleanup(name, action):
            try:
                value = action()
                try: record(name, result=value)
                except BaseException as error: cleanup_errors.append((name + "-record", type(error).__name__))
            except BaseException as error:
                cleanup_errors.append((name, type(error).__name__))
        if arm_started:
            cleanup("server-test-window-closed", lambda: server.close_window(attempt))
        if media_started:
            cleanup("incoming-client-closed", media.close)
        if device_started:
            cleanup("native-device-evidence", device.collect)
            cleanup("ordinary-device-restored", device.recover)
            cleanup("device-recovery-evidence", device.collect)
            # Do not delete the only recovery copies if restoration failed.
            if not any(name == "ordinary-device-restored" for name, _ in cleanup_errors):
                cleanup("device-staging-cleaned", device.cleanup)
        if header_started:
            cleanup("server-header-restored", lambda: server.restore_header(attempt))
        def final_state():
            after = device.snapshot()
            if after.get("bootId") != before.get("bootId") or after.get("originalCards") != before.get("originalCards"):
                raise RuntimeError("Boot/card identity changed during trial")
            server.inspect()
            if incoming and media_started:
                media.release_lock_after_idle()
            return after
        cleanup("final-state-confirmed", final_state)
    if failure or cleanup_errors:
        record("trial-failed", failure=type(failure).__name__ if failure else None, cleanupErrors=cleanup_errors,
               remoteVoiceVerified=False)
        raise RuntimeError("Native trial or restoration failed; no automatic retry") from failure
    record("trial-finished", localExecutionVerified=True, fullDuplexVerified=False, remoteVoiceVerified=False)
    return evidence


class IncomingMediaSession:
    """Register the owned browser before loading hardware or spending the gate."""
    def __init__(self):
        self.process = self.output = None
        self.attempt = None
        self.contact = None
        self.offset = 0
        self.path = PRIVATE / "native-pcm-media.jsonl"

    def rows(self):
        with self.path.open(encoding="utf-8") as source:
            source.seek(self.offset)
            text = source.read(262145)
        if len(text) > 262144:
            raise RuntimeError("Incoming diagnostic log exceeded its bound")
        result = []
        for line in text.splitlines():
            try: row = json.loads(line)
            except ValueError: continue
            if isinstance(row, dict): result.append(row)
        return result

    def prepare(self, attempt):
        marker(attempt)
        if self.process is not None:
            raise RuntimeError("Do not start the incoming client twice")
        self.attempt = attempt
        self.contact = "mc" + marker(attempt)[:8]
        self.output = self.path.open("a", encoding="utf-8")
        self.path.chmod(0o600)
        self.output.write(json.dumps(dict(phase="attempt-start", attempt=attempt, direction="incoming")) + "\n")
        self.output.flush()
        self.offset = self.output.tell()
        self.process = subprocess.Popen([NODE, str(HERE / "check_voice_media.mjs"), getattr(self,'mode',"--authorized-native-pcm-incoming"), attempt],
            env={**os.environ, **getattr(self,'environment',{}), "VOICE_URL":"https://works.caufo.me:18463/call/", "VOICE_PROBE_CONTACT":self.contact},
            stdin=subprocess.DEVNULL, stdout=self.output, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        while self.process.poll() is None:
            if any(row.get("phase") == "incoming-client-registered" for row in self.rows()):
                self.registered = True
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("Incoming browser registration timed out before hardware/gate")
            time.sleep(0.1)
        raise RuntimeError("Incoming browser stopped before registration")

    def __call__(self, attempt):
        if attempt != self.attempt or self.process is None:
            raise RuntimeError("Incoming client does not own this attempt")
        deadline = time.monotonic() + 65
        announced = False
        while self.process.poll() is None:
            if not announced:
                for row in self.rows():
                    if row.get("phase") == "server-window-confirmed":
                        until = row.get("safeDeadlineMs")
                        remaining = until - int(time.time()*1000) if type(until) is int else -1
                        if not 20000 <= remaining <= 30000:
                            raise RuntimeError("Incoming ready notice is stale or leaves too little human response time")
                        print(json.dumps(dict(phase="incoming-ready", attempt=attempt,
                            synchronizedAtMs=row["synchronizedAtMs"], safeDeadlineMs=row["safeDeadlineMs"])), flush=True)
                        announced = True
                        break
            if time.monotonic() >= deadline:
                raise RuntimeError("Owned incoming client exceeded its deadline; do not restart")
            time.sleep(0.1)
        if self.process.returncode:
            raise subprocess.CalledProcessError(self.process.returncode, [NODE, "owned-incoming-client"])
        result = [row for row in self.rows() if row.get("phase") == "native-pcm-local-execution-result"]
        if len(result) != 1:
            raise RuntimeError("Exactly one incoming native result required")
        return result[0]

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()  # graceful owned browser/SIP cleanup
            self.process.wait(timeout=12)
        if self.output is not None:
            self.output.close()
            self.output = None

    def release_lock_after_idle(self):
        """Caller has independently verified restored/idle phone and server.

        The browser may have exited while the test call was still ringing, so
        its conservative lock can survive until the device recovery finishes.
        """
        if self.process is None:
            return
        if self.process.poll() is None:
            raise RuntimeError("Incoming browser is still running; retain its lock")
        path = PRIVATE / "voice-call.lock"
        if not path.exists():
            return
        if path.is_symlink() or path.read_text() != self.attempt:
            raise RuntimeError("Foreign browser lock; do not remove it")
        path.unlink()


def run_media(attempt, incoming=False):
    marker(attempt)
    path = PRIVATE / "native-pcm-media.jsonl"
    with path.open("a", encoding="utf-8") as output:
        path.chmod(0o600)
        output.write(json.dumps({"phase": "attempt-start", "attempt": attempt, "direction":"incoming" if incoming else "outgoing"}) + "\n")
        output.flush()
        offset = output.tell()
        mode = "--authorized-native-pcm-incoming" if incoming else "--authorized-native-pcm-service"
        subprocess.run([NODE, str(HERE / "check_voice_media.mjs"), mode, attempt],
            env={**os.environ, "VOICE_URL": "https://works.caufo.me:18463/call/"},
            stdout=output, stderr=subprocess.STDOUT, timeout=80, check=True)
    with path.open(encoding="utf-8") as source:
        source.seek(offset)
        rows = [json.loads(line) for line in source if line.startswith('{"phase":"native-pcm-local-execution-result"')]
    if len(rows) != 1:
        raise RuntimeError("Exactly one native media result required")
    return rows[0]


def artifact_preflight():
    paths = {HERE / "original_sim_voice.ko": MODULE_SHA, HERE / "voice_pcm_play": HELPER_SHA,
             HERE / "native_pcm_gateway.apk": CANDIDATE_SHA, PRIVATE / "gateway-normal.apk": ORIGINAL_APP}
    for path, sha in paths.items():
        if digest(path) != sha:
            raise RuntimeError("Reviewed artifact changed: " + path.name)
    return {path.name: sha for path, sha in paths.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default="S8090S00402142011746", choices=["S8090S00402142011746"])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--server-preflight", action="store_true", help="Only SSH/tunnel/registration checks, zero calls")
    mode.add_argument("--execute-native-output", action="store_true", help="Requires fresh human native-audio authorization")
    mode.add_argument("--execute-native-incoming", action="store_true", help="Requires a new single incoming-call and tone authorization")
    parser.add_argument("--attempt", help="Fresh UUID4; never reused or retried")
    args = parser.parse_args()
    executing = args.execute_native_output or args.execute_native_incoming
    if executing:
        approval = "ORIGINAL_SIM_NATIVE_PCM_INCOMING_AUTHORIZED" if args.execute_native_incoming else "ORIGINAL_SIM_NATIVE_PCM_AUTHORIZED"
        if os.environ.get(approval) != "yes" or not args.attempt:
            parser.error("Execution requires fresh human approval, its operator flag, and a new --attempt")
        marker(args.attempt)
    with (PRIVATE / "native-voip-trial.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        phone = Phone(args.serial)
        result = {"time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                  "artifacts": artifact_preflight(), "phone": phone.snapshot(), "executed": False, "callsPlaced": 0}
        history_path = PRIVATE / "native-pcm-trial-result.json"
        history = json.loads(history_path.read_text()) if history_path.exists() else []
        def record(phase, **fields):
            row = {"attempt": args.attempt, "phase": phase,
                   "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), **fields}
            history.append(row)
            save(history_path, history)
            print(json.dumps(row), flush=True)
        if executing:
            if not isinstance(history, list) or any(row.get("attempt") == args.attempt for row in history):
                raise RuntimeError("Attempt already reserved; do not repeat it")
            if (PRIVATE / "voice-call.lock").exists():
                raise RuntimeError("Another browser call lock exists; inspect its owner before proceeding")
            record("authorization-reserved", artifacts=result["artifacts"], callsPlaced=0,
                   direction="incoming" if args.execute_native_incoming else "outgoing")
        try:
            if args.server_preflight or executing:
                password = os.environ.get("ORIGINAL_SIM_TRIAL_PASSWORD") or getpass.getpass("SSH password (not stored): ")
                with Server(password) as server:
                    result["server"] = server.inspect()
                    if not args.execute_native_incoming:
                        subprocess.run([NODE, str(HERE / "check_voice_media.mjs"), "--registration-check"],
                            env={**os.environ, "VOICE_URL": "https://works.caufo.me:18463/call/"}, check=True, timeout=55,
                            stdout=subprocess.DEVNULL)
                        result["browserRegistered"] = True
                    if executing:
                        # Unknown outcomes remain unknown; never report zero
                        # physical calls after a partially executed attempt.
                        result["executed"] = True
                        result["callsPlaced"] = None
                        if args.execute_native_incoming:
                            client = IncomingMediaSession()
                            try:
                                result["nativeEvidence"] = coordinate(Device(args.serial), server, args.attempt,
                                    client, record, incoming=True)
                            finally:
                                result["browserRegistered"] = client.registered
                        else:
                            result["nativeEvidence"] = coordinate(Device(args.serial), server, args.attempt, run_media, record)
                        result["callsPlaced"] = result["nativeEvidence"]["realSimCalls"]
            result["after"] = phone.snapshot()
            if result["after"]["bootId"] != result["phone"]["bootId"]:
                raise RuntimeError("Phone rebooted during read-only preflight")
        except BaseException as error:
            result["failed"] = type(error).__name__
            raise
        finally:
            save(PRIVATE / "native-pcm-trial-preflight.json", result)
        print(json.dumps(result))


if __name__ == "__main__":
    main()
