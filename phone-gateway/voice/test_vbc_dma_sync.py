#!/usr/bin/env python3
"""Test the actual fixed-driver sync function against simulated IRQ/tasklet/MMIO.

Real private-layout assertions run in the separate ARM64 kernel build. Host
fixtures use smaller structures and test ordering/failure logic, not live
concurrency, real registers, or the installed kernel binding.
"""
from pathlib import Path
import ast
import re
import subprocess
import tempfile
import unittest


PRELUDE = r'''
#undef BUILD_BUG_ON
/* Host mock layouts differ. The real ARM64 object checks every assertion. */
#define BUILD_BUG_ON(x) do { (void)sizeof(x); } while(0)
#define __iomem
#define BIT(n) (1U<<(n))
#ifndef EUCLEAN
#define EUCLEAN 117
#endif
enum sprd_dma_chn_mode { MODE_NONE };
enum sprd_dma_trg_mode { TRIGGER_NONE };
enum sprd_dma_int_type { INTERRUPT_NONE };
struct list_head { struct list_head *next,*prev; };
static void INIT_LIST_HEAD(struct list_head *l) { l->next=l->prev=l; }
static int list_empty(const struct list_head *l) { return l->next==l; }
static void list_add_tail(struct list_head *l,struct list_head *head) {
    l->next=head;l->prev=head->prev;head->prev->next=l;head->prev=l;
}
static void list_del_init(struct list_head *l) { l->prev->next=l->next;l->next->prev=l->prev;INIT_LIST_HEAD(l); }
struct tasklet_struct { void (*func)(unsigned long);unsigned long data;int pending; };
struct virt_dma_desc { struct dma_async_tx_descriptor tx;struct list_head node; };
struct virt_dma_chan {
    struct dma_chan chan;struct tasklet_struct task;void (*desc_free)(struct virt_dma_desc *);
    spinlock_t lock;struct list_head desc_allocated,desc_submitted,desc_issued,desc_completed;
    struct virt_dma_desc *cyclic;
};
static int sync_atomic,sync_irq_disabled;
static int in_atomic(void) { return sync_atomic; }
static int irqs_disabled(void) { return sync_irq_disabled; }
static u32 readl(const volatile void *);
static void writel(u32,volatile void *);
static void synchronize_irq(unsigned int);
static void tasklet_kill(struct tasklet_struct *);
'''

