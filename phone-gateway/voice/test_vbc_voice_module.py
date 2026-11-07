#!/usr/bin/env python3
"""Run real entry/exit, wire wrappers and publication guards with host fixtures.

Hashing, device metadata, kernel objects and native APIs are simulated here.
This does not load a phone module or prove the firmware protocol/ABI.
"""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


def definition(source, name, structure=False):
    start = source.index("struct " + name + " {" if structure else name + "(")
    if not structure:
        start = source.rfind("\n", 0, start) + 1
    brace, depth = source.index("{", start), 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end + (1 if structure else 0)] + "\n"


PRELUDE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <ctype.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef int32_t s32;
typedef uint16_t __le16;
#define __packed __attribute__((packed))
#define __iomem
#define __init
#define __exit
#define U32_MAX UINT32_MAX
#define HZ 100
#define CAP_SYS_RAWIO 17
#define MODULE_STATE_LIVE 0
#define MODULE_STATE_COMING 1
#define MODULE_STATE_GOING 2
#define READ_ONCE(x) (x)
#define le16_to_cpu(x) (x)
#define pr_info(...) test_log(__VA_ARGS__)
#define pr_err(...) test_log(__VA_ARGS__)
static void test_log(const char *format,...) { (void)format; }
typedef struct { int unused; } spinlock_t;
struct mutex { int unused; };
struct module { int state; };
static struct module owner;
#define THIS_MODULE (&owner)
struct device { int unused; };
struct dma_chan;
struct vbc_voice_lease { int unused; };
struct vbc_voice_pcm { int unused; };
static bool register_pcm,hal_verified;
static unsigned duration_s;
static char attempt_id[33];
#define VBC_RUN_ID attempt_id
static unsigned long jiffies;
static int probe_kernel_read(void *,const void *,size_t);
static int capable(int);
static int try_module_get(struct module *);
static void module_put(struct module *);
static void put_device(struct device *);
'''


PRELUDE += '\n' + Path(__file__).with_name('voice_session_limits.h').read_text()

HARNESS = r'''
static int vbc_claim(void *,unsigned *,unsigned long *,bool *);
static struct vbc_module_context context;
static struct device parent;
static struct vbc_voice_lease lease_token;
static struct vbc_voice_pcm endpoint_token;
static int refs,get_failure,capability,lease_claims,copy_calls,submit_calls,copy_error,submit_error;
static int probe_calls,probe_failure,voice_mode,voice_values[4];
static int hash_error,metadata_error,parent_error,lease_error,dma_error,pcm_error,unregister_error;
static int hashes,metadata_reads,parents,leases,dmas,pcms,device_puts,lease_destroys,dma_destroys,unregisters;
static char events[32];static unsigned event_count;
static void event(char c) { assert(event_count<sizeof(events)-1);events[event_count++]=c;events[event_count]=0; }
static int probe_kernel_read(void *out,const void *address,size_t bytes) {
    assert(address && bytes);++probe_calls;if(probe_calls==probe_failure)return -EFAULT;
    if(voice_mode) { assert(bytes==4 && probe_calls<=4);memcpy(out,&voice_values[probe_calls-1],4); }
    else memset(out,0x5a,bytes);return 0;
}
static int capable(int c) { assert(c==CAP_SYS_RAWIO);return capability; }
static int try_module_get(struct module *m) { assert(m==&owner);if(get_failure)return 0;++refs;return 1; }
static void module_put(struct module *m) { assert(m==&owner && refs>0);--refs; }
static void put_device(struct device *d) { assert(d==&parent);++device_puts;event('P'); }
static int native_copy(void *p,size_t bytes) { assert(p && bytes==4);++copy_calls;return copy_error; }
static int native_submit(u16 c,u32 cmd,u32 p0,u32 p1,u32 p2,s32 p3) {
    assert(c==0 && cmd==9 && p0==39 && p1==UINT32_MAX && p2==0x90000000 && p3==0);
    ++submit_calls;return submit_error;
}
int vbc_voice_lease_claim(void *p,unsigned *uid,unsigned long *fifo,bool *owned) {
    assert(p==&lease_token);++lease_claims;*uid=6;*fifo=0x1490004;*owned=true;return 0;
}
int vbc_voice_lease_release(void *p) { assert(p==&lease_token);return 0; }
int vbc_voice_state_read_mcdt(void *p,struct vbc_mcdt_lease_state *s) { (void)p;(void)s;abort(); }
int vbc_voice_state_verify_access(void *p,bool held) { (void)p;(void)held;abort(); }
int vbc_voice_lease_create(const struct vbc_voice_lease_binding *b,struct vbc_voice_lease **out) {
    assert(b->pcm_minor==11 && b->normal_hal_nonappend_verified && b->state_context==&context.state);
    assert(b->read_mcdt==vbc_voice_state_read_mcdt && b->verify_access_state==vbc_voice_state_verify_access);
    ++leases;event('L');*out=NULL;if(lease_error)return lease_error;*out=&lease_token;return 0;
}
int vbc_voice_lease_destroy(struct vbc_voice_lease *p) { assert(p==&lease_token);++lease_destroys;event('l');return 0; }
int vbc_voice_dma_create(const struct vbc_voice_dma_binding *b,struct vbc_voice_pcm_backend *out) {
    assert(b->context==&lease_token && b->device==&parent && b->owner==&owner && b->expected_uid==6 && b->expected_fifo==0x1490004);
    assert(!b->quiesce && b->native_sync.stop && b->native_sync.terminate && b->native_sync.tasklet_function);
    ++dmas;event('D');if(dma_error)return dma_error;out->context=&lease_token;return 0;
}
int vbc_voice_dma_destroy(struct vbc_voice_pcm_backend *b) { assert(b->context==&lease_token);++dma_destroys;event('d');b->context=NULL;return 0; }
int vbc_voice_pcm_register(struct device *d,struct module *m,const struct vbc_voice_wire *w,
        const struct vbc_voice_pcm_backend *b,unsigned long expires,struct vbc_voice_pcm **out) {
    assert(d==&parent && m==&owner && b==&context.backend && w==&context.wire && expires==jiffies+duration_s*HZ);
    ++pcms;event('C');*out=NULL;
    /* Publication can race userspace before module_init returns. */
    unsigned uid;unsigned long fifo;bool owned=true;
    assert(owner.state==MODULE_STATE_COMING);
    assert(vbc_claim(&lease_token,&uid,&fifo,&owned)==-EPERM && !owned && !lease_claims);
    if(pcm_error)return pcm_error;*out=&endpoint_token;return 0;
}
int vbc_voice_pcm_unregister(struct vbc_voice_pcm *p) { assert(p==&endpoint_token);++unregisters;event('c');return unregister_error; }
static int vbc_hash_known_image(void) { ++hashes;event('H');return hash_error; }
static int vbc_load_metadata(void) { ++metadata_reads;event('M');return metadata_error; }
static int vbc_parent_device(void) { ++parents;event('B');context.parent=&parent;return parent_error; }
static void reset(void) {
    memset(&context,0,sizeof(context));refs=get_failure=lease_claims=copy_calls=submit_calls=copy_error=submit_error=0;
    probe_calls=probe_failure=voice_mode=0;capability=1;owner.state=MODULE_STATE_LIVE;
    hash_error=metadata_error=parent_error=lease_error=dma_error=pcm_error=unregister_error=0;
    hashes=metadata_reads=parents=leases=dmas=pcms=device_puts=lease_destroys=dma_destroys=unregisters=0;event_count=0;events[0]=0;
    duration_s=60;register_pcm=false;hal_verified=false;memset(attempt_id,0,sizeof(attempt_id));jiffies=123;
    for(unsigned i=0;i<VBC_SYM_COUNT;i++)context.symbols[i]=0xffffff8001000000UL+i*4;
    context.symbols[VBC_SYM_AUDIO_CMD_COPY]=(unsigned long)native_copy;
    context.symbols[VBC_SYM_AUD_SEND_MSG]=(unsigned long)native_submit;
    context.text=0xffffff8008080000UL;context.ipc=0xffffff8009328c58UL;context.wire.expected.physical_address=0x90000000;
    context.lease=&lease_token;
}
static void play_mode(void) { register_pcm=true;hal_verified=true;memset(attempt_id,'a',32);attempt_id[32]=0;owner.state=MODULE_STATE_COMING; }
'''


MAIN = r'''
int main(void) {
    int cases=0,i;u8 data[4];unsigned uid;unsigned long fifo;bool owned;
    u16 payload[]={1,1};
#define CASE(name) do { (void)(name);++cases;reset(); } while(0)
    CASE("bounded read");assert(!vbc_read(0xffffff8001000000UL,data,4) && probe_calls==1 && data[0]==0x5a);
    for(i=0;i<5;i++) {CASE("invalid bounded read");unsigned long a=0xffffff8001000000UL;size_t n=4;
        if(i==0)a=0x1000;if(i==1)a+=1;if(i==2)a=~0UL-3;if(i==3)n=0;if(i==4)n=8193;
        assert(vbc_read(a,data,n)==-EINVAL && !probe_calls);}
    CASE("NULL read output");assert(vbc_read(0xffffff8001000000UL,NULL,4)==-EINVAL && !probe_calls);
    CASE("probe read failure");probe_failure=1;assert(vbc_read(0xffffff8001000000UL,data,4)==-EFAULT);
    for(i=0;i<5;i++) {CASE("voice snapshots");voice_mode=1;voice_values[0]=voice_values[2]=1;voice_values[1]=voice_values[3]=1;
        if(i==1)voice_values[0]=voice_values[2]=0;if(i==2)voice_values[1]=voice_values[3]=0;
        if(i==3)voice_values[2]=2;if(i==4)voice_values[0]=voice_values[2]=-1;
        assert(vbc_voice_active()==(i==0?1:i<3?0:-EAGAIN));}
    for(i=1;i<=4;i++) {CASE("voice read error");voice_mode=1;probe_failure=i;assert(vbc_voice_active()==-EFAULT);}
    CASE("bounded header");struct vbc_voice_ipc_header header;assert(!vbc_header(&header) && probe_calls==1);
    CASE("enable payload");assert(!vbc_copy(payload,4) && context.pending_enable && copy_calls==1);
    CASE("disable payload");payload[0]=0;assert(!vbc_copy(payload,4) && !context.pending_enable);payload[0]=1;
    for(i=0;i<4;i++) {CASE("invalid payload");u16 p[]={1,1};if(i==2)p[0]=2;if(i==3)p[1]=0;
        assert(vbc_copy(i==0?NULL:p,i==1?3:4)==-EINVAL && !copy_calls);}
    CASE("copy error cannot publish enable");copy_error=-EIO;assert(vbc_copy(payload,4)==-EIO && !context.pending_enable);
    for(i=0;i<6;i++) {CASE("fixed submit fields");
        assert(vbc_submit(i==0?1:0,i==1?8:9,i==2?38:39,i==3?0:UINT32_MAX,i==4?0:0x90000000,i==5?1:0)==-EINVAL && !refs && !submit_calls);}
    CASE("enable pins once then accepted disable releases");context.pending_enable=true;
    assert(!vbc_submit(0,9,39,UINT32_MAX,0x90000000,0) && refs==1);
    assert(!vbc_submit(0,9,39,UINT32_MAX,0x90000000,0) && refs==1);
    context.pending_enable=false;assert(!vbc_submit(0,9,39,UINT32_MAX,0x90000000,0) && !refs);
    CASE("failed enable stays pinned");context.pending_enable=true;submit_error=-EIO;
    assert(vbc_submit(0,9,39,UINT32_MAX,0x90000000,0)==-EIO && refs==1 && context.mix_reference);
    CASE("failed disable stays pinned");context.mix_reference=true;refs=1;submit_error=-EIO;
    assert(vbc_submit(0,9,39,UINT32_MAX,0x90000000,0)==-EIO && refs==1);
    CASE("pin refusal does not submit");context.pending_enable=true;get_failure=1;
    assert(vbc_submit(0,9,39,UINT32_MAX,0x90000000,0)==-ENODEV && !submit_calls);
    for(i=0;i<3;i++) {CASE("publication and privilege boundary");owned=true;
        if(i==0)owner.state=MODULE_STATE_COMING;if(i==1)owner.state=MODULE_STATE_GOING;if(i==2)capability=0;
        assert(vbc_claim(&lease_token,&uid,&fifo,&owned)==-EPERM && !owned && !lease_claims);}
    CASE("live root claim");assert(!vbc_claim(&lease_token,&uid,&fifo,&owned) && owned && uid==6 && fifo==0x1490004 && lease_claims==1);
    CASE("missing ownership output");assert(vbc_claim(&lease_token,&uid,&fifo,NULL)==-EINVAL && !lease_claims);
    for(i=0;i<2;i++) {CASE("duration bound");duration_s=i?61:0;assert(vbc_module_init()==-EINVAL && !hashes);}
    for(i=0;i<3;i++) {CASE("explicit registration inputs");play_mode();if(i==0)hal_verified=false;if(i==1)attempt_id[31]=0;if(i==2)attempt_id[0]='z';assert(vbc_module_init()==-EINVAL && !hashes);}
    CASE("hash fails before metadata");hash_error=-ESTALE;assert(vbc_module_init()==-ESTALE && !metadata_reads && !parents && !device_puts);
    CASE("metadata fails before device");metadata_error=-EIO;assert(vbc_module_init()==-EIO && !parents && !device_puts);
    CASE("parent reference unwinds");parent_error=-ESTALE;assert(vbc_module_init()==-ESTALE && device_puts==1 && !context.parent);
    CASE("verify mode cannot create endpoint");assert(!vbc_module_init() && !leases && !dmas && !pcms);vbc_module_exit();assert(device_puts==1 && !unregisters);
    CASE("lease creation unwinds parent");play_mode();lease_error=-ENOMEM;assert(vbc_module_init()==-ENOMEM && device_puts==1 && !lease_destroys && !dmas);
    CASE("DMA creation unwinds lease");play_mode();dma_error=-ENOMEM;assert(vbc_module_init()==-ENOMEM && lease_destroys==1 && device_puts==1 && !pcms);
    CASE("PCM failure unwinds DMA then lease");play_mode();pcm_error=-EIO;assert(vbc_module_init()==-EIO && !strcmp(events,"HMBLDCdlP"));
    CASE("full registration remains inert and cleans in order");play_mode();assert(!vbc_module_init() && context.endpoint==&endpoint_token && !copy_calls && !submit_calls && !lease_claims);
    assert(vbc_claim(&lease_token,&uid,&fifo,&owned)==-EPERM && !owned);owner.state=MODULE_STATE_LIVE;
    vbc_module_exit();assert(!strcmp(events,"HMBLDCcdlP") && unregisters==1 && dma_destroys==1 && lease_destroys==1 && device_puts==1);
    CASE("local unregister error does not skip owned teardown");play_mode();assert(!vbc_module_init());unregister_error=-EIO;vbc_module_exit();assert(dma_destroys==1 && lease_destroys==1 && device_puts==1);
    printf("%d module lifecycle, wire ownership and publication scenarios passed\n",cases);return 0;
}
'''


class VoiceModuleTests(unittest.TestCase):
    def test_actual_lifecycle_and_wire_wrappers(self):
        directory = Path(__file__).resolve().parent
        source = (directory / "vbc_voice_module.c").read_text()
        code = PRELUDE
        for name in ("vbc_voice_wire.h", "vbc_voice_pcm.h", "vbc_dma_sync.h", "vbc_voice_dma.h",
                     "vbc_voice_lease.h", "vbc_voice_state.h", "vbc_voice_identity.h"):
            code += re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        code += definition(source, "vbc_module_context", structure=True) + HARNESS
        for name in ("vbc_kernel_pointer", "vbc_read", "vbc_header", "vbc_voice_active", "vbc_copy",
                     "vbc_submit", "vbc_claim", "vbc_register_endpoint", "vbc_module_init", "vbc_module_exit"):
            code += definition(source, name)
        code += MAIN
        with tempfile.TemporaryDirectory(prefix="esim-voice-module-") as tmp:
            path, binary = Path(tmp) / "test.c", Path(tmp) / "test"
            path.write_text(code)
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-Wno-unused-const-variable", "-fsanitize=address,undefined", "-g",
                            str(path), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
