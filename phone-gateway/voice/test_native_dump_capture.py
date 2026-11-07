"""Real native capture core against faulting host callbacks; no phone or audio."""
from pathlib import Path
import subprocess
import json
import tempfile
import unittest
from test_voice_pcm_play import PRELUDE

HARNESS = r'''
static unsigned mode,elapsed,generated,calls[13],commits,maps,unmaps;
static unsigned long hw,app,boundary;
static bool running;
static int16_t ring[DUMP_BUFFER*DUMP_CHANNELS];
static void generate(unsigned frames) {
 for(unsigned i=0;i<frames;i++) {
  unsigned index=(unsigned)(hw%DUMP_BUFFER)*DUMP_CHANNELS;
  int16_t v=mode==21 ? (int16_t)(generated%4096):mode==22 ? (int16_t)(generated%DUMP_BUFFER):1000;
  ring[index]=mode==29 ? 0:v;ring[index+1]=mode==30 ? -v:v;
  ++generated;if(++hw>=boundary)hw-=boundary;
 }
}
static int fake_clock(int c,struct timespec *out) {
 assert(c==CLOCK_MONOTONIC);out->tv_sec=elapsed/1000;out->tv_nsec=(elapsed%1000)*1000000UL;return 0;
}
static int fake_poll(struct pollfd *event,unsigned long n,int ms) {
 assert(event->fd==9 && event->events==POLLIN && n==1 && ms==5);elapsed+=5;event->revents=0;
 if(mode==13){dump_stop=SIGTERM;errno=EINTR;return -1;}
 if(mode==14){event->revents=POLLHUP;return 1;}
 if(mode==31){if((elapsed-100)%40==0){hw+=DUMP_BUFFER;if(hw>=boundary)hw-=boundary;}return 0;}
 if(mode!=10 && !(mode==20 && elapsed>=1100 && elapsed<4100))generate(mode==19 ? 480:mode==12 ? 80:240);
 return 0;
}
static void *fake_mmap(void *address,size_t bytes,int prot,int flags,int fd,off_t offset) {
 assert(!address && bytes==DUMP_BUFFER*DUMP_FRAME_BYTES && prot==PROT_READ && flags==MAP_SHARED && fd==9 && offset==0);++maps;
 if(mode==23){errno=ENOMEM;return MAP_FAILED;}return ring;
}
static int fake_munmap(void *address,size_t bytes) {
 assert(address==ring && bytes==DUMP_BUFFER*DUMP_FRAME_BYTES);++unmaps;
 if(mode==24){errno=EIO;return -1;}return 0;
}
static int fake_ioctl(int fd,unsigned long request,void *arg) {
 assert(fd==9 && request>0 && request<13);calls[request]++;
 if(mode==1 && request==SNDRV_PCM_IOCTL_HW_REFINE){errno=EIO;return -1;}
 if(mode==2 && request==SNDRV_PCM_IOCTL_HW_PARAMS){errno=EIO;return -1;}
 if(mode==3 && request==SNDRV_PCM_IOCTL_HW_PARAMS)elapsed=2101;
 if(mode==4 && request==SNDRV_PCM_IOCTL_SW_PARAMS){errno=EIO;return -1;}
 if(mode==5 && request==SNDRV_PCM_IOCTL_PREPARE){errno=EIO;return -1;}
 if(mode==6 && request==SNDRV_PCM_IOCTL_PREPARE)elapsed=2101;
 if(mode==7 && request==SNDRV_PCM_IOCTL_START){errno=EIO;return -1;}
 if(request==SNDRV_PCM_IOCTL_HW_PARAMS) {
  struct snd_pcm_hw_params *p=arg;
  assert(p->intervals[SNDRV_PCM_HW_PARAM_RATE-8].min==48000);
  assert(p->intervals[SNDRV_PCM_HW_PARAM_CHANNELS-8].min==2);
  assert(p->intervals[SNDRV_PCM_HW_PARAM_PERIOD_BYTES-8].min==3840);
  assert(p->intervals[SNDRV_PCM_HW_PARAM_BUFFER_BYTES-8].min==7680);
  assert(p->intervals[SNDRV_PCM_HW_PARAM_PERIODS-8].min==2);
  assert(p->masks[0].bits[0]==(1U<<SNDRV_PCM_ACCESS_MMAP_INTERLEAVED));
  assert(p->flags==SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP);p->info=SNDRV_PCM_INFO_NO_PERIOD_WAKEUP;
 }
 if(request==SNDRV_PCM_IOCTL_SW_PARAMS) {
  boundary=((struct snd_pcm_sw_params *)arg)->boundary;
  app=hw=mode==28 ? boundary-960:0;
 }
 if(request==SNDRV_PCM_IOCTL_START)running=true;
 if(request==SNDRV_PCM_IOCTL_SYNC_PTR) {
  struct snd_pcm_sync_ptr *p=arg;
  if(running && mode==8){errno=EIO;return -1;}
  if(running && mode==11){errno=EINTR;return -1;}
  if(p->flags&SNDRV_PCM_SYNC_PTR_APPL) {
   if(running && mode==15)generate(DUMP_PERIOD);
   p->c.control.appl_ptr=mode==26 && running ? app+1:app;
  } else {
   ++commits;if(mode==25){errno=EIO;return -1;}
   app=p->c.control.appl_ptr;
  }
  p->s.status.hw_ptr=mode==9 && running ? boundary:mode==27 && running ? app+DUMP_BUFFER+1:hw;
  p->s.status.state=running ? SNDRV_PCM_STATE_RUNNING:SNDRV_PCM_STATE_PREPARED;
 }
 if(request==SNDRV_PCM_IOCTL_STATUS) {
  struct snd_pcm_status *p=arg;p->state=mode==16 ? SNDRV_PCM_STATE_XRUN:SNDRV_PCM_STATE_RUNNING;
 }
 if(mode==17 && request==SNDRV_PCM_IOCTL_DROP){errno=EIO;return -1;}
 if(mode==18 && request==SNDRV_PCM_IOCTL_HW_FREE){errno=EIO;return -1;}
 return 0;
}
int main(void) {
 for(mode=0;mode<=31;mode++) {
  elapsed=100;generated=0;running=false;commits=maps=unmaps=0;dump_stop=0;memset(calls,0,sizeof(calls));memset(ring,0,sizeof(ring));
  printf("{\"testMode\":%u}\n",mode);
  struct dump_report report;int ret=dump_capture(9,&report);
  if(mode==0 || mode==12 || mode==19 || mode==20 || mode==21 || mode==22 || mode==28 || mode==29 || mode==30 || mode==31) {
   assert(ret==0 && report.bins==6 && report.frames>0 && report.frames<=576000 && report.elapsed_ms>=6000 && report.elapsed_ms<=6100);
   if(mode==0 || mode==28 || mode==29 || mode==30) {
    assert(report.peak==1000 && report.frames>=287000 && report.frames<=288000);
    assert(report.square_sum==(uint64_t)report.frames*1000*1000*(mode==29 ? 1:2));
   }
   if(mode==31)assert(report.hardware_position_changes==0 && report.stable_position_advances>100);
   if(mode==22)assert(report.hardware_position_changes>100 && report.stable_position_advances==0);
   if(mode==21)assert(report.repeated_blocks==0);
   if(mode==22)assert(report.repeated_blocks>=report.blocks-2);
  } else assert(ret<0);
  assert(calls[SNDRV_PCM_IOCTL_PREPARE]<=1 && calls[SNDRV_PCM_IOCTL_START]<=1);
  if(mode==0 || mode>=3)assert(calls[SNDRV_PCM_IOCTL_HW_FREE]==1);
  if(mode==1 || mode==2)assert(calls[SNDRV_PCM_IOCTL_HW_FREE]==0);
  if(mode==0 || (mode>=5 && mode!=23))assert(calls[SNDRV_PCM_IOCTL_DROP]==1);
  if(mode==0 || mode>=4)assert(unmaps==(mode==23 ? 0:1));
  if(mode==8 || mode==9 || mode==26 || mode==27)assert(commits==0);
  if(mode==10)assert(report.frames==0 && elapsed<=8120);
 }
 puts("native_dump_fault_cases=32");return 0;
}
'''


