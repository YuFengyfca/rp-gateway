// SPDX-License-Identifier: GPL-2.0
/* Fixed private layout derived from sprd-linux/ud710_bsp
 * 4aaa077fed8900894184c368fc764ab54bb50121 drivers/dma/sprd-dma.c.
 * This component is not registered or bound to the phone.
 */
#include <linux/types.h>
#include <linux/dma/sprd-dma.h>
#include <linux/errno.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/irqflags.h>
#include <linux/kernel.h>
#include <linux/list.h>
#include <linux/preempt.h>
#include <linux/spinlock.h>
#include <linux/string.h>
#include "virt-dma.h"
#include "vbc_dma_sync.h"

/* The active native descriptor embeds virt_dma_desc at offset zero. */
struct vbc_sprd_channel {
	struct virt_dma_chan vc;
	void __iomem *registers;
	struct sprd_dma_linklist link;
	struct dma_slave_config config;
	u32 number, uid;
	enum sprd_dma_chn_mode mode;
	enum sprd_dma_trg_mode trigger;
	enum sprd_dma_int_type interrupt;
	struct virt_dma_desc *active_descriptor;
};

struct vbc_sprd_device {
	struct dma_device device;
	void __iomem *global_registers;
	struct clk *clock, *ashb_clock;
	int irq;
	u32 channel_count;
	struct vbc_sprd_channel channels[0];
};

int vbc_dma_sync_bind(const struct vbc_dma_sync_api *api, struct dma_chan *channel,
		      struct vbc_dma_sync_binding *out)
{
	struct vbc_sprd_device *device;
	struct vbc_sprd_channel *native;
	unsigned long base, registers;
	unsigned int number;

	BUILD_BUG_ON(sizeof(struct dma_device) != 0x128);
	BUILD_BUG_ON(offsetof(struct dma_chan, device) != 0);
	BUILD_BUG_ON(offsetof(struct dma_chan, chan_id) != 0x10);
	BUILD_BUG_ON(offsetof(struct dma_chan, client_count) != 0x38);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_device, device) != 0);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_device, global_registers) != 0x128);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_device, clock) != 0x130);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_device, ashb_clock) != 0x138);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_device, irq) != 0x140);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_device, channel_count) != 0x144);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_device, channels) != 0x148);
	if (!out)
		return -EINVAL;
	memset(out, 0, sizeof(*out));
	if (!api || !api->stop || !api->terminate || !api->tasklet_function ||
	    !channel || !channel->device || !channel->device->dev)
		return -EINVAL;
	if (in_atomic() || irqs_disabled())
		return -EWOULDBLOCK;
	/* Validate native API before interpreting its private enclosing object. */
	if (channel->device->device_terminate_all != api->terminate ||
	    channel->device->device_synchronize || channel->client_count != 1)
		return -ESTALE;
	device = container_of(channel->device, struct vbc_sprd_device, device);
	if (!device->channel_count || device->channel_count > 64 ||
	    (unsigned int)device->device.chancnt != device->channel_count || device->irq <= 0 ||
	    device->irq >= 4096 || channel->chan_id < 0 ||
	    (unsigned int)channel->chan_id >= device->channel_count)
		return -ESTALE;
	number = channel->chan_id;
	native = &device->channels[number];
	if (&native->vc.chan != channel || native->number != number ||
	    native->vc.task.func != api->tasklet_function ||
	    native->vc.task.data != (unsigned long)&native->vc)
		return -ESTALE;
	base = (unsigned long)device->global_registers;
	if (base < 0xffffff8000000000UL || (base & 0xfff) || base > ~0UL - 0x2000)
		return -ESTALE;
	registers = base + 0x1000 + number * 0x40;
	if ((unsigned long)native->registers != registers)
		return -ESTALE;
	out->stop = api->stop;
	out->terminate = api->terminate;
	out->tasklet_function = api->tasklet_function;
	out->register_base = registers;
	out->channel_number = number;
	out->irq = device->irq;
	return 0;
}

static bool vbc_dma_lists_empty(struct virt_dma_chan *vc)
{
	return list_empty(&vc->desc_allocated) && list_empty(&vc->desc_submitted) &&
		list_empty(&vc->desc_issued) && list_empty(&vc->desc_completed);
}

int vbc_dma_sync_stop(const struct vbc_dma_sync_binding *binding,
		      struct dma_chan *channel, struct vbc_dma_sync_result *result)
{
	struct vbc_sprd_channel *native;
	struct virt_dma_chan *vc;
	struct virt_dma_desc *active;
	unsigned long flags;
	bool was_enabled, detached = false;
	int ret = -EINVAL;

