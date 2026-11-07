"""Exercise the real direction wrapper and restoration functions without a phone."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from test_vbc_voice_module import definition


class DirectionChecks(unittest.TestCase):
    def test_owned_startup_and_text_restoration_failures(self):
        source=Path(__file__).with_name('voice_capture_direction.c').read_text()
        prelude=r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <errno.h>
#include <stddef.h>
typedef uint8_t u8;typedef uint16_t u16;typedef uint32_t u32;typedef int32_t s32;
#define __packed __attribute__((packed))
#define wmb() ((void)0)
#define noinline
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,y) ((x)=(y))
#define CAP_SYS_RAWIO 17
#define CAPTURE_CALL_OFFSET 4
#define CAPTURE_ORIGINAL_BL 0x940025eeU
#define pr_info(...) ((void)attempt_id)
typedef int atomic_t;
static int atomic_read(atomic_t *v){return *v;}
static void atomic_inc(atomic_t *v){++*v;}
static void atomic_dec(atomic_t *v){--*v;}
static int atomic_cmpxchg(atomic_t *v,int old,int next){int ret=*v;if(ret==old)*v=next;return ret;}
static int control_lock;
static int ipc_mutex,tail_writes;
static int *ipc_lock=&ipc_mutex;
static unsigned int record_type=1,initial_tail;
static bool tail_written,tail_restored=true;
static u32 shared_tail=1;
struct capture_ipc_header {unsigned long address,physical;u32 bytes;} __packed;
static struct capture_ipc_header ipc_header;
static bool held=true;
static int guard,puts_count;
struct kernel_param {int unused;};
#define THIS_MODULE ((void *)1)
static int kstrtobool(const char *v,bool *out){*out=!strcmp(v,"1");return 0;}
static void cancel_delayed_work_sync(int *work){assert(work==&guard);}
static void module_put(void *module){assert(module==THIS_MODULE && control_lock==1);++puts_count;}
static void mutex_lock(int *v){assert(!*v);*v=1;}
static void mutex_unlock(int *v){assert(*v);*v=0;}
static unsigned grace;
static void synchronize_rcu_tasks(void){++grace;}
static bool hook_active=true;
static atomic_t consumed,callbacks;
static int capture_status,captured_bytes,capability=1,live=1,send_result,originals,sends;
static int probe_error,patch_error;
static unsigned patches;
static u32 instruction;
static unsigned long text,addresses[6];
static u32 replacement=0x94000011U;
static char attempt_id[33]="a1b2c3d41111422283330123456789ab";
struct task {char comm[16];};static struct task task;static struct task *current=&task;
static int capable(int cap){assert(cap==17);return capability;}
static int probe_kernel_read(void *out,const void *in,size_t bytes){if(probe_error)return -EFAULT;if((unsigned long)in==text+0x12a8c58UL){memcpy(out,&ipc_header,bytes);return 0;}memcpy(out,in,bytes);return 0;}
static int probe_kernel_write(void *out,const void *in,size_t bytes){assert(ipc_mutex==1 && out==&shared_tail && bytes==4);memcpy(out,in,bytes);++tail_writes;return 0;}
static int original(int scene,int stream,void *wire){(void)scene;(void)stream;(void)wire;++originals;return 0;}
static int send_command(u16 channel,int scene,int stream,u32 cmd,void *wire,size_t bytes,s32 timeout){
 u8 *p=wire;assert(channel==0 && scene==13 && stream==1 && cmd==4 && bytes==620 && timeout==750);
 assert(p[616]==record_type && p[617]==0 && p[618]==0 && p[619]==0);shared_tail=record_type;++sends;return send_result;
}
static int scene_ref(int scene,int stream){assert(scene==5 && stream==0);return live;}
static int patch(void *sites[],u32 words[],int count){assert(count==1);++patches;if(patch_error)return -EIO;memcpy(sites[0],words,4);return 0;}
'''
        harness=r'''
int main(void){
 u8 in[616],out[620];u32 scene=13,stream=1;unsigned i;
 memset(in,0xa5,sizeof(in));memcpy(in+32,&scene,4);memcpy(in+36,&stream,4);
 assert(extend_startup(out,in)==0);assert(!memcmp(out,in,616));assert(out[616]==1);
 for(i=617;i<620;i++)assert(out[i]==0);
 record_type=2;assert(extend_startup(out,in)==0 && out[616]==2);record_type=1;
 ipc_header.address=(unsigned long)&shared_tail-616;ipc_header.physical=0x87780000;ipc_header.bytes=1024;
 addresses[1]=(unsigned long)original;addresses[2]=(unsigned long)send_command;
 addresses[3]=(unsigned long)patch;addresses[4]=addresses[5]=(unsigned long)scene_ref;
 strcpy(task.comm,"native_voice_ca");
 assert(capture_startup(6,1,in)==0 && originals==1 && sends==0 && !callbacks);
 capability=0;assert(capture_startup(13,1,in)==0 && originals==2 && !consumed);capability=1;
 live=0;assert(capture_startup(13,1,in)==-EPERM && sends==0 && !consumed);live=1;
 assert(capture_startup(13,1,in)==0 && sends==1 && captured_bytes==620 && !callbacks);
 assert(capture_startup(13,1,in)==-EPERM && sends==1);
 consumed=0;send_result=-EIO;assert(capture_startup(13,1,in)==-EIO && sends==2 && capture_status==-EIO);
 consumed=0;scene=12;memcpy(in+32,&scene,4);assert(capture_startup(13,1,in)==-EINVAL && sends==2);
 text=(unsigned long)&instruction-CAPTURE_CALL_OFFSET;instruction=CAPTURE_ORIGINAL_BL;
 assert(patch_call(CAPTURE_ORIGINAL_BL,replacement)==0 && patches==1 && instruction==replacement);
 assert(patch_call(CAPTURE_ORIGINAL_BL,replacement)==0 && patches==1);
 instruction=0;assert(patch_call(replacement,CAPTURE_ORIGINAL_BL)==-ESTALE && patches==1);
 instruction=replacement;probe_error=1;assert(disarm_hook()==-EFAULT && hook_active);probe_error=0;
 patch_error=1;assert(disarm_hook()==-EIO && hook_active && grace==0);patch_error=0;
 callbacks=1;assert(disarm_hook()==-EBUSY && !hook_active && instruction==CAPTURE_ORIGINAL_BL && grace==1);
 callbacks=0;assert(disarm_hook()==0 && instruction==CAPTURE_ORIGINAL_BL);
 assert(tail_restored && shared_tail==0 && tail_writes==1);
 tail_restored=false;shared_tail=99;assert(restore_tail()==-ESTALE && shared_tail==99 && tail_writes==1);
 shared_tail=1;assert(restore_tail()==0 && shared_tail==0 && tail_writes==2);
 assert(disarm_set("1",NULL)==0 && !held && puts_count==1);
 assert(disarm_set("1",NULL)==0 && puts_count==1);
 assert(disarm_set("0",NULL)==-EINVAL && puts_count==1);
 return 0;
}
'''
        functions='\n'.join(definition(source,n) for n in ['restore_tail','extend_startup','capture_startup','patch_call','disarm_hook','disarm_set'])
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'checks.c').write_text(prelude+functions+harness)
            subprocess.run(['clang','-std=c11','-Wall','-Wextra','-Werror','-Wno-unused-parameter',str(root/'checks.c'),'-o',str(root/'checks')],check=True)
            subprocess.run([str(root/'checks')],check=True)


if __name__=='__main__':unittest.main()