HARNESS = r'''
static struct vbc_sprd_channel native;
static struct dma_device engine;
static struct vbc_dma_sync_binding binding;
static struct vbc_dma_sync_result result;
static struct virt_dma_desc *objects[3];
static int freed,stops,joins,kills,terminates,halt_fault,terminate_error,leave_list,callback_copied,callbacks_completed,mask_fault;
static u32 config_register,pause_register,interrupt_register;
static char events[32];static size_t event_count;
static void event(char c) { assert(event_count<sizeof(events)-1);events[event_count++]=c;events[event_count]=0; }
static void dummy_task(unsigned long arg) { (void)arg; }
static void other_task(unsigned long arg) { (void)arg; }
static void stop(void *channel) {
    assert(channel==&native && dma_locked==1);++stops;event('S');
    if(halt_fault!=1)config_register=0;
    if(halt_fault!=2)pause_register=BIT(2);
    native.active_descriptor=NULL;
}
static u32 readl(const volatile void *addr) {
    assert(dma_locked==1);
    if((unsigned long)addr==binding.register_base+8)return config_register;
    if((unsigned long)addr==binding.register_base+12)return interrupt_register;
    assert((unsigned long)addr==binding.register_base);return pause_register;
}
static void writel(u32 value,volatile void *addr) {
    assert(dma_locked==1 && stops==1 && (unsigned long)addr==binding.register_base+12);
    assert((value&0x1f000000)==0x1f000000 && !(value&0x1f));
    interrupt_register=mask_fault?1:value;
}
static void synchronize_irq(unsigned int irq) {
    assert(irq==91 && !dma_locked && stops==1 && !native.active_descriptor && !native.vc.cyclic);
    ++joins;event('I');
}
static void tasklet_kill(struct tasklet_struct *task) {
    assert(task==&native.vc.task && !dma_locked && joins==1 && !native.active_descriptor && !native.vc.cyclic);
    assert(!freed);++kills;event('K');task->pending=0;
    if(callback_copied) { ++callbacks_completed;callback_copied=0; }
}
static void free_list(struct list_head *head) {
    while(!list_empty(head)) {
        struct virt_dma_desc *vd=container_of(head->next,struct virt_dma_desc,node);
        list_del_init(&vd->node);
        for(int i=0;i<3;i++)if(objects[i]==vd){objects[i]=NULL;++freed;free(vd);vd=NULL;break;}
        assert(!vd);
    }
}
static int terminate(struct dma_chan *channel) {
    assert(channel==&native.vc.chan && !dma_locked && kills==1 && !callback_copied);
    assert(!native.active_descriptor && !native.vc.cyclic);++terminates;event('T');
    if(!leave_list) {
        free_list(&native.vc.desc_allocated);free_list(&native.vc.desc_submitted);
        free_list(&native.vc.desc_issued);free_list(&native.vc.desc_completed);
    }
    return terminate_error;
}
static int wrong_terminate(struct dma_chan *c) { (void)c;abort(); }
static void unwanted_sync(struct dma_chan *c) { (void)c;abort(); }
static struct virt_dma_desc *object(int index) {
    assert(!objects[index]);objects[index]=calloc(1,sizeof(*objects[index]));assert(objects[index]);
    INIT_LIST_HEAD(&objects[index]->node);return objects[index];
}
static void reset(void) {
    /* Host fixture teardown models eventual device recovery for retained
     * storage; it is not a successful cleanup performed by the function.
     */
    for(int i=0;i<3;i++){free(objects[i]);objects[i]=NULL;}
    memset(&native,0,sizeof(native));memset(&engine,0,sizeof(engine));memset(&binding,0,sizeof(binding));
    memset(&result,0,sizeof(result));
    native.vc.chan.device=&engine;native.registers=(void *)0xffffff8001000000UL;native.number=6;
    native.vc.task.func=dummy_task;native.vc.task.data=(unsigned long)&native.vc;
    INIT_LIST_HEAD(&native.vc.desc_allocated);INIT_LIST_HEAD(&native.vc.desc_submitted);
    INIT_LIST_HEAD(&native.vc.desc_issued);INIT_LIST_HEAD(&native.vc.desc_completed);
    spin_lock_init(&native.vc.lock);engine.device_terminate_all=terminate;
    binding.stop=stop;binding.terminate=terminate;binding.tasklet_function=dummy_task;
    binding.register_base=(unsigned long)native.registers;binding.channel_number=6;binding.irq=91;
    freed=stops=joins=kills=terminates=halt_fault=terminate_error=leave_list=callback_copied=callbacks_completed=0;
    sync_atomic=sync_irq_disabled=mask_fault=0;config_register=pause_register=0;interrupt_register=0x1f;event_count=0;events[0]=0;
}
static int run(void) { int ret=vbc_dma_sync_stop(&binding,&native.vc.chan,&result);assert(ret==result.error && !dma_locked);return ret; }
static void running(void) {
    native.active_descriptor=object(0);native.vc.cyclic=objects[0];native.vc.task.pending=1;
    config_register=BIT(0);callback_copied=1;
}
static void no_touch(void) { assert(!stops && !joins && !kills && !terminates && !freed && !result.callbacks_drained && !result.hardware_stopped && !result.descriptors_reclaimed); }
static int cases;
#define CASE(name) do { ++cases;reset(); } while(0)
int main(void) {
    int i;
    CASE("prepared descriptor, no transfer");list_add_tail(&object(0)->node,&native.vc.desc_allocated);
    assert(run()==0 && result.callbacks_drained && result.hardware_stopped && result.descriptors_reclaimed && freed==1 && !strcmp(events,"SIKT"));
    CASE("running cyclic callback copied before stop");running();list_add_tail(&object(1)->node,&native.vc.desc_submitted);
    assert(run()==0 && freed==2 && callbacks_completed==1 && !result.retained_descriptor && !strcmp(events,"SIKT"));
    CASE("already paused");running();pause_register=BIT(2);assert(run()==0 && freed==1);
    CASE("empty idle channel");assert(run()==0 && result.descriptors_reclaimed && !freed);
    CASE("NULL result");assert(vbc_dma_sync_stop(&binding,&native.vc.chan,NULL)==-EINVAL);no_touch();
    CASE("NULL binding");assert(vbc_dma_sync_stop(NULL,&native.vc.chan,&result)==-EINVAL);no_touch();
    CASE("NULL channel");assert(vbc_dma_sync_stop(&binding,NULL,&result)==-EINVAL);no_touch();
    for(i=0;i<8;i++) {
        CASE("invalid binding inputs");switch(i){case 0:native.vc.chan.device=NULL;break;case 1:binding.stop=NULL;break;
        case 2:binding.terminate=NULL;break;case 3:binding.tasklet_function=NULL;break;case 4:binding.irq=0;break;case 5:binding.irq=4096;break;
        case 6:binding.channel_number=64;break;case 7:binding.register_base=1;break;}
        assert(run()==-EINVAL);no_touch();
    }
    CASE("atomic context");sync_atomic=1;assert(run()==-EWOULDBLOCK);no_touch();
    CASE("IRQs disabled");sync_irq_disabled=1;assert(run()==-EWOULDBLOCK);no_touch();
    for(i=0;i<6;i++) {
        CASE("fixed identity differs");switch(i){case 0:binding.register_base+=4;break;case 1:native.number++;break;case 2:native.vc.task.func=other_task;break;
        case 3:native.vc.task.data++;break;case 4:engine.device_terminate_all=wrong_terminate;break;case 5:engine.device_synchronize=unwanted_sync;break;}
        assert(run()==-ESTALE);no_touch();
    }
    CASE("DMA enable bit will not clear");running();halt_fault=1;
    assert(run()==-EIO && result.callbacks_drained && !result.hardware_stopped && !result.descriptors_reclaimed);
    assert(result.retained_descriptor==objects[0] && !freed && !terminates && callbacks_completed==1 && !strcmp(events,"SIK"));
    CASE("pause acknowledgement missing");running();halt_fault=2;
    assert(run()==-EIO && result.callbacks_drained && !result.hardware_stopped && !freed && !terminates);
    CASE("channel interrupts cannot be masked");running();mask_fault=1;
    assert(run()==-EIO && result.hardware_stopped && result.callbacks_drained && !result.interrupts_masked && !freed && !terminates);
    CASE("active list ownership inconsistent");running();list_add_tail(&objects[0]->node,&native.vc.desc_issued);
    assert(run()==-EUCLEAN && result.hardware_stopped && result.callbacks_drained && !result.descriptors_reclaimed && !freed && !terminates);
    CASE("terminate error after successful reclamation");running();terminate_error=-EIO;
    assert(run()==-EIO && result.hardware_stopped && result.callbacks_drained && result.descriptors_reclaimed && freed==1);
    CASE("positive terminate result is error");running();terminate_error=1;assert(run()==-EIO && result.descriptors_reclaimed && freed==1);
    CASE("terminate leaves a descriptor");running();leave_list=1;
    assert(run()==-EUCLEAN && result.hardware_stopped && result.callbacks_drained && !result.descriptors_reclaimed && !freed);
    CASE("terminate error and remaining descriptor");running();leave_list=1;terminate_error=-EBUSY;
    assert(run()==-EBUSY && !result.descriptors_reclaimed && !freed);
    reset();printf("%d fixed DMA sync ordering and failure scenarios passed\n",cases);return 0;
}
'''


