// SPDX-License-Identifier: GPL-2.0
/* Fixed-image status providers, inert until bound by an identity-checked
 * loader. Reference: ud710_bsp 4aaa077fed8900894184c368fc764ab54bb50121.
 */
#include <linux/errno.h>
#include <linux/io.h>
#include <linux/irqflags.h>
#include <linux/kernel.h>
#include <linux/mutex.h>
#include <linux/preempt.h>
#include <linux/regmap.h>
#include <linux/string.h>
#include "vbc_voice_state.h"

/* Exact native private layout; the loader must verify its image and fields.
 * Access primitives use readl for the shared count, as the original code does.
 */
struct vbc_agdsp_state { s32 ap_enable_cnt, cp_enable_cnt; };
struct vbc_agdsp_access {
	struct vbc_agdsp_state *state;
	u32 smem_phy_addr, smem_size, ddr_addr_offset;
	struct task_struct *thread;
	int ready;
	u8 dst, channel, mbx_core;
	struct regmap *agcp_ahb, *pmu_apb;
	u32 auto_agcp_access;
	u32 sleep_ctrl_reg, deepslp_mask, slp_status_reg, slp_status_mask;
	u32 pwr_status4_reg, sys_slp_mask, pwr_status3_reg, slp_mask;
	u32 access_reg, access_mask;
	spinlock_t lock;
};
struct vbc_dac_status { int interrupt_enabled, dma_enabled, dma_channel, int_count; };

static int vbc_state_context(void)
{
	return in_atomic() || irqs_disabled() ? -EWOULDBLOCK : 0;
}

int vbc_voice_state_verify_access(void *context, bool held)
{
	const struct vbc_voice_state_binding *binding = context;
	struct vbc_agdsp_access *access;
	unsigned long flags;
	u32 gate;
	s32 count;
	int ret;

	BUILD_BUG_ON(sizeof(struct vbc_agdsp_state) != 8);
	BUILD_BUG_ON(offsetof(struct vbc_agdsp_access, state) != 0);
	BUILD_BUG_ON(offsetof(struct vbc_agdsp_access, ready) != 0x20);
	BUILD_BUG_ON(offsetof(struct vbc_agdsp_access, agcp_ahb) != 0x28);
	BUILD_BUG_ON(offsetof(struct vbc_agdsp_access, auto_agcp_access) != 0x38);
	BUILD_BUG_ON(offsetof(struct vbc_agdsp_access, access_reg) != 0x5c);
	BUILD_BUG_ON(offsetof(struct vbc_agdsp_access, access_mask) != 0x60);
	BUILD_BUG_ON(offsetof(struct vbc_agdsp_access, lock) != 0x64);
	BUILD_BUG_ON(sizeof(struct vbc_agdsp_access) != 0x68);
	if (!binding || !binding->agdsp)
		return -EINVAL;
	ret = vbc_state_context();
	if (ret)
		return ret;
	access = binding->agdsp;
	spin_lock_irqsave(&access->lock, flags);
	ret = -ENODEV;
	if (!access->ready || !access->state || !access->agcp_ahb ||
	    !access->access_mask || (access->access_reg & 3))
		goto out;
	ret = -EOPNOTSUPP;
	if (access->auto_agcp_access)
		goto out;
	count = (s32)readl((void __iomem *)&access->state->ap_enable_cnt);
	ret = -EUCLEAN;
	if (count < 0 || (held && !count))
		goto out;
	ret = regmap_read(access->agcp_ahb, access->access_reg, &gate);
	if (ret) {
		if (ret > 0)
			ret = -EIO;
		goto out;
	}
	/* native disable clears the AP gate on the last AP reference, regardless
	 * of CP count. Other AP users may keep both count and gate positive.
	 */
	ret = (gate & access->access_mask) == (count ? access->access_mask : 0) ? 0 : -EIO;
out:
	spin_unlock_irqrestore(&access->lock, flags);
	return ret;
}

struct vbc_mcdt_sample {
	int interrupt_enabled, dma_enabled, dma_channel, slot;
	u32 request, route, ack;
};

static void vbc_read_mcdt_sample(const struct vbc_voice_state_binding *binding,
				struct vbc_mcdt_sample *sample)
{
	const struct vbc_dac_status *dac = binding->dac1_status;

	sample->interrupt_enabled = READ_ONCE(dac->interrupt_enabled);
	sample->dma_enabled = READ_ONCE(dac->dma_enabled);
	sample->dma_channel = READ_ONCE(dac->dma_channel);
	sample->slot = READ_ONCE(*binding->dac1_slot);
	sample->request = readl(binding->mcdt_base + 0xb0) & BIT(17);
	sample->route = (readl(binding->mcdt_base + 0x148) >> 4) & 0xf;
	sample->ack = (readl(binding->mcdt_base + 0x154) >> 4) & 0xf;
}

int vbc_voice_state_read_mcdt(void *context, struct vbc_mcdt_lease_state *out)
{
	const struct vbc_voice_state_binding *binding = context;
	struct vbc_mcdt_sample first, second;
	unsigned long flags;
	u32 clock;
	int ret;

	BUILD_BUG_ON(sizeof(struct vbc_dac_status) != 16);
	BUILD_BUG_ON(offsetof(struct vbc_dac_status, dma_enabled) != 4);
	BUILD_BUG_ON(offsetof(struct vbc_dac_status, dma_channel) != 8);
	if (!out)
		return -EINVAL;
	memset(out, 0, sizeof(*out));
	if (!binding || !binding->dac1_status || !binding->dac1_slot ||
	    !binding->mcdt_mutex || !binding->mcdt_lock ||
	    !binding->mcdt_base || !binding->mcdt_clock)
		return -EINVAL;
	ret = vbc_voice_state_verify_access(context, true);
	if (ret)
		return ret;
	mutex_lock(binding->mcdt_mutex);
	spin_lock_irqsave(binding->mcdt_lock, flags);
	ret = regmap_read(binding->mcdt_clock, 0, &clock);
	if (ret)
		goto out;
	ret = -EHOSTDOWN;
	if (!(clock & BIT(12)))
		goto out;
	vbc_read_mcdt_sample(binding, &first);
	smp_rmb();
	vbc_read_mcdt_sample(binding, &second);
	ret = -EAGAIN;
	if (memcmp(&first, &second, sizeof(first)))
		goto out;
	ret = regmap_read(binding->mcdt_clock, 0, &clock);
	if (ret)
		goto out;
	ret = -EHOSTDOWN;
	if (!(clock & BIT(12)))
		goto out;
	ret = -EUCLEAN;
	if (first.interrupt_enabled < 0 || first.interrupt_enabled > 1 ||
	    first.dma_enabled < 0 || first.dma_enabled > 1 ||
	    first.dma_channel < 0 || first.dma_channel > 4 || first.slot < 0 || first.slot > 1)
		goto out;
	out->interrupt_enabled = first.interrupt_enabled;
	out->dma_enabled = first.dma_enabled;
	out->dma_channel = first.dma_channel;
	out->slot_reserved = first.slot;
	out->hardware_request_enabled = !!first.request;
	out->hardware_dma_route = first.route;
	out->hardware_dma_ack = first.ack;
	ret = 0;
out:
	spin_unlock_irqrestore(binding->mcdt_lock, flags);
	mutex_unlock(binding->mcdt_mutex);
	return ret > 0 ? -EIO : ret;
}
