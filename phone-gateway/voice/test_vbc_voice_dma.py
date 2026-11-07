#!/usr/bin/env python3
"""Run actual DMA adapter C against faulting host-only DMA/memory callbacks.

No phone, kernel registration or real DMA is used. The real lease/quiesce
binding remains unimplemented; these tests exercise only its caller contract.
"""
from pathlib import Path
import ast
import re
import subprocess
import tempfile
import unittest


DMA_PRELUDE = r'''
typedef int dma_cookie_t;
typedef uint64_t dma_addr_t;
typedef uint64_t phys_addr_t;
#define U32_MAX UINT32_MAX
#define GFP_KERNEL 0
#define ALIGN(n,a) (((n)+(a)-1)&~((a)-1))
#define BUILD_BUG_ON(x) _Static_assert(!(x), "DMA invariant")
#define dma_wmb() __sync_synchronize()
#define IS_ERR(p) ((uintptr_t)(p)>=(uintptr_t)-4095)
#define IS_ERR_OR_NULL(p) (!(p)||IS_ERR(p))
#define PTR_ERR(p) ((int)(intptr_t)(p))
#define ERR_PTR(n) ((void *)(intptr_t)(n))
#define SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP 1
#define DMA_SLAVE_BUSWIDTH_4_BYTES 4
#define SPRD_DMA_FRAG_REQ 0
#define SPRD_DMA_TRANS_INT 4
#define SPRD_DMA_FLAGS(c,t,r,i) (((c)<<24)|((t)<<16)|((r)<<8)|(i))
enum { DDR32=5 };
typedef struct { int held; } spinlock_t;
#define spin_lock_init(l) ((l)->held=0)
static int dma_locked;
typedef struct { int unused; } wait_queue_head_t;
static void (*wait_hook)(void);
static int module_refs,module_get_error,wakeups;
static int try_module_get(struct module *owner) { assert(owner);if(module_get_error)return 0;++module_refs;return 1; }
static void module_put(struct module *owner) { assert(owner && module_refs>0);--module_refs; }
static void init_waitqueue_head(wait_queue_head_t *q) { q->unused=0; }
#define wait_event(q,condition) do { (void)(q);assert(!dma_locked);if(!(condition)){assert(wait_hook);wait_hook();}assert(condition); } while(0)
static void wake_up(wait_queue_head_t *q) { (void)q;assert(!dma_locked);++wakeups; }
#define spin_lock_irqsave(l,f) do { (f)=0; assert(!(l)->held); (l)->held=1; ++dma_locked; } while(0)
#define spin_unlock_irqrestore(l,f) do { (void)(f); assert((l)->held); (l)->held=0; --dma_locked; } while(0)
struct scatterlist { dma_addr_t address; unsigned length; };
#define sg_dma_address(s) ((s)->address)
#define sg_dma_len(s) ((s)->length)
static void sg_init_table(struct scatterlist *s,unsigned n) { memset(s,0,n*sizeof(*s)); }
enum dma_transfer_direction { DMA_MEM_TO_DEV=1 };
enum dma_status { DMA_COMPLETE=0,DMA_IN_PROGRESS=1,DMA_ERROR=3 };
struct dma_tx_state { u32 residue; };
struct dma_slave_config {
    enum dma_transfer_direction direction;
    dma_addr_t src_addr,dst_addr;
    unsigned src_addr_width,dst_addr_width,src_maxburst,step,slave_id;
};
struct sprd_dma_linklist { unsigned long virt_addr; phys_addr_t phy_addr,wrap_ptr; };
struct dma_chan;
struct dma_async_tx_descriptor {
    struct dma_chan *chan;
    dma_cookie_t (*tx_submit)(struct dma_async_tx_descriptor *);
    void (*callback)(void *);
    void *callback_param;
};
struct dma_device {
    int (*device_config)(struct dma_chan *,struct dma_slave_config *);
    struct dma_async_tx_descriptor *(*device_prep_slave_sg)(struct dma_chan *,struct scatterlist *,unsigned,
            enum dma_transfer_direction,unsigned long,void *);
    int (*device_pause)(struct dma_chan *);
    void (*device_issue_pending)(struct dma_chan *);
    enum dma_status (*device_tx_status)(struct dma_chan *,dma_cookie_t,struct dma_tx_state *);
};
struct dma_chan { struct dma_device *device; };
static int alloc_context_error;
static void *kzalloc(size_t bytes,int flags) { (void)flags;return alloc_context_error?NULL:calloc(1,bytes); }
static void kfree(void *p) { free(p); }
static struct dma_chan *dma_request_slave_channel(struct device *,const char *);
static void dma_release_channel(struct dma_chan *);
static void *audio_mem_vmap(phys_addr_t,size_t,int);
static void audio_mem_unmap(const void *);
static void snd_pcm_period_elapsed(struct snd_pcm_substream *);
static int dmaengine_slave_config(struct dma_chan *c,struct dma_slave_config *p) { return c->device->device_config(c,p); }
static dma_cookie_t dmaengine_submit(struct dma_async_tx_descriptor *d) { return d->tx_submit(d); }
static int dma_submit_error(dma_cookie_t cookie) { return cookie<0?cookie:0; }
static void dma_async_issue_pending(struct dma_chan *c) { c->device->device_issue_pending(c); }
static int dmaengine_pause(struct dma_chan *c) { return c->device->device_pause(c); }
static enum dma_status dmaengine_tx_status(struct dma_chan *c,dma_cookie_t k,struct dma_tx_state *s) { return c->device->device_tx_status(c,k,s); }
'''

