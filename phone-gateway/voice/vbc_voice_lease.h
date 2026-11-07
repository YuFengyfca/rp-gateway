/* SPDX-License-Identifier: GPL-2.0 */
#ifndef ORIGINAL_SIM_VBC_VOICE_LEASE_H
#define ORIGINAL_SIM_VBC_VOICE_LEASE_H

#include <linux/types.h>

struct file;
struct snd_pcm;
struct snd_pcm_substream;
struct vbc_voice_lease;

struct vbc_mcdt_lease_state {
	int interrupt_enabled;
	int dma_enabled;
	int dma_channel;
	int slot_reserved;
	bool hardware_request_enabled;
	int hardware_dma_route;
	int hardware_dma_ack;
};

/* Only fixed TYH211U card0/device6 FE_ST_VOIP, DAC1, UID6, FIFO 0x1490004.
 * These private functions/metadata must be identity-verified before binding.
 * read_mcdt reads consistent DAC1 software metadata AND request-enable state;
 * it must not read FIFO/audio data. It runs only with AGDSP access held.
 * The normal HAL must be verified to use non-O_APPEND opens. This protects
 * ordinary clients, not arbitrary root programs bypassing ALSA ownership.
 */
struct vbc_voice_lease_binding {
	unsigned int pcm_minor;
	bool normal_hal_nonappend_verified;
	void *state_context;
	int (*attach)(struct snd_pcm *, int, struct file *, struct snd_pcm_substream **);
	int (*mcdt_enable)(unsigned int channel, unsigned int watermark);
	void (*mcdt_disable)(unsigned int channel);
	unsigned long (*mcdt_fifo)(unsigned int channel);
	int (*read_mcdt)(void *state_context, struct vbc_mcdt_lease_state *);
	/* Under the native AGDSP state lock: check shared counter/access gate
	 * consistency, and a positive count when our reference is held. False
	 * does not demand a zero shared count: other owners may still hold refs.
	 */
	int (*verify_access_state)(void *state_context, bool our_reference_held);
};

/* Process context only. No module entry, runner or symbol lookup is provided. */
int vbc_voice_lease_create(const struct vbc_voice_lease_binding *, struct vbc_voice_lease **);
/* Direct callbacks for a future binding wrapper. Caller serializes them and
 * holds the owner module/context until release or quarantined device recovery.
 * Pair release exactly once only when release_required is true, including
 * partial failure. False means this attempt owns nothing (e.g. busy owner).
 */
int vbc_voice_lease_claim(void *, unsigned int *uid, unsigned long *fifo, bool *release_required);
int vbc_voice_lease_release(void *);
int vbc_voice_lease_destroy(struct vbc_voice_lease *);

#endif