BINDING_HARNESS = r'''
static struct { struct vbc_sprd_device controller; struct vbc_sprd_channel channels[4]; } fixture;
static struct dma_chan *owned;
static struct device parent;
static struct vbc_dma_sync_api api;
static struct vbc_dma_sync_binding bound;
static void stop(void *p) { (void)p;abort(); }
static int terminate(struct dma_chan *p) { (void)p;abort(); }
static int wrong_terminate(struct dma_chan *p) { (void)p;abort(); }
static void task(unsigned long p) { (void)p;abort(); }
static void other_task(unsigned long p) { (void)p;abort(); }
static void unexpected_sync(struct dma_chan *p) { (void)p;abort(); }
static u32 readl(const volatile void *p) { (void)p;abort(); }
static void writel(u32 v,volatile void *p) { (void)v;(void)p;abort(); }
static void synchronize_irq(unsigned i) { (void)i;abort(); }
static void tasklet_kill(struct tasklet_struct *p) { (void)p;abort(); }
static void setup(void) {
    memset(&fixture,0,sizeof(fixture));memset(&bound,0xa5,sizeof(bound));
    api=(struct vbc_dma_sync_api){.stop=stop,.terminate=terminate,.tasklet_function=task};
    fixture.controller.device.dev=&parent;fixture.controller.device.chancnt=4;
    fixture.controller.device.device_terminate_all=terminate;fixture.controller.channel_count=4;
    fixture.controller.global_registers=(void *)0xffffff8001000000UL;fixture.controller.irq=91;
    for(int i=0;i<4;i++) {
        struct vbc_sprd_channel *c=&fixture.channels[i];c->vc.chan.device=&fixture.controller.device;
        c->vc.chan.chan_id=i;c->vc.chan.client_count=1;c->number=i;
        c->registers=(void *)(0xffffff8001001000UL+0x40*i);
        c->vc.task.func=task;c->vc.task.data=(unsigned long)&c->vc;
    }
    owned=&fixture.channels[2].vc.chan;sync_atomic=sync_irq_disabled=dma_locked=0;
}
static void rejected(int expected) {
    struct vbc_dma_sync_binding zero={0};
    assert(vbc_dma_sync_bind(&api,owned,&bound)==expected && !memcmp(&bound,&zero,sizeof(bound)) && !dma_locked);
}
int main(void) {
    int cases=0,i;
#define CASE(name) do { (void)(name);++cases;setup(); } while(0)
    for(i=0;i<4;i++) {
        CASE("every owned channel resolves");owned=&fixture.channels[i].vc.chan;
        assert(!vbc_dma_sync_bind(&api,owned,&bound) && bound.irq==91 && bound.channel_number==(unsigned)i);
        assert(bound.register_base==0xffffff8001001000UL+0x40*i && bound.stop==stop && bound.terminate==terminate && bound.tasklet_function==task);
    }
    CASE("NULL result");assert(vbc_dma_sync_bind(&api,owned,NULL)==-EINVAL);
    CASE("NULL api");assert(vbc_dma_sync_bind(NULL,owned,&bound)==-EINVAL);
    for(i=0;i<6;i++) {
        CASE("incomplete inputs");switch(i){case 0:api.stop=NULL;break;case 1:api.terminate=NULL;break;
        case 2:api.tasklet_function=NULL;break;case 3:owned=NULL;break;case 4:owned->device=NULL;break;
        case 5:fixture.controller.device.dev=NULL;break;}rejected(-EINVAL);
    }
    for(i=0;i<2;i++) {CASE("nonprocess binding");sync_atomic=i==0;sync_irq_disabled=i==1;rejected(-EWOULDBLOCK);}
    for(i=0;i<4;i++) {
        CASE("native API/exclusive ownership mismatch");switch(i){case 0:fixture.controller.device.device_terminate_all=wrong_terminate;break;
        case 1:fixture.controller.device.device_synchronize=unexpected_sync;break;case 2:owned->client_count=0;break;case 3:owned->client_count=2;break;}
        rejected(-ESTALE);
    }
    for(i=0;i<8;i++) {
        CASE("controller range metadata mismatch");switch(i){case 0:fixture.controller.channel_count=0;break;
        case 1:fixture.controller.channel_count=65;break;case 2:fixture.controller.device.chancnt=3;break;
        case 3:fixture.controller.irq=0;break;case 4:fixture.controller.irq=-1;break;case 5:fixture.controller.irq=4096;break;
        case 6:owned->chan_id=-1;break;case 7:owned->chan_id=4;break;}rejected(-ESTALE);
    }
    for(i=0;i<4;i++) {
        CASE("channel enclosing identity mismatch");switch(i){case 0:owned->chan_id=1;break;case 1:fixture.channels[2].number=1;break;
        case 2:fixture.channels[2].vc.task.func=other_task;break;case 3:fixture.channels[2].vc.task.data++;break;}rejected(-ESTALE);
    }
    for(i=0;i<4;i++) {
        CASE("register mapping mismatch");switch(i){case 0:fixture.controller.global_registers=(void *)0x10000000UL;break;
        case 1:fixture.controller.global_registers=(void *)0xffffff8001000004UL;break;
        case 2:fixture.controller.global_registers=(void *)0xfffffffffffff000UL;break;case 3:fixture.channels[2].registers=(void *)0xffffff8001001040UL;break;}
        rejected(-ESTALE);
    }
    printf("%d owned native DMA binding scenarios passed; zero hardware operations\n",cases);return 0;
}
'''

