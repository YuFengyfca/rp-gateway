"""Run the real route-control logic with faulting host ALSA callbacks.

Minimal host structs test behavior, not the target ABI. No phone or hardware.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest
import json

PRELUDE = r'''
#include <assert.h>
#define ROUTE_CONTROL_TEST
#define SNDRV_CTL_ELEM_IFACE_MIXER 2
#define SNDRV_CTL_ELEM_TYPE_BOOLEAN 1
#define SNDRV_CTL_ELEM_TYPE_ENUMERATED 3
#define SNDRV_CTL_ELEM_ACCESS_READ 1
#define SNDRV_CTL_ELEM_ACCESS_WRITE 2
#define SNDRV_CTL_ELEM_ACCESS_INACTIVE 4
#define SNDRV_CTL_ELEM_ACCESS_LOCK 8
#define SNDRV_CTL_IOCTL_ELEM_INFO 1
#define SNDRV_CTL_IOCTL_ELEM_READ 2
#define SNDRV_CTL_IOCTL_ELEM_WRITE 3
#define SNDRV_CTL_IOCTL_CARD_INFO 4
struct snd_ctl_elem_id {unsigned numid,iface,device,subdevice,index;unsigned char name[44];};
struct snd_ctl_elem_info {struct snd_ctl_elem_id id;unsigned type,access,count;
 union {struct {unsigned items,item;char name[64];}enumerated;}value;};
struct snd_ctl_elem_value {struct snd_ctl_elem_id id;
 union {struct {long value[128];}integer;struct {unsigned item[128];}enumerated;}value;};
'''

TIMING_HARNESS = r'''
static unsigned backend_calls,clock_calls;
static int fail_clock,fail_backend;
static uint64_t ticks=1000;
static int fake_clock(clockid_t id,struct timespec *ts) {
 assert(id==CLOCK_MONOTONIC);clock_calls++;
 if(fail_clock){errno=EIO;return -1;}
 ts->tv_sec=0;ts->tv_nsec=(long)ticks;ticks+=100;errno=EAGAIN;return 0;
}
static int fake_backend(int fd,unsigned long op,void *arg) {
 assert(fd==9 && !arg && op);assert(errno==EDOM);backend_calls++;
 if(fail_backend){errno=EBUSY;return -1;}return 0;
}
int main(void) {
 route_driver_ioctl=fake_backend;route_clock=fake_clock;
 errno=EDOM;assert(route_timed_ioctl(9,SNDRV_CTL_IOCTL_ELEM_INFO,NULL)==0 && errno==EDOM);
 assert(route_calls[1]==1 && route_ns[1]==100);
 fail_backend=1;errno=EDOM;assert(route_timed_ioctl(9,SNDRV_CTL_IOCTL_ELEM_READ,NULL)==-1 && errno==EBUSY);fail_backend=0;
 for(unsigned i=0;i<8;i++){errno=EDOM;assert(!route_timed_ioctl(9,SNDRV_CTL_IOCTL_ELEM_WRITE,NULL));assert(route_write_ns[i]==100);}
 assert(route_clock_ok && route_calls[3]==8 && route_ns[3]==800 && backend_calls==10);
 errno=EDOM;assert(!route_timed_ioctl(9,SNDRV_CTL_IOCTL_ELEM_WRITE,NULL));assert(!route_clock_ok && route_calls[3]==9);
 unsigned calls=backend_calls;fail_clock=1;errno=EDOM;
 assert(!route_timed_ioctl(9,SNDRV_CTL_IOCTL_CARD_INFO,NULL) && errno==EDOM && backend_calls==calls+1);
 calls=clock_calls;assert(!route_timing_report(NULL,0));assert(!route_timing_report("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",0));assert(clock_calls==calls);
 assert(route_timing_report("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",0));
 puts("timing-preserves-ioctl-errno-and-bounds");return 0;
}
'''
HARNESS = r'''
static int mode,writes,values[10];
static int fake_ioctl(int fd,unsigned long op,void *arg) {
 assert(fd==9);
 struct snd_ctl_elem_id *id=arg;
 int n=-1;for(unsigned i=0;i<10;i++)if(!strcmp((char *)id->name,routes[i].name))n=(int)i;
 assert(n>=0);const struct route_name *rule=&routes[n];id->numid=(unsigned)n+1;
 bool faulty=n==4;
 if(op==SNDRV_CTL_IOCTL_ELEM_INFO) {
  struct snd_ctl_elem_info *info=arg;
  info->type=rule->boolean?SNDRV_CTL_ELEM_TYPE_BOOLEAN:SNDRV_CTL_ELEM_TYPE_ENUMERATED;
  info->count=1;info->access=SNDRV_CTL_ELEM_ACCESS_READ|SNDRV_CTL_ELEM_ACCESS_WRITE;
  if(!rule->boolean) {
   unsigned count=0;while(count<4 && rule->values[count])count++;
   info->value.enumerated.items=count;
   unsigned item=info->value.enumerated.item;assert(item<count);
   snprintf(info->value.enumerated.name,64,"%s",rule->values[item]);
  }
  if(faulty) {
   if(mode==1)info->count=2;
   if(mode==2)info->type=99;
   if(mode==3)info->access=SNDRV_CTL_ELEM_ACCESS_WRITE;
   if(mode==4)info->access=SNDRV_CTL_ELEM_ACCESS_READ;
   if(mode==5)info->access|=SNDRV_CTL_ELEM_ACCESS_LOCK;
   if(mode==6)info->access|=SNDRV_CTL_ELEM_ACCESS_INACTIVE;
   if(mode==7)info->value.enumerated.items=65;
   if(mode==8)memset(info->value.enumerated.name,'X',64);
   if(mode==9)snprintf(info->value.enumerated.name,64,"UNKNOWN");
   if(mode==10)id->iface=0;
   if(mode==11){errno=EIO;return -1;}
   if(mode==12)snprintf(info->value.enumerated.name,64,"DUMP_POS_DAC1_E");
  }
 }else if(op==SNDRV_CTL_IOCTL_ELEM_READ) {
  struct snd_ctl_elem_value *data=arg;
  if(rule->boolean)data->value.integer.value[0]=values[n];
  else data->value.enumerated.item[0]=(unsigned)values[n];
  if(faulty && mode==13)data->value.enumerated.item[0]=99;
  if(faulty && mode==14)id->index=1;
  if(n==7 && mode==15)data->value.integer.value[0]=2;
  if(writes && mode==17) {if(rule->boolean)data->value.integer.value[0]=0;else data->value.enumerated.item[0]=0;}
 }else if(op==SNDRV_CTL_IOCTL_ELEM_WRITE) {
  struct snd_ctl_elem_value *data=arg;++writes;
  if(mode==16 && writes==2){errno=EIO;return -1;}
  values[n]=rule->boolean?(int)data->value.integer.value[0]:(int)data->value.enumerated.item[0];
 }else assert(0);
 return 0;
}
static void reset(int next) {mode=next;writes=0;memset(values,0,sizeof(values));}
int main(void) {
 route_ioctl=fake_ioctl;
 const char *batch[]={"VBC_MUX_ADC0_SOURCE","ADC_SOURCE_VBCIF",
 "VBC_MUX_AP01_DSP_RCD","AP01_TO_DSP_ENABLE","VBC_DUMP_POS","DUMP_POS_DAC1_E","S_VBC_DUMP SWITCH","On"};
 reset(0);assert(!route_batch(9,4,batch));assert(writes==4 && values[0]==1 && values[3]==1 && values[4]==1 && values[7]==1);
 struct route_control ctl;assert(!route_resolve(9,"VBC_DUMP_POS",NULL,&ctl));assert(!strcmp(ctl.text,"DUMP_POS_DAC1_E"));
 assert(!route_resolve(9,"S_VBC_DUMP SWITCH",NULL,&ctl) && !strcmp(ctl.text,"On"));
 for(int i=1;i<=14;i++){reset(i);assert(route_batch(9,4,batch)<0);assert(writes==0);}
 reset(15);assert(route_resolve(9,"S_VBC_DUMP SWITCH",NULL,&ctl)<0 && !writes);
 reset(0);values[9]=16;assert(!route_resolve(9,"SPKL Mixer DACLSPKL Switch",NULL,&ctl) && !strcmp(ctl.text,"On"));
 values[9]=2;assert(route_resolve(9,"SPKL Mixer DACLSPKL Switch",NULL,&ctl)<0);
 reset(16);assert(route_batch(9,4,batch)==-EIO && writes==2 && values[0]==1 && values[3]==0);
 reset(17);assert(route_batch(9,4,batch)==-EIO && writes==1);
 reset(0);const char *duplicate[]={batch[0],batch[1],batch[0],batch[1]};
 assert(route_batch(9,2,duplicate)<0 && !writes);
 const char *unknown[]={"Unknown control","On"};assert(route_batch(9,1,unknown)<0 && !writes);
 const char *badvalue[]={batch[0],"OTHER"};assert(route_batch(9,1,badvalue)<0 && !writes);
 const char *read_only[]={"Speaker Function","Off"};assert(route_batch(9,1,read_only)<0 && !writes);
 assert(route_batch(9,0,batch)<0 && route_batch(9,9,batch)<0 && !writes);
 puts("route-control: ordered batch, 14 pre-write faults, read-back/partial failure and allowlist checks passed");
 return 0;
}
'''


class RouteControlChecks(unittest.TestCase):
    def test_optional_timing_preserves_driver_calls_errors_and_bounded_metadata(self):
        source=Path(__file__).with_name('voice_route_control_timing.c').read_text().split('#define ioctl route_timed_ioctl')[0]
        source=source.replace('#include <sound/asound.h>','').replace('#include <sys/sysmacros.h>','')
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder)/'check.c';binary=Path(folder)/'check'
            file.write_text(PRELUDE+source+TIMING_HARNESS)
            subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror',str(file),'-o',str(binary)],check=True)
            result=subprocess.run([str(binary)],check=True,text=True,capture_output=True)
            report=json.loads(result.stderr)
            self.assertEqual(report['phase'],'native-route-timing')
            self.assertFalse(report['clockOk'])
            self.assertEqual(report['calls'],[1,1,1,9,0])
            self.assertEqual(len(report['writeNs']),8)

    def test_real_control_logic(self):
        source = Path(__file__).with_name('voice_route_control.c').read_text()
        source = source.replace('#include <sound/asound.h>', '').replace('#include <sys/sysmacros.h>', '')
        with tempfile.TemporaryDirectory() as folder:
            source_path = Path(folder) / 'check.c'
            binary = Path(folder) / 'check'
            source_path.write_text(PRELUDE + source + HARNESS)
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(source_path), '-o', str(binary)], check=True)
            result = subprocess.run([str(binary)], check=True, text=True, capture_output=True)
            self.assertIn('checks passed', result.stdout)


if __name__ == '__main__':
    unittest.main()
