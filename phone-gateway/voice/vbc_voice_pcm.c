// SPDX-License-Identifier: GPL-2.0
/* Dedicated ALSA playback frontend. No hardware binding or module entry point.
 * The original ASoC card, platform probe and shared pm_dma are never modified.
 */
#include <linux/device.h>
#include <linux/errno.h>
#include <linux/jiffies.h>
#include <linux/kernel.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/workqueue.h>
#include <sound/core.h>
#include <sound/pcm.h>
#include <sound/pcm_params.h>
#include "vbc_voice_pcm.h"
#include "voice_session_limits.h"

#define VBC_PCM_POLL_MS 100
#ifdef ORIGINAL_SIM_CALL_SESSION
#define VBC_PCM_STREAM_MS (VOICE_PROFILE_STREAM_SECONDS * 1000U)
#else
#define VBC_PCM_STREAM_MS 10000U
#endif
#define VBC_PCM_CARD_MS VOICE_PROFILE_ENDPOINT_MS

struct vbc_voice_pcm {
	struct snd_card *card;
	struct device *parent;
	struct vbc_voice_wire wire;
	struct vbc_voice_pcm_backend backend;
	struct mutex operation;
	struct delayed_work guard;
	struct snd_pcm_substream *stream;
	unsigned long expires, stream_expires;
	bool acquisition_attempted, configuration_attempted;
	bool mix_uncertain;
	/* Accessed by atomic trigger/pointer as well as process callbacks. */
	bool ready, running, configured, closing;
	int fault, trigger_fault;
	int *final_fault;
};

static const struct snd_pcm_hardware vbc_pcm_hardware = {
	.info = SNDRV_PCM_INFO_INTERLEAVED | SNDRV_PCM_INFO_BLOCK_TRANSFER,
	.formats = SNDRV_PCM_FMTBIT_S16_LE,
	.rates = SNDRV_PCM_RATE_16000,
	.rate_min = 16000, .rate_max = 16000,
	.channels_min = 1, .channels_max = 1,
	.buffer_bytes_max = 5120,
	.period_bytes_min = 640, .period_bytes_max = 640,
	.periods_min = 2, .periods_max = 8,
};

static int vbc_pcm_error(int ret)
{
	return ret > 0 ? -EIO : ret;
}

static void vbc_pcm_fault(struct vbc_voice_pcm *pcm, int error)
{
	if (error && !pcm->fault)
		pcm->fault = vbc_pcm_error(error);
}

static bool vbc_pcm_expired(struct vbc_voice_pcm *pcm)
{
	return time_after_eq(jiffies, pcm->expires) ||
		time_after_eq(jiffies, pcm->stream_expires);
}

/* Caller holds operation; trigger never takes operation. */
static void vbc_pcm_disable(struct vbc_voice_pcm *pcm)
{
	struct vbc_voice_wire_result result;
	int ret;

	WRITE_ONCE(pcm->ready, false);
	if (!pcm->mix_uncertain)
		return;
	ret = vbc_voice_mix_try_set(&pcm->wire, false, &result);
	/* Even success is local submission, not an ACK. Never hide failed cleanup
	 * or allow another prepare to overwrite an uncertain failed disable.
	 */
	if (ret)
		vbc_pcm_fault(pcm, ret);
	else
		pcm->mix_uncertain = false;
}

static void vbc_pcm_guard(struct work_struct *work)
{
	struct vbc_voice_pcm *pcm = container_of(to_delayed_work(work),
						struct vbc_voice_pcm, guard);
	unsigned long flags;
	bool linked;
	int active;

	mutex_lock(&pcm->operation);
	if (!pcm->stream)
		goto out;
	snd_pcm_stream_lock_irqsave(pcm->stream, flags);
	linked = snd_pcm_stream_linked(pcm->stream);
	snd_pcm_stream_unlock_irqrestore(pcm->stream, flags);
	active = pcm->wire.voice_active();
	if (!READ_ONCE(pcm->ready) || READ_ONCE(pcm->closing) ||
	    vbc_pcm_expired(pcm) || active != 1 || linked) {
		int ret;

		WRITE_ONCE(pcm->ready, false);
		/* Never issue a group stop that could affect another sound card.
		 * Checking linkage and stopping share ALSA's stream/link lock.
		 * close/hw_free join this worker before releasing runtime or DMA.
		 */
		if (READ_ONCE(pcm->running)) {
			snd_pcm_stream_lock_irqsave(pcm->stream, flags);
			if (snd_pcm_stream_linked(pcm->stream))
				vbc_pcm_fault(pcm, -EXDEV);
			else
				vbc_pcm_fault(pcm, snd_pcm_stop(pcm->stream, SNDRV_PCM_STATE_XRUN));
			/* Failed START can leave DMA armed while ALSA is PREPARED,
			 * where normal ALSA STOP skips the driver. Explicit fallback
			 * STOP affects only this endpoint, even if somebody linked it.
			 */
			if (READ_ONCE(pcm->running)) {
				ret = pcm->backend.trigger(pcm->backend.context,
						  pcm->stream, SNDRV_PCM_TRIGGER_STOP);
				vbc_pcm_fault(pcm, ret);
				if (!ret)
					WRITE_ONCE(pcm->running, false);
			}
			snd_pcm_stream_unlock_irqrestore(pcm->stream, flags);
		}
		vbc_pcm_fault(pcm, READ_ONCE(pcm->trigger_fault));
		vbc_pcm_disable(pcm);
		goto out;
	}
	schedule_delayed_work(&pcm->guard, msecs_to_jiffies(VBC_PCM_POLL_MS));
out:
	mutex_unlock(&pcm->operation);
}

