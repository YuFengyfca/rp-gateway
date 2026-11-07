// SPDX-License-Identifier: GPL-2.0
/* Fixed original-FE reservation and DAC1/AGDSP lease. Inert until a separately
 * reviewed, identity-checked loader supplies private callbacks and invokes it.
 */
#include <linux/device.h>
#include <linux/errno.h>
#include <linux/fs.h>
#include <linux/irqflags.h>
#include <linux/kernel.h>
#include <linux/mutex.h>
#include <linux/pm_wakeup.h>
#include <linux/preempt.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <sound/core.h>
#include <sound/minors.h>
#include <sound/pcm.h>
#include "agdsp_access.h"
#include "vbc_voice_lease.h"

#define VBC_LEGACY_PCM_MINOR 11
#define VBC_MCDT_UID 6
#define VBC_MCDT_FIFO 0x01490004UL

struct vbc_voice_lease {
	struct vbc_voice_lease_binding binding;
	struct mutex lock;
	struct wakeup_source *wakeup;
	struct snd_pcm *pcm;
	struct snd_pcm_substream *reserved[2];
	struct snd_pcm_runtime *runtime[2];
	bool active, wake_held, access_held, access_uncertain, mcdt_held, broken;
	int fault;
};

static int vbc_lease_error(int ret)
{
	return ret > 0 ? -EIO : ret;
}

static bool vbc_mcdt_empty(const struct vbc_mcdt_lease_state *state)
{
	return !state->interrupt_enabled && !state->dma_enabled && !state->dma_channel &&
		!state->slot_reserved && !state->hardware_request_enabled;
}

static bool vbc_reservation_valid(struct vbc_voice_lease *lease, int stream)
{
	struct snd_pcm_substream *s = lease->reserved[stream];
	struct snd_pcm_runtime *r = lease->runtime[stream];

	return s && r && s == lease->pcm->streams[stream].substream && s->runtime == r &&
		s->ref_count == 1 && !s->hw_opened && !s->pcm_release &&
		s->pcm == lease->pcm && s->stream == stream && !snd_pcm_stream_linked(s) &&
		lease->pcm->streams[stream].substream_opened == 1 &&
		r->status && r->status->state == SNDRV_PCM_STATE_OPEN &&
		!r->private_data && !r->private_free && !r->hw_constraints.rules &&
		!atomic_read(&s->mmap_count);
}

static int vbc_reserve_legacy(struct vbc_voice_lease *lease)
{
	struct snd_pcm *pcm;
	struct file file = { .f_flags = O_NONBLOCK };
	struct snd_pcm_substream *s;
	int ret = -ESTALE, stream;

	pcm = snd_lookup_minor_data(lease->binding.pcm_minor, SNDRV_DEVICE_TYPE_PCM_PLAYBACK);
	if (!pcm)
		return -ENODEV;
	lease->pcm = pcm; /* snd_lookup_minor_data holds card_dev until unref. */
	mutex_lock(&pcm->open_mutex);
	if (!pcm->card || pcm->card->number != 0 || pcm->device != 6 ||
	    strcmp(pcm->card->id, "sprdphonesc2730") || strcmp(pcm->id, "FE_ST_VOIP (*)") ||
	    (pcm->info_flags & SNDRV_PCM_INFO_HALF_DUPLEX))
		goto out;
	ret = -ENODEV;
	if (pcm->card->shutdown)
		goto out;
	ret = -EBUSY;
	for (stream = 0; stream < 2; stream++) {
		s = pcm->streams[stream].substream;
		if (pcm->streams[stream].substream_count != 1 || !s || s->next ||
		    s->ref_count || s->runtime || s->hw_opened || s->pcm_release ||
		    pcm->streams[stream].substream_opened)
			goto out;
	}
	for (stream = 0; stream < 2; stream++) {
		struct snd_pcm_substream *expected = pcm->streams[stream].substream;

		s = NULL;
		ret = vbc_lease_error(lease->binding.attach(pcm, stream, &file, &s));
		if (s && s == expected && s->runtime) {
			lease->reserved[stream] = s;
			lease->runtime[stream] = s->runtime;
		}
		if ((s && s != expected) ||
		    (expected->runtime && !lease->reserved[stream])) {
			lease->broken = true;
			ret = ret ? ret : -EUCLEAN;
			goto out;
		}
		if (ret)
			goto out;
		if (!vbc_reservation_valid(lease, stream)) {
			lease->broken = true;
			ret = -EUCLEAN;
			goto out;
		}
	}
	ret = 0;
out:
	mutex_unlock(&pcm->open_mutex);
	return ret;
}

