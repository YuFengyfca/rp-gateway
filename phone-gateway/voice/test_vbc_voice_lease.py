#!/usr/bin/env python3
"""Execute actual lease C with simulated ALSA, wakeup, access and MCDT APIs.

No phone, device open, clock change or kernel registration occurs. Simulated
recovery of retained fixtures is not a production recovery implementation.
Host layouts differ; only the real ARM64 build enforces private offset asserts.
"""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


PRELUDE = r'''
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <stdio.h>
#include <assert.h>
typedef uint32_t u32;
#ifndef EPROBE_DEFER
#define EPROBE_DEFER 517
#endif
#ifndef EUCLEAN
#define EUCLEAN 117
#endif
#define GFP_KERNEL 0
#define BUILD_BUG_ON(x) do { } while(0)
#define O_NONBLOCK 0x800
#define O_APPEND 0x400
#define SNDRV_PCM_STATE_OPEN 0
#define SNDRV_PCM_INFO_HALF_DUPLEX 1
#define SNDRV_DEVICE_TYPE_PCM_PLAYBACK 4
typedef struct { int counter; } atomic_t;
#define atomic_read(a) ((a)->counter)
struct mutex { int held; };
static int locks,lock_busy;
static int kernel_atomic,kernel_irq;
static int in_atomic(void) { return kernel_atomic; }
static int irqs_disabled(void) { return kernel_irq; }
static void mutex_init(struct mutex *m) { m->held=0; }
static void mutex_lock(struct mutex *m) { assert(!m->held);m->held=1;++locks; }
static int mutex_trylock(struct mutex *m) { if(lock_busy)return 0;mutex_lock(m);return 1; }
static void mutex_unlock(struct mutex *m) { assert(m->held);m->held=0;--locks; }
struct file { unsigned int f_flags; };
struct device { int refs; };
struct snd_card { int number;char id[16];int shutdown;struct device card_dev; };
struct snd_pcm_status { int state; };
struct snd_pcm_runtime {
    struct snd_pcm_status *status;
    void *private_data;
    void (*private_free)(struct snd_pcm_runtime *);
    struct { void *rules; } hw_constraints;
};
struct snd_pcm;
struct snd_pcm_substream {
    struct snd_pcm_runtime *runtime;
    int ref_count,hw_opened;
    void (*pcm_release)(struct snd_pcm_substream *);
    struct snd_pcm *pcm;
    int stream,linked;
    struct snd_pcm_substream *next;
    atomic_t mmap_count;
};
struct snd_pcm {
    struct snd_card *card;int device;char id[64];unsigned info_flags;
    struct mutex open_mutex;
    struct { struct snd_pcm_substream *substream;int substream_count,substream_opened; } streams[2];
};
struct wakeup_source { bool active; };
static int allocation_error,wakeup_error;
static void *kzalloc(size_t n,int flags) { (void)flags;return allocation_error?NULL:calloc(1,n); }
static void kfree(void *p) { free(p); }
static int snd_pcm_stream_linked(struct snd_pcm_substream *s) { return s->linked; }
static void *snd_lookup_minor_data(unsigned int,int);
static void snd_card_unref(struct snd_card *);
static void snd_pcm_release_substream(struct snd_pcm_substream *);
static struct wakeup_source *wakeup_source_register(const char *);
static void wakeup_source_unregister(struct wakeup_source *);
static void __pm_stay_awake(struct wakeup_source *);
static void __pm_relax(struct wakeup_source *);
static int agdsp_access_enable(void);
static int agdsp_access_disable(void);
'''