HARNESS = r'''
struct memory { u32 physical,bytes; void *area; int mapped; };
static struct memory memory[2];
static struct device parent;
static struct module owner;
static struct dma_device engine;
static struct dma_chan channel;
static struct dma_async_tx_descriptor *tx;
static struct snd_pcm_substream stream;
static struct snd_pcm_runtime runtime;
static struct vbc_voice_dma_binding binding;
static struct vbc_voice_pcm_backend backend;
static int claims,unclaims,requests,channel_releases,allocs,maps,unmaps,mem_frees,quiesces;
static int configs,preps,submits,issues,pauses,period_callbacks;
static int claim_error,release_error,quiesce_error,request_error,alloc_fail,map_fail,translate_fault;
static int config_error,prep_error,submit_cookie,pause_error,claim_mismatch,bad_size;
static int unsafe_quiesce;
static int result_error;
static bool claim_owns_attempt;
static enum dma_status dma_status;
static u32 dma_position;
static char events[512];static size_t events_count;
static void event(char c) { assert(events_count<sizeof(events)-1);events[events_count++]=c;events[events_count]=0; }
static struct memory *find(u32 physical) { for(int i=0;i<2;i++)if(memory[i].area && memory[i].physical==physical)return &memory[i];abort(); }
static u32 memory_alloc(int type,u32 *bytes) {
    assert(type==5 && !dma_locked);++allocs;event('A');
    if(allocs==alloc_fail)return 0;
    for(int i=0;i<2;i++)if(!memory[i].area) {
        memory[i].physical=0x90000000U+(u32)i*0x10000;
        memory[i].bytes=*bytes;memory[i].area=calloc(1,*bytes);assert(memory[i].area);
        if(bad_size)*bytes+=4096;
        return memory[i].physical;
    }
    abort();
}
static void memory_free(int type,u32 physical,u32 bytes) {
    struct memory *m=find(physical);assert(type==5 && !dma_locked && !m->mapped && m->bytes==bytes);
    ++mem_frees;event('F');free(m->area);memset(m,0,sizeof(*m));
}
static void *audio_mem_vmap(phys_addr_t physical,size_t bytes,int uncached) {
    struct memory *m=find((u32)physical);assert(!dma_locked && bytes==m->bytes && uncached==1 && !m->mapped);
    ++maps;event('M');if(maps==map_fail)return NULL;m->mapped=1;return m->area;
}
static void audio_mem_unmap(const void *area) {
    assert(!dma_locked);for(int i=0;i<2;i++)if(memory[i].area==area){assert(memory[i].mapped);memory[i].mapped=0;++unmaps;event('U');return;}abort();
}
static u32 translate(int type,u32 address,bool inverse) {
    assert(type==5 && !dma_locked);
    if(translate_fault==1)return 0;
    if(translate_fault==2)return address+1;
    if(translate_fault==3 && !inverse && (address&4095))return address+0x10000001;
    if(translate_fault==4 && inverse)return address;
    if(translate_fault==5 && !inverse && (address&0xffff)==640)return address+0x10000004;
    return inverse?address-0x10000000:address+0x10000000;
}
static int claim(void *context,unsigned *uid,unsigned long *fifo,bool *release_required) {
    assert(context==&parent && !dma_locked);++claims;event('C');
    *release_required=claim_owns_attempt;
    *uid=claim_mismatch==1?8:7;*fifo=claim_mismatch==2?0x70000108UL:0x70000104UL;return claim_error;
}
static int unclaim(void *context) { assert(context==&parent && !dma_locked);++unclaims;event('R');return release_error; }
static struct dma_chan *dma_request_slave_channel(struct device *d,const char *name) {
    assert(d==&parent && !strcmp(name,"voip_p") && !dma_locked);++requests;event('N');
    return request_error==1?NULL:request_error<0?ERR_PTR(request_error):&channel;
}
static void dma_release_channel(struct dma_chan *c) { assert(c==&channel && !dma_locked && !tx);++channel_releases;event('L'); }
static int quiesce(void *context,struct dma_chan *c,struct vbc_dma_sync_result *r) {
    assert(context==&parent && c==&channel && !dma_locked);++quiesces;event('Q');
    memset(r,0,sizeof(*r));r->callbacks_drained=!(unsafe_quiesce&1);
    r->hardware_stopped=!(unsafe_quiesce&2);r->descriptors_reclaimed=!(unsafe_quiesce&4);
    r->interrupts_masked=!(unsafe_quiesce&8);
    r->error=result_error;
    /* Contract simulation: drain a final queued callback BEFORE descriptor free. */
    if(tx && tx->callback)tx->callback(tx->callback_param);
    if(unsafe_quiesce) { r->retained_descriptor=tx;return quiesce_error; }
    free(tx);tx=NULL;return quiesce_error;
}
static int configure(struct dma_chan *c,struct dma_slave_config *cfg) {
    assert(c==&channel && !dma_locked);++configs;event('G');
    assert(cfg->direction==DMA_MEM_TO_DEV && cfg->src_addr==0xa0000000UL && cfg->dst_addr==0x70000104UL);
    assert(cfg->src_addr_width==4 && cfg->dst_addr_width==4 && cfg->src_maxburst==640 && cfg->step==4 && cfg->slave_id==7);
    return config_error;
}
static dma_cookie_t submit(struct dma_async_tx_descriptor *d) {
    assert(d==tx && dma_locked==1);++submits;event('S');return submit_cookie;
}
static struct dma_async_tx_descriptor *prepare_sg(struct dma_chan *c,struct scatterlist *sg,unsigned periods,
        enum dma_transfer_direction direction,unsigned long flags,void *context) {
    struct sprd_dma_linklist *ll=context;assert(c==&channel && !dma_locked && !tx);++preps;event('P');
    assert(periods==4 && direction==DMA_MEM_TO_DEV && flags==4 && ll->phy_addr==0xa0010000UL && !ll->wrap_ptr);
    assert(ll->virt_addr==(unsigned long)memory[1].area);
    for(unsigned i=0;i<periods;i++)assert(sg[i].address==0xa0000000UL+i*640 && sg[i].length==640);
    if(prep_error==1)return NULL;if(prep_error<0)return ERR_PTR(prep_error);
    tx=calloc(1,sizeof(*tx));assert(tx);tx->chan=prep_error==2?NULL:c;tx->tx_submit=prep_error==3?NULL:submit;return tx;
}
static int pause_dma(struct dma_chan *c) { assert(c==&channel && dma_locked==1);++pauses;event('T');return pause_error; }
static void issue(struct dma_chan *c) { assert(c==&channel && dma_locked==1);++issues;event('I'); }
static enum dma_status status(struct dma_chan *c,dma_cookie_t cookie,struct dma_tx_state *s) {
    assert(c==&channel && cookie>0 && dma_locked==1);s->residue=dma_position;return dma_status;
}
static void snd_pcm_period_elapsed(struct snd_pcm_substream *s) { assert(s==&stream && !dma_locked);++period_callbacks;event('B'); }
static struct snd_pcm_hw_params parameters(void) {
    struct snd_pcm_hw_params p={16000,1,SNDRV_PCM_FORMAT_S16_LE,SNDRV_PCM_ACCESS_RW_INTERLEAVED,640,4,2560,0};return p;
}
static void reset(void) {
    assert(!backend.context && !parent.refs && !tx && !memory[0].area && !memory[1].area && !dma_locked && !module_refs);
    memset(&stream,0,sizeof(stream));memset(&runtime,0,sizeof(runtime));memset(&binding,0,sizeof(binding));memset(&engine,0,sizeof(engine));
    stream.runtime=&runtime;channel.device=&engine;
    claims=unclaims=requests=channel_releases=allocs=maps=unmaps=mem_frees=quiesces=0;
    configs=preps=submits=issues=pauses=period_callbacks=0;claim_error=release_error=quiesce_error=request_error=alloc_fail=map_fail=translate_fault=0;
    config_error=prep_error=pause_error=claim_mismatch=bad_size=alloc_context_error=0;submit_cookie=9;dma_status=DMA_IN_PROGRESS;dma_position=0xa0000000;
    module_get_error=unsafe_quiesce=result_error=wakeups=0;wait_hook=NULL;
    claim_owns_attempt=true;
    events_count=0;events[0]=0;
    engine.device_config=configure;engine.device_prep_slave_sg=prepare_sg;engine.device_pause=pause_dma;
    engine.device_issue_pending=issue;engine.device_tx_status=status;
    binding.device=&parent;binding.owner=&owner;binding.context=&parent;binding.expected_uid=7;binding.expected_fifo=0x70000104UL;
    binding.claim=claim;binding.release=unclaim;binding.quiesce=quiesce;binding.alloc=memory_alloc;binding.free=memory_free;binding.translate=translate;
}
static void created(void) { assert(vbc_voice_dma_create(&binding,&backend)==0 && parent.refs==1); }
static void acquired(void) { created();assert(backend.acquire(backend.context,&stream)==0); }
static void configured(void) { struct snd_pcm_hw_params p=parameters();acquired();assert(backend.hw_params(backend.context,&stream,&p)==0); }
static void prepared(void) { configured();assert(backend.prepare(backend.context,&stream)==0); }
static int released(void) { int ret=backend.release(backend.context,&stream);assert(vbc_voice_dma_destroy(&backend)==0 && !parent.refs && !backend.context && !module_refs);return ret; }
static void finish_captured_callback(void) {
    struct vbc_voice_dma *dma=backend.context;
    assert(!dma->running && !dma->configured && dma->stream_callbacks==1 && !quiesces && !mem_frees);
    dma->stream_callbacks=0;
}
static void simulated_reboot(void) {
    /* Fixture-only destruction of deliberately retained kernel resources.
     * This is not a cleanup API and does not pretend normal release succeeded.
     */
    struct vbc_voice_dma *dma=backend.context;
    assert(dma->quarantined && !dma->stream && dma->owner_held && module_refs==1);
    if(dma->channel)assert(!mem_frees && !channel_releases && !unclaims);
    if(tx && tx->callback)tx->callback(tx->callback_param);
    assert(!period_callbacks && vbc_voice_dma_destroy(&backend)==-EBUSY);
    for(int i=0;i<2;i++){free(memory[i].area);memset(&memory[i],0,sizeof(memory[i]));}
    free(tx);tx=NULL;free(dma);memset(&backend,0,sizeof(backend));parent.refs=module_refs=0;
}
static int cases;
#define CASE(name) do { ++cases;reset(); } while(0)
'''

