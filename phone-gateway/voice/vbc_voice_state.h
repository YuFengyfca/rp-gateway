/* SPDX-License-Identifier: GPL-2.0 */
#ifndef ORIGINAL_SIM_VBC_VOICE_STATE_H
#define ORIGINAL_SIM_VBC_VOICE_STATE_H

#include <linux/types.h>
#include <linux/spinlock.h>
#include "vbc_voice_lease.h"

struct mutex;
struct regmap;

/* Fixed original TYH211U metadata, held alive by the future image/device
 * loader. No pointer discovery, mapping, registration or hardware writes.
 * agdsp is the verified g_agdsp_access object, dac1_status is
 * &g_dac_channel[1], dac1_slot is &mcdt_dac_dma_channel[1]. The register base
 * is the original MCDT mapping, never a userspace address or new ioremap.
 * All pointers/offsets and regmap atomic access must be verified before use.
 */
struct vbc_voice_state_binding {
	void *agdsp;
	const void *dac1_status;
	const int *dac1_slot;
	struct mutex *mcdt_mutex;
	spinlock_t *mcdt_lock;
	void __iomem *mcdt_base;
	struct regmap *mcdt_clock;
};

/* Process context. Holds native AGDSP lock while reading shared AP count and
 * gate state; checks an owned reference when held=true. Auto-access mode is
 * deliberately unsupported until its runtime gate semantics are verified.
 */
int vbc_voice_state_verify_access(void *binding, bool held);
/* Caller owns an AGDSP reference and excludes old FE/other DAC1 writers for
 * the whole lease. Native locks + two samples detect transitions but do not
 * create exclusion: old status writers do not all use those locks. Reads only
 * status metadata, clock status, MCDT_DMA_EN and DAC route/ACK selection,
 * never FIFO/audio registers. Idle route/ACK values may legitimately be stale.
 * out is zero on failure. No callbacks are installed by these functions.
 */
int vbc_voice_state_read_mcdt(void *binding, struct vbc_mcdt_lease_state *out);

#endif