class NativeDumpCaptureChecks(unittest.TestCase):
    def test_real_core_failure_matrix(self):
        self.check_core(False)

    def test_voice9_irq_mono_ten_second_core_failure_matrix(self):
        self.check_core(True)

    def test_dump16_irq_stereo_ten_second_core_failure_matrix(self):
        self.check_core(False,True)

    def test_sample_writer_handles_partial_write_and_enospc(self):
        self.check_core(False,True,True)

    def test_call_capture_masks_startup_then_runs_thirty_seconds(self):
        self.check_core(False,True,session=True)

    def check_core(self,voice,dump_irq=False,sample=False,session=False,source_override=None,session_harness=None,session_prelude="",session_build=None):
        source = source_override if source_override is not None else Path(__file__).with_name('native_dump_capture.c').read_text()
        core = source[source.index('#if defined(ORIGINAL_SIM_VOICE_CAPTURE)'):source.index('static int dump_text')]
        prelude = '#include <unistd.h>\n'+PRELUDE.replace('static int fake_sleep(const struct timespec *,struct timespec *);', '')
        prelude = prelude.replace('#define nanosleep fake_sleep', '')
        prelude=prelude.replace('unsigned rmask;','unsigned rmask,flags,info;')
        prelude += r'''
#include <math.h>
#include <sys/mman.h>
#define SNDRV_PCM_IOCTL_START 11
#define SNDRV_PCM_IOCTL_SYNC_PTR 12
#define SNDRV_PCM_ACCESS_MMAP_INTERLEAVED 0
#define SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP 4
#define SNDRV_PCM_INFO_NO_PERIOD_WAKEUP 0x00800000
#define SNDRV_PCM_SYNC_PTR_HWSYNC 1
#define SNDRV_PCM_SYNC_PTR_APPL 2
#define SNDRV_PCM_SYNC_PTR_AVAIL_MIN 4
struct snd_pcm_sync_ptr {
 unsigned flags;struct {struct {int state;unsigned long hw_ptr;} status;} s;
 struct {struct {unsigned long appl_ptr,avail_min;} control;} c;
};
static void *fake_mmap(void *,size_t,int,int,int,off_t);
static int fake_munmap(void *,size_t);
#define mmap fake_mmap
#define munmap fake_munmap
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'core.c';binary = Path(folder) / 'core'
            harness=HARNESS
            if dump_irq:
                core='#define ORIGINAL_SIM_DUMP_IRQ_CAPTURE\n'+core
                harness=harness.replace('p->flags==SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP','p->flags==0')
                harness=harness.replace('elapsed<=8120','elapsed<=12120').replace('report.bins==6','report.bins==10')
                harness=harness.replace('report.frames<=576000','report.frames<=960000').replace('report.elapsed_ms>=6000','report.elapsed_ms>=10000').replace('report.elapsed_ms<=6100','report.elapsed_ms<=10100')
                harness=harness.replace('report.frames>=287000 && report.frames<=288000','report.frames>=479000 && report.frames<=480000')
            if voice:
                core='#define ORIGINAL_SIM_VOICE_CAPTURE\n'+core
                harness=harness.replace('ring[index+1]=mode==30 ? -v:v;','if(DUMP_CHANNELS==2)ring[index+1]=mode==30 ? -v:v;')
                harness=harness.replace('(elapsed-100)%40','(elapsed-100)%240').replace('480:mode==12 ? 80:240','80:mode==12 ? 13:40')
                harness=harness.replace('min==48000','min==8000').replace('min==2);','min==1);',1).replace('min==3840','min==1920').replace('min==7680','min==3840')
                harness=harness.replace('p->flags==SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP','p->flags==0')
                harness=harness.replace('elapsed<=8120','elapsed<=12120').replace('stable_position_advances>100','stable_position_advances>30')
                harness=harness.replace('report.bins==6','report.bins==10').replace('report.frames<=576000','report.frames<=160000').replace('report.elapsed_ms>=6000','report.elapsed_ms>=10000').replace('report.elapsed_ms<=6100','report.elapsed_ms<=10100')
                harness=harness.replace('report.peak==1000','report.peak==(mode==29 ? 0:1000)').replace('report.frames>=287000 && report.frames<=288000','report.frames>=79000 && report.frames<=80000').replace('(mode==29 ? 1:2)','(mode==29 ? 0:1)')
            if sample:
                prelude+='\nstatic ssize_t sample_write(int,const void *,size_t);\n#define write sample_write\n'
                harness=harness[:harness.index('int main(void)')]+r'''
