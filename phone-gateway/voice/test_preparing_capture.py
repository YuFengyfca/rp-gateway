"""Isolated DIALING metadata admission; host fixtures do not open phone PCM."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE=Path(__file__).resolve().parent

class PreparingCaptureChecks(unittest.TestCase):
    def test_exact_fresh_dialing_proof_and_pcm_state(self):
        source=(HERE/'preparing_capture.c').read_text()
        start=source.index('static bool preparing_nonce(')
        end=source.index('static int preparing_private_text(')
        core=source[start:end]
        nonce='a'*32
        def proof(**changes):
            value=dict(preparing_call_verified=True,phase='DIALING',original_hal_verified=True,began_elapsed_ms=990,checked_elapsed_ms=1000,attempt=nonce)
            value.update(changes)
            return json.dumps(value,separators=(',',':'))
        cases=[(proof(),1000,True),(proof(),1250,True),(proof(),1251,False),(proof(),999,False),(proof(),2**64-1,False),
               (proof(phase='ACTIVE'),1000,False),(proof(phase='RINGING'),1000,False),(proof(preparing_call_verified=False),1000,False),
               (proof(original_hal_verified=False),1000,False),(proof(attempt='b'*32),1000,False),(proof(began_elapsed_ms=1001),1000,False),
               (proof(began_elapsed_ms=0,checked_elapsed_ms=1001),1001,False),(proof(began_elapsed_ms=0,checked_elapsed_ms=1000),1000,True),
               (proof()+' ',1000,False),(proof()[:-1]+',"extra":1}',1000,False),(proof().replace(':990',':0990'),1000,False),
               (proof().replace(':990',':+990'),1000,False),(proof().replace(':990',':-1'),1000,False),(proof().replace(':990',':18446744073709551616'),1000,False),
               ('',1000,False),('{}',1000,False)]
        harness='''#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <stdio.h>
#include <assert.h>
'''+core+'\nint main(void){\n'
        for text,now,valid in cases:
            harness+=f'assert(preparing_evidence({json.dumps(text)},"{nonce}",UINT64_C({now}))=={str(valid).lower()});\n'
        harness+='''assert(!preparing_nonce(NULL));assert(!preparing_nonce("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"));
assert(!preparing_running(NULL));assert(!preparing_running("state: RUNNING"));assert(!preparing_running("state: XRUN\\n"));
assert(preparing_running("state: RUNNING\\nhw_ptr: 12345\\nappl_ptr: 12345\\n"));
assert(!preparing_running("state: RUNNINGX\\n"));puts("freshness_cases=21;pcm_state_cases=5");return 0;}
'''
        with tempfile.TemporaryDirectory() as folder:
            c=Path(folder)/'admission.c';binary=Path(folder)/'admission';c.write_text(harness)
            subprocess.run(['cc','-Wall','-Wextra','-Werror',str(c),'-o',str(binary)],check=True,capture_output=True,text=True)
            result=subprocess.run([str(binary)],check=True,capture_output=True,text=True)
            self.assertIn('freshness_cases=21',result.stdout)

    def test_real_java_state_parser_and_proof_serialization(self):
        # All Android calls are reflective; the host exercises the exact pure parser.
        jdk=HERE.parents[2]/'work/remote-sim-tools/jdk/bin'
        if not jdk.exists():self.skipTest('Bundled JDK unavailable')
        harness='''public class PreparingProbeChecks {
 public static void main(String[] args) {
 String n="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
 String call="CallsManager:\\n  mCalls:\\n    [TC@abc, DIALING, com.android.phone/.TelephonyConnectionService, payload]\\n  mCallAudioManager:\\n";
 if(!PreparingCallProbe.dialing(call,2,2))throw new AssertionError("DIALING parser");
 if(PreparingCallProbe.dialing(call.replace("DIALING","ACTIVE"),2,2))throw new AssertionError("ACTIVE parser");
 if(PreparingCallProbe.dialing(call+call,2,2))throw new AssertionError("ambiguous parser");
 String p=PreparingCallProbe.result("DIALING",2,2,990,1000,n);
 if(!p.contains("\\"preparing_call_verified\\":true")||!p.endsWith(n+"\\"}"))throw new AssertionError(p);
 for(String s:new String[]{"ACTIVE","ANSWERED","IDLE","RINGING","UNKNOWN","MULTIPLE"})
 if(!PreparingCallProbe.result(s,2,2,990,1000,n).contains("\\"preparing_call_verified\\":false"))throw new AssertionError(s);
 for(int a=0;a<3;a++)for(int m=0;m<4;m++)
 if(PreparingCallProbe.result("DIALING",a,m,990,1000,n).contains("\\"preparing_call_verified\\":true")!=(a==2&&m==2))throw new AssertionError();
 String[][] bad={{"DIALING","-1","1000",n},{"DIALING","1001","1000",n},{"BAD","990","1000",n},{"DIALING","990","1000","wrong"}};
 for(String[] b:bad){try{PreparingCallProbe.result(b[0],2,2,Long.parseLong(b[1]),Long.parseLong(b[2]),b[3]);throw new AssertionError();}catch(IllegalArgumentException expected){}}
 System.out.println("java_snapshot_cases=26");
 }
}'''
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder);(p/'PreparingProbeChecks.java').write_text(harness)
            subprocess.run([str(jdk/'javac'),'-d',folder,str(HERE.parent/'VendorVoipProbe.java'),str(HERE/'PreparingCallProbe.java'),str(p/'PreparingProbeChecks.java')],check=True,capture_output=True,text=True)
            result=subprocess.run([str(jdk/'java'),'-cp',folder,'PreparingProbeChecks'],check=True,capture_output=True,text=True)
            self.assertIn('java_snapshot_cases=26',result.stdout)

if __name__=='__main__':unittest.main()