def literal(path, name):
    tree = ast.parse(path.read_text())
    return next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == name for target in node.targets))


class FixedDmaSyncTests(unittest.TestCase):
    def run_code(self, code):
        with tempfile.TemporaryDirectory(prefix="esim-dma-sync-") as tmp:
            source, binary = Path(tmp) / "test.c", Path(tmp) / "test"
            source.write_text(code)
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-Wno-unused-function", "-Wno-unused-variable", "-Wno-undefined-internal",
                            "-fsanitize=address,undefined", "-g", str(source), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())

    def test_real_owned_channel_binding(self):
        directory = Path(__file__).resolve().parent
        code = literal(directory / "test_vbc_voice_pcm.py", "PRELUDE")
        code += literal(directory / "test_vbc_voice_dma.py", "DMA_PRELUDE")
        code = code.replace("struct dma_chan { struct dma_device *device; };",
                            "struct dma_chan { struct dma_device *device; int chan_id,client_count; };")
        code = code.replace("struct dma_device {", "struct dma_device { struct device *dev; int chancnt; int (*device_terminate_all)(struct dma_chan *); void (*device_synchronize)(struct dma_chan *);")
        code += PRELUDE
        for name in ("vbc_dma_sync.h", "vbc_dma_sync.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        code += BINDING_HARNESS
        self.run_code(code)

    def test_real_sync_function(self):
        directory = Path(__file__).resolve().parent
        code = literal(directory / "test_vbc_voice_pcm.py", "PRELUDE")
        code += literal(directory / "test_vbc_voice_dma.py", "DMA_PRELUDE")
        code = code.replace("struct dma_chan { struct dma_device *device; };", "struct dma_chan { struct dma_device *device; int chan_id,client_count; };")
        code = code.replace("struct dma_device {", "struct dma_device { struct device *dev; int chancnt; int (*device_terminate_all)(struct dma_chan *); void (*device_synchronize)(struct dma_chan *);")
        code += PRELUDE
        for name in ("vbc_dma_sync.h", "vbc_dma_sync.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        code += HARNESS
        self.run_code(code)

    def test_real_adapter_with_real_sync(self):
        directory = Path(__file__).resolve().parent
        code = literal(directory / "test_vbc_voice_pcm.py", "PRELUDE")
        code = code.replace("size_t dma_bytes,buffer_size;", "size_t dma_bytes,buffer_size; uint64_t dma_addr;")
        code = code.replace("period_bytes,periods,buffer_bytes;", "period_bytes,periods,buffer_bytes,flags;")
        code += literal(directory / "test_vbc_voice_dma.py", "DMA_PRELUDE")
        code = code.replace("struct dma_chan { struct dma_device *device; };", "struct dma_chan { struct dma_device *device; int chan_id,client_count; };")
        code = code.replace("struct dma_device {", "struct dma_device { struct device *dev; int chancnt; int (*device_terminate_all)(struct dma_chan *); void (*device_synchronize)(struct dma_chan *);")
        code += PRELUDE
        for name in ("vbc_voice_wire.h", "vbc_voice_pcm.h", "vbc_dma_sync.h", "vbc_voice_dma.h", "vbc_dma_sync.c", "vbc_voice_dma.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        self.assertNotIn("&channel", code)
        self.assertNotIn("channel.device", code)
        code += r'''
static struct { struct vbc_sprd_device controller; struct vbc_sprd_channel channels[32]; } native_fixture;
#define native (native_fixture.channels[15])
#define engine (native_fixture.controller.device)
#define fixture_channel (native.vc.chan)
static struct vbc_dma_sync_binding sync_binding;
static u32 hw_config,hw_pause,hw_interrupt;
static int halt_fault,mask_fault,term_error,term_leaves,sync_joins,sync_kills,sync_terminates;
'''
        harness = literal(directory / "test_vbc_voice_dma.py", "HARNESS")
        harness = harness.replace("static struct dma_chan channel;", "").replace("static struct dma_device engine;", "")

        def replace_function(text, signature, body):
            start = text.index(signature)
            opening = text.index("{", start)
            depth = 1
            end = opening + 1
            while depth:
                depth += (text[end] == "{") - (text[end] == "}")
                end += 1
            return text[:start] + body + text[end:]

        harness = replace_function(harness, "static int quiesce(", r'''
static int quiesce(void *context,struct dma_chan *c,struct vbc_dma_sync_result *r) {
    assert(context==&parent && c==&channel && !dma_locked);++quiesces;event('Q');
    return vbc_dma_sync_stop(&sync_binding,c,r);
}
''')
        harness = replace_function(harness, "static dma_cookie_t submit(", r'''
static dma_cookie_t submit(struct dma_async_tx_descriptor *d) {
    struct virt_dma_desc *vd=container_of(d,struct virt_dma_desc,tx);
    assert(d==tx && dma_locked==1);++submits;event('S');list_del_init(&vd->node);
    native.active_descriptor=vd;native.vc.cyclic=vd;return submit_cookie;
}
''')
        harness = harness.replace("tx=calloc(1,sizeof(*tx));assert(tx);", """struct virt_dma_desc *vd=calloc(1,sizeof(*vd));assert(vd);
    INIT_LIST_HEAD(&vd->node);list_add_tail(&vd->node,&native.vc.desc_allocated);tx=&vd->tx;""")
        harness = harness.replace("++issues;event('I');", "++issues;event('I');hw_config=BIT(0);")
        code += harness
        code += r'''
static void task_function(unsigned long arg) { (void)arg; }
static void bad_task_function(unsigned long arg) { (void)arg; }
static u32 readl(const volatile void *p) {
    assert(dma_locked==1);unsigned long address=(unsigned long)p;
    if(address==sync_binding.register_base)return hw_pause;
    if(address==sync_binding.register_base+8)return hw_config;
    assert(address==sync_binding.register_base+12);return hw_interrupt;
}
static void writel(u32 v,volatile void *p) {
    assert(dma_locked==1 && (unsigned long)p==sync_binding.register_base+12);
    hw_interrupt=mask_fault?1:v;
}
static void stop_native(void *p) {
    assert(p==&native && dma_locked==1);event('e');native.active_descriptor=NULL;
    if(halt_fault!=1)hw_config=0;if(halt_fault!=2)hw_pause=BIT(2);
}
static void synchronize_irq(unsigned int irq) {
    assert(!dma_locked && irq==91 && !native.active_descriptor && !native.vc.cyclic);
    ++sync_joins;event('i');
}
static void tasklet_kill(struct tasklet_struct *task) {
    assert(!dma_locked && task==&native.vc.task && sync_joins>sync_kills);
    assert(!native.active_descriptor && !native.vc.cyclic && !mem_frees);
    if(tx && tx->callback)tx->callback(tx->callback_param);
    ++sync_kills;event('k');
}
static int terminate_native(struct dma_chan *c) {
    assert(c==&channel && !dma_locked && sync_kills>sync_terminates && !native.active_descriptor);
    ++sync_terminates;event('f');
    if(!term_leaves) {
        struct list_head *heads[]={&native.vc.desc_allocated,&native.vc.desc_submitted,&native.vc.desc_issued,&native.vc.desc_completed};
        for(unsigned i=0;i<4;i++)while(!list_empty(heads[i])) {
            struct virt_dma_desc *vd=container_of(heads[i]->next,struct virt_dma_desc,node);
            assert(&vd->tx==tx);list_del_init(&vd->node);tx=NULL;free(vd);
        }
    }
    return term_error;
}
static void sync_reset(void) {
    memset(&native,0,sizeof(native));native.vc.chan.device=&engine;
    native.registers=(void *)0xffffff80010013c0UL;native.number=15;
    native.vc.chan.chan_id=15;native.vc.chan.client_count=1;
    native_fixture.controller.global_registers=(void *)0xffffff8001000000UL;native_fixture.controller.irq=91;
    native_fixture.controller.channel_count=32;engine.chancnt=32;engine.dev=&parent;
    binding.quiesce=NULL;binding.native_sync=(struct vbc_dma_sync_api){.stop=stop_native,.terminate=terminate_native,.tasklet_function=task_function};
    native.vc.task.func=task_function;native.vc.task.data=(unsigned long)&native.vc;
    INIT_LIST_HEAD(&native.vc.desc_allocated);INIT_LIST_HEAD(&native.vc.desc_submitted);
    INIT_LIST_HEAD(&native.vc.desc_issued);INIT_LIST_HEAD(&native.vc.desc_completed);spin_lock_init(&native.vc.lock);
    engine.device_terminate_all=terminate_native;engine.device_synchronize=NULL;
    sync_binding.stop=stop_native;sync_binding.terminate=terminate_native;sync_binding.tasklet_function=task_function;
    sync_binding.register_base=(unsigned long)native.registers;sync_binding.channel_number=15;sync_binding.irq=91;
    hw_config=hw_pause=0;hw_interrupt=0x1f;halt_fault=mask_fault=term_error=term_leaves=sync_joins=sync_kills=sync_terminates=0;
}
#define ICASE(name) do { ++cases;reset();sync_reset(); } while(0)
int main(void) {
    ICASE("prepared cleanup");prepared();assert(released()==0 && sync_terminates==1 && mem_frees==2);
    ICASE("running cleanup drains before buffer release");prepared();assert(backend.trigger(backend.context,&stream,1)==0);
    tx->callback(tx->callback_param);assert(period_callbacks==1);assert(released()==0 && period_callbacks==1 && sync_terminates==1);
    assert(strstr(events,"eikfUFUF"));
    ICASE("reprepare reclaims through fixed sync");prepared();assert(backend.prepare(backend.context,&stream)==0 && sync_terminates==1);
    assert(released()==0 && sync_terminates==2);
    ICASE("halt unconfirmed keeps DMA data");prepared();assert(backend.trigger(backend.context,&stream,1)==0);halt_fault=2;
    assert(backend.release(backend.context,&stream)==-EIO && sync_kills==1 && !sync_terminates);simulated_reboot();
    ICASE("IRQ mask unconfirmed keeps DMA data");prepared();assert(backend.trigger(backend.context,&stream,1)==0);mask_fault=1;
    assert(backend.release(backend.context,&stream)==-EIO && sync_kills==1 && !sync_terminates);simulated_reboot();
    ICASE("reclaimed error remains visible");prepared();term_error=-EBUSY;assert(released()==-EBUSY && mem_frees==2);
    ICASE("remaining native descriptor quarantined");prepared();assert(backend.trigger(backend.context,&stream,1)==0);term_leaves=1;
    assert(backend.release(backend.context,&stream)==-EUCLEAN && sync_terminates==1);simulated_reboot();
    ICASE("runtime identity mismatch keeps callback context alive");prepared();assert(backend.trigger(backend.context,&stream,1)==0);
    native.vc.task.func=bad_task_function;
    assert(backend.release(backend.context,&stream)==-ESTALE && !sync_joins && !sync_terminates);simulated_reboot();
    for(int i=0;i<4;i++) {
        ICASE("invalid native binding before configure retains unknown channel");created();
        if(i==0)native.vc.chan.client_count=2;if(i==1)native.vc.task.func=bad_task_function;
        if(i==2)native.registers=(void *)0xffffff8001000004UL;if(i==3)native_fixture.controller.irq=0;
        assert(backend.acquire(backend.context,&stream)==-ESTALE && !allocs && !configs && !sync_joins);
        assert(backend.release(backend.context,&stream)==-ESTALE && !channel_releases && !unclaims);simulated_reboot();
    }
    reset();printf("%d real DMA adapter + native bind + fixed sync integration scenarios passed\n",cases);return 0;
}
'''
        self.run_code(code.replace("&channel", "&fixture_channel").replace("channel.device", "fixture_channel.device"))


if __name__ == "__main__":
    unittest.main()
