#!/usr/bin/env python3
"""Execute fixed status readers with simulated native locks/regmap/MMIO.

No phone, kernel loading, register mapping, hardware writes or audio IO.
The same private-layout assertions are also compiled in the real ARM64 build.
"""
from pathlib import Path
import ast
import re
import subprocess
import tempfile
import unittest


PRELUDE = r'''
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <assert.h>
typedef uint8_t u8;
typedef uint32_t u32;
typedef int32_t s32;
#define __iomem
#define BIT(x) (1U<<(x))
#define READ_ONCE(x) (*(volatile __typeof__(x) *)&(x))
#define BUILD_BUG_ON(x) _Static_assert(!(x), "private layout")
#ifndef EUCLEAN
#define EUCLEAN 117
#endif
typedef struct { int held; } spinlock_t;
struct mutex { int held; };
struct regmap { int kind; };
static int kernel_atomic,kernel_irq,locks,barriers;
static int in_atomic(void) { return kernel_atomic; }
static int irqs_disabled(void) { return kernel_irq; }
static void mutex_lock(struct mutex *m) { assert(!m->held);m->held=1;++locks; }
static void mutex_unlock(struct mutex *m) { assert(m->held);m->held=0;--locks; }
#define spin_lock_irqsave(m,f) do { (f)=0;assert(!(m)->held);(m)->held=1;++locks; } while(0)
#define spin_unlock_irqrestore(m,f) do { (void)(f);assert((m)->held);(m)->held=0;--locks; } while(0)
#define smp_rmb() do { ++barriers; } while(0)
static u32 readl(const void *);
static int regmap_read(struct regmap *,unsigned,u32 *);
'''


HARNESS = r'''
static struct vbc_agdsp_access access;
static struct vbc_agdsp_state shared;
static struct vbc_dac_status dac;
static int slot;
static struct mutex native_mutex;
static spinlock_t native_spin;
static struct regmap gate_map,clock_map;
static u32 registers[128],gate_value,clock_value;
static struct vbc_voice_state_binding binding;
static int gate_error,clock_error,clock_error_call,gate_reads,clock_reads,request_reads,count_reads;
static int mutate_status,mutate_request,drop_clock;
static u32 readl(const void *address) {
    if(address==&shared.ap_enable_cnt) {
        assert(access.lock.held && locks==1);++count_reads;return (u32)shared.ap_enable_cnt;
    }
    assert(address==(unsigned char *)registers+0xb0 || address==(unsigned char *)registers+0x148 || address==(unsigned char *)registers+0x154);
    assert(native_mutex.held && native_spin.held && locks==2 && shared.ap_enable_cnt>0);
    if(address!=(unsigned char *)registers+0xb0)return *(const u32 *)address;
    u32 v=registers[0xb0/4];++request_reads;
    if(request_reads==1 && mutate_status)dac.dma_enabled=1;
    if(request_reads==1 && mutate_request)registers[0xb0/4]^=BIT(17);
    return v;
}
static int regmap_read(struct regmap *map,unsigned reg,u32 *value) {
    if(map==&gate_map) {
        assert(reg==access.access_reg && access.lock.held && locks==1);++gate_reads;
        *value=gate_value;return gate_error;
    }
    assert(map==&clock_map && reg==0 && native_mutex.held && native_spin.held && locks==2);
    ++clock_reads;*value=drop_clock && clock_reads==2?0:clock_value;
    return clock_error_call==clock_reads?clock_error:0;
}
static void reset(void) {
    assert(!locks);memset(&access,0,sizeof(access));memset(&dac,0,sizeof(dac));
    memset(registers,0,sizeof(registers));shared.ap_enable_cnt=3;shared.cp_enable_cnt=0;
    access.state=&shared;access.ready=1;access.agcp_ahb=&gate_map;access.access_reg=0x10;access.access_mask=BIT(2);
    gate_value=BIT(2);clock_value=BIT(12);slot=0;
    binding=(struct vbc_voice_state_binding){.agdsp=&access,.dac1_status=&dac,.dac1_slot=&slot,
        .mcdt_mutex=&native_mutex,.mcdt_lock=&native_spin,.mcdt_base=registers,.mcdt_clock=&clock_map};
    gate_error=clock_error=clock_error_call=gate_reads=clock_reads=request_reads=count_reads=0;
    mutate_status=mutate_request=drop_clock=kernel_atomic=kernel_irq=barriers=0;
}
static void read_error(int error) {
    struct vbc_mcdt_lease_state out;memset(&out,0xa5,sizeof(out));
    assert(vbc_voice_state_read_mcdt(&binding,&out)==error);
    struct vbc_mcdt_lease_state zero={0};assert(!memcmp(&out,&zero,sizeof(out)) && !locks);
}
'''