static unsigned sample_fault,saved_bytes;
static ssize_t sample_write(int fd,const void *data,size_t count) {
 assert(fd==123 && count>0 && count<=DUMP_PERIOD*DUMP_FRAME_BYTES);
 if(sample_fault==2){errno=ENOSPC;return -1;}
 size_t n=count>177 ? 177:count;
 for(size_t i=0;i<n;i++)assert(((const unsigned char *)data)[i]==(((saved_bytes+i)&1) ? 3:232));
 saved_bytes+=(unsigned)n;return (ssize_t)n;
}
int main(void) {
 for(sample_fault=1;sample_fault<=2;sample_fault++) {
  mode=0;elapsed=100;generated=0;running=false;commits=maps=unmaps=0;dump_stop=0;
  sample_fd=123;sample_bytes=saved_bytes=0;memset(calls,0,sizeof(calls));memset(ring,0,sizeof(ring));
  struct dump_report report;int ret=dump_capture(9,&report);
  if(sample_fault==1)assert(ret==0 && report.bins==10 && sample_bytes==report.frames*DUMP_FRAME_BYTES && sample_bytes==saved_bytes);
  else assert(ret==-ENOSPC && sample_bytes==0);
  assert(calls[SNDRV_PCM_IOCTL_DROP]==1 && calls[SNDRV_PCM_IOCTL_HW_FREE]==1 && unmaps==1);
 }
 puts("native_dump_sample_cases=2");return 0;
}
'''
            if session:
                prelude+='\n#define ORIGINAL_SIM_CALL_SESSION\nstatic unsigned call_capture_seconds=30;\nstatic bool call_forwarding_ready;\nstatic int dump_call_ready(void);\n'
                harness=harness[:harness.index('int main(void)')]+r'''