HARNESS = r'''
static struct snd_card card;
static struct snd_pcm pcm;
static struct snd_pcm_substream streams[2],foreign_stream;
static struct vbc_voice_lease_binding binding;
static struct vbc_voice_lease *lease;
static struct vbc_mcdt_lease_state mcdt;
static int lookup_missing,attach_error,attach_failure_stream,attach_bad,read_failure,read_count;
static int access_error,access_disable_error,enable_result,enable_partial,disable_stuck,fifo_wrong;
static bool timeout_added_reference;
static int read_bad_selection;
static bool release_required;
static int verify_count,verify_failure;
static int attached,released,access_gets,access_puts,clock_refs,mcdt_enables,mcdt_disables,wake_gets,wake_puts,wake_sources;
static char events[512];static size_t event_count;
static void event(char c) { assert(event_count<sizeof(events)-1);events[event_count++]=c;events[event_count]=0; }
static void *snd_lookup_minor_data(unsigned minor,int type) {
    assert(minor==11 && type==SNDRV_DEVICE_TYPE_PCM_PLAYBACK && locks==1);event('L');
    if(lookup_missing)return NULL;++card.card_dev.refs;return &pcm;
}
static void snd_card_unref(struct snd_card *c) { assert(c==&card && c->card_dev.refs==1 && locks==1);--c->card_dev.refs;event('U'); }
static int attach(struct snd_pcm *p,int stream,struct file *file,struct snd_pcm_substream **out) {
    assert(p==&pcm && pcm.open_mutex.held && locks==2 && (stream==0 || stream==1));
    assert(file->f_flags==O_NONBLOCK && !(file->f_flags&O_APPEND));event(stream?'c':'p');
    *out=NULL;
    if(attach_error && stream==attach_failure_stream)return attach_error;
    struct snd_pcm_substream *s=&streams[stream];s->runtime=calloc(1,sizeof(*s->runtime));assert(s->runtime);
    s->runtime->status=calloc(1,sizeof(*s->runtime->status));assert(s->runtime->status);
    s->ref_count=1;++pcm.streams[stream].substream_opened;++attached;*out=s;
    if(attach_bad==1)s->hw_opened=1;
    if(attach_bad==2)s->runtime->status->state=3;
    if(attach_bad==3)s->ref_count=2;
    if(attach_bad==4)*out=&foreign_stream;
    if(attach_bad==5)*out=NULL;
    return 0;
}
static void snd_pcm_release_substream(struct snd_pcm_substream *s) {
    assert(pcm.open_mutex.held && locks==2 && s->runtime && s->ref_count==1 && !s->hw_opened);
    assert(s->runtime->status->state==SNDRV_PCM_STATE_OPEN && !s->pcm_release && !s->runtime->private_data);
    assert(!lease->mcdt_held && clock_refs==3);
    event(s->stream?'C':'P');free(s->runtime->status);free(s->runtime);s->runtime=NULL;
    --s->ref_count;--pcm.streams[s->stream].substream_opened;++released;
}
static struct wakeup_source *wakeup_source_register(const char *name) {
    assert(!strcmp(name,"original-sim-voice-lease") && !locks);
    if(wakeup_error)return NULL;struct wakeup_source *w=calloc(1,sizeof(*w));assert(w);++wake_sources;return w;
}
static void wakeup_source_unregister(struct wakeup_source *w) { assert(w && !w->active && !locks);--wake_sources;free(w); }
static void __pm_stay_awake(struct wakeup_source *w) { assert(w && !w->active && locks==1);w->active=true;++wake_gets;event('W'); }
static void __pm_relax(struct wakeup_source *w) { assert(w && w->active && locks==1);w->active=false;++wake_puts;event('w'); }
static int agdsp_access_enable(void) {
    assert(lease->wakeup->active && lease->reserved[0] && lease->reserved[1] && locks==1);
    ++access_gets;event('A');if(!access_error || (access_error==-EBUSY && timeout_added_reference))++clock_refs;return access_error;
}
static int agdsp_access_disable(void) {
    assert(clock_refs==4 && pcm.open_mutex.held && locks==2);++access_puts;event('a');
    if(access_disable_error)return access_disable_error;--clock_refs;return 0;
}
static int verify_access_state(void *context,bool ours) {
    assert(context==&mcdt);
    assert(clock_refs==(ours?4:3) && locks==(ours?1:2));++verify_count;
    return verify_count==verify_failure?-EIO:0;
}
static int read_mcdt(void *context,struct vbc_mcdt_lease_state *state) {
    assert(context==&mcdt);
    assert(clock_refs==4 && locks>=1);++read_count;event('R');if(read_count==read_failure)return -EFAULT;*state=mcdt;if(read_count==2 && read_bad_selection==1)state->hardware_dma_route=0;if(read_count==2 && read_bad_selection==2)state->hardware_dma_ack=0;return 0;
}
static int mcdt_enable(unsigned channel,unsigned watermark) {
    assert(channel==1 && watermark==320 && clock_refs==4 && locks==1);++mcdt_enables;event('D');
    if(enable_result<=0) { if(enable_partial)mcdt.slot_reserved=1;return enable_result; }
    mcdt.dma_enabled=1;mcdt.dma_channel=1;mcdt.slot_reserved=1;mcdt.hardware_request_enabled=true;mcdt.hardware_dma_route=mcdt.hardware_dma_ack=1;return enable_result;
}
static void mcdt_disable(unsigned channel) {
    assert(channel==1 && clock_refs==4 && locks==2 && pcm.open_mutex.held);++mcdt_disables;event('d');
    if(!disable_stuck)memset(&mcdt,0,sizeof(mcdt));
}
static unsigned long mcdt_fifo(unsigned channel) { assert(channel==1 && clock_refs==4);return fifo_wrong?0x01490008UL:0x01490004UL; }
static void reset(void) {
    assert(!lease && !wake_sources && !card.card_dev.refs && !locks && !streams[0].runtime && !streams[1].runtime);
    memset(&card,0,sizeof(card));memset(&pcm,0,sizeof(pcm));memset(streams,0,sizeof(streams));memset(&foreign_stream,0,sizeof(foreign_stream));
    memset(&binding,0,sizeof(binding));memset(&mcdt,0,sizeof(mcdt));
    card.number=0;strcpy(card.id,"sprdphonesc2730");pcm.card=&card;pcm.device=6;strcpy(pcm.id,"FE_ST_VOIP (*)");mutex_init(&pcm.open_mutex);
    for(int i=0;i<2;i++){streams[i].pcm=&pcm;streams[i].stream=i;pcm.streams[i].substream=&streams[i];pcm.streams[i].substream_count=1;}
    binding.pcm_minor=11;binding.normal_hal_nonappend_verified=true;binding.attach=attach;binding.mcdt_enable=mcdt_enable;
    binding.mcdt_disable=mcdt_disable;binding.mcdt_fifo=mcdt_fifo;binding.read_mcdt=read_mcdt;
    binding.verify_access_state=verify_access_state;binding.state_context=&mcdt;
    lookup_missing=attach_error=attach_bad=read_failure=read_count=access_error=access_disable_error=enable_partial=disable_stuck=fifo_wrong=0;
    attached=released=access_gets=access_puts=mcdt_enables=mcdt_disables=wake_gets=wake_puts=0;
    allocation_error=wakeup_error=lock_busy=0;enable_result=6;attach_failure_stream=0;clock_refs=3;event_count=0;events[0]=0;
    timeout_added_reference=true;read_bad_selection=0;
    kernel_atomic=kernel_irq=0;
    verify_count=verify_failure=0;
}
static void created(void) { assert(vbc_voice_lease_create(&binding,&lease)==0 && lease && wake_sources==1); }
static int claim_lease(void) { unsigned uid=99;unsigned long fifo=99;release_required=true;int ret=vbc_voice_lease_claim(lease,&uid,&fifo,&release_required);
    assert(!locks);if(!ret)assert(uid==6 && fifo==0x01490004UL);else assert(!uid && !fifo);return ret; }
static void claimed(void) { created();assert(claim_lease()==0); }
static void destroyed(void) { assert(vbc_voice_lease_destroy(lease)==0);lease=NULL;assert(!wake_sources && !card.card_dev.refs && !locks && clock_refs==3); }
static void release_normal(void) { assert(vbc_voice_lease_release(lease)==0);destroyed(); }
static void simulated_recovery(void) {
    /* Fixture-only teardown of quarantined resources, not a release path. */
    assert(lease && lease->broken && vbc_voice_lease_destroy(lease)==-EBUSY && !locks);
    for(int i=0;i<2;i++)if(streams[i].runtime){free(streams[i].runtime->status);free(streams[i].runtime);streams[i].runtime=NULL;}
    free(lease->wakeup);free(lease);lease=NULL;wake_sources=0;card.card_dev.refs=0;clock_refs=3;
}
static int cases;
#define CASE(name) do { ++cases;reset(); } while(0)
'''