MAIN = r'''
int main(void) {
    int i,cases=0;
    struct vbc_mcdt_lease_state out;
#define CASE(name) do { (void)(name);++cases;reset(); } while(0)
    CASE("owned access");assert(!vbc_voice_state_verify_access(&binding,true) && count_reads==1 && gate_reads==1 && !locks);
    CASE("other users retain gate");assert(!vbc_voice_state_verify_access(&binding,false));
    CASE("last reference gone");shared.ap_enable_cnt=0;gate_value=0;assert(!vbc_voice_state_verify_access(&binding,false));
    CASE("owned reference lost");shared.ap_enable_cnt=0;assert(vbc_voice_state_verify_access(&binding,true)==-EUCLEAN && !gate_reads);
    CASE("negative count");shared.ap_enable_cnt=-1;assert(vbc_voice_state_verify_access(&binding,false)==-EUCLEAN && !gate_reads);
    CASE("owned gate absent");gate_value=0;assert(vbc_voice_state_verify_access(&binding,true)==-EIO);
    CASE("unreleased last gate");shared.ap_enable_cnt=0;assert(vbc_voice_state_verify_access(&binding,false)==-EIO);
    CASE("multi-bit gate complete");access.access_mask|=BIT(3);gate_value|=BIT(3);assert(!vbc_voice_state_verify_access(&binding,true));
    CASE("multi-bit gate partial");access.access_mask|=BIT(3);assert(vbc_voice_state_verify_access(&binding,true)==-EIO);
    CASE("unrelated gate bits");gate_value|=BIT(10);assert(!vbc_voice_state_verify_access(&binding,true));
    CASE("missing binding");assert(vbc_voice_state_verify_access(NULL,true)==-EINVAL);
    CASE("missing access");binding.agdsp=NULL;assert(vbc_voice_state_verify_access(&binding,true)==-EINVAL);
    for(i=0;i<5;i++) {
        CASE("native metadata missing");
        if(i==0)access.ready=0;if(i==1)access.state=NULL;if(i==2)access.agcp_ahb=NULL;
        if(i==3)access.access_mask=0;if(i==4)access.access_reg|=1;
        assert(vbc_voice_state_verify_access(&binding,true)==-ENODEV && !count_reads && !gate_reads && !locks);
    }
    CASE("auto gate unsupported");access.auto_agcp_access=1;assert(vbc_voice_state_verify_access(&binding,true)==-EOPNOTSUPP && !count_reads);
    CASE("gate read error");gate_error=-ETIMEDOUT;assert(vbc_voice_state_verify_access(&binding,true)==-ETIMEDOUT && !locks);
    CASE("positive gate read error");gate_error=3;assert(vbc_voice_state_verify_access(&binding,true)==-EIO && !locks);
    for(i=0;i<2;i++) {
        CASE("nonprocess access");kernel_atomic=i==0;kernel_irq=i==1;
        assert(vbc_voice_state_verify_access(&binding,true)==-EWOULDBLOCK && !count_reads && !gate_reads && !locks);
    }
    CASE("empty DAC1");assert(!vbc_voice_state_read_mcdt(&binding,&out));
    assert(!out.interrupt_enabled && !out.dma_enabled && !out.dma_channel && !out.slot_reserved && !out.hardware_request_enabled);
    assert(clock_reads==2 && request_reads==2 && barriers==1 && !locks);
    CASE("owned DAC1");dac.dma_enabled=slot=1;dac.dma_channel=1;registers[0xb0/4]=BIT(17);registers[0x148/4]=registers[0x154/4]=1<<4;
    assert(!vbc_voice_state_read_mcdt(&binding,&out) && out.dma_enabled==1 && out.dma_channel==1 && out.slot_reserved==1 && out.hardware_request_enabled && out.hardware_dma_route==1 && out.hardware_dma_ack==1);
    CASE("foreign interrupt reported");dac.interrupt_enabled=1;assert(!vbc_voice_state_read_mcdt(&binding,&out) && out.interrupt_enabled==1);
    CASE("wrong channel reported");dac.dma_enabled=1;dac.dma_channel=4;assert(!vbc_voice_state_read_mcdt(&binding,&out) && out.dma_channel==4);
    CASE("other request bits ignored");registers[0xb0/4]=BIT(16)|BIT(18);assert(!vbc_voice_state_read_mcdt(&binding,&out) && !out.hardware_request_enabled);
    CASE("orphan request reported");registers[0xb0/4]=BIT(17);assert(!vbc_voice_state_read_mcdt(&binding,&out) && !out.dma_enabled && out.hardware_request_enabled);
    CASE("idle route selection remains visible");registers[0x148/4]=0x76;registers[0x154/4]=0x98;assert(!vbc_voice_state_read_mcdt(&binding,&out) && out.hardware_dma_route==7 && out.hardware_dma_ack==9 && !out.dma_enabled);
    CASE("clock absent");clock_value=0;read_error(-EHOSTDOWN);assert(clock_reads==1 && !request_reads);
    CASE("clock changes");drop_clock=1;read_error(-EHOSTDOWN);assert(clock_reads==2 && request_reads==2);
    CASE("software transition");mutate_status=1;read_error(-EAGAIN);assert(clock_reads==1 && request_reads==2);
    CASE("hardware transition");mutate_request=1;read_error(-EAGAIN);
    for(i=1;i<=2;i++) {
        CASE("clock read error");clock_error=-ETIMEDOUT;clock_error_call=i;read_error(-ETIMEDOUT);
        CASE("positive clock read error");clock_error=1;clock_error_call=i;read_error(-EIO);
    }
    for(i=0;i<8;i++) {
        CASE("invalid DAC metadata");
        if(i==0)dac.interrupt_enabled=-1;if(i==1)dac.interrupt_enabled=2;
        if(i==2)dac.dma_enabled=-1;if(i==3)dac.dma_enabled=2;
        if(i==4)dac.dma_channel=-1;if(i==5)dac.dma_channel=5;if(i==6)slot=-1;if(i==7)slot=2;
        read_error(-EUCLEAN);
    }
    for(i=0;i<7;i++) {
        CASE("missing MCDT binding field");
        if(i==0)binding.dac1_status=NULL;if(i==1)binding.dac1_slot=NULL;if(i==2)binding.mcdt_mutex=NULL;
        if(i==3)binding.mcdt_lock=NULL;if(i==4)binding.mcdt_base=NULL;if(i==5)binding.mcdt_clock=NULL;
        if(i==6)binding.agdsp=NULL;read_error(-EINVAL);assert(!request_reads && !clock_reads);
    }
    CASE("no output");assert(vbc_voice_state_read_mcdt(&binding,NULL)==-EINVAL && !count_reads);
    CASE("no binding zeroes output");memset(&out,0xa5,sizeof(out));assert(vbc_voice_state_read_mcdt(NULL,&out)==-EINVAL);
    struct vbc_mcdt_lease_state zero={0};assert(!memcmp(&out,&zero,sizeof(out)));
    CASE("access failure blocks MCDT");gate_error=-EIO;read_error(-EIO);assert(!request_reads && !clock_reads);
    for(i=0;i<2;i++) {
        CASE("nonprocess MCDT");kernel_atomic=i==0;kernel_irq=i==1;read_error(-EWOULDBLOCK);
        assert(!count_reads && !request_reads && !clock_reads && !locks);
    }
    assert(!locks);printf("%d fixed access/MCDT state scenarios passed\n",cases);return 0;
}
'''