int vbc_voice_lease_create(const struct vbc_voice_lease_binding *binding,
			   struct vbc_voice_lease **out)
{
	struct vbc_voice_lease *lease;

	/* Installed attach/release disassembly and native exported type CRCs. */
	BUILD_BUG_ON(offsetof(struct file, f_flags) != 0x40);
	BUILD_BUG_ON(offsetof(struct snd_pcm, streams[0].substream) != 0xd0);
	BUILD_BUG_ON(sizeof(struct snd_pcm_str) != 0x310);
	BUILD_BUG_ON(offsetof(struct snd_pcm_substream, runtime) != 0x118);
	BUILD_BUG_ON(offsetof(struct snd_pcm_substream, ref_count) != 0x198);
	BUILD_BUG_ON(offsetof(struct snd_pcm_substream, pcm_release) != 0x1a8);
	BUILD_BUG_ON(offsetof(struct snd_pcm_runtime, status) != 0x100);
	if (!out)
		return -EINVAL;
	*out = NULL;
	if (in_atomic() || irqs_disabled())
		return -EWOULDBLOCK;
	if (!binding || binding->pcm_minor != VBC_LEGACY_PCM_MINOR ||
	    !binding->normal_hal_nonappend_verified || !binding->state_context || !binding->attach ||
	    !binding->mcdt_enable || !binding->mcdt_disable || !binding->mcdt_fifo ||
	    !binding->read_mcdt || !binding->verify_access_state)
		return -EINVAL;
	lease = kzalloc(sizeof(*lease), GFP_KERNEL);
	if (!lease)
		return -ENOMEM;
	lease->binding = *binding;
	mutex_init(&lease->lock);
	lease->wakeup = wakeup_source_register("original-sim-voice-lease");
	if (!lease->wakeup) {
		kfree(lease);
		return -ENOMEM;
	}
	*out = lease;
	return 0;
}

int vbc_voice_lease_claim(void *context, unsigned int *uid, unsigned long *fifo,
			bool *release_required)
{
	struct vbc_voice_lease *lease = context;
	struct vbc_mcdt_lease_state state;
	int ret;

	if (!release_required)
		return -EINVAL;
	*release_required = false;
	if (!lease || !uid || !fifo)
		return -EINVAL;
	*uid = 0;
	*fifo = 0;
	if (in_atomic() || irqs_disabled())
		return -EWOULDBLOCK;
	if (!mutex_trylock(&lease->lock))
		return -EBUSY;
	ret = lease->fault ? lease->fault : -EBUSY;
	if (lease->active || lease->broken || lease->fault)
		goto out;
	lease->active = true;
	*release_required = true;
	ret = vbc_reserve_legacy(lease);
	if (ret)
		goto out;
	__pm_stay_awake(lease->wakeup);
	lease->wake_held = true;
	ret = agdsp_access_enable();
	/* Nonzero status cannot identify reference ownership: -EBUSY can be a
	 * mailbox failure BEFORE increment or a wake timeout AFTER increment.
	 * Only success proves one reference. Nonzero errors can also propagate
	 * from lower layers, so errno alone never proves a safe rollback path.
	 * Errors retain the lease, never decrement a possibly foreign reference.
	 */
	if (!ret)
		lease->access_held = true;
	else
		lease->access_uncertain = true;
	ret = vbc_lease_error(ret);
	if (ret)
		goto out;
	ret = vbc_lease_error(lease->binding.verify_access_state(lease->binding.state_context, true));
	if (ret)
		goto out;
	ret = vbc_lease_error(lease->binding.read_mcdt(lease->binding.state_context, &state));
	if (ret)
		goto out;
	ret = -EBUSY;
	if (!vbc_mcdt_empty(&state))
		goto out;
	ret = lease->binding.mcdt_enable(1, 320);
	if (ret <= 0) {
		int status = vbc_lease_error(lease->binding.read_mcdt(lease->binding.state_context, &state));

		if (status || !vbc_mcdt_empty(&state))
			lease->broken = true;
		ret = ret ? ret : -EIO;
		goto out;
	}
	lease->mcdt_held = true;
	if (ret != VBC_MCDT_UID) {
		ret = -ESTALE;
		goto out;
	}
	ret = vbc_lease_error(lease->binding.read_mcdt(lease->binding.state_context, &state));
	if (ret)
		goto out;
	ret = -ESTALE;
	if (state.interrupt_enabled || state.dma_enabled != 1 || state.dma_channel != 1 ||
	    state.slot_reserved != 1 || !state.hardware_request_enabled ||
	    state.hardware_dma_route != 1 || state.hardware_dma_ack != 1 ||
	    lease->binding.mcdt_fifo(1) != VBC_MCDT_FIFO)
		goto out;
	*uid = VBC_MCDT_UID;
	*fifo = VBC_MCDT_FIFO;
	ret = 0;
out:
	if (ret && (lease->broken || lease->access_uncertain) && !lease->fault)
		lease->fault = ret;
	mutex_unlock(&lease->lock);
	return ret;
}