NATIVE_DUMMIES = r'''
static void native_stop_dummy(void *p) { (void)p;abort(); }
static int native_term_dummy(struct dma_chan *p) { (void)p;abort(); }
static void native_task_dummy(unsigned long p) { (void)p;abort(); }
'''

MAIN = r'''
int main(void) {
    struct snd_pcm_hw_params p;
    int i;
    CASE("complete DMA lifecycle");prepared();assert(backend.pointer(backend.context,&stream)==0);
    assert(backend.trigger(backend.context,&stream,1)==0 && submits==1 && issues==1);
    tx->callback(tx->callback_param);assert(period_callbacks==1);
    dma_position+=640;assert(backend.pointer(backend.context,&stream)==320);
    assert(backend.trigger(backend.context,&stream,0)==0);tx->callback(tx->callback_param);assert(period_callbacks==1);
    assert(released()==0 && quiesces==1 && mem_frees==2 && channel_releases==1 && unclaims==1);
    assert(strstr(events,"QUFUF"));
    CASE("NULL out");assert(vbc_voice_dma_create(&binding,NULL)==-EINVAL);
    CASE("NULL binding");assert(vbc_voice_dma_create(NULL,&backend)==-EINVAL && !backend.context);
    for(i=0;i<8;i++) {
        CASE("missing binding member");
        switch(i) {case 0:binding.device=NULL;break;case 1:binding.claim=NULL;break;case 2:binding.release=NULL;break;
        case 3:binding.quiesce=NULL;break;case 4:binding.alloc=NULL;break;case 5:binding.free=NULL;break;case 6:binding.translate=NULL;break;case 7:binding.owner=NULL;break;}
        assert(vbc_voice_dma_create(&binding,&backend)==-EINVAL && !parent.refs);
    }
    for(i=0;i<5;i++) {
        CASE("invalid fixed identity");switch(i){case 0:binding.expected_uid=0;break;case 1:binding.expected_uid=256;break;
        case 2:binding.expected_fifo=0;break;case 3:binding.expected_fifo=0x100000000UL;break;case 4:binding.expected_fifo++;break;}
        assert(vbc_voice_dma_create(&binding,&backend)==-EINVAL);
    }
    for(i=0;i<3;i++) {
        CASE("partial native API rejected");binding.quiesce=NULL;
        binding.native_sync=(struct vbc_dma_sync_api){.stop=native_stop_dummy,.terminate=native_term_dummy,.tasklet_function=native_task_dummy};
        if(i==0)binding.native_sync.stop=NULL;if(i==1)binding.native_sync.terminate=NULL;if(i==2)binding.native_sync.tasklet_function=NULL;
        assert(vbc_voice_dma_create(&binding,&backend)==-EINVAL && !parent.refs);
    }
    CASE("two stop paths rejected");binding.native_sync.stop=native_stop_dummy;assert(vbc_voice_dma_create(&binding,&backend)==-EINVAL);
    CASE("complete native API creates inert adapter");binding.quiesce=NULL;
    binding.native_sync=(struct vbc_dma_sync_api){.stop=native_stop_dummy,.terminate=native_term_dummy,.tasklet_function=native_task_dummy};
    created();assert(vbc_voice_dma_destroy(&backend)==0 && !parent.refs && !requests);
    CASE("context allocation failure");alloc_context_error=1;assert(vbc_voice_dma_create(&binding,&backend)==-ENOMEM && !parent.refs);
    CASE("unused adapter destroy");created();assert(vbc_voice_dma_destroy(&backend)==0 && !parent.refs);
    CASE("held adapter cannot destroy");acquired();assert(vbc_voice_dma_destroy(&backend)==-EBUSY);assert(released()==0);
    CASE("owner module cannot be pinned");created();module_get_error=1;assert(backend.acquire(backend.context,&stream)==-ENODEV);
    assert(released()==0 && !claims && !requests);
    CASE("partial claim failure");created();claim_error=-EBUSY;assert(backend.acquire(backend.context,&stream)==-EBUSY && !requests);assert(released()==0 && unclaims==1);
    CASE("positive claim is failure");created();claim_error=1;assert(backend.acquire(backend.context,&stream)==-EIO);assert(released()==0);
    CASE("busy foreign owner cannot be released by failed attempt");created();claim_error=-EBUSY;claim_owns_attempt=false;
    assert(backend.acquire(backend.context,&stream)==-EBUSY);assert(released()==0 && !unclaims && !requests);
    CASE("success without ownership proof is rejected");created();claim_owns_attempt=false;
    assert(backend.acquire(backend.context,&stream)==-EIO);assert(released()==0 && !unclaims && !requests);
    for(i=1;i<=2;i++) {CASE("claim identity changed");created();claim_mismatch=i;assert(backend.acquire(backend.context,&stream)==-ESTALE && !requests);assert(released()==0);}
    CASE("channel absent");created();request_error=1;assert(backend.acquire(backend.context,&stream)==-ENODEV);assert(released()==0);
    CASE("channel error pointer");created();request_error=-EBUSY;assert(backend.acquire(backend.context,&stream)==-EBUSY);assert(released()==0);
    for(i=0;i<6;i++) {
        CASE("incomplete DMA provider");created();switch(i){case 0:channel.device=NULL;break;case 1:engine.device_config=NULL;break;
        case 2:engine.device_prep_slave_sg=NULL;break;case 3:engine.device_pause=NULL;break;case 4:engine.device_issue_pending=NULL;break;case 5:engine.device_tx_status=NULL;break;}
        assert(backend.acquire(backend.context,&stream)==-ENOSYS);assert(released()==0);
    }
    CASE("duplicate acquire");acquired();assert(backend.acquire(backend.context,&stream)==-EBUSY && claims==1);assert(released()==0);
    for(i=0;i<9;i++) {
        CASE("invalid PCM parameters");acquired();p=parameters();switch(i){case 0:p.rate=8000;break;case 1:p.channels=2;break;
        case 2:p.format=99;break;case 3:p.access=0;break;case 4:p.period_bytes=320;break;case 5:p.periods=1;break;case 6:p.periods=9;break;
        case 7:p.buffer_bytes=7;break;case 8:p.flags=SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP;break;}
        assert(backend.hw_params(backend.context,&stream,&p)==-EINVAL && !allocs);assert(released()==0);
    }
    for(i=1;i<=2;i++) {CASE("shared memory allocation failure");acquired();alloc_fail=i;p=parameters();assert(backend.hw_params(backend.context,&stream,&p)==-ENOMEM);assert(released()==0 && !quiesces && mem_frees==i-1);}
    for(i=1;i<=2;i++) {CASE("uncached map failure");acquired();map_fail=i;p=parameters();assert(backend.hw_params(backend.context,&stream,&p)==-ENOMEM);assert(released()==0 && mem_frees==i);}
    for(i=1;i<=5;i++) {CASE("invalid DSP address translation");acquired();translate_fault=i;p=parameters();assert(backend.hw_params(backend.context,&stream,&p)==-ERANGE);assert(released()==0 && !quiesces);}
    CASE("unexpected size cannot change free extent");acquired();bad_size=1;p=parameters();assert(backend.hw_params(backend.context,&stream,&p)==-ERANGE);assert(released()==0 && mem_frees==1);
    CASE("duplicate configure");configured();p=parameters();assert(backend.hw_params(backend.context,&stream,&p)==-EBUSY);assert(released()==0);
    CASE("prepare without configuration");acquired();assert(backend.prepare(backend.context,&stream)==-EBADFD);assert(released()==0);
    for(i=0;i<2;i++) {CASE("configuration error");configured();config_error=i?1:-EIO;assert(backend.prepare(backend.context,&stream)==-EIO);assert(released()==0 && quiesces==1);}
    for(i=0;i<4;i++) {CASE("descriptor preparation failure");configured();prep_error=i==0?1:i==1?-EIO:i==2?2:3;int wanted=i==0?-ENOMEM:i==1?-EIO:-EPROTO;
        assert(backend.prepare(backend.context,&stream)==wanted);assert(released()==0 && quiesces==1);}
    CASE("start without descriptor");configured();assert(backend.trigger(backend.context,&stream,1)==-EBADFD && !issues);assert(released()==0);
    for(i=0;i<2;i++) {CASE("invalid submit cookie");prepared();submit_cookie=i?-EIO:0;assert(backend.trigger(backend.context,&stream,1)==-EIO && !issues);assert(released()==0 && quiesces==1);}
    CASE("duplicate START");prepared();assert(backend.trigger(backend.context,&stream,1)==0);assert(backend.trigger(backend.context,&stream,1)==-EBADFD && submits==1);assert(released()==0);
    CASE("unknown trigger");prepared();assert(backend.trigger(backend.context,&stream,99)==-EINVAL && !submits);assert(released()==0);
    for(i=0;i<2;i++) {CASE("STOP reports errors");prepared();assert(backend.trigger(backend.context,&stream,1)==0);pause_error=i?1:-EIO;assert(backend.trigger(backend.context,&stream,0)==-EIO);assert(released()==0);}
    CASE("prepare while running rejected");prepared();assert(backend.trigger(backend.context,&stream,1)==0);assert(backend.prepare(backend.context,&stream)==-EBADFD);assert(released()==0);
    CASE("reprepare joins old callbacks");prepared();assert(backend.trigger(backend.context,&stream,1)==0);assert(backend.trigger(backend.context,&stream,0)==0);
    assert(backend.prepare(backend.context,&stream)==0 && quiesces==1 && !period_callbacks);assert(released()==0 && quiesces==2);
    CASE("quiesce error during reprepare stays visible");prepared();quiesce_error=-EIO;assert(backend.prepare(backend.context,&stream)==-EIO && quiesces==1);
    assert(backend.prepare(backend.context,&stream)==-EIO && configs==1);assert(released()==-EIO);
    for(i=0;i<6;i++) {CASE("absolute pointer range validation");prepared();assert(backend.trigger(backend.context,&stream,1)==0);
        dma_position=i==0?0xa0000a00:i==1?0x9ffffffe:i==2?0xa0000a02:i==3?0xa0000001:i==4?640:0xa0000000;
        if(i==5)dma_status=DMA_ERROR;
        assert(backend.pointer(backend.context,&stream)==(i?SNDRV_PCM_POS_XRUN:0));assert(released()==0);}
    CASE("callback after stop ignored");prepared();assert(backend.trigger(backend.context,&stream,1)==0);assert(backend.trigger(backend.context,&stream,0)==0);
    tx->callback(tx->callback_param);assert(!period_callbacks);assert(released()==0);
    CASE("quiesce cleanup error still drains callbacks");prepared();assert(backend.trigger(backend.context,&stream,1)==0);quiesce_error=-EIO;
    assert(released()==-EIO && !period_callbacks && mem_frees==2);
    CASE("positive cleanup result is error");prepared();quiesce_error=1;assert(released()==-EIO && mem_frees==2);
    CASE("cleanup ESTALE cannot skip channel release");prepared();quiesce_error=-ESTALE;
    assert(released()==-ESTALE && mem_frees==2 && channel_releases==1 && unclaims==1);
    CASE("claim release uncertainty retains owner and lease");acquired();release_error=-EIO;
    assert(backend.release(backend.context,&stream)==-EIO && unclaims==1 && channel_releases==1 && module_refs==1);simulated_reboot();
    CASE("hw_free idempotent");prepared();assert(backend.hw_free(backend.context,&stream)==0);assert(backend.hw_free(backend.context,&stream)==0 && quiesces==1 && mem_frees==2);assert(released()==0);
    CASE("captured ALSA callback must return before cleanup");prepared();((struct vbc_voice_dma *)backend.context)->stream_callbacks=1;wait_hook=finish_captured_callback;
    assert(released()==0 && quiesces==1 && mem_frees==2);
    for(i=1;i<=15;i++) {
        CASE("unconfirmed drain/halt/reclaim quarantines resources");prepared();unsafe_quiesce=i;
        assert(backend.release(backend.context,&stream)==-EIO && !runtime.dma_area);
        assert(backend.acquire(backend.context,&stream)==-EIO);simulated_reboot();
    }
    CASE("quarantine after reprepare failure");prepared();unsafe_quiesce=2;
    assert(backend.prepare(backend.context,&stream)==-EIO && quiesces==1);
    assert(backend.release(backend.context,&stream)==-EIO && quiesces==1);simulated_reboot();
    CASE("result error cannot be masked by zero callback return");prepared();result_error=-EIO;assert(released()==-EIO && mem_frees==2);
    CASE("NULL destroy");assert(vbc_voice_dma_destroy(NULL)==-EINVAL);
    printf("%d DMA adapter allocation, protocol and lifecycle scenarios passed\n",cases);return 0;
}
'''