static unsigned deny_ready;
static int dump_call_ready(void) {return deny_ready ? -EPERM:elapsed>=1500;}
int main(void) {
 for(deny_ready=0;deny_ready<=1;deny_ready++) {
  mode=0;elapsed=100;generated=0;running=false;commits=maps=unmaps=0;dump_stop=0;call_forwarding_ready=false;
  memset(calls,0,sizeof(calls));memset(ring,0,sizeof(ring));
  struct dump_report report;int ret=dump_capture(9,&report);
  if(!deny_ready)assert(ret==0 && report.bins==30 && report.frames>1439000 && report.elapsed_ms>=30000 && call_forwarding_ready);
  else assert(ret==-EPERM && !call_forwarding_ready && report.frames==0);
  assert(calls[SNDRV_PCM_IOCTL_DROP]==1 && calls[SNDRV_PCM_IOCTL_HW_FREE]==1 && unmaps==1);
 }
 puts("call_capture_gate_and_thirty_seconds=passed");return 0;
}
'''
            if session_harness is not None:
                prelude += session_prelude
                harness=harness.split('static unsigned deny_ready;',1)[0]+session_harness
            path.write_text(prelude + core + harness)
            if session_build is not None:binary=session_build(Path(folder),path)
            else:
                compiled=subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(path), '-lm', '-o', str(binary)], capture_output=True,text=True)
                self.assertEqual(compiled.returncode,0,compiled.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            if session_harness is not None:return result.stdout
            if session:
                rows=[json.loads(l) for l in result.stdout.splitlines() if l.startswith('{')]
                bins=[r for r in rows if r.get('phase')=='native-dump-energy']
                self.assertEqual(bins[0]['rms'],0)
                self.assertGreater(bins[-1]['rms'],.01)
                self.assertIn('call_capture_gate_and_thirty_seconds=passed',result.stdout);return
            if sample:
                self.assertIn('native_dump_sample_cases=2',result.stdout);return
            self.assertIn('native_dump_fault_cases=32', result.stdout)
            self.assertNotIn('samples=', result.stdout)
            current=None
            for line in result.stdout.splitlines():
                if not line.startswith('{'):continue
                row=json.loads(line)
                if 'testMode' in row:current=row['testMode']
                if row.get('phase')!='native-dump-energy' or row['frames']==0:continue
                if voice:
                    self.assertEqual(len(row['channelRms']),1)
                    self.assertEqual(row['channelRms'][0],row['rms'])
                    self.assertEqual(row['channelPeak'][0],row['peak'])
                if current==29 and not voice:
                    self.assertEqual(row['channelRms'][0],0)
                    self.assertAlmostEqual(row['channelRms'][1],1000/32768,places=8)
                if current==30 and not voice:self.assertEqual(row['mean'],0)

    def test_independent_active_cache_requires_fresh_complete_owned_nonce_result(self):
        source=Path(__file__).with_name('native_dump_capture.c').read_text()
        function=source[source.index('static int dump_cached_active'):source.index('/* Run the independent Telecom check')]
        fixture=r'''