class VoiceStateTests(unittest.TestCase):
    def test_real_lease_with_real_state(self):
        directory = Path(__file__).resolve().parent
        tree = ast.parse((directory / "test_vbc_voice_lease.py").read_text())
        fixture = {node.targets[0].id: ast.literal_eval(node.value)
                   for node in tree.body if isinstance(node, ast.Assign)
                   and isinstance(node.targets[0], ast.Name)
                   and node.targets[0].id in ("PRELUDE", "HARNESS")}
        code = fixture["PRELUDE"] + INTEGRATION_PRELUDE
        for name in ("vbc_voice_lease.h", "vbc_voice_state.h", "vbc_voice_state.c", "vbc_voice_lease.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        code += INTEGRATION_GLOBALS
        harness = fixture["HARNESS"]
        for name in ("read_mcdt", "verify_access_state"):
            start = harness.index("static int " + name + "(")
            brace, depth = harness.index("{", start), 1
            end = brace + 1
            while depth:
                depth += (harness[end] == "{") - (harness[end] == "}")
                end += 1
            harness = harness[:start] + harness[end:]
        harness = harness.replace("binding.read_mcdt=read_mcdt", "binding.read_mcdt=vbc_voice_state_read_mcdt")
        harness = harness.replace("binding.verify_access_state=verify_access_state;binding.state_context=&mcdt",
                                  "binding.verify_access_state=vbc_voice_state_verify_access;binding.state_context=&state_binding")
        harness = harness.replace("mcdt.hardware_dma_route=mcdt.hardware_dma_ack=1;return enable_result;",
                                  "mcdt.hardware_dma_route=mcdt.hardware_dma_ack=1;state_sync_mcdt();return enable_result;")
        harness = harness.replace("if(!disable_stuck)memset(&mcdt,0,sizeof(mcdt));",
                                  "if(!disable_stuck)memset(&mcdt,0,sizeof(mcdt));state_sync_mcdt();")
        harness = harness.replace("release_required=true;int ret=vbc_voice_lease_claim",
                                  "release_required=true;state_sync_mcdt();int ret=vbc_voice_lease_claim")
        code += harness + INTEGRATION_MAIN
        self.compile_and_run(code)

    def test_fixed_state_readers(self):
        directory = Path(__file__).resolve().parent
        code = PRELUDE
        for name in ("vbc_voice_lease.h", "vbc_voice_state.h", "vbc_voice_state.c"):
            code += "\n" + re.sub(r"^#include .*\n", "", (directory / name).read_text(), flags=re.M)
        code += HARNESS + MAIN
        self.compile_and_run(code)

    def compile_and_run(self, code):
        with tempfile.TemporaryDirectory(prefix="esim-voice-state-") as tmp:
            source, binary = Path(tmp) / "test.c", Path(tmp) / "test"
            source.write_text(code)
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-fsanitize=address,undefined", "-g", str(source), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())


INTEGRATION_PRELUDE = r'''
typedef uint8_t u8;
typedef int32_t s32;
#define __iomem
#define BIT(x) (1U<<(x))
#define READ_ONCE(x) (*(volatile __typeof__(x) *)&(x))
typedef struct { int held; } spinlock_t;
struct regmap { int kind; };
#define spin_lock_irqsave(m,f) do { (f)=0;assert(!(m)->held);(m)->held=1;++locks; } while(0)
#define spin_unlock_irqrestore(m,f) do { (void)(f);assert((m)->held);(m)->held=0;--locks; } while(0)
#define smp_rmb() do { } while(0)
static u32 readl(const void *);
static int regmap_read(struct regmap *,unsigned,u32 *);
'''

INTEGRATION_GLOBALS = r'''
static struct vbc_voice_state_binding state_binding;
static struct vbc_agdsp_access native_access;
static struct vbc_agdsp_state native_shared;
static struct vbc_dac_status native_dac;
static int native_slot;
static void state_sync_mcdt(void);
static struct mutex state_mutex;
static spinlock_t state_spin;
static struct regmap state_gate,state_clock;
static u32 state_registers[128],state_gate_value,state_clock_value;
static int state_gate_error,state_fail_after_put,state_unstable,state_reads,state_request_off,state_route_override,state_ack_override;
'''

INTEGRATION_MAIN = r'''
static void state_sync_mcdt(void) {
    native_dac.interrupt_enabled=mcdt.interrupt_enabled;native_dac.dma_enabled=mcdt.dma_enabled;
    native_dac.dma_channel=mcdt.dma_channel;native_dac.int_count=0;native_slot=mcdt.slot_reserved;
}
static u32 readl(const void *p) {
    if(p==&native_shared.ap_enable_cnt) { assert(native_access.lock.held);return clock_refs; }
    assert(state_mutex.held && state_spin.held && clock_refs==4);
    if(p==(unsigned char *)state_registers+0x148)return (u32)(state_route_override>=0?state_route_override:mcdt.hardware_dma_route)<<4;
    if(p==(unsigned char *)state_registers+0x154)return (u32)(state_ack_override>=0?state_ack_override:mcdt.hardware_dma_ack)<<4;
    assert(p==(unsigned char *)state_registers+0xb0);
    u32 v=!state_request_off && mcdt.hardware_request_enabled?BIT(17):0;
    if(++state_reads==1 && state_unstable)native_dac.dma_enabled=1;
    return v;
}
static int regmap_read(struct regmap *map,unsigned reg,u32 *v) {
    if(map==&state_gate) {
        assert(native_access.lock.held && reg==0x10);*v=state_gate_value;
        return state_gate_error || (state_fail_after_put && access_puts)?-EIO:0;
    }
    assert(map==&state_clock && reg==0 && state_mutex.held && state_spin.held);
    *v=state_clock_value;return 0;
}
static void state_reset(void) {
    memset(&native_access,0,sizeof(native_access));
    native_access.state=&native_shared;native_access.ready=1;native_access.agcp_ahb=&state_gate;
    native_access.access_reg=0x10;native_access.access_mask=BIT(2);
    state_binding=(struct vbc_voice_state_binding){.agdsp=&native_access,.dac1_status=&native_dac,
        .dac1_slot=&native_slot,.mcdt_mutex=&state_mutex,.mcdt_lock=&state_spin,
        .mcdt_base=state_registers,.mcdt_clock=&state_clock};
    state_gate_value=BIT(2);state_clock_value=BIT(12);
    state_gate_error=state_fail_after_put=state_unstable=state_reads=state_request_off=0;state_route_override=state_ack_override=-1;
}
#undef CASE
#define CASE(name) do { (void)(name);++cases;reset();state_reset(); } while(0)
int main(void) {
    CASE("normal ownership/readback/release");claimed();release_normal();assert(access_gets==1 && access_puts==1 && released==2);
    CASE("missing clock before enable");created();state_clock_value=0;assert(claim_lease()==-EHOSTDOWN && !mcdt_enables);release_normal();
    CASE("bad shared gate before enable");created();state_gate_value=0;assert(claim_lease()==-EIO && !mcdt_enables);state_gate_value=BIT(2);release_normal();
    CASE("gate read error before enable");created();state_gate_error=1;assert(claim_lease()==-EIO && !mcdt_enables);state_gate_error=0;release_normal();
    CASE("foreign DAC request remains");created();mcdt.hardware_request_enabled=true;assert(claim_lease()==-EBUSY && !mcdt_enables);release_normal();assert(!mcdt_disables && mcdt.hardware_request_enabled);
    CASE("foreign slot remains");created();mcdt.slot_reserved=1;assert(claim_lease()==-EBUSY);release_normal();assert(!mcdt_disables && mcdt.slot_reserved==1);
    CASE("metadata transition refuses enable");created();state_unstable=1;assert(claim_lease()==-EAGAIN && !mcdt_enables);release_normal();
    CASE("request write not visible");created();state_request_off=1;assert(claim_lease()==-ESTALE && mcdt_enables==1);release_normal();assert(mcdt_disables==1);
    CASE("route write not visible");created();state_route_override=0;assert(claim_lease()==-ESTALE && mcdt_enables==1);release_normal();
    CASE("ACK write not visible");created();state_ack_override=0;assert(claim_lease()==-ESTALE && mcdt_enables==1);release_normal();
    CASE("clock gone during release retains resources");claimed();state_clock_value=0;assert(vbc_voice_lease_release(lease)==-EHOSTDOWN && !access_puts && !released);simulated_recovery();
    CASE("silent shared disable read error retains resources");claimed();state_fail_after_put=1;
    assert(vbc_voice_lease_release(lease)==-EIO && access_puts==1 && !released && lease->access_uncertain);simulated_recovery();
    CASE("auto access unsupported fails closed");created();native_access.auto_agcp_access=1;
    assert(claim_lease()==-EOPNOTSUPP && !mcdt_enables);native_access.auto_agcp_access=0;release_normal();
    CASE("enable error remains ambiguous");created();access_error=-EBUSY;assert(claim_lease()==-EBUSY);
    assert(vbc_voice_lease_release(lease)==-EBUSY && !access_puts && !released);simulated_recovery();
    CASE("ordinary existing stream prevents native reads");created();streams[1].ref_count=1;
    assert(claim_lease()==-EBUSY && !access_gets && !state_reads);release_normal();
    CASE("double acquisition does not release existing owner");claimed();assert(claim_lease()==-EBUSY && !release_required && !access_puts);release_normal();
    assert(!locks && !state_mutex.held && !state_spin.held && !native_access.lock.held);
    printf("%d real lease + real state integration scenarios passed\n",cases);return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
