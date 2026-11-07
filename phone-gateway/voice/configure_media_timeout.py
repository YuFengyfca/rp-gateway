#!/usr/bin/env python3
"""Adjust only the owned remote/gsmgateway endpoint RTP inactivity limits.

Never prints SIP credentials. Default is a read-only plan. Keep the independent
dialplan absolute call limit; this change allows media to start after slow GSM
answering instead of expiring immediately at answer.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile


def sha(data):
    return hashlib.sha256(data).hexdigest()


def patch_config(data):
    text=data.decode('utf-8')
    lines=text.splitlines(keepends=True)
    starts=[i for i,line in enumerate(lines) if re.fullmatch(r'\[[^\]]+\](?:\([^\n]*\))?\s*',line.strip())]+[len(lines)]
    found=set()
    for start,end in zip(starts,starts[1:]):
        name=lines[start].strip().split(']',1)[0][1:]
        block=lines[start+1:end]
        if name not in ('remote','gsmgateway') or not any(re.fullmatch(r'type\s*=\s*endpoint\s*',x.strip()) for x in block):continue
        if name in found:raise ValueError('Duplicate owned endpoint')
        indexes=[i for i in range(start+1,end) if re.match(r'^\s*rtp_timeout\s*=',lines[i])]
        if len(indexes)!=1:raise ValueError('Endpoint timeout is missing or duplicated')
        i=indexes[0]
        if not re.fullmatch(r'\s*rtp_timeout\s*=\s*(30|60)\s*',lines[i]):raise ValueError('Unexpected timeout; preserve configuration')
        lines[i]=re.sub(r'(=\s*)(30|60)(\s*)$',r'\g<1>60\3',lines[i])
        found.add(name)
    if found!={'remote','gsmgateway'}:raise ValueError('Both owned endpoints are required')
    return ''.join(lines).encode('utf-8')


def atomic_write(path,data,identity):
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(prefix='.original-sim-rtp-',dir=path.parent,delete=False) as out:
            temporary=out.name
            out.write(data);out.flush();os.fsync(out.fileno())
            os.fchown(out.fileno(),identity.st_uid,identity.st_gid)
            os.fchmod(out.fileno(),stat.S_IMODE(identity.st_mode))
        os.replace(temporary,path)
    finally:
        if temporary and os.path.exists(temporary):os.unlink(temporary)


def apply_config(path,backup,expected):
    if path.is_symlink() or not path.is_file() or os.listxattr(path):raise ValueError('Unsupported configuration file identity')
    original=path.read_bytes();identity=path.stat()
    if sha(original)!=expected:raise ValueError('Configuration changed since review')
    changed=patch_config(original)
    if changed==original:return {'changed':False,'sha256':expected}
    backup.mkdir(mode=0o700)
    os.chmod(backup,0o700)
    with (backup/'pjsip.conf').open('xb') as out:
        os.fchmod(out.fileno(),0o600);out.write(original);out.flush();os.fsync(out.fileno())
    metadata={'before':expected,'after':sha(changed),'uid':identity.st_uid,'gid':identity.st_gid,'mode':stat.S_IMODE(identity.st_mode)}
    fd=os.open(backup/'metadata.json',os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,'w') as out:json.dump(metadata,out);out.flush();os.fsync(out.fileno())
    # Refuse a concurrent replacement; the saved copy remains available.
    current=path.stat()
    if (current.st_ino,current.st_dev)!=(identity.st_ino,identity.st_dev) or sha(path.read_bytes())!=expected:raise ValueError('Concurrent configuration change')
    atomic_write(path,changed,identity)
    return {'changed':True,'beforeSha256':expected,'sha256':sha(changed),'backup':str(backup)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=Path('/etc/asterisk/pjsip.conf'))
    parser.add_argument('--backup',type=Path,default=Path('/opt/original-sim-voice/rtp-timeout-recovery'))
    parser.add_argument('--apply',action='store_true');parser.add_argument('--expected-sha')
    args=parser.parse_args()
    if args.apply:
        if os.geteuid()!=0 or not args.expected_sha:parser.error('Root and reviewed configuration hash required')
        print(json.dumps(apply_config(args.config,args.backup,args.expected_sha)))
    else:
        data=args.config.read_bytes();changed=patch_config(data)
        print(json.dumps({'changed':False,'wouldChange':data!=changed,'beforeSha256':sha(data),'afterSha256':sha(changed),'rtpTimeoutSeconds':60}))


if __name__=='__main__':main()