static int vbc_pcm_open(struct snd_pcm_substream *substream)
{
	struct vbc_voice_pcm *pcm = substream->pcm->private_data;
	int ret;

	mutex_lock(&pcm->operation);
	ret = -EBUSY;
	if (pcm->stream || READ_ONCE(pcm->closing))
		goto out;
	ret = pcm->fault ? pcm->fault : -ETIME;
	if (pcm->fault || time_after_eq(jiffies, pcm->expires))
		goto out;
	ret = -EPERM;
	if (substream->stream != SNDRV_PCM_STREAM_PLAYBACK ||
	    pcm->wire.voice_active() != 1)
		goto out;
	substream->runtime->hw = vbc_pcm_hardware;
	ret = snd_pcm_hw_constraint_integer(substream->runtime,
					    SNDRV_PCM_HW_PARAM_PERIODS);
	if (ret < 0)
		goto out;
	pcm->acquisition_attempted = true;
	ret = vbc_pcm_error(pcm->backend.acquire(pcm->backend.context, substream));
	if (!ret && time_after_eq(jiffies, pcm->expires))
		ret = -ETIME;
	if (ret) {
		vbc_pcm_fault(pcm, pcm->backend.release(pcm->backend.context, substream));
		pcm->acquisition_attempted = false;
		goto out;
	}
	pcm->stream = substream;
	substream->runtime->private_data = pcm;
out:
	mutex_unlock(&pcm->operation);
	return ret;
}

static int vbc_pcm_trigger(struct snd_pcm_substream *substream, int command)
{
	struct vbc_voice_pcm *pcm = substream->pcm->private_data;
	int ret;

	/* Resume is not advertised: suspend stops; a new prepare is required. */
	if (command == SNDRV_PCM_TRIGGER_SUSPEND)
		command = SNDRV_PCM_TRIGGER_STOP;
	if (command != SNDRV_PCM_TRIGGER_START && command != SNDRV_PCM_TRIGGER_STOP)
		return -EINVAL;
	if (command == SNDRV_PCM_TRIGGER_START &&
	    (!smp_load_acquire(&pcm->ready) || READ_ONCE(pcm->closing) ||
	     vbc_pcm_expired(pcm) || snd_pcm_stream_linked(substream)))
		return -EPIPE;
	/* Record uncertainty before invoking DMA, including failed starts. */
	if (command == SNDRV_PCM_TRIGGER_START)
		WRITE_ONCE(pcm->running, true);
	ret = vbc_pcm_error(pcm->backend.trigger(pcm->backend.context, substream, command));
	if (ret && !READ_ONCE(pcm->trigger_fault))
		WRITE_ONCE(pcm->trigger_fault, ret);
	if (command == SNDRV_PCM_TRIGGER_STOP || ret) {
		WRITE_ONCE(pcm->ready, false);
		if (!ret)
			WRITE_ONCE(pcm->running, false);
		mod_delayed_work(system_wq, &pcm->guard, 0);
	}
	return ret;
}

static int vbc_pcm_free_locked(struct vbc_voice_pcm *pcm,
			       struct snd_pcm_substream *substream)
{
	int ret;

	WRITE_ONCE(pcm->ready, false);
	vbc_pcm_fault(pcm, READ_ONCE(pcm->trigger_fault));
	/* This process callback runs after ALSA has serialized stream actions.
	 * A failed START/STOP is conservatively followed by an explicit STOP.
	 */
	if (READ_ONCE(pcm->running)) {
		ret = vbc_pcm_error(pcm->backend.trigger(pcm->backend.context,
						    substream, SNDRV_PCM_TRIGGER_STOP));
		vbc_pcm_fault(pcm, ret);
		WRITE_ONCE(pcm->running, false);
	}
	vbc_pcm_disable(pcm);
	if (pcm->configuration_attempted) {
		ret = pcm->backend.hw_free(pcm->backend.context, substream);
		vbc_pcm_fault(pcm, ret);
		pcm->configuration_attempted = false;
	}
	WRITE_ONCE(pcm->configured, false);
	return pcm->fault;
}

