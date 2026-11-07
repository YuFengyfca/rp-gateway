"""Exercise generated real capture loop with a physical-clock/RTP sink fixture."""
from pathlib import Path
import json
import unittest
from build_continuous_capture import derive
import test_native_dump_capture as native_capture_checks
HERE=Path(__file__).resolve().parent
GLOBALS='''static bool call_preparing,warm_active_verified;
static uint64_t warm_active_at;
static unsigned warm_held_frames,warm_active_frames;
static bool warm_fresh_reported;
static int warm_try_active(void);
static int warm_rearm_pcm(int,uint64_t,unsigned long,unsigned long *,unsigned long *);
'''
HARNESS=r'''
static unsigned scenario,gate_checks,verifications,send_calls,nonzero_sends,zero_sends,rearm_calls;
static uint64_t active_at,forward_at,first_send;
static int warm_try_active(void) {
 gate_checks++;
 if(scenario==2)return -EPERM;
 if(scenario==3)return -ESTALE;
 if(elapsed<active_at)return 0;
 verifications++;warm_active_at=elapsed;warm_active_verified=true;return 1;
}
static int __attribute__((unused)) warm_rearm_pcm(int fd,uint64_t until,unsigned long limit,unsigned long *application,unsigned long *last) {
 (void)until;assert(fd==9&&limit==boundary&&++rearm_calls==1);
 int result=fake_ioctl(fd,SNDRV_PCM_IOCTL_DROP,NULL);if(result)return result;
 running=false;result=fake_ioctl(fd,SNDRV_PCM_IOCTL_PREPARE,NULL);if(result)return result;
 app=hw=0;*application=*last=0;
 return fake_ioctl(fd,SNDRV_PCM_IOCTL_START,NULL);
}
static int dump_call_ready(void) {return elapsed>=forward_at;}
static ssize_t fixture_send(int fd,const void *data,size_t bytes,int flags) {
 assert(fd==123 && bytes && bytes<=DUMP_PERIOD*DUMP_FRAME_BYTES && flags==(MSG_DONTWAIT|MSG_NOSIGNAL));
 assert(elapsed>=active_at && warm_active_verified && verifications==1);
 if(!send_calls)first_send=elapsed;
 send_calls++;bool nonzero=false;
 for(size_t i=0;i<bytes;i++)if(((const unsigned char *)data)[i])nonzero=true;
 if(elapsed<forward_at)assert(!nonzero);
 if(nonzero){assert(elapsed>=forward_at);nonzero_sends++;}else zero_sends++;
 return (ssize_t)bytes;
}
int main(void) {
 for(scenario=0;scenario<6;scenario++) {
  mode=scenario==4?13:0;elapsed=100;generated=0;running=false;commits=maps=unmaps=0;dump_stop=0;call_forwarding_ready=false;
  call_preparing=true;warm_active_verified=false;warm_active_at=0;warm_held_frames=0;warm_active_frames=0;warm_fresh_reported=false;stream_fd=123;stream_bytes=0;
  gate_checks=verifications=send_calls=nonzero_sends=zero_sends=rearm_calls=0;first_send=0;
  active_at=scenario==1?12000:1000;forward_at=scenario==5?40000:scenario==1?13000:1500;
  memset(calls,0,sizeof(calls));memset(ring,0,sizeof(ring));
  struct dump_report report;int ret=dump_capture(9,&report);
  fprintf(stderr,"scenario=%u result=%d frames=%u\n",scenario,ret,report.frames);
  if(scenario==5){assert(ret==-ETIMEDOUT && send_calls>0 && nonzero_sends==0 && verifications==1);}
  else if(scenario==2||scenario==3||scenario==4) {
   assert(ret==(scenario==2?-EPERM:scenario==3?-ESTALE:-ECANCELED));assert(send_calls==0 && stream_bytes==0 && verifications==0);
  } else {
   assert(ret==0 && report.elapsed_ms>=30000 && report.elapsed_ms<=30100);
   assert(warm_held_frames>40000 && first_send>=active_at && first_send<=active_at+10);
   assert(verifications==1 && gate_checks>10 && send_calls>100 && nonzero_sends>100 && zero_sends>10);
   assert(report.frames>1439000 && stream_bytes==(report.frames-warm_held_frames)*DUMP_FRAME_BYTES);
   assert(call_forwarding_ready && calls[SNDRV_PCM_IOCTL_START]==1 && calls[SNDRV_PCM_IOCTL_PREPARE]==1);
  }
  assert(calls[SNDRV_PCM_IOCTL_DROP]==1 && calls[SNDRV_PCM_IOCTL_HW_FREE]==1 && unmaps==1 && maps==1);
  printf("{\"scenario\":%u,\"result\":%d,\"heldFrames\":%u,\"firstSendMs\":%llu,\"streamBytes\":%u,\"starts\":%u,\"activeVerifications\":%u}\n",scenario,ret,warm_held_frames,(unsigned long long)first_send,stream_bytes,calls[SNDRV_PCM_IOCTL_START],verifications);
 }
 puts("continuous_capture_cases=6");return 0;
}
'''
class ContinuousCaptureChecks(unittest.TestCase):
    def test_single_rearm_refuses_stale_call_and_stops_at_each_ioctl_failure(self):
        import subprocess,tempfile
        from build_continuous_capture import WARM_FUNCTIONS
        function=WARM_FUNCTIONS[WARM_FUNCTIONS.index('static int warm_rearm_pcm('):]
        fixture=r'''#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <assert.h>
#include <sys/stat.h>
#define SNDRV_PCM_IOCTL_DROP 1
#define SNDRV_PCM_IOCTL_PREPARE 2
#define SNDRV_PCM_IOCTL_SYNC_PTR 3
#define SNDRV_PCM_IOCTL_START 4
#define SNDRV_PCM_SYNC_PTR_APPL 2
#define SNDRV_PCM_SYNC_PTR_AVAIL_MIN 4
#define SNDRV_PCM_STATE_PREPARED 2
struct snd_pcm_sync_ptr {unsigned flags;struct {struct {unsigned long appl_ptr;} control;} c;struct {struct {int state;unsigned long hw_ptr;} status;} s;};
static unsigned scenario,ioctls,warm_rearms;
static const char *call_attempt="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",*warm_directory="/owned";
static int fake_lstat(const char *p,struct stat *s){(void)p;(void)s;if(scenario==1)return 0;errno=ENOENT;return -1;}
#define lstat fake_lstat
static bool dump_cached_active(const char *d,const char *a){assert(!strcmp(d,warm_directory)&&!strcmp(a,call_attempt));return scenario!=2;}
static int dump_text(const char *p,char *t,size_t n){assert(strstr(p,"pcm5"));snprintf(t,n,"%s",scenario==3?"closed":"RUNNING");return 0;}
static bool preparing_running(const char *t){return !strcmp(t,"RUNNING");}
static uint64_t dump_now(void){return 1000;}
static int dump_ioctl(int fd,unsigned request,void *value,uint64_t until,bool *accepted){
 assert(fd==9&&until==2000&&request==++ioctls);*accepted=false;
 if(scenario>=4&&scenario<=7&&request==scenario-3)return -EIO;
 if(request==SNDRV_PCM_IOCTL_SYNC_PTR){
  struct snd_pcm_sync_ptr *p=value;assert(p->flags==(SNDRV_PCM_SYNC_PTR_APPL|SNDRV_PCM_SYNC_PTR_AVAIL_MIN));
  p->s.status.state=scenario==8?3:SNDRV_PCM_STATE_PREPARED;
  p->c.control.appl_ptr=scenario==9?100:0;p->s.status.hw_ptr=scenario==10?100:0;
 }else assert(value==NULL);
 *accepted=true;return 0;
}
'''+function+r'''
int main(void){
 for(scenario=0;scenario<11;scenario++){
  ioctls=warm_rearms=0;unsigned long app=99,hw=77;int result=warm_rearm_pcm(9,2000,100,&app,&hw);
  if(scenario==0)assert(!result&&ioctls==4&&warm_rearms==1&&!app&&!hw);
  else {
   assert(warm_rearms==0&&result<0);
   if(scenario<=3)assert(!ioctls&&app==99&&hw==77);
   else if(scenario<=7)assert(ioctls==scenario-3&&result==-EIO);
   else assert(ioctls==3&&result==-EIO);
  }
 }
 return 0;
}
'''
        with tempfile.TemporaryDirectory() as folder:
            c=Path(folder)/'rearm.c';binary=Path(folder)/'rearm';c.write_text(fixture)
            result=subprocess.run(['cc','-Wall','-Wextra','-Werror',str(c),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_warm_admission_distinguishes_dialing_and_independent_active(self):
        import subprocess,tempfile
        from build_continuous_capture import WARM_FUNCTIONS
        function=WARM_FUNCTIONS[:WARM_FUNCTIONS.index('static int warm_try_active(void) {')]
        fixture=r'''#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <assert.h>
#include <signal.h>
#include <sys/stat.h>
static unsigned scenario,cache_checks;
static bool warm_admission_active;
static int dump_stop;
static const char *nonce="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
static bool preparing_directory(const char *p){(void)p;return true;}
static int preparing_private_text(const char *p,char *t,size_t n){
 const char *v=nonce;
 if(strstr(p,"early-call-state.json"))v=scenario==1||scenario==2?"{\"phase\":\"ACTIVE\",}":scenario==4?"{\"phase\":\"UNKNOWN\",}":"{\"phase\":\"DIALING\",}";
 if(scenario==5 && strstr(p,"/owner"))v="wrong";
 snprintf(t,n,"%s",v);return 0;
}
static int dump_text(const char *p,char *t,size_t n){snprintf(t,n,"%s",strstr(p,"attempt_id")?nonce:"RUNNING");return 0;}
static bool preparing_running(const char *p){(void)p;return scenario!=8;}
static int fake_lstat(const char *p,struct stat *st){(void)p;(void)st;if(scenario==6)return 0;errno=ENOENT;return -1;}
#define lstat fake_lstat
static uint64_t preparing_boot_ms(void){return 1000;}
static bool preparing_evidence(const char *t,const char *a,uint64_t now){(void)t;assert(!strcmp(a,nonce)&&now==1000);return scenario==0||scenario==7;}
static bool dump_cached_active(const char *d,const char *a){assert(!strcmp(d,"/owned")&&!strcmp(a,nonce));cache_checks++;return scenario!=2;}
'''+function+r'''
int main(void){
 for(scenario=0;scenario<9;scenario++){
  cache_checks=0;warm_admission_active=false;dump_stop=scenario==7?SIGTERM:0;
  int result=warm_admit("/owned",nonce);
  if(scenario==0)assert(!result&&!warm_admission_active&&!cache_checks);
  else if(scenario==1)assert(!result&&warm_admission_active&&cache_checks==1);
  else if(scenario==2)assert(result==-ESTALE&&!warm_admission_active&&cache_checks==1);
  else if(scenario==3||scenario==4)assert(result==-ESTALE&&!cache_checks);
  else if(scenario==5)assert(result==-EPERM&&!cache_checks);
  else if(scenario==6)assert(result==-ECANCELED&&!cache_checks);
  else if(scenario==7)assert(result==-EINTR&&!cache_checks);
  else assert(result==-EBUSY&&!cache_checks);
 }
 return 0;
}
'''
        with tempfile.TemporaryDirectory() as folder:
            c=Path(folder)/'warm.c';binary=Path(folder)/'warm';c.write_text(fixture)
            result=subprocess.run(['cc','-Wall','-Wextra','-Werror',str(c),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)

    # Run only candidate-specific entries; the base suite is independently callable.
    def test_generated_admission_uses_only_explicit_warm_permit(self):
        import subprocess,tempfile
        source=derive((HERE/'native_dump_capture.c').read_text(),(HERE/'preparing_capture.c').read_text())
        begin=source.index('    snprintf(path,sizeof(path),"%s/warm-capture-permit",directory);')
        end=source.index('    if(!call_preparing && !dump_cached_active',begin)
        block=source[begin:end]
        harness='''#include <stdio.h>
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <assert.h>
#include <sys/stat.h>
#include <string.h>
static unsigned scenario;
static unsigned long long dump_now(void) { return 1000; }
static int fake_lstat(const char *path,struct stat *st) {
 (void)st;assert(strstr(path,"/warm-capture-permit"));
 if(scenario==0){errno=ENOENT;return -1;}
 if(scenario==3){errno=EACCES;return -1;}
 return 0;
}
#define lstat fake_lstat
static int warm_admit(const char *directory,const char *attempt) {(void)directory;(void)attempt;return scenario==2?-EPERM:0;}
int main(void) {
 for(scenario=0;scenario<4;scenario++) {
 char path[256],warm_directory[192],*argv[]={"tool","--call-stream","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",NULL};
 const char *directory="/owned";struct stat st;bool call_preparing=false,progressed=false,warm_admission_active=false;int ret=0;
'''+block+'''
progressed=true;
done:
 if(scenario==0)assert(!call_preparing && !ret && progressed);
 if(scenario==1)assert(call_preparing && progressed && !strcmp(warm_directory,directory));
 if(scenario==2)assert(!call_preparing && !progressed && ret==-EPERM);
 if(scenario==3)assert(!call_preparing && !progressed);
 }
 return 0;
}
'''
        with tempfile.TemporaryDirectory() as folder:
            c=Path(folder)/'admission.c';binary=Path(folder)/'admission';c.write_text(harness)
            built=subprocess.run(['cc','-Wall','-Wextra','-Werror',str(c),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(built.returncode,0,built.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_warm_socket_opens_only_after_active_configuration(self):
        import subprocess,tempfile
        source=derive((HERE/'native_dump_capture.c').read_text(),(HERE/'preparing_capture.c').read_text())
        begin=source.index('static int warm_try_active(void) {');end=source.index('\n#include \"native_marker_publish.c\"',begin)
        function=source[begin:end]
        harness=r'''#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <assert.h>
#include <sys/stat.h>
static unsigned scenario,connections,warm_held_frames;
static bool warm_active_verified;
static uint64_t warm_active_at;
static char warm_directory[192]="/owned",call_attempt[33]="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
static int fake_lstat(const char *path,struct stat *st){(void)st;assert(strstr(path,"capture-configured"));if(!scenario){errno=ENOENT;return -1;}return 0;}
#define lstat fake_lstat
static int preparing_private_text(const char *path,char *text,size_t size){(void)path;snprintf(text,size,"%s",scenario==1?"wrong":call_attempt);return 0;}
static int dump_cached_active(const char *dir,const char *attempt){assert(!strcmp(dir,warm_directory)&&!strcmp(attempt,call_attempt));return scenario!=2;}
static int dump_text(const char *path,char *text,size_t size){assert(strstr(path,"pcm5"));snprintf(text,size,"%s",scenario==3?"closed":"state: RUNNING\nowner_pid: 1");return 0;}
static bool preparing_running(const char *text){return !strncmp(text,"state: RUNNING\n",15-1);}
static int dump_stream_open(const char *attempt){assert(!strcmp(attempt,call_attempt));connections++;return scenario==4?-EPIPE:0;}
static uint64_t dump_now(void){return scenario==5?UINT64_MAX:1000;}
'''+function+r'''
int main(void){
 for(scenario=0;scenario<7;scenario++){
  connections=0;warm_active_verified=false;warm_active_at=0;
  int result=warm_try_active();
  if(scenario<4)assert(connections==0 && result<=0 && !warm_active_verified);
  if(scenario==4)assert(connections==1 && result==-EPIPE && !warm_active_verified);
  if(scenario==5)assert(connections==1 && result==-EIO && !warm_active_verified);
  if(scenario==6){assert(result==1&&connections==1&&warm_active_at==1000&&warm_active_verified);assert(warm_try_active()==1&&connections==1);}
 }
 return 0;
}
'''
        with tempfile.TemporaryDirectory() as folder:
            c=Path(folder)/'active-socket.c';binary=Path(folder)/'active-socket';c.write_text(harness)
            result=subprocess.run(['cc','-Wall','-Wextra','-Werror',str(c),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_active_gate_progresses_while_hardware_is_starved(self):
        self.check_starved_core(False)

    def test_experimental_rearm_is_limited_to_one_attempt(self):
        self.check_starved_core(True)

    def check_starved_core(self,experimental_rearm):
        source=derive((HERE/'native_dump_capture.c').read_text(),(HERE/'preparing_capture.c').read_text(),experimental_dma_rearm=experimental_rearm)
        anchor='#if defined(ORIGINAL_SIM_VOICE_CAPTURE) || defined(ORIGINAL_SIM_DUMP_IRQ_CAPTURE)'
        source=source.replace(anchor,anchor+'\n'+GLOBALS)
        prelude='\n#include <sys/socket.h>\nstatic ssize_t fixture_send(int,const void *,size_t,int);\n#define send fixture_send\n#define ORIGINAL_SIM_DUMP_STREAM\n'
        custom=HARNESS[:HARNESS.index('int main(void)')]+r'''
int main(void) {
 scenario=0;mode=32;elapsed=100;generated=0;running=false;commits=maps=unmaps=0;dump_stop=0;call_forwarding_ready=false;
 call_preparing=true;warm_active_verified=false;warm_active_at=0;warm_held_frames=0;warm_active_frames=0;warm_fresh_reported=false;stream_fd=123;stream_bytes=0;
 gate_checks=verifications=send_calls=nonzero_sends=zero_sends=rearm_calls=0;first_send=0;active_at=1000;forward_at=1500;
 memset(calls,0,sizeof(calls));memset(ring,0,sizeof(ring));
 struct dump_report report;int ret=dump_capture(9,&report);
 assert(ret==0 && warm_active_verified && verifications==1 && gate_checks>100);
 assert(first_send>=active_at && first_send<=active_at+10 && send_calls>100 && nonzero_sends>100);
 assert(report.frames>1390000 && report.elapsed_ms>=30000 && stream_bytes==report.frames*DUMP_FRAME_BYTES);
 assert(warm_held_frames==0 && call_forwarding_ready && calls[SNDRV_PCM_IOCTL_START]==2 && rearm_calls==1);
 assert(calls[SNDRV_PCM_IOCTL_DROP]==2 && calls[SNDRV_PCM_IOCTL_HW_FREE]==1 && unmaps==1);
 puts("starved_hardware_active_gate=passed");return 0;
}
'''
        if not experimental_rearm:
            custom=custom.replace('SNDRV_PCM_IOCTL_START]==2 && rearm_calls==1','SNDRV_PCM_IOCTL_START]==1 && rearm_calls==0').replace('SNDRV_PCM_IOCTL_DROP]==2','SNDRV_PCM_IOCTL_DROP]==1')
        old=native_capture_checks.HARNESS
        needle=' if(mode!=10 && !(mode==20 && elapsed>=1100 && elapsed<4100))generate('
        self.assertIn(needle,old)
        native_capture_checks.HARNESS=old.replace(needle,' if(mode==32 && !warm_active_verified)return 0;\n'+needle)
        try:
            output=native_capture_checks.NativeDumpCaptureChecks.check_core(self,False,True,session=True,source_override=source,session_harness=custom,session_prelude=prelude)
        finally:native_capture_checks.HARNESS=old
        self.assertIn('starved_hardware_active_gate=passed',output)
        if not experimental_rearm:
            events=[json.loads(row) for row in output.splitlines() if row.startswith('{')]
            stalled=[row for row in events if row.get('phase')=='native-capture-hardware-stalled']
            resumed=[row for row in events if row.get('phase')=='native-capture-hardware-resumed']
            self.assertEqual(len(stalled),1);self.assertEqual(len(resumed),1)
            self.assertEqual(stalled[0]['uptimeMs'],180);self.assertEqual(stalled[0]['lastAdvanceUptimeMs'],100)
            self.assertEqual(stalled[0]['frames'],0);self.assertEqual(resumed[0]['uptimeMs'],1005)
            fresh=[row for row in events if row.get('phase')=='native-capture-warm-fresh-after-active']
            self.assertEqual(len(fresh),1);self.assertEqual(fresh[0]['newFrames'],960)
            self.assertGreaterEqual(fresh[0]['uptimeMs'],1000)



    def test_continuous_hardware_gate_and_transport_faults(self):
        source=derive((HERE/'native_dump_capture.c').read_text(),(HERE/'preparing_capture.c').read_text())
        anchor='#if defined(ORIGINAL_SIM_VOICE_CAPTURE) || defined(ORIGINAL_SIM_DUMP_IRQ_CAPTURE)'
        source=source.replace(anchor,anchor+'\n'+GLOBALS)
        prelude='''\n#include <sys/socket.h>
static ssize_t fixture_send(int,const void *,size_t,int);
#define send fixture_send
#define ORIGINAL_SIM_DUMP_STREAM
'''
        output=native_capture_checks.NativeDumpCaptureChecks.check_core(self,False,True,session=True,source_override=source,session_harness=HARNESS,session_prelude=prelude)
        rows=[json.loads(row) for row in output.splitlines() if row.startswith('{"scenario"')]
        self.assertEqual(len(rows),6);self.assertGreater(rows[1]['heldFrames'],500000)
        self.assertEqual(rows[1]['activeVerifications'],1)

if __name__=='__main__':unittest.main()
