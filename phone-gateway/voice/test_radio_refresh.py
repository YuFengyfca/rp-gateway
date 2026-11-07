"""Isolated refresh/rollback checks; no device or network operations."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).parent


class RadioRefreshTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='radio-refresh-fixture-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        bins = self.root / 'bin'; bins.mkdir()
        code = '#!' + sys.executable + '\n' + '''
import hashlib,os,sys,time
from pathlib import Path
r=Path(os.environ['RADIO_FIXTURE_ROOT']);tool=Path(sys.argv[0]).name;a=sys.argv[1:]
fault=os.environ.get('RADIO_FIXTURE_FAULT','')
if tool=='id':print('0')
elif tool=='getprop':print('TYH211U' if a[0]=='ro.product.model' else '29')
elif tool=='settings':print((r/'mode').read_text().strip())
elif tool=='cmd':
 if len(a)==2:print('enabled' if (r/'mode').read_text().strip()=='1' else 'disabled')
 else:
  if fault=='enable' and a[-1]=='enable':sys.exit(3)
  if fault=='disable' and a[-1]=='disable':sys.exit(3)
  with (r/'events').open('a') as f:f.write(a[-1]+'\\n')
  (r/'mode').write_text('1' if a[-1]=='enable' else '0')
elif tool=='sha256sum':print(hashlib.sha256(Path(a[0]).read_bytes()).hexdigest()+'  '+a[0])
elif tool=='app_process':print('{"current_call_state":"ACTIVE","aggregate_call_state":2,}' if fault=='busy' else '{"current_call_state":"IDLE","aggregate_call_state":0,}')
elif tool=='timeout':os.execvp(a[1],a[1:])
elif tool=='stat':print('0')
elif tool=='nohup':os.execl('/bin/sleep','sleep','30')
elif tool=='sleep':time.sleep(.01)
else:sys.exit(2)
'''
        for name in ('id','getprop','settings','cmd','sha256sum','app_process','timeout','stat','nohup','sleep'):
            p=bins/name;p.write_text(code);p.chmod(0o700)
        (bins/'sh').symlink_to('/bin/sh')
        (self.root/'mode').write_text('0')
        (self.root/'phone-vendor-voip-probe.jar').write_bytes((HERE.parent/'vendor-voip-probe.jar').read_bytes())
        source=(HERE/'refresh_radio.sh').read_text().replace('/data/local/tmp/',str(self.root)+'/').replace('/system/bin/',str(bins)+'/')
        self.script=self.root/'refresh.sh';self.script.write_text(source)
        self.env=dict(os.environ,RADIO_FIXTURE_ROOT=str(self.root),PATH=str(bins)+os.pathsep+os.environ.get('PATH',''))
        self.lease=self.root/'original-sim-radio-refresh'

    def run_script(self, mode, fault=''):
        p=subprocess.Popen(['/bin/sh',str(self.script),mode],env=dict(self.env,RADIO_FIXTURE_FAULT=fault),
                           stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
        def cleanup():
            try:os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError:pass
        self.addCleanup(cleanup)
        out,err=p.communicate(timeout=20)
        return p.returncode,out,err

    def events(self):
        return (self.root/'events').read_text().splitlines() if (self.root/'events').exists() else []

    def test_check_only_does_not_write(self):
        self.assertEqual(self.run_script('--check-only')[0],0)
        self.assertEqual(self.events(),[]);self.assertFalse(self.lease.exists())

    def test_busy_and_preexisting_airplane_mode_refuse(self):
        self.assertNotEqual(self.run_script('--refresh-once','busy')[0],0)
        (self.root/'mode').write_text('1')
        self.assertNotEqual(self.run_script('--refresh-once')[0],0)
        self.assertEqual(self.events(),[]);self.assertFalse(self.lease.exists())

    def test_refresh_restores_and_removes_lease(self):
        self.assertEqual(self.run_script('--refresh-once')[0],0)
        self.assertEqual(self.events(),['enable','disable'])
        self.assertEqual((self.root/'mode').read_text(),'0');self.assertFalse(self.lease.exists())

    def test_enable_failure_restores_without_leaving_lease(self):
        self.assertNotEqual(self.run_script('--refresh-once','enable')[0],0)
        self.assertEqual((self.root/'mode').read_text(),'0');self.assertFalse(self.lease.exists())

    def test_disable_failure_keeps_lease_for_explicit_recovery(self):
        self.assertNotEqual(self.run_script('--refresh-once','disable')[0],0)
        self.assertTrue(self.lease.exists());self.assertEqual((self.root/'mode').read_text(),'1')
        self.assertEqual(self.run_script('--restore')[0],0)
        self.assertEqual((self.root/'mode').read_text(),'0');self.assertFalse(self.lease.exists())


if __name__ == '__main__':unittest.main()