static int vbc_pcm_hw_free(struct snd_pcm_substream *substream)
{
	struct vbc_voice_pcm *pcm = substream->pcm->private_data;
	int ret;

	/* Never join a worker while holding the mutex it needs. */
	cancel_delayed_work_sync(&pcm->guard);
	mutex_lock(&pcm->operation);
	ret = vbc_pcm_free_locked(pcm, substream);
	mutex_unlock(&pcm->operation);
	return ret;
}

static int vbc_pcm_close(struct snd_pcm_substream *substream)
{
	struct vbc_voice_pcm *pcm = substream->pcm->private_data;
	int ret;

	cancel_delayed_work_sync(&pcm->guard);
	mutex_lock(&pcm->operation);
	vbc_pcm_free_locked(pcm, substream);
	if (pcm->acquisition_attempted) {
		vbc_pcm_fault(pcm, pcm->backend.release(pcm->backend.context, substream));
		pcm->acquisition_attempted = false;
	}
	pcm->stream = NULL;
	substream->runtime->private_data = NULL;
	ret = pcm->fault;
	mutex_unlock(&pcm->operation);
	return ret;
}

static int vbc_pcm_hw_params(struct snd_pcm_substream *substream,
			     struct snd_pcm_hw_params *params)
{
	struct vbc_voice_pcm *pcm = substream->pcm->private_data;
	int ret;

	if (params_rate(params) != 16000 || params_channels(params) != 1 ||
	    params_format(params) != SNDRV_PCM_FORMAT_S16_LE ||
	    params_access(params) != SNDRV_PCM_ACCESS_RW_INTERLEAVED ||
	    params_period_bytes(params) != 640 || params_periods(params) < 2 ||
	    params_periods(params) > 8 ||
	    params_buffer_bytes(params) != params_periods(params) * 640)
		return -EINVAL;
	cancel_delayed_work_sync(&pcm->guard);
	mutex_lock(&pcm->operation);
	ret = vbc_pcm_free_locked(pcm, substream);
	if (ret)
		goto out;
	ret = -EPERM;
	if (READ_ONCE(pcm->closing) || time_after_eq(jiffies, pcm->expires) ||
	    pcm->wire.voice_active() != 1)
		goto out;
	pcm->configuration_attempted = true;
	ret = vbc_pcm_error(pcm->backend.hw_params(pcm->backend.context, substream, params));
	if (ret)
		goto unwind;
	ret = -ETIME;
	if (time_after_eq(jiffies, pcm->expires))
		goto unwind;
	ret = -EIO;
	if (!substream->runtime->dma_area ||
	    substream->runtime->dma_bytes < params_buffer_bytes(params))
		goto unwind;
	WRITE_ONCE(pcm->configured, true);
	ret = 0;
	goto out;
unwind:
	vbc_pcm_free_locked(pcm, substream);
out:
	mutex_unlock(&pcm->operation);
	return ret;
}

static int vbc_pcm_prepare(struct snd_pcm_substream *substream)
{
	struct vbc_voice_pcm *pcm = substream->pcm->private_data;
	struct vbc_voice_wire_result result;
	int ret;

	cancel_delayed_work_sync(&pcm->guard);
	mutex_lock(&pcm->operation);
	ret = -EBUSY;
	if (READ_ONCE(pcm->running)) {
		schedule_delayed_work(&pcm->guard, 0);
		goto out;
	}
	vbc_pcm_disable(pcm);
	ret = pcm->fault ? pcm->fault : -EBADFD;
	if (pcm->fault || !READ_ONCE(pcm->configured) || READ_ONCE(pcm->closing))
		goto out;
	ret = -ETIME;
	if (time_after_eq(jiffies, pcm->expires))
		goto out;
	ret = vbc_pcm_error(pcm->backend.prepare(pcm->backend.context, substream));
	if (ret)
		goto out;
	ret = -ETIME;
	if (time_after_eq(jiffies, pcm->expires))
		goto out;
	pcm->stream_expires = jiffies + msecs_to_jiffies(VBC_PCM_STREAM_MS);
	if (time_after(pcm->stream_expires, pcm->expires))
		pcm->stream_expires = pcm->expires;
	ret = vbc_voice_mix_try_set(&pcm->wire, true, &result);
	pcm->mix_uncertain |= result.enable_may_have_reached_dsp;
	if (!ret && vbc_pcm_expired(pcm))
		ret = -ETIME;
	if (ret) {
		vbc_pcm_disable(pcm);
		goto out;
	}
	/* Publish the prepared DMA state and deadline before atomic START sees it. */
	smp_store_release(&pcm->ready, true);
	schedule_delayed_work(&pcm->guard, msecs_to_jiffies(VBC_PCM_POLL_MS));
out:
	mutex_unlock(&pcm->operation);
	return ret;
}

