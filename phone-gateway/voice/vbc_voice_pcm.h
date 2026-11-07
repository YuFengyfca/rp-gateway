/* SPDX-License-Identifier: GPL-2.0 */
#ifndef ORIGINAL_SIM_VBC_VOICE_PCM_H
#define ORIGINAL_SIM_VBC_VOICE_PCM_H

#include <linux/types.h>
#include "vbc_voice_wire.h"

struct device;
struct module;
struct snd_pcm_substream;
struct snd_pcm_hw_params;
struct vbc_voice_pcm;

/* Hardware binding is deliberately separate from the ALSA endpoint.
 * All callbacks and their structure ABI must be independently verified.
 * acquire/release must provide exclusive MCDT/DMA ownership, including legacy
 * users; a prior idle observation is insufficient. release and hw_free must
 * accept partially failed acquisition/configuration. On return no callback may
 * still access this ALSA stream/runtime. On uncertain hardware shutdown a
 * backend may quarantine its own independently pinned context and memory;
 * later callbacks must be barred from retaining/accessing the ALSA stream.
 * hw_params supplies runtime->dma_area/dma_addr/dma_bytes and buffer metadata;
 * do not use the unchecked vendor open/close pair as these callbacks.
 * trigger and pointer must be atomic-safe, bounded, and must not send IPC.
 * Other callbacks run in process context under the endpoint operation mutex.
 * They must not re-enter this endpoint or its work queue. No callback may
 * retain substream after release. Successful return is exactly zero.
 */
struct vbc_voice_pcm_backend {
	void *context;
	int (*acquire)(void *, struct snd_pcm_substream *);
	int (*hw_params)(void *, struct snd_pcm_substream *,
			 struct snd_pcm_hw_params *);
	int (*prepare)(void *, struct snd_pcm_substream *);
	int (*trigger)(void *, struct snd_pcm_substream *, int command);
	unsigned long (*pointer)(void *, struct snd_pcm_substream *);
	int (*hw_free)(void *, struct snd_pcm_substream *);
	int (*release)(void *, struct snd_pcm_substream *);
};

/* This creates only a mono 16 kHz S16 playback endpoint. It is not duplex
 * completion. No module entry point or automatic registration is provided.
 * Caller must own backend/context/wire until unregister returns, supply a
 * fixed-image verified binding, and separately authorize registration/IO.
 * expires is an absolute jiffies deadline in the future, at most 60 seconds.
 * Each prepare sets a 10-second stop deadline and cannot extend expires.
 * A 100 ms process worker checks it: scheduler delay or a stuck backend can
 * delay stopping, so this is not a hard real-time deadline or a DSP watchdog.
 */
int vbc_voice_pcm_register(struct device *parent, struct module *owner,
			   const struct vbc_voice_wire *wire,
			   const struct vbc_voice_pcm_backend *backend,
			   unsigned long expires, struct vbc_voice_pcm **endpoint);

/* Disconnects the card, then waits for open file descriptors to close using
 * normal ALSA lifetime rules. It must not be called from an endpoint callback.
 * A stuck userspace FD can delay return: there is no forced module unload.
 * A zero result proves local cleanup only, never DSP acknowledgement.
 */
int vbc_voice_pcm_unregister(struct vbc_voice_pcm *endpoint);

#endif
