"""Real shell gates against codec tables and a read-only ALSA output fixture."""
from pathlib import Path
import tempfile,subprocess,shlex,unittest
HERE=Path(__file__).resolve().parent
class PreparedHardwareChecks(unittest.TestCase):
    def check(self,table,output='Digital ADC In Sel ADC\nDigital ADC1 In Sel ADC\n',status=0):
        with tempfile.TemporaryDirectory() as folder:
            d=Path(folder);(d/'codec').write_text(table);(d/'adc').write_text(output)
            helper=d/'voice_route_control';helper.write_text('#!/bin/sh\n[ "$#" = 3 ] && [ "$1" = --get-batch ] && [ "$2" = "Digital ADC In Sel" ] && [ "$3" = "Digital ADC1 In Sel" ] || exit 8\ncat '+shlex.quote(str(d/'adc'))+'\nexit '+str(status)+'\n');helper.chmod(0o700)
            source=(HERE/'prepared_hardware_checks.sh').read_text().replace('/proc/asound/card0/sprd-codec',shlex.quote(str(d/'codec')))
            return subprocess.run(['/bin/sh','-c','set -eu\ndirectory='+shlex.quote(folder)+'\n'+source+'\nprepared_hardware_ready'],capture_output=True,text=True,timeout=5)
    @staticmethod
    def table(mic=0,pa=0):
        return f'codec digital part\n0x0070 | 0x0000 0x0000 0x0003 0x0000\ncodec analog part\n0x0070 | 0x0001 0x0002 0x{mic:04x} 0x0003\n0x00a0 | 0x0001 0x0002 0x0003 0x{pa:04x}\n'
    def test_bit_semantics_and_unrelated_bits(self):
        for mic in [0,16,256,65520]:
            for pa in [0,1,63,128,65535-64]:self.assertEqual(self.check(self.table(mic,pa)).returncode,0,(mic,pa))
        for mic in [1,3,7,15,65535]:self.assertNotEqual(self.check(self.table(mic,0)).returncode,0)
        for pa in [64,65,127,65535]:self.assertNotEqual(self.check(self.table(0,pa)).returncode,0)
    def test_malformed_missing_or_duplicate_never_becomes_silence(self):
        valid=self.table()
        for text in ['',valid.split('codec analog part')[0],valid.replace('0x00a0','0x00a1'),valid+'0x0070 | 0x0001 0x0002 0x0000 0x0003\n',valid.replace('0x0000','0xFFFF'),valid.replace('0x0000','0x000'),valid.replace('0x0000','0x00000'),valid.replace('0x0000','NaN'),valid.replace('0x0000 0x0003','0x0000 0x0003 EXTRA')]:
            self.assertNotEqual(self.check(text).returncode,0,text)
    def test_exact_two_adc_selections_and_helper_success_required(self):
        good='Digital ADC In Sel ADC\nDigital ADC1 In Sel ADC\n'
        for output in ['',good.replace('ADC1','ADC2'),good.replace('Sel ADC','Sel DMIC'),good+good,good+'EXTRA\n','\n'.join(reversed(good.splitlines()))+'\n']:
            self.assertNotEqual(self.check(self.table(),output).returncode,0,output)
        self.assertNotEqual(self.check(self.table(),good,3).returncode,0)
if __name__=='__main__':unittest.main()
