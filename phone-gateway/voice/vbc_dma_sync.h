/* SPDX-License-Identifier: GPL-2.0 */
#ifndef ORIGINAL_SIM_VBC_DMA_SYNC_H
#define ORIGINAL_SIM_VBC_DMA_SYNC_H

#include <linux/types.h>
#include <linux/dmaengine.h>

/* This is ONLY the fixed TYH211U driver layout, not a generic DMA helper.
 * The future loader must verify the image/function fingerprints and all
 * metadata before allowing this helper to see an exclusively owned channel.
 * The original card/driver cannot be unbound or modified during this lease.
 * stop is the verified native sprd_dma_stop pointer (one channel argument).
 */
struct vbc_dma_sync_binding {
	void (*stop)(void *native_channel);
	int (*terminate)(struct dma_chan *);
	void (*tasklet_function)(unsigned long);
	unsigned long register_base;
	unsigned int channel_number;
	unsigned int irq;
};

/* All three function identities must already match the fixed boot image. */
struct vbc_dma_sync_api {
	void (*stop)(void *native_channel);
	int (*terminate)(struct dma_chan *);
	void (*tasklet_function)(unsigned long);
};

/* Derive per-channel IRQ/register metadata from an already exclusively
 * requested native channel. Does not request/release a channel, stop DMA,
 * access registers or write native driver state. Caller retains its request,
 * device/driver lifetime and clocks through bind + stop. On failure out is zero.
 * This is not symbol/image verification or permission to execute stop.
 */
int vbc_dma_sync_bind(const struct vbc_dma_sync_api *, struct dma_chan *,
		      struct vbc_dma_sync_binding *out);

struct vbc_dma_sync_result {
	int error;
	bool callbacks_drained;
	bool hardware_stopped;
	bool interrupts_masked;
	bool descriptors_reclaimed;
	/* Set only when detached active storage could not safely be handed to
	 * the driver's free lists. Caller must retain it until device recovery.
	 */
	void *retained_descriptor;
};

/* Process context only; no registration, symbol lookup or automatic execution.
 * Caller serializes prepare/issue/release and holds clocks/device ownership.
 * IRQ/tasklet joins can wait; this is NOT a hard-time-bounded watchdog.
 * All four result booleans must be true before freeing DMA buffers/channel.
 * In particular, nonzero returns do not imply that release is safe. The DMA
 * adapter must preserve quarantine results; runtime binding/preflight remains
 * mandatory before either component may run on the phone.
 */
int vbc_dma_sync_stop(const struct vbc_dma_sync_binding *binding,
		      struct dma_chan *channel, struct vbc_dma_sync_result *result);

#endif