static snd_pcm_uframes_t vbc_pcm_pointer(struct snd_pcm_substream *substream)
{
	struct vbc_voice_pcm *pcm = substream->pcm->private_data;
	unsigned long position;

	if (!READ_ONCE(pcm->configured))
		return 0;
	position = pcm->backend.pointer(pcm->backend.context, substream);
	return position < substream->runtime->buffer_size ? position : SNDRV_PCM_POS_XRUN;
}

static const struct snd_pcm_ops vbc_pcm_ops = {
	.open = vbc_pcm_open, .close = vbc_pcm_close,
	.ioctl = snd_pcm_lib_ioctl, .hw_params = vbc_pcm_hw_params,
	.hw_free = vbc_pcm_hw_free, .prepare = vbc_pcm_prepare,
	.trigger = vbc_pcm_trigger, .pointer = vbc_pcm_pointer,
};

static void vbc_pcm_card_free(struct snd_card *card)
{
	struct vbc_voice_pcm *pcm = card->private_data;

	cancel_delayed_work_sync(&pcm->guard);
	if (pcm->final_fault)
		*pcm->final_fault = pcm->fault;
	put_device(pcm->parent);
}

int vbc_voice_pcm_register(struct device *parent, struct module *owner,
			   const struct vbc_voice_wire *wire,
			   const struct vbc_voice_pcm_backend *backend,
			   unsigned long expires, struct vbc_voice_pcm **endpoint)
{
	struct snd_card *card;
	struct snd_pcm *alsa_pcm;
	struct vbc_voice_pcm *pcm;
	int ret;

	if (!endpoint)
		return -EINVAL;
	*endpoint = NULL;
	if (!parent || !owner || !wire || !wire->ipc_lock || !wire->read_header ||
	    !wire->voice_active || !wire->copy_parameter || !wire->submit ||
	    !backend || !backend->acquire || !backend->hw_params || !backend->prepare ||
	    !backend->trigger || !backend->pointer || !backend->hw_free || !backend->release)
		return -EINVAL;
	if (!time_after(expires, jiffies) ||
	    time_after(expires, jiffies + msecs_to_jiffies(VBC_PCM_CARD_MS)))
		return -ETIME;
	ret = snd_card_new(parent, -1, "RemoteSIMVoice", owner, sizeof(*pcm), &card);
	if (ret)
		return ret;
	pcm = card->private_data;
	pcm->card = card;
	pcm->parent = get_device(parent);
	pcm->wire = *wire;
	pcm->backend = *backend;
	pcm->expires = expires;
	mutex_init(&pcm->operation);
	INIT_DELAYED_WORK(&pcm->guard, vbc_pcm_guard);
	card->private_free = vbc_pcm_card_free;
	strlcpy(card->driver, "RemoteSIMVoice", sizeof(card->driver));
	strlcpy(card->shortname, "Remote SIM Voice", sizeof(card->shortname));
	strlcpy(card->longname, "Dedicated original SIM voice test PCM", sizeof(card->longname));
	ret = snd_pcm_new(card, "Remote SIM Voice", 0, 1, 0, &alsa_pcm);
	if (ret)
		goto fail;
	alsa_pcm->private_data = pcm;
	snd_pcm_set_ops(alsa_pcm, SNDRV_PCM_STREAM_PLAYBACK, &vbc_pcm_ops);
	ret = snd_card_register(card);
	if (ret)
		goto fail;
	*endpoint = pcm;
	return 0;
fail:
	snd_card_free(card);
	return ret;
}

int vbc_voice_pcm_unregister(struct vbc_voice_pcm *pcm)
{
	struct snd_card *card;
	int ret, fault = 0;

	if (!pcm)
		return -EINVAL;
	card = pcm->card;
	mutex_lock(&pcm->operation);
	WRITE_ONCE(pcm->closing, true);
	pcm->final_fault = &fault;
	mutex_unlock(&pcm->operation);
	snd_card_disconnect(card);
	/* Stop active DMA promptly, while card/runtime still exist. */
	mod_delayed_work(system_wq, &pcm->guard, 0);
	flush_delayed_work(&pcm->guard);
	/* private_free copies the final fault after all close callbacks. The
	 * synchronous snd_card_free completion keeps this stack slot alive.
	 */
	ret = snd_card_free(card);
	return ret ? ret : fault;
}
