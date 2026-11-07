#!/usr/bin/env python3
"""Compile and run the real system WKWebView check in a private temporary dir."""
from pathlib import Path
import re
import os
import signal
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
PRIVATE = HERE.parents[2] / 'work/phone-gateway/private-dashboard-state'

if __name__ == '__main__':
    if len(sys.argv) != 2 or not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f-]{27}', sys.argv[1]):
        raise SystemExit('An owned attempt UUID is required')
    with tempfile.TemporaryDirectory(prefix='original-sim-system-webkit-') as temporary:
        executable = Path(temporary) / 'media-check'
        child = None
        cancelled = False
        def cancel(_signal, _frame):
            global cancelled
            cancelled = True
            if child is not None and child.poll() is None: child.terminate()
        signal.signal(signal.SIGTERM, cancel)
        try:
            child = subprocess.Popen(['xcrun', 'swiftc', '-parse-as-library', str(HERE / 'check_system_webkit_media.swift'), '-o', str(executable)])
            code = child.wait(timeout=45)
            if code or cancelled: raise SystemExit(code or 143)
            page = os.environ.get('ORIGINAL_SIM_SYSTEM_PAGE')
            if page is not None and not re.fullmatch(r'https://works\.caufo\.me/call/verify-[0-9a-f-]{36}/index\.html',page): raise ValueError('Unexpected owned verification page')
            child = subprocess.Popen([str(executable), sys.argv[1], str(PRIVATE / 'access.txt'), str(PRIVATE / 'system-webkit-media-current.json'), *([page] if page else [])])
            code = child.wait(timeout=95)
            raise SystemExit(code)
        finally:
            if child is not None and child.poll() is None:
                child.terminate()
                try: child.wait(timeout=3)
                except subprocess.TimeoutExpired: child.kill(); child.wait(timeout=3)
