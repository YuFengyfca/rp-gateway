#!/usr/bin/env python3
"""Exercise the real PCM frontend C using simulated ALSA/workqueue/backend APIs.

This does not load a module, allocate real DMA, connect a phone, or prove DSP
support. Lock-order assertions and injected callback failures test frontend
lifetime rules; real kernel concurrency and hardware binding need separate proof.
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
#include <limits.h>
#include <assert.h>
#ifndef EBADFD
#define EBADFD 77
#endif
typedef uint16_t u16;
typedef uint32_t u32;
typedef int32_t s32;
typedef unsigned long snd_pcm_uframes_t;
#define __packed __attribute__((packed))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,v) ((x)=(v))
#define smp_load_acquire(p) (*(p))
#define smp_store_release(p,v) (*(p)=(v))
#define time_after(a,b) ((long)((b)-(a)) < 0)
#define time_after_eq(a,b) ((long)((a)-(b)) >= 0)
#define msecs_to_jiffies(x) ((unsigned long)(x))
#define container_of(p,t,m) ((t *)((char *)(p)-offsetof(t,m)))
static unsigned long jiffies;
static int locked, stream_locked, atomic_context;
struct mutex { int held; };
static void mutex_init(struct mutex *m) { m->held=0; }
static void mutex_lock(struct mutex *m) {
    assert(!atomic_context && !m->held && !stream_locked);
    m->held=1; ++locked;
}
static void mutex_unlock(struct mutex *m) {
    assert(m->held); m->held=0; --locked;
}
struct work_struct { int unused; };
struct delayed_work {
    struct work_struct work;
    void (*fn)(struct work_struct *);
    int pending;
};
#define to_delayed_work(w) container_of(w,struct delayed_work,work)
#define INIT_DELAYED_WORK(d,f) ((d)->fn=(f))
static void *system_wq;
static int schedule_delayed_work(struct delayed_work *w,unsigned long delay) {
    (void)delay; w->pending=1; return 1;
}
static int mod_delayed_work(void *q,struct delayed_work *w,unsigned long d) {
    (void)q; return schedule_delayed_work(w,d);
}
static int cancel_delayed_work_sync(struct delayed_work *w) {
    assert(!locked && !atomic_context); w->pending=0; return 1;
}
static int flush_delayed_work(struct delayed_work *w) {
    assert(!locked && !atomic_context);
    if(w->pending) { w->pending=0; w->fn(&w->work); }
    return 1;
}
struct device { int refs; };
struct module { int unused; };
static struct device *get_device(struct device *d) { ++d->refs; return d; }
static void put_device(struct device *d) { assert(d->refs>0); --d->refs; }
static size_t test_strlcpy(char *d,const char *s,size_t n) {
    size_t len=strlen(s); if(n) { size_t k=len<n-1?len:n-1; memcpy(d,s,k); d[k]=0; }
    return len;
}
#define strlcpy test_strlcpy
#define SNDRV_PCM_STREAM_PLAYBACK 0
#define SNDRV_PCM_STREAM_CAPTURE 1
#define SNDRV_PCM_TRIGGER_START 1
#define SNDRV_PCM_TRIGGER_STOP 0
#define SNDRV_PCM_TRIGGER_SUSPEND 5
#define SNDRV_PCM_STATE_XRUN 4
#define SNDRV_PCM_POS_XRUN ULONG_MAX
#define SNDRV_PCM_INFO_INTERLEAVED 1
#define SNDRV_PCM_INFO_BLOCK_TRANSFER 2
#define SNDRV_PCM_FMTBIT_S16_LE 4
#define SNDRV_PCM_RATE_16000 8
#define SNDRV_PCM_FORMAT_S16_LE 2
#define SNDRV_PCM_ACCESS_RW_INTERLEAVED 3
#define SNDRV_PCM_HW_PARAM_PERIODS 4
struct snd_pcm_hardware {
    unsigned long info,formats,rates,rate_min,rate_max,channels_min,channels_max;
    unsigned long buffer_bytes_max,period_bytes_min,period_bytes_max;
    unsigned long periods_min,periods_max;
};
struct snd_pcm_hw_params { unsigned rate,channels,format,access,period_bytes,periods,buffer_bytes; };
#define params_rate(p) ((p)->rate)
#define params_channels(p) ((p)->channels)
#define params_format(p) ((p)->format)
#define params_access(p) ((p)->access)
#define params_period_bytes(p) ((p)->period_bytes)
#define params_periods(p) ((p)->periods)
#define params_buffer_bytes(p) ((p)->buffer_bytes)
struct snd_pcm_substream;
struct snd_pcm_ops {
    int (*open)(struct snd_pcm_substream *);
    int (*close)(struct snd_pcm_substream *);
    int (*ioctl)(struct snd_pcm_substream *,unsigned int,void *);
    int (*hw_params)(struct snd_pcm_substream *,struct snd_pcm_hw_params *);
    int (*hw_free)(struct snd_pcm_substream *);
    int (*prepare)(struct snd_pcm_substream *);
    int (*trigger)(struct snd_pcm_substream *,int);
    snd_pcm_uframes_t (*pointer)(struct snd_pcm_substream *);
};
struct snd_pcm_runtime {
    struct snd_pcm_hardware hw;
    void *private_data,*dma_area;
    size_t dma_bytes,buffer_size;
};
struct snd_card {
    void *private_data;
    void (*private_free)(struct snd_card *);
    char driver[16],shortname[32],longname[80];
};
struct snd_pcm { void *private_data; const struct snd_pcm_ops *ops; };
struct snd_pcm_substream { struct snd_pcm *pcm; struct snd_pcm_runtime *runtime; int stream; };
static struct snd_card *test_card;
static struct snd_pcm *test_alsa;
static struct snd_pcm_substream *test_stream;
static int new_error,pcm_new_error,register_error,constraint_result,disconnected,alsa_running,stream_linked,group_stops;
static int snd_card_new(struct device *d,int idx,const char *id,struct module *o,
                        int extra,struct snd_card **out) {
    (void)d;(void)idx;(void)id;(void)o;
    if(new_error) return new_error;
    *out=calloc(1,sizeof(**out)+(size_t)extra); assert(*out);
    (*out)->private_data=(*out)+1; test_card=*out; return 0;
}
static int snd_pcm_new(struct snd_card *c,const char *id,int n,int p,int r,struct snd_pcm **out) {
    (void)c;(void)id;(void)n;assert(p==1 && r==0);
    if(pcm_new_error) return pcm_new_error;
    *out=calloc(1,sizeof(**out)); assert(*out);test_alsa=*out;return 0;
}
static void snd_pcm_set_ops(struct snd_pcm *p,int stream,const struct snd_pcm_ops *ops) {
    assert(stream==0);p->ops=ops;
}
static int snd_card_register(struct snd_card *c) { assert(c==test_card);return register_error; }
static int snd_card_disconnect(struct snd_card *c) { assert(c==test_card);++disconnected;return 0; }
static int snd_card_free(struct snd_card *c) {
    assert(!locked);
    if(test_stream && test_stream->runtime->private_data) {
        test_alsa->ops->hw_free(test_stream);
        test_alsa->ops->close(test_stream);
    }
    if(c->private_free) c->private_free(c);
    free(test_alsa);test_alsa=NULL;free(c);test_card=NULL;return 0;
}
static int snd_pcm_hw_constraint_integer(struct snd_pcm_runtime *r,int p) {
    (void)r;assert(p==4);return constraint_result;
}
static int snd_pcm_lib_ioctl(struct snd_pcm_substream *s,unsigned int c,void *a) {
    (void)s;(void)c;(void)a;return 0;
}
#define snd_pcm_stream_lock_irqsave(s,f) do { (void)(s);(f)=0;assert(!stream_locked);stream_locked=1;atomic_context=1; } while(0)
#define snd_pcm_stream_unlock_irqrestore(s,f) do { (void)(s);(void)(f);assert(stream_locked);stream_locked=0;atomic_context=0; } while(0)
static int snd_pcm_stream_linked(struct snd_pcm_substream *s) { (void)s;assert(stream_locked);return stream_linked; }
static int snd_pcm_stop(struct snd_pcm_substream *s,int state) {
    assert(stream_locked && state==SNDRV_PCM_STATE_XRUN);++group_stops;
    if(alsa_running) { s->pcm->ops->trigger(s,SNDRV_PCM_TRIGGER_STOP);alsa_running=0; }
    return 0; /* Actual ALSA stop intentionally ignores driver STOP errors. */
}
'''

HARNESS = r'''
static struct device parent;
static struct module owner;
static struct mutex ipc;
static struct snd_pcm_substream stream;
static struct snd_pcm_runtime runtime;
static struct vbc_voice_pcm_backend backend;
static struct vbc_voice_wire wire;
static int active_state,acquire_error,params_error,prepare_error,start_error,stop_error,free_error,release_error;
static int enable_error,disable_error,enable_attempted,bad_buffer;
static unsigned long acquire_delay,params_delay,prepare_delay,enable_delay;
static int acquires,releases,params_calls,prepares,starts,stops,frees,enables,disables;
static unsigned long dma_position;
static char dma_buffer[5120];
static char events[512];static size_t event_count;
static void event(char c) { assert(event_count<sizeof(events)-1);events[event_count++]=c;events[event_count]=0; }
static int read_header(struct vbc_voice_ipc_header *h) { *h=wire.expected;return 0; }
static int active(void) { assert(!atomic_context);return active_state; }
static int copy_parameter(void *p,size_t n) { (void)p;(void)n;abort(); }
static int submit(u16 c,u32 cmd,u32 p0,u32 p1,u32 p2,s32 p3) {
    (void)c;(void)cmd;(void)p0;(void)p1;(void)p2;(void)p3;abort();
}
int vbc_voice_mix_try_set(const struct vbc_voice_wire *w,bool enable,struct vbc_voice_wire_result *r) {
    assert(locked && !atomic_context && w->voice_active==active);
    memset(r,0,sizeof(*r));
    if(enable) { ++enables;event('E');jiffies+=enable_delay;r->enable_may_have_reached_dsp=enable_attempted;return enable_error; }
    ++disables;event('D');return disable_error;
}
static void check(void *c,struct snd_pcm_substream *s) { assert(c==&parent && s==&stream); }
static int acquire(void *c,struct snd_pcm_substream *s) { check(c,s);assert(locked);++acquires;event('A');jiffies+=acquire_delay;return acquire_error; }
static int hw_params(void *c,struct snd_pcm_substream *s,struct snd_pcm_hw_params *p) {
    check(c,s);assert(locked);++params_calls;event('H');
    jiffies+=params_delay;
    if(!params_error) {
        runtime.dma_area=bad_buffer==1?NULL:dma_buffer;
        runtime.dma_bytes=bad_buffer==2?1:p->buffer_bytes;
        runtime.buffer_size=p->buffer_bytes/2;
    }
    return params_error;
}
static int prepare(void *c,struct snd_pcm_substream *s) { check(c,s);assert(locked);++prepares;event('P');jiffies+=prepare_delay;return prepare_error; }
static int trigger(void *c,struct snd_pcm_substream *s,int cmd) {
    check(c,s);
    if(cmd==SNDRV_PCM_TRIGGER_START) { ++starts;event('S');return start_error; }
    assert(cmd==SNDRV_PCM_TRIGGER_STOP);++stops;event('T');return stop_error;
}
static unsigned long pointer(void *c,struct snd_pcm_substream *s) { check(c,s);return dma_position; }
static int hw_free(void *c,struct snd_pcm_substream *s) {
    check(c,s);assert(locked);++frees;event('F');runtime.dma_area=NULL;runtime.dma_bytes=0;return free_error;
}
static int release(void *c,struct snd_pcm_substream *s) { check(c,s);assert(locked);++releases;event('R');return release_error; }
static struct snd_pcm_hw_params valid_params(void) {
    struct snd_pcm_hw_params p={16000,1,SNDRV_PCM_FORMAT_S16_LE,SNDRV_PCM_ACCESS_RW_INTERLEAVED,640,4,2560};return p;
}
static void reset(void) {
    assert(!test_card && !test_alsa && !parent.refs && !locked && !stream_locked);
    memset(&stream,0,sizeof(stream));memset(&runtime,0,sizeof(runtime));
    memset(&backend,0,sizeof(backend));memset(&wire,0,sizeof(wire));
    jiffies=1000;new_error=pcm_new_error=register_error=constraint_result=disconnected=alsa_running=stream_linked=group_stops=0;
    active_state=1;acquire_error=params_error=prepare_error=start_error=stop_error=free_error=release_error=0;
    enable_error=disable_error=bad_buffer=0;enable_attempted=1;
    acquire_delay=params_delay=prepare_delay=enable_delay=0;
    acquires=releases=params_calls=prepares=starts=stops=frees=enables=disables=0;dma_position=0;
    event_count=0;events[0]=0;
    backend.context=&parent;backend.acquire=acquire;backend.hw_params=hw_params;backend.prepare=prepare;
    backend.trigger=trigger;backend.pointer=pointer;backend.hw_free=hw_free;backend.release=release;
    wire.ipc_lock=&ipc;wire.read_header=read_header;wire.voice_active=active;wire.copy_parameter=copy_parameter;wire.submit=submit;
    stream.runtime=&runtime;test_stream=&stream;
}
static struct vbc_voice_pcm *registered(void) {
    struct vbc_voice_pcm *p=NULL;
    assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies+60000,&p)==0);
    assert(p && parent.refs==1);stream.pcm=test_alsa;return p;
}
static void opened(struct vbc_voice_pcm *p) { assert(vbc_pcm_open(&stream)==0 && p->stream==&stream); }
static void configured(struct vbc_voice_pcm *p) {
    struct snd_pcm_hw_params args=valid_params();opened(p);assert(vbc_pcm_hw_params(&stream,&args)==0 && p->configured);
}
static void prepared(struct vbc_voice_pcm *p) { configured(p);assert(vbc_pcm_prepare(&stream)==0 && p->ready); }
static int atomic_trigger(int cmd) {
    int r;atomic_context=1;stream_locked=1;r=vbc_pcm_trigger(&stream,cmd);stream_locked=0;atomic_context=0;
    if(cmd==SNDRV_PCM_TRIGGER_START && !r) alsa_running=1;
    if(cmd==SNDRV_PCM_TRIGGER_STOP && !r) alsa_running=0;
    return r;
}
static void guard_once(struct vbc_voice_pcm *p) { p->guard.pending=0;vbc_pcm_guard(&p->guard.work); }
static int done(struct vbc_voice_pcm *p) { int r=vbc_voice_pcm_unregister(p);assert(!test_card && !parent.refs && !locked);return r; }
static int cases;
#define CASE(name) do { ++cases;reset(); } while(0)

int main(void) {
    struct vbc_voice_pcm *p;
    struct snd_pcm_hw_params args;
    int i;
    CASE("full open/configure/start/stop/free/close");p=registered();prepared(p);
    assert(atomic_trigger(SNDRV_PCM_TRIGGER_START)==0 && p->running);
    guard_once(p);assert(p->guard.pending && !disables);
    assert(atomic_trigger(SNDRV_PCM_TRIGGER_STOP)==0);guard_once(p);
    assert(!p->ready && !p->running && disables==1);
    assert(vbc_pcm_hw_free(&stream)==0 && frees==1);
    assert(vbc_pcm_close(&stream)==0 && releases==1);
    assert(done(p)==0 && !strcmp(events,"AHPESTDFR"));

    CASE("NULL out");assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies+1,NULL)==-EINVAL);
    CASE("NULL parent");p=(void *)1;assert(vbc_voice_pcm_register(NULL,&owner,&wire,&backend,jiffies+1,&p)==-EINVAL && !p);
    CASE("NULL owner");assert(vbc_voice_pcm_register(&parent,NULL,&wire,&backend,jiffies+1,&p)==-EINVAL);
    CASE("NULL wire");assert(vbc_voice_pcm_register(&parent,&owner,NULL,&backend,jiffies+1,&p)==-EINVAL);
    CASE("NULL backend");assert(vbc_voice_pcm_register(&parent,&owner,&wire,NULL,jiffies+1,&p)==-EINVAL);
    for(i=0;i<7;i++) {
        CASE("missing backend callback");
        switch(i) {case 0:backend.acquire=NULL;break;case 1:backend.hw_params=NULL;break;case 2:backend.prepare=NULL;break;
            case 3:backend.trigger=NULL;break;case 4:backend.pointer=NULL;break;case 5:backend.hw_free=NULL;break;case 6:backend.release=NULL;break;}
        assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies+1,&p)==-EINVAL);
    }
    CASE("expired registration");assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies,&p)==-ETIME);
    CASE("oversized registration");assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies+60001,&p)==-ETIME);
    CASE("card allocation failure");new_error=-ENOMEM;assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies+1,&p)==-ENOMEM && !parent.refs);
    CASE("PCM allocation failure");pcm_new_error=-ENOMEM;assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies+1,&p)==-ENOMEM && !parent.refs && !test_card);
    CASE("card registration failure");register_error=-EIO;assert(vbc_voice_pcm_register(&parent,&owner,&wire,&backend,jiffies+1,&p)==-EIO && !parent.refs && !test_card);
    CASE("expired open");p=registered();jiffies=p->expires;assert(vbc_pcm_open(&stream)==-ETIME && !acquires);assert(done(p)==0);
    CASE("inactive open");p=registered();active_state=0;assert(vbc_pcm_open(&stream)==-EPERM && !acquires);assert(done(p)==0);
    CASE("unknown open");p=registered();active_state=-EIO;assert(vbc_pcm_open(&stream)==-EPERM && !acquires);assert(done(p)==0);
    CASE("capture refused");p=registered();stream.stream=1;assert(vbc_pcm_open(&stream)==-EPERM && !acquires);assert(done(p)==0);
    CASE("second open refused");p=registered();opened(p);assert(vbc_pcm_open(&stream)==-EBUSY && acquires==1);assert(done(p)==0);
    CASE("positive integer constraint is success");p=registered();constraint_result=1;opened(p);assert(done(p)==0);
    CASE("constraint failure");p=registered();constraint_result=-EINVAL;assert(vbc_pcm_open(&stream)==-EINVAL && !acquires);assert(done(p)==0);
    CASE("partial acquire failure");p=registered();acquire_error=-EBUSY;assert(vbc_pcm_open(&stream)==-EBUSY && releases==1 && !p->stream);assert(done(p)==0);
    CASE("acquire returns after expiry");p=registered();acquire_delay=60000;assert(vbc_pcm_open(&stream)==-ETIME && releases==1 && !p->stream);assert(done(p)==0);
    CASE("positive acquire failure");p=registered();acquire_error=1;assert(vbc_pcm_open(&stream)==-EIO && releases==1);assert(done(p)==0);
    CASE("partial acquire release failure poisons card");p=registered();acquire_error=-EBUSY;release_error=-EIO;
    assert(vbc_pcm_open(&stream)==-EBUSY && releases==1);assert(vbc_pcm_open(&stream)==-EIO && acquires==1);assert(done(p)==-EIO);
    for(i=0;i<8;i++) {
        CASE("format/size rejected before backend");p=registered();opened(p);args=valid_params();
        switch(i) {case 0:args.rate=8000;break;case 1:args.channels=2;break;case 2:args.format=9;break;
            case 3:args.access=0;break;case 4:args.period_bytes=320;break;case 5:args.periods=1;break;
            case 6:args.periods=9;break;case 7:args.buffer_bytes=1;break;}
        assert(vbc_pcm_hw_params(&stream,&args)==-EINVAL && !params_calls);assert(done(p)==0);
    }
    CASE("partial configure failure freed once");p=registered();opened(p);params_error=-ENOMEM;args=valid_params();
    assert(vbc_pcm_hw_params(&stream,&args)==-ENOMEM && frees==1 && !p->configured);assert(done(p)==0 && frees==1);
    CASE("positive configure failure");p=registered();opened(p);params_error=1;args=valid_params();
    assert(vbc_pcm_hw_params(&stream,&args)==-EIO && frees==1);assert(done(p)==0);
    CASE("configure returns after expiry");p=registered();opened(p);params_delay=60000;args=valid_params();
    assert(vbc_pcm_hw_params(&stream,&args)==-ETIME && frees==1 && !p->configured);assert(done(p)==0);
    for(i=1;i<=2;i++) {
        CASE("invalid backend buffer");p=registered();opened(p);bad_buffer=i;args=valid_params();
        assert(vbc_pcm_hw_params(&stream,&args)==-EIO && frees==1 && !p->configured);assert(done(p)==0);
    }
    CASE("call ended before configure");p=registered();opened(p);active_state=0;args=valid_params();
    assert(vbc_pcm_hw_params(&stream,&args)==-EPERM && !params_calls);assert(done(p)==0);
    CASE("prepare before configuration");p=registered();opened(p);assert(vbc_pcm_prepare(&stream)==-EBADFD && !enables);assert(done(p)==0);
    CASE("prepare backend failure");p=registered();configured(p);prepare_error=-EIO;assert(vbc_pcm_prepare(&stream)==-EIO && !enables);assert(done(p)==0);
    CASE("prepare returns after expiry");p=registered();configured(p);prepare_delay=60000;assert(vbc_pcm_prepare(&stream)==-ETIME && !enables);assert(done(p)==0);
    CASE("enable returns after stream expiry");p=registered();configured(p);enable_delay=10000;
    assert(vbc_pcm_prepare(&stream)==-ETIME && enables==1 && disables==1 && !p->ready);assert(done(p)==0);
    CASE("enable fails before send");p=registered();configured(p);enable_error=-EBUSY;enable_attempted=0;
    assert(vbc_pcm_prepare(&stream)==-EBUSY && !disables && !p->ready);assert(done(p)==0);
    CASE("enable attempted then failed");p=registered();configured(p);enable_error=-EIO;
    assert(vbc_pcm_prepare(&stream)==-EIO && disables==1 && !p->ready);assert(done(p)==0);
    CASE("failed enable cleanup blocks retry");p=registered();configured(p);enable_error=-EIO;disable_error=-EBUSY;
    assert(vbc_pcm_prepare(&stream)==-EIO && disables==1 && p->mix_uncertain);
    assert(vbc_pcm_prepare(&stream)==-EBUSY && enables==1);assert(done(p)==-EBUSY);
    CASE("START without prepare");p=registered();configured(p);assert(atomic_trigger(1)==-EPIPE && !starts);assert(done(p)==0);
    CASE("pause/resume unsupported");p=registered();prepared(p);assert(atomic_trigger(9)==-EINVAL && !starts);assert(done(p)==0);
    CASE("suspend stops and requires prepare");p=registered();prepared(p);assert(atomic_trigger(1)==0);
    assert(atomic_trigger(SNDRV_PCM_TRIGGER_SUSPEND)==0 && !p->running && !p->ready);guard_once(p);
    assert(disables==1 && atomic_trigger(1)==-EPIPE);assert(done(p)==0);
    CASE("deadline before START");p=registered();prepared(p);jiffies=p->stream_expires;assert(atomic_trigger(1)==-EPIPE && !starts);guard_once(p);assert(disables==1);assert(done(p)==0);
    CASE("failed START with ALSA still PREPARED");p=registered();prepared(p);start_error=-EIO;
    assert(atomic_trigger(1)==-EIO && p->running && !alsa_running);guard_once(p);
    assert(stops==1 && !p->running && disables==1);assert(done(p)==-EIO);
    CASE("failed STOP fallback");p=registered();prepared(p);assert(atomic_trigger(1)==0);stop_error=-EIO;
    assert(atomic_trigger(0)==-EIO);stop_error=0;guard_once(p);assert(stops>=2 && !p->running && disables==1);assert(done(p)==-EIO);
    CASE("call ends during stream");p=registered();prepared(p);assert(atomic_trigger(1)==0);active_state=0;guard_once(p);
    assert(!p->running && !p->ready && stops==1 && disables==1);assert(done(p)==0);
    CASE("unknown call state during stream");p=registered();prepared(p);assert(atomic_trigger(1)==0);active_state=-EIO;guard_once(p);
    assert(!p->running && disables==1);assert(done(p)==0);
    CASE("stream ten second deadline");p=registered();prepared(p);assert(p->stream_expires==jiffies+10000);assert(atomic_trigger(1)==0);
    jiffies+=10000;guard_once(p);assert(!p->running && disables==1);assert(done(p)==0);
    CASE("card deadline caps stream");p=registered();configured(p);jiffies=p->expires-500;assert(vbc_pcm_prepare(&stream)==0 && p->stream_expires==p->expires);assert(done(p)==0);
    CASE("jiffies wrap does not extend stream");jiffies=ULONG_MAX-20000;p=registered();prepared(p);
    assert(p->stream_expires==jiffies+10000);assert(done(p)==0);
    CASE("prepare while running keeps guard");p=registered();prepared(p);assert(atomic_trigger(1)==0);
    assert(vbc_pcm_prepare(&stream)==-EBUSY && p->guard.pending && disables==0);assert(done(p)==0);
    CASE("pointer clamps invalid position");p=registered();configured(p);dma_position=runtime.buffer_size;
    assert(vbc_pcm_pointer(&stream)==SNDRV_PCM_POS_XRUN);dma_position=17;assert(vbc_pcm_pointer(&stream)==17);assert(done(p)==0);
    CASE("pointer never calls backend after free");p=registered();configured(p);assert(vbc_pcm_hw_free(&stream)==0);dma_position=17;assert(vbc_pcm_pointer(&stream)==0);assert(done(p)==0);
    CASE("hw_free joins guard before DMA memory release");p=registered();prepared(p);assert(atomic_trigger(1)==0);
    assert(vbc_pcm_hw_free(&stream)==0 && !p->guard.pending);assert(strstr(events,"STDF"));assert(done(p)==0);
    CASE("cleanup free failure blocks reopen");p=registered();configured(p);free_error=-EIO;
    assert(vbc_pcm_close(&stream)==-EIO && releases==1);assert(vbc_pcm_open(&stream)==-EIO && acquires==1);assert(done(p)==-EIO);
    CASE("unregister captures final close fault");p=registered();configured(p);release_error=-EIO;assert(done(p)==-EIO && releases==1);
    CASE("unregister stops running stream");p=registered();prepared(p);assert(atomic_trigger(1)==0);assert(done(p)==0 && stops==1 && disables==1 && releases==1);
    CASE("linked stream cannot start");p=registered();prepared(p);stream_linked=1;assert(atomic_trigger(1)==-EPIPE && !starts);assert(done(p)==0);
    CASE("link after start stops only own DMA");p=registered();prepared(p);assert(atomic_trigger(1)==0);stream_linked=1;guard_once(p);
    assert(!p->running && !group_stops && stops==1 && disables==1);assert(done(p)==-EXDEV);
    CASE("no file opened during unregister");p=registered();assert(done(p)==0 && !acquires && !disables);
    CASE("NULL unregister");assert(vbc_voice_pcm_unregister(NULL)==-EINVAL);
    printf("%d PCM frontend lifecycle and failure scenarios passed\n",cases);
    return 0;
}
'''


class PcmFrontendTests(unittest.TestCase):
    def assemble(self, names):
        directory = Path(__file__).resolve().parent
        code = PRELUDE + '\n' + (directory/'voice_session_limits.h').read_text()
        for name in names:
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        return code

    def run_code(self, code):
        with tempfile.TemporaryDirectory(prefix="esim-pcm-test-") as tmp:
            source = Path(tmp) / "test.c"
            binary = Path(tmp) / "test"
            source.write_text(code)
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-fsanitize=address,undefined", "-g", str(source), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())

    def test_real_frontend(self):
        self.run_code(self.assemble(("vbc_voice_wire.h", "vbc_voice_pcm.h", "vbc_voice_pcm.c")) + HARNESS)

    def test_call_profile_survives_short_deadlines_and_stops_on_hangup(self):
        code='#define ORIGINAL_SIM_CALL_SESSION\n'+self.assemble(("vbc_voice_wire.h","vbc_voice_pcm.h","vbc_voice_pcm.c"))
        prefix=HARNESS[:HARNESS.index('int main(void)')].replace('jiffies+60000','jiffies+VOICE_PROFILE_ENDPOINT_MS')
        self.run_code(code+prefix+r'''
int main(void) {
    struct vbc_voice_pcm *p;
    CASE("call survives old ten/sixty second deadlines");p=registered();prepared(p);
    assert(atomic_trigger(SNDRV_PCM_TRIGGER_START)==0);
    jiffies+=10000;guard_once(p);assert(p->running && p->ready && !disables);
    jiffies+=60000;guard_once(p);assert(p->running && p->ready && !disables);
    assert(runtime.dma_bytes==2560);
    active_state=0;guard_once(p);assert(!p->running && !p->ready && stops==1 && disables==1);
    assert(done(p)==0);
    CASE("call guard expires without extending itself");p=registered();prepared(p);
    assert(atomic_trigger(SNDRV_PCM_TRIGGER_START)==0);
    jiffies=p->stream_expires;guard_once(p);assert(!p->running && disables==1);assert(done(p)==0);
    printf("Call profile sustained clock, fixed ring, hangup and maximum duration passed\n");return 0;
}
''')

    def test_frontend_with_real_wire(self):
        code = self.assemble(("vbc_voice_wire.h", "vbc_voice_pcm.h"))
        code += r'''
typedef uint16_t __le16;
#define BUILD_BUG_ON(x) _Static_assert(!(x), "wire invariant")
#define cpu_to_le16(x) (x)
_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "little endian host");
static int in_atomic(void) { return atomic_context; }
static int irqs_disabled(void) { return atomic_context; }
static int enable_error, enable_attempted;
static bool wire_payload_enable;
static int mutex_trylock(struct mutex *m) {
    assert(!atomic_context && !stream_locked && !m->held);
    if(enable_error && !enable_attempted) return 0;
    m->held=1; ++locked; return 1;
}
'''
        directory = Path(__file__).resolve().parent
        for name in ("vbc_voice_wire.c", "vbc_voice_pcm.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        harness = HARNESS
        # Remove only the fake wire function; compile the production function.
        start = harness.index("int vbc_voice_mix_try_set(")
        end = harness.index("static void check(", start)
        harness = harness[:start] + harness[end:]
        start = harness.index("static int copy_parameter(")
        end = harness.index("static void check(", start)
        harness = harness[:start] + r'''
static int copy_parameter(void *p,size_t bytes) {
    const unsigned char *b=p;
    assert(ipc.held && locked==2 && bytes==4);
    assert((b[0]==0 || b[0]==1) && b[1]==0 && b[2]==1 && b[3]==0);
    wire_payload_enable=b[0];
    if(wire_payload_enable) { ++enables;event('E');jiffies+=enable_delay; }
    else { ++disables;event('D'); }
    return 0;
}
static int submit(u16 channel,u32 command,u32 p0,u32 p1,u32 p2,s32 p3) {
    assert(ipc.held && locked==2 && channel==0 && command==9 && p0==39);
    assert(p1==UINT32_MAX && p2==wire.expected.physical_address && p3==0);
    return wire_payload_enable?enable_error:disable_error;
}
''' + harness[end:]
        harness = harness.replace("wire.ipc_lock=&ipc;", """wire.expected.virtual_address=0xffffff8001000000UL;
    wire.expected.physical_address=0x90000000UL;wire.expected.bytes=1024;
    wire.ipc_lock=&ipc;""")
        harness = harness.replace("PCM frontend lifecycle and failure scenarios passed", "PCM frontend + real wire integration scenarios passed")
        self.run_code(code + harness)


if __name__ == "__main__":
    unittest.main()