class DmaAdapterTests(unittest.TestCase):
    def test_real_adapter(self):
        directory = Path(__file__).resolve().parent
        fixture = ast.parse((directory / "test_vbc_voice_pcm.py").read_text())
        prelude = next(ast.literal_eval(node.value) for node in fixture.body
                       if isinstance(node, ast.Assign) and any(
                           isinstance(target, ast.Name) and target.id == "PRELUDE" for target in node.targets))
        code = prelude.replace("size_t dma_bytes,buffer_size;", "size_t dma_bytes,buffer_size; dma_addr_placeholder dma_addr;")
        code = code.replace("dma_addr_placeholder", "uint64_t")
        code = code.replace("period_bytes,periods,buffer_bytes;", "period_bytes,periods,buffer_bytes,flags;")
        code += DMA_PRELUDE
        for name in ("vbc_voice_wire.h", "vbc_voice_pcm.h", "vbc_dma_sync.h", "vbc_voice_dma.h", "vbc_voice_dma.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        # Unit mode deliberately uses the custom quiesce fixture. Native calls
        # must be tested by the real helper integration, never hidden here.
        code += r'''
int vbc_dma_sync_bind(const struct vbc_dma_sync_api *a,struct dma_chan *c,struct vbc_dma_sync_binding *b) {
    (void)a;(void)c;(void)b;abort();
}
int vbc_dma_sync_stop(const struct vbc_dma_sync_binding *b,struct dma_chan *c,struct vbc_dma_sync_result *r) {
    (void)b;(void)c;(void)r;abort();
}
'''
        code += HARNESS + NATIVE_DUMMIES + MAIN
        with tempfile.TemporaryDirectory(prefix="esim-dma-test-") as tmp:
            source = Path(tmp) / "test.c"
            binary = Path(tmp) / "test"
            source.write_text(code)
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-Wno-unused-function", "-Wno-unused-variable", "-fsanitize=address,undefined",
                            "-g", str(source), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