MAIN = r'''
static void foreign_release(struct snd_pcm_substream *s) { (void)s;abort(); }
static void foreign_private_free(struct snd_pcm_runtime *r) { (void)r;abort(); }
int main(void) {
    int i;
    CASE("full dual-FE and hardware lease");claimed();assert(attached==2 && released==0 && clock_refs==4 && mcdt_enables==1);
    assert(vbc_voice_lease_destroy(lease)==-EBUSY);release_normal();assert(released==2 && access_puts==1 && mcdt_disables==1 && wake_puts==1);
    assert(!strcmp(events,"LpcWARDRdRaCPwU"));
    CASE("NULL out");assert(vbc_voice_lease_create(&binding,NULL)==-EINVAL);
    CASE("NULL binding");assert(vbc_voice_lease_create(NULL,&lease)==-EINVAL && !lease);
    for(i=0;i<9;i++) {
        CASE("invalid fixed binding");switch(i){case 0:binding.pcm_minor=12;break;case 1:binding.normal_hal_nonappend_verified=false;break;
        case 2:binding.attach=NULL;break;case 3:binding.mcdt_enable=NULL;break;case 4:binding.mcdt_disable=NULL;break;case 5:binding.mcdt_fifo=NULL;break;case 6:binding.read_mcdt=NULL;break;case 7:binding.verify_access_state=NULL;break;case 8:binding.state_context=NULL;break;}
        assert(vbc_voice_lease_create(&binding,&lease)==-EINVAL && !wake_sources);
    }
    CASE("context allocation failure");allocation_error=1;assert(vbc_voice_lease_create(&binding,&lease)==-ENOMEM && !wake_sources);
    CASE("wake source allocation failure");wakeup_error=1;assert(vbc_voice_lease_create(&binding,&lease)==-ENOMEM && !wake_sources);
    CASE("unused lease destroy");created();destroyed();
    CASE("NULL claim context");unsigned uid;unsigned long fifo;assert(vbc_voice_lease_claim(NULL,&uid,&fifo,&release_required)==-EINVAL && !release_required);
    CASE("NULL claim outputs");created();assert(vbc_voice_lease_claim(lease,NULL,&fifo,&release_required)==-EINVAL && !lease->active && !release_required);destroyed();
    CASE("NULL claim ownership result");created();assert(vbc_voice_lease_claim(lease,&uid,&fifo,NULL)==-EINVAL && !lease->active);destroyed();
    CASE("lease mutex busy");created();lock_busy=1;assert(claim_lease()==-EBUSY && !lease->active);lock_busy=0;destroyed();
    CASE("duplicate claim cannot increase references or own existing lease");claimed();assert(claim_lease()==-EBUSY && !release_required && attached==2 && clock_refs==4);release_normal();
    CASE("minor missing");created();lookup_missing=1;assert(claim_lease()==-ENODEV && !attached);release_normal();
    for(i=0;i<6;i++) {
        CASE("wrong legacy identity or shutdown");created();switch(i){case 0:card.number=1;break;case 1:pcm.device=7;break;
        case 2:strcpy(card.id,"other");break;case 3:strcpy(pcm.id,"other");break;case 4:pcm.info_flags=SNDRV_PCM_INFO_HALF_DUPLEX;break;case 5:card.shutdown=1;break;}
        assert(claim_lease()==(i==5?-ENODEV:-ESTALE) && !attached && !access_gets);release_normal();
    }
    for(i=0;i<5;i++) {
        CASE("legacy stream already occupied or malformed");created();switch(i){case 0:streams[0].ref_count=1;break;case 1:streams[1].ref_count=1;break;
        case 2:pcm.streams[0].substream_count=2;break;case 3:streams[1].hw_opened=1;break;case 4:pcm.streams[0].substream_opened=1;break;}
        assert(claim_lease()==-EBUSY && !attached && !access_gets);release_normal();
    }
    for(i=0;i<2;i++) {CASE("partial attach failure unwinds only owned streams");created();attach_error=-ENOMEM;attach_failure_stream=i;
        assert(claim_lease()==-ENOMEM && release_required && attached==i && !access_gets);release_normal();assert(released==i);}
    CASE("positive attach return rejected");created();attach_error=1;assert(claim_lease()==-EIO);release_normal();
    for(i=1;i<=5;i++) {CASE("invalid attached state is retained");created();attach_bad=i;
        assert(claim_lease()==-EUCLEAN && !access_gets);assert(vbc_voice_lease_release(lease)==-EUCLEAN && !released);simulated_recovery();}
    CASE("defer errno alone cannot prove rollback ownership");created();access_error=-EPROBE_DEFER;assert(claim_lease()==-EPROBE_DEFER && clock_refs==3);
    assert(vbc_voice_lease_release(lease)==-EPROBE_DEFER && !access_puts && !released);simulated_recovery();
    CASE("access timeout cannot be identified by errno");created();access_error=-EBUSY;assert(claim_lease()==-EBUSY && clock_refs==4);
    assert(vbc_voice_lease_release(lease)==-EBUSY && !access_puts && !released);simulated_recovery();
    CASE("same access errno without reference increment");created();access_error=-EBUSY;timeout_added_reference=false;
    assert(claim_lease()==-EBUSY && clock_refs==3);assert(vbc_voice_lease_release(lease)==-EBUSY && !access_puts && !released);simulated_recovery();
    CASE("access partial MMIO failure must not decrement foreign refs");created();access_error=-EINVAL;assert(claim_lease()==-EINVAL && clock_refs==3);
    assert(vbc_voice_lease_release(lease)==-EINVAL && !access_puts && !released);simulated_recovery();
    CASE("unexpected positive access return");created();access_error=1;assert(claim_lease()==-EIO);assert(vbc_voice_lease_release(lease)==-EIO && !access_puts);simulated_recovery();
    CASE("initial MCDT metadata read fails");created();read_failure=1;assert(claim_lease()==-EFAULT && !mcdt_enables);release_normal();
    CASE("access state unconfirmed before MCDT access");created();verify_failure=1;assert(claim_lease()==-EIO && !mcdt_enables && !read_count);
    release_normal();assert(access_puts==1 && verify_count==2);
    for(i=0;i<5;i++) {
        CASE("other MCDT owner never disabled");created();switch(i){case 0:mcdt.interrupt_enabled=1;break;case 1:mcdt.dma_enabled=1;break;
        case 2:mcdt.slot_reserved=1;break;case 3:mcdt.hardware_request_enabled=true;break;case 4:mcdt.dma_channel=1;break;}
        assert(claim_lease()==-EBUSY && !mcdt_enables);release_normal();assert(!mcdt_disables && access_puts==1);
    }
    for(i=0;i<3;i++) {CASE("MCDT failed without modifying state");created();enable_result=i==0?0:i==1?-EBUSY:-1;
        assert(claim_lease()==(i==0?-EIO:enable_result));release_normal();assert(!mcdt_disables);}
    CASE("MCDT ambiguous partial allocation kept");created();enable_result=-EBUSY;enable_partial=1;assert(claim_lease()==-EBUSY);
    assert(vbc_voice_lease_release(lease)==-EBUSY && !mcdt_disables && !access_puts);simulated_recovery();
    CASE("wrong positive UID still owns and releases allocation");created();enable_result=7;assert(claim_lease()==-ESTALE);release_normal();assert(mcdt_disables==1);
    for(i=1;i<=2;i++) {CASE("wrong hardware selection rejected and rolled back");created();read_bad_selection=i;assert(claim_lease()==-ESTALE);release_normal();assert(mcdt_disables==1);}
    CASE("idle selection values do not imply occupied");created();mcdt.hardware_dma_route=7;mcdt.hardware_dma_ack=9;assert(!claim_lease());release_normal();
    CASE("wrong FIFO rejected and rolled back");created();fifo_wrong=1;assert(claim_lease()==-ESTALE);release_normal();
    CASE("post-enable read failure still releases own allocation");created();read_failure=2;assert(claim_lease()==-EFAULT);release_normal();assert(mcdt_disables==1);
    CASE("MCDT shutdown cannot be confirmed");claimed();disable_stuck=1;assert(vbc_voice_lease_release(lease)==-EIO && !access_puts && !released);
    assert(claim_lease()==-EIO && mcdt_enables==1);simulated_recovery();
    CASE("MCDT shutdown read fails");claimed();read_failure=3;assert(vbc_voice_lease_release(lease)==-EFAULT && !access_puts && !released);simulated_recovery();
    for(i=0;i<2;i++) {CASE("access release error retained");claimed();access_disable_error=i?1:-EINVAL;
        assert(vbc_voice_lease_release(lease)==(i?-EIO:-EINVAL) && !released && !wake_puts);simulated_recovery();}
    CASE("zero access release return still needs readback");claimed();verify_failure=2;
    assert(vbc_voice_lease_release(lease)==-EIO && access_puts==1 && clock_refs==3 && !released && !wake_puts);simulated_recovery();
    for(i=0;i<8;i++) {
        CASE("unexpected shadow user prevents hardware teardown");claimed();struct snd_pcm_substream *s=&streams[0];
        switch(i){case 0:s->ref_count=2;break;case 1:s->hw_opened=1;break;case 2:s->runtime->status->state=3;break;
        case 3:s->pcm_release=foreign_release;break;case 4:s->runtime->private_data=(void *)1;break;case 5:s->runtime->private_free=foreign_private_free;break;
        case 6:s->linked=1;break;case 7:s->mmap_count.counter=1;break;}
        assert(vbc_voice_lease_release(lease)==-EUCLEAN && !mcdt_disables && !access_puts && !released);simulated_recovery();
    }
    CASE("release inactive is idempotent");created();assert(vbc_voice_lease_release(lease)==0 && !access_puts);destroyed();
    CASE("NULL release");assert(vbc_voice_lease_release(NULL)==-EINVAL);
    CASE("NULL destroy");assert(vbc_voice_lease_destroy(NULL)==-EINVAL);
    for(i=0;i<2;i++) {
        CASE("create rejects nonprocess context");kernel_atomic=i==0;kernel_irq=i==1;
        assert(vbc_voice_lease_create(&binding,&lease)==-EWOULDBLOCK && !lease && !wake_sources);
    }
    for(i=0;i<2;i++) {
        CASE("claim rejects nonprocess context");created();kernel_atomic=i==0;kernel_irq=i==1;
        assert(claim_lease()==-EWOULDBLOCK && !lease->active && !attached);kernel_atomic=kernel_irq=0;destroyed();
    }
    for(i=0;i<2;i++) {
        CASE("release rejects nonprocess context without touching owners");claimed();kernel_atomic=i==0;kernel_irq=i==1;
        assert(vbc_voice_lease_release(lease)==-EWOULDBLOCK && !mcdt_disables && !access_puts);kernel_atomic=kernel_irq=0;release_normal();
    }
    for(i=0;i<2;i++) {
        CASE("destroy rejects nonprocess context");created();kernel_atomic=i==0;kernel_irq=i==1;
        assert(vbc_voice_lease_destroy(lease)==-EWOULDBLOCK && wake_sources==1);kernel_atomic=kernel_irq=0;destroyed();
    }
    printf("%d fixed voice lease ownership and failure scenarios passed\n",cases);return 0;
}
'''


class VoiceLeaseTests(unittest.TestCase):
    def test_real_lease(self):
        directory = Path(__file__).resolve().parent
        code = PRELUDE
        for name in ("vbc_voice_lease.h", "vbc_voice_lease.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        code += HARNESS + MAIN
        with tempfile.TemporaryDirectory(prefix="esim-voice-lease-") as tmp:
            source, binary = Path(tmp) / "test.c", Path(tmp) / "test"
            source.write_text(code)
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-fsanitize=address,undefined", "-g", str(source), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