#define _DARWIN_C_SOURCE
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
static unsigned mode;
static uint64_t dump_boot_now(void){return mode==14 ? UINT64_MAX:10000;}
static int fake_fstat(int fd,struct stat *st){int ret=fstat(fd,st);st->st_uid=mode==4 ? 10145:0;if(mode==21)st->st_mode|=04000;return ret;}
static ssize_t fake_read(int fd,void *out,size_t size){ssize_t n=read(fd,out,size);return mode==13 && n>1 ? n-1:n;}
#define fstat fake_fstat
#define read fake_read
'''
        main=r'''
int main(int argc,char **argv){
 assert(argc==2);char path[512],raw[256];const char *nonce="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
 snprintf(path,sizeof(path),"%s/capture-active-state.json",argv[1]);
 for(mode=0;mode<23;mode++){
  unlink(path);rmdir(path);
  const char *stamp=mode==1 ? "8999":mode==2 ? "10001":mode==10 ? "09900":mode==11 ? "184467440737095516160":mode==17 ? "0":mode==18 ? "9000":mode==22 ? "+9900":"9900";
  snprintf(raw,sizeof(raw),"{\"single_active_call\":%s,\"audio_objects_created\":false,\"settings_written\":false,\"verified_elapsed_ms\":%s,\"attempt\":\"%s\"}%s",
    mode==6 ? "false":"true",stamp,mode==20 ? "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb":nonce,mode==7 ? "":"\n");
  if(mode==9)strcat(raw,"extra\n");
  if(mode==12)strcpy(raw,"{\"single_active_call\":true,\"verified_elapsed_ms\":9900}\n");
  if(mode==19)strcpy(raw,"{\"single_active_call\":true}\n");
  if(mode==5)assert(!symlink("/nonexistent",path));
  else if(mode==16)assert(!mkdir(path,0700));
  else if(mode!=15){
   FILE *file=fopen(path,"w");assert(file);size_t n=strlen(raw);if(mode==8)raw[30]=0;
   assert(fwrite(raw,1,n,file)==n);assert(!fclose(file));assert(!chmod(path,mode==3 ? 0644:0600));
  }
  int accepted=dump_cached_active(argv[1],nonce);
  assert(accepted==(mode==0 || mode==18));
 }
 unlink(path);rmdir(path);puts("independent_active_cache_cases=23");return 0;
}
'''
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);file=root/'cache.c';binary=root/'cache';stage=root/'stage';stage.mkdir()
            file.write_text(fixture+function+main)
            result=subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror',str(file),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(binary),str(stage)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('independent_active_cache_cases=23',result.stdout)

    def test_live_configuration_gate_rejects_foreign_stale_and_cancelled_admission(self):
        source=Path(__file__).with_name('native_dump_capture.c').read_text()
        fn=source[source.index('static int dump_wait_configured'):source.index('\n#endif',source.index('static int dump_wait_configured'))]
        fixture=r"""
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <sys/stat.h>
static unsigned mode,elapsed,sleeps,endpoint_checks;
static int dump_stop;
static uint64_t dump_now(void){return mode==9 ? UINT64_MAX:elapsed;}
static int fake_lstat(const char *p,struct stat *s){
 assert(!strcmp(p,"/owned/capture-configured"));
 if(mode==0 && elapsed<30){errno=ENOENT;return -1;}
 if(mode==5 || mode==10){errno=ENOENT;return -1;}
 if(mode==6){errno=EACCES;return -1;}
 s->st_mode=mode==1 ? S_IFLNK|0600:mode==2 ? S_IFREG|0644:S_IFREG|0600;
 s->st_uid=mode==3 ? 10145:0;return 0;
}
static int dump_text(const char *p,char *out,size_t n){
 if(!strcmp(p,"/owned/capture-configured"))snprintf(out,n,"%s",mode==4 ? "foreign":"nonce");
 else {
  assert(n>=256);
  assert(!strcmp(p,"/proc/asound/card0/pcm5c/sub0/status")||!strcmp(p,"/proc/asound/card0/pcm5p/sub0/status"));
  ++endpoint_checks;snprintf(out,n,"%s",mode==7 ? "closed":mode==11 ? "state: RUNNINGoops\n":"state: RUNNING\nowner_pid: 1\ntrigger_time: 1792175018.696735761\ntstamp: 0.000000000\ndelay: 80\navail: 80\navail_max: 320\n-----\nhw_ptr: 120000\nappl_ptr: 119920");
 }
 return 0;
}
static int fake_sleep(const struct timespec *p,struct timespec *out){assert(!out && p->tv_sec==0 && p->tv_nsec==10000000);++sleeps;elapsed+=10;if(mode==8 || mode==10)dump_stop=1;return 0;}
#define lstat fake_lstat
#define nanosleep fake_sleep
"""
        main=r"""
int main(void){for(mode=0;mode<12;mode++){
 elapsed=sleeps=endpoint_checks=0;dump_stop=mode==8;
 int ret=dump_wait_configured("/owned","nonce");
 if(mode==0)assert(!ret && sleeps==3 && endpoint_checks==2);
 else if(mode==5)assert(ret==-ETIMEDOUT && elapsed==5000 && endpoint_checks==0);
 else if(mode==6)assert(ret==-EACCES && endpoint_checks==0);
 else if(mode==7 || mode==11)assert(ret==-EBUSY && endpoint_checks==1);
 else if(mode==8 || mode==10)assert(ret==-EINTR && endpoint_checks==0);
 else if(mode==9)assert(ret==-EIO && endpoint_checks==0);
 else assert(ret==-EPERM && endpoint_checks==0);
}puts("live_configuration_gate_cases=12");return 0;}
"""
        with tempfile.TemporaryDirectory() as d:
            file=Path(d)/'gate.c';binary=Path(d)/'gate';file.write_text(fixture+fn+main)
            result=subprocess.run(['cc','-std=c11','-D_DARWIN_C_SOURCE','-Wall','-Wextra','-Werror',str(file),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('live_configuration_gate_cases=12',result.stdout)

    def test_stream_sender_handles_short_writes_stalls_disconnect_and_deadline(self):
        source=Path(__file__).with_name('native_dump_capture.c').read_text()
        fn=source[source.index('static int dump_stream_write'):source.index('\n#endif',source.index('static int dump_stream_write'))]
        code=r"""
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <poll.h>
#define MSG_DONTWAIT 64
#define MSG_NOSIGNAL 16384
static int stream_fd=42;static unsigned stream_bytes,mode,calls,elapsed;
static uint64_t dump_now(void){return elapsed;}
static int dump_deadline(uint64_t until){return elapsed>=until ? -ETIMEDOUT:0;}
static ssize_t fake_send(int fd,const void *data,size_t count,int flags){
 assert(fd==42 && data && count>0 && flags==(MSG_DONTWAIT|MSG_NOSIGNAL));++calls;
 if(mode==1 && calls==1){errno=EINTR;return -1;}
 if(mode==2 && calls==1){errno=EAGAIN;return -1;}
 if(mode==3){errno=EPIPE;return -1;}
 if(mode==4){errno=EAGAIN;return -1;}
 if(mode==5)return 0;
 return count>17 ? 17:(ssize_t)count;
}
static int fake_poll(struct pollfd *p,unsigned long n,int ms){assert(n==1 && ms==5 && p->events==POLLOUT);elapsed+=5;p->revents=0;return 0;}
#define send fake_send
#define poll fake_poll
"""
        main=r"""
int main(void){char data[256]={0};for(mode=0;mode<6;mode++){
 calls=elapsed=stream_bytes=0;int ret=dump_stream_write(data,sizeof(data),200);
 if(mode<3)assert(ret==0 && stream_bytes==256);
 else if(mode==4)assert(ret==-ETIMEDOUT && elapsed==100 && stream_bytes==0);
 else assert(ret==-EPIPE && stream_bytes==0);
}puts("stream_cases=6");return 0;}
"""
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'stream.c';binary=Path(d)/'stream';path.write_text(code+fn+main)
            r=subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror',str(path),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stderr)
            r=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stderr);self.assertIn('stream_cases=6',r.stdout)

    def test_fixed_metadata_identity_matrix(self):
        source = Path(__file__).with_name('native_dump_capture.c').read_text()
        profile = source[source.index('#if defined(ORIGINAL_SIM_VOICE_CAPTURE)'):source.index('static volatile')]
        function = source[source.index('static int dump_metadata'):source.index('static int dump_active')]
        fixture = r'''#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/types.h>
