#!/usr/bin/env python3
"""Arm only a freshly authorized call test; never originates a call.

The browser runner separately consumes the human's one-call authorization.
The matching systemd guard closes routing even if that runner disappears.
"""
import argparse
import fcntl
import os
from pathlib import Path
import subprocess
import time
import uuid

AST = '/usr/sbin/asterisk'
NUMBER = '+8619057485769'
SERVICE_NUMBER = '10010'


def cli(command):
    return subprocess.check_output([AST, '-rx', command], text=True, timeout=5)


def value(key):
    response = cli('database get original-sim ' + key)
    return response.split('Value: ', 1)[1].strip() if 'Value: ' in response else ''


def close(attempt):
    if value('test-attempt') != attempt:
        return
    cli('database put original-sim live 0')
    cli('database del original-sim test-number')
    cli('database del original-sim test-used')
    cli('database del original-sim test-direction')
    cli('database del original-sim test-attempt')
    cli('database del original-sim test-until-ms')


def arm(attempt, history=Path('/opt/original-sim-voice/test-authorizations'), direction='outgoing', service_check=False):
    if direction not in ('outgoing', 'incoming'):
        raise ValueError('Unknown call direction')
    if service_check and direction != 'outgoing':
        raise ValueError('Service check is outbound only')
    history.mkdir(mode=0o700, exist_ok=True)
    with open(history / '.arm.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _arm(attempt, history, direction, service_check)


def _arm(attempt, history, direction, service_check=False):
    if value('test-attempt') or value('live') != '0':
        raise RuntimeError('Routing or another test is already active')
    if not cli('core show channels count').startswith('0 active channels\n0 active calls\n'):
        raise RuntimeError('Server idle state is not confirmed')
    if not any('gsmgateway/' in line and ' Avail ' in line for line in cli('pjsip show contacts').splitlines()):
        raise RuntimeError('Gateway reachability is not confirmed')
    # Reject re-arming the same consumed authorization on the server as well.
    fd = os.open(history / attempt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    cli('database put original-sim test-attempt ' + attempt)
    try:
        cli('database put original-sim test-direction ' + direction)
        cli('database del original-sim test-used')
        cli('database put original-sim test-number ' + (SERVICE_NUMBER if service_check else NUMBER))
        timeout = '180s' if direction == 'incoming' else '70s'
        deadline_ms = int(time.time() * 1000) + (180000 if direction == 'incoming' else 70000)
        cli('database put original-sim test-until-ms ' + str(deadline_ms))
        subprocess.run(['systemd-run', '--quiet', '--on-active=' + timeout,
                        '--unit=original-sim-test-' + attempt,
                        '/usr/bin/python3', str(Path(__file__).resolve()), 'close', attempt], check=True)
        cli('database put original-sim live 1')
    except Exception:
        close(attempt)
        raise
    print('One-call ' + direction + ' test window armed; route limited to the approved number. Guard: ' + timeout)
    print('Window expires at Unix milliseconds: ' + str(deadline_ms))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('arm', 'close'))
    parser.add_argument('authorization', type=lambda text: str(uuid.UUID(text)))
    parser.add_argument('--direction', choices=('outgoing','incoming'), default='outgoing')
    parser.add_argument('--service-check', action='store_true', help='One explicitly authorized passive 10010 check')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise PermissionError('Use only on the dedicated voice server as root')
    if args.action == 'close':
        close(args.authorization)
    else:
        arm(args.authorization, direction=args.direction, service_check=args.service_check)


if __name__ == '__main__':
    main()