	/* These exact offsets were observed in the installed boot image. They
	 * catch build-layout drift, not an unverified runtime/image binding.
	 */
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, vc) != 0);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, vc.lock) != 0x88);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, vc.cyclic) != 0xd0);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, registers) != 0xd8);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, link) != 0xe0);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, config) != 0xf8);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, number) != 0x138);
	BUILD_BUG_ON(offsetof(struct vbc_sprd_channel, active_descriptor) != 0x150);
	BUILD_BUG_ON(sizeof(struct vbc_sprd_channel) != 0x158);
	BUILD_BUG_ON(offsetof(struct virt_dma_desc, tx) != 0);
	BUILD_BUG_ON(offsetof(struct virt_dma_desc, node) != 0x48);
	BUILD_BUG_ON(sizeof(struct virt_dma_desc) != 0x58);
	if (!result)
		return -EINVAL;
	memset(result, 0, sizeof(*result));
	if (!binding || !channel || !channel->device || !binding->stop ||
	    !binding->terminate || !binding->tasklet_function || !binding->irq ||
	    binding->irq >= 4096 || binding->channel_number >= 64 ||
	    binding->register_base < 0xffffff8000000000UL || (binding->register_base & 3))
		goto done;
	ret = -EWOULDBLOCK;
	if (in_atomic() || irqs_disabled())
		goto done;
	native = container_of(channel, struct vbc_sprd_channel, vc.chan);
	vc = &native->vc;
	ret = -ESTALE;
	/* These are metadata reads of an already identity-verified driver object.
	 * No fault-prone speculative pointer search is done by this helper.
	 */
	if ((unsigned long)native->registers != binding->register_base ||
	    native->number != binding->channel_number ||
	    vc->task.func != binding->tasklet_function || vc->task.data != (unsigned long)vc ||
	    channel->device->device_terminate_all != binding->terminate ||
	    channel->device->device_synchronize)
		goto done;
	spin_lock_irqsave(&vc->lock, flags);
	active = native->active_descriptor;
	/* The verified start implementation uses list_del_init on active nodes. */
	if (active)
		detached = active->node.next == &active->node && active->node.prev == &active->node;
	was_enabled = !!(readl(native->registers + 8) & BIT(0));
	binding->stop(native);
	/* Block any later channel IRQ from scheduling our descriptor again. An
	 * already running tasklet may have copied its callback: join it below.
	 */
	native->active_descriptor = NULL;
	vc->cyclic = NULL;
	/* Only this channel's five interrupt enables are masked; status bits
	 * 24..28 are write-one-to-clear in the fixed controller implementation.
	 */
	writel((readl(native->registers + 12) & ~0x1fU) | 0x1f000000U,
	       native->registers + 12);
	result->interrupts_masked = !(readl(native->registers + 12) & 0x1fU);
	result->hardware_stopped = !(readl(native->registers + 8) & BIT(0)) &&
		(!was_enabled || (readl(native->registers) & BIT(2)));
	spin_unlock_irqrestore(&vc->lock, flags);
	synchronize_irq(binding->irq);
	tasklet_kill(&vc->task);
	result->callbacks_drained = true;
	/* Never hand memory back when halt is unconfirmed or list ownership is
	 * inconsistent. No terminate/free operation has occurred on this path.
	 */
	ret = -EIO;
	if (!result->hardware_stopped || !result->interrupts_masked || (active && !detached)) {
		result->retained_descriptor = active;
		if (result->hardware_stopped && result->interrupts_masked)
			ret = -EUCLEAN;
		goto done;
	}
	spin_lock_irqsave(&vc->lock, flags);
	if (active)
		list_add_tail(&active->node, &vc->desc_allocated);
	spin_unlock_irqrestore(&vc->lock, flags);
	/* current stays NULL; stock terminate reclaims the former active object
	 * through its own list path, without reviving it as an IRQ-visible active.
	 */
	ret = binding->terminate(channel);
	if (ret > 0)
		ret = -EIO;
	spin_lock_irqsave(&vc->lock, flags);
	result->descriptors_reclaimed = !native->active_descriptor && !vc->cyclic && vbc_dma_lists_empty(vc);
	spin_unlock_irqrestore(&vc->lock, flags);
	if (!result->descriptors_reclaimed && !ret)
		ret = -EUCLEAN;
done:
	result->error = ret;
	return ret;
}