int vbc_voice_lease_release(void *context)
{
	struct vbc_voice_lease *lease = context;
	struct vbc_mcdt_lease_state state;
	struct snd_pcm *pcm;
	struct snd_card *card = NULL;
	int ret = 0, stream;
	bool pcm_locked = false;

	if (!lease)
		return -EINVAL;
	if (in_atomic() || irqs_disabled())
		return -EWOULDBLOCK;
	mutex_lock(&lease->lock);
	if (!lease->active)
		goto out;
	ret = lease->fault ? lease->fault : -EUCLEAN;
	if (lease->broken || lease->access_uncertain)
		goto retain;
	pcm = lease->pcm;
	if (pcm) {
		mutex_lock(&pcm->open_mutex);
		pcm_locked = true;
		if (!pcm->card)
			goto retain;
		for (stream = 0; stream < 2; stream++)
			if (lease->reserved[stream] && !vbc_reservation_valid(lease, stream))
				goto retain;
	}
	if (lease->mcdt_held) {
		lease->binding.mcdt_disable(1);
		ret = vbc_lease_error(lease->binding.read_mcdt(lease->binding.state_context, &state));
		if (ret || !vbc_mcdt_empty(&state)) {
			if (!ret)
				ret = -EIO;
			goto retain;
		}
		lease->mcdt_held = false;
	}
	if (lease->access_held) {
		ret = vbc_lease_error(agdsp_access_disable());
		if (ret)
			goto retain;
		lease->access_held = false;
		ret = vbc_lease_error(lease->binding.verify_access_state(lease->binding.state_context, false));
		if (ret) {
			lease->access_uncertain = true;
			goto retain;
		}
	}
	if (pcm) {
		for (stream = 1; stream >= 0; stream--) {
			struct snd_pcm_substream *s = lease->reserved[stream];

			if (!s)
				continue;
			/* OPEN-only, hw_opened==0: core release never calls the old
			 * platform's hardware open/close/params callbacks here.
			 */
			snd_pcm_release_substream(s);
			if (s->runtime || s->ref_count || s->hw_opened) {
				ret = -EUCLEAN;
				goto retain;
			}
			lease->reserved[stream] = NULL;
			lease->runtime[stream] = NULL;
		}
		card = pcm->card;
		mutex_unlock(&pcm->open_mutex);
		pcm_locked = false;
		lease->pcm = NULL;
	}
	if (lease->wake_held) {
		__pm_relax(lease->wakeup);
		lease->wake_held = false;
	}
	if (card)
		snd_card_unref(card);
	lease->active = false;
	ret = 0;
	goto out;
retain:
	lease->broken = true;
	if (!ret)
		ret = -EIO;
	if (!lease->fault)
		lease->fault = ret;
	if (pcm_locked)
		mutex_unlock(&lease->pcm->open_mutex);
out:
	mutex_unlock(&lease->lock);
	return ret;
}

int vbc_voice_lease_destroy(struct vbc_voice_lease *lease)
{
	if (!lease)
		return -EINVAL;
	if (in_atomic() || irqs_disabled())
		return -EWOULDBLOCK;
	mutex_lock(&lease->lock);
	if (lease->active || lease->pcm || lease->reserved[0] || lease->reserved[1] ||
	    lease->wake_held || lease->access_held || lease->access_uncertain ||
	    lease->mcdt_held || lease->broken) {
		mutex_unlock(&lease->lock);
		return -EBUSY;
	}
	mutex_unlock(&lease->lock);
	wakeup_source_unregister(lease->wakeup);
	kfree(lease);
	return 0;
}