#ifndef makedev
#define makedev(a,b) ((dev_t)(((a)<<16)|(b)))
#endif
static unsigned mode;
static int dump_text(const char *path,char *out,size_t size) {
 const char *text;
 if(mode==7)return -EIO;
 if(!strcmp(path,"/proc/asound/card0/id"))text=mode==1 ? "other" : "sprdphonesc2730";
 else if(!strcmp(path,"/proc/asound/card0/pcm16c/info"))text=mode==2 ? "\nid: other\n" : mode==8 ? "unresolved" : "card: 0\nid: FE_ST_DUMP (*)\nname: x";
 else if(!strcmp(path,"/proc/asound/card0/pcm16c/sub0/status"))text=mode==3 ? "state: RUNNING" : mode==9 ? "closed other" : "closed";
 else if(!strcmp(path,"/proc/asound/card0/pcm0c/sub0/status"))text=mode==4 ? "state: RUNNING" : "closed";
 else if(!strcmp(path,"/sys/class/sound/pcmC0D16c/dev"))text=mode==5 ? "115:32" : mode==6 ? "116:32x" : "116:32";
 else {assert(!"Unexpected metadata target");return -EIO;}
 assert(strlen(text)<size);strcpy(out,text);return 0;
}
''' + profile + function + r'''
int main(void) {
 for(mode=0;mode<10;mode++) {dev_t d=0;int ret=dump_metadata(&d);
  if(mode==0)assert(ret==0 && d==makedev(116,32));else assert(ret<0);
 }
 puts("native_dump_identity_cases=10");return 0;
}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'identity.c';binary=Path(folder)/'identity';path.write_text(fixture)
            compiled=subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror',str(path),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(compiled.returncode,0,compiled.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('native_dump_identity_cases=10',result.stdout)


if __name__ == '__main__': unittest.main()
