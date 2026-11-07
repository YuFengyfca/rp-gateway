/* SPDX-License-Identifier: GPL-2.0 */
#ifndef ORIGINAL_SIM_VBC_VOICE_DMA_H
#define ORIGINAL_SIM_VBC_VOICE_DMA_H

#include <linux/dmaengine.h>
#include "vbc_voice_pcm.h"
#include "vbc_dma_sync.h"

/* A fixed-image binding must provide these operations before this adapter can
 * be registered. There is no symbol lookup, fallback, module entry or automatic
 * registration here. claim/release must exclude the original VOIP FE and other
 * MCDT1 users for the entire stream, not merely observe that they were idle.
 * claim must also hold the AGDSP access/clock and suspend protection required
 * by this DMA stream until quiesce has finished and release relinquishes them.
 * release accepts partial claim failure and returns with no retained stream.
 *
 * quiesce reports hardware halt, callback drain and descriptor reclamation
 * independently, including channel interrupt masking. Only four true results
 * permit freeing buffers/channel.
 * Unconfirmed results quarantine the lease/memory/channel/context and retain
 * an owner module reference; no forced unload or implicit retry is permitted.
 * The adapter separately joins callbacks that already captured the ALSA stream,
 * so closing the file cannot leave a retained ALSA runtime pointer behind.
 * The stock driver lacks device_synchronize; its terminate_sync alone is not
 * a valid quiesce binding. The fixed helper still needs a verified loader and
 * the original FE/MCDT/clock lease before any registration is permitted.
 */
struct vbc_voice_dma_binding {
	struct device *device;
	struct module *owner;
	void *context;
	unsigned int expected_uid;
	unsigned long expected_fifo;
	/* release_required identifies THIS attempt, including partial failure.
	 * A busy existing owner must leave it false and must never be released.
	 */
	int (*claim)(void *, unsigned int *uid, unsigned long *fifo, bool *release_required);
	int (*release)(void *);
	int (*quiesce)(void *, struct dma_chan *, struct vbc_dma_sync_result *);
	/* Exactly one stop path: a custom quiesce OR this complete native API.
	 * Native mode derives metadata from the owned channel at acquisition and
	 * again at teardown, then invokes the real fixed bind/stop helpers.
	 */
	struct vbc_dma_sync_api native_sync;
	/* Original signatures, DDR32 == 5. All must have verified fixed-image ABI.
	 * alloc must return an owned page-aligned allocation of the requested size
	 * or zero; it cannot transfer an unrelated/stale address to this adapter.
	 */
	u32 (*alloc)(int memory_type, u32 *bytes);
	void (*free)(int memory_type, u32 address, u32 bytes);
	u32 (*translate)(int memory_type, u32 address, bool inverse);
};

/* Creates an inert DMA adapter and fills the PCM backend callbacks. The caller
 * holds binding.context alive through PCM unregister and adapter destroy.
 * Backend memory uses original DDR32 allocator and uncached audio_mem_vmap;
 * no PCM data is logged, exported or saved by this component.
 */
int vbc_voice_dma_create(const struct vbc_voice_dma_binding *binding,
			 struct vbc_voice_pcm_backend *backend);
/* Only after PCM unregister, with no acquired channel or retained substream. */
int vbc_voice_dma_destroy(struct vbc_voice_pcm_backend *backend);

#endif
