// SPDX-License-Identifier: GPL-2.0
/* Single-stage MCDT1 playback DMA adapter, based on fixed UD710 BSP
 * 4aaa077fed8900894184c368fc764ab54bb50121. Missing fixed-image lease/quiesce
 * bindings intentionally prevent deployment; offline build is not voice proof.
 */
#include <linux/device.h>
#include <linux/dma/sprd-dma.h>
#include <linux/errno.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/scatterlist.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/string.h>
#include <linux/wait.h>
#include <sound/pcm.h>
#include <sound/pcm_params.h>
#include "audio_mem.h"
#include "vbc_voice_dma.h"

#define VBC_DMA_DDR32 5
#define VBC_DMA_NODE_BYTES 4096
#define VBC_DMA_MAX_PERIODS 8
#define VBC_DMA_PERIOD_BYTES 640

struct vbc_dma_memory {
	u32 physical, bytes;
	void *mapped;
};

struct vbc_voice_dma {
	struct vbc_voice_dma_binding binding;
	struct snd_pcm_substream *stream;
	struct dma_chan *channel;
	struct dma_async_tx_descriptor *descriptor;
	struct dma_slave_config config;
	struct sprd_dma_linklist link;
	struct scatterlist sg[VBC_DMA_MAX_PERIODS];
	struct vbc_dma_memory data, nodes;
	spinlock_t lock;
	unsigned int stream_callbacks; /* Protected by lock; wait condition uses READ_ONCE. */
	wait_queue_head_t callback_wait;
	dma_cookie_t cookie;
	u32 dsp_data, buffer_bytes, periods;
	bool claim_attempted, configured, running, dma_touched;
	bool owner_held, quarantined;
	void *retained_descriptor;
	int fault;
};

static int vbc_dma_error(int ret)
{
	return ret > 0 ? -EIO : ret;
}

static int vbc_dma_quiesce(struct vbc_voice_dma *dma)
{
	struct vbc_dma_sync_result result;
	struct vbc_dma_sync_binding native;
	int ret;

	if (dma->quarantined)
		return dma->fault;
	memset(&result, 0, sizeof(result));
	if (dma->binding.native_sync.stop) {
		ret = vbc_dma_sync_bind(&dma->binding.native_sync, dma->channel, &native);
		if (!ret)
			ret = vbc_dma_sync_stop(&native, dma->channel, &result);
	} else {
		ret = vbc_dma_error(dma->binding.quiesce(dma->binding.context, dma->channel, &result));
	}
	if (!ret)
		ret = vbc_dma_error(result.error);
	if (!result.callbacks_drained || !result.hardware_stopped || !result.interrupts_masked ||
	    !result.descriptors_reclaimed) {
		dma->quarantined = true;
		dma->retained_descriptor = result.retained_descriptor;
		if (!ret)
			ret = -EIO;
	} else {
		dma->descriptor = NULL;
		dma->cookie = 0;
		dma->dma_touched = false;
	}
	if (ret && !dma->fault)
		dma->fault = ret;
	return ret;
}

static void vbc_dma_detach_stream(struct snd_pcm_substream *stream)
{
	stream->runtime->dma_area = NULL;
	stream->runtime->dma_addr = 0;
	stream->runtime->dma_bytes = 0;
}

static void vbc_dma_memory_free(struct vbc_voice_dma *dma,
				struct vbc_dma_memory *memory)
{
	if (memory->mapped)
		audio_mem_unmap(memory->mapped);
	if (memory->physical)
		dma->binding.free(VBC_DMA_DDR32, memory->physical, memory->bytes);
	memset(memory, 0, sizeof(*memory));
}

static int vbc_dma_memory_alloc(struct vbc_voice_dma *dma,
				 struct vbc_dma_memory *memory, u32 bytes)
{
	u32 actual = bytes;

	memory->physical = dma->binding.alloc(VBC_DMA_DDR32, &actual);
	/* Fixed DDR32 allocator reserves the requested extent. Its size output
	 * is validated below, never trusted as the extent to pass to free.
	 */
	memory->bytes = bytes;
	if (!memory->physical)
		return -ENOMEM;
	/* DDR32 is page-backed; do not accept an unexpected size/alignment/range. */
	if (actual != bytes || (memory->physical & 4095) ||
	    memory->physical > U32_MAX - bytes)
		return -ERANGE;
	memory->mapped = audio_mem_vmap(memory->physical, actual, 1);
	if (!memory->mapped)
		return -ENOMEM;
	memset(memory->mapped, 0, actual);
	return 0;
}

static int vbc_dma_translate(struct vbc_voice_dma *dma, u32 physical,
			    u32 bytes, u32 *translated)
{
	u32 first, last;

	if (!bytes || physical > U32_MAX - (bytes - 1))
		return -ERANGE;
	first = dma->binding.translate(VBC_DMA_DDR32, physical, false);
	last = dma->binding.translate(VBC_DMA_DDR32, physical + bytes - 1, false);
	if (!first || (first & 3) || first > U32_MAX - (bytes - 1) ||
	    last != first + bytes - 1 ||
	    dma->binding.translate(VBC_DMA_DDR32, first, true) != physical ||
	    dma->binding.translate(VBC_DMA_DDR32, last, true) != physical + bytes - 1)
		return -ERANGE;
	*translated = first;
	return 0;
}

static int vbc_dma_acquire(void *context, struct snd_pcm_substream *stream)
{
	struct vbc_voice_dma *dma = context;
	struct vbc_dma_sync_binding native;
	unsigned int uid = 0;
	unsigned long fifo = 0;
	int ret;

	if (dma->fault)
		return dma->fault;
	if (dma->stream || dma->channel || dma->claim_attempted)
		return -EBUSY;
	dma->stream = stream;
	if (!try_module_get(dma->binding.owner))
		return -ENODEV;
	dma->owner_held = true;
	dma->claim_attempted = false;
	ret = vbc_dma_error(dma->binding.claim(dma->binding.context, &uid, &fifo,
					      &dma->claim_attempted));
	if (ret)
		return ret; /* Frontend invokes release even for partial failure. */
	if (!dma->claim_attempted)
		return -EIO;
	if (uid != dma->binding.expected_uid || fifo != dma->binding.expected_fifo)
		return -ESTALE;
	dma->channel = dma_request_slave_channel(dma->binding.device, "voip_p");
	if (IS_ERR_OR_NULL(dma->channel)) {
		ret = dma->channel ? PTR_ERR(dma->channel) : -ENODEV;
		dma->channel = NULL;
		return ret;
	}
	if (dma->binding.native_sync.stop) {
		ret = vbc_dma_sync_bind(&dma->binding.native_sync, dma->channel, &native);
		if (ret) {
			/* Native free_chan_resources itself stops hardware. Do not call
			 * it on an object whose register/controller identity is unknown,
			 * even when this adapter has not configured any descriptors yet.
			 */
			dma->fault = ret;
			dma->quarantined = true;
			return ret;
		}
	}
	if (!dma->channel->device || !dma->channel->device->device_config ||
	    !dma->channel->device->device_prep_slave_sg ||
	    !dma->channel->device->device_pause ||
	    !dma->channel->device->device_issue_pending ||
	    !dma->channel->device->device_tx_status)
		return -ENOSYS;
	return 0;
}

static int vbc_dma_hw_free(void *context, struct snd_pcm_substream *stream)
{
	struct vbc_voice_dma *dma = context;
	unsigned long flags;
	int ret = 0;

	if (dma->stream != stream)
		return -ESTALE;
	spin_lock_irqsave(&dma->lock, flags);
	dma->running = false;
	dma->configured = false;
	spin_unlock_irqrestore(&dma->lock, flags);
	/* New callbacks cannot capture stream after running became false. Join
	 * callbacks that had captured it before releasing runtime via ALSA close.
	 */
	wait_event(dma->callback_wait, READ_ONCE(dma->stream_callbacks) == 0);
	if (dma->channel && dma->dma_touched)
		ret = vbc_dma_quiesce(dma);
	if (ret && !dma->fault)
		dma->fault = ret;
	vbc_dma_detach_stream(stream);
	if (dma->quarantined)
		return dma->fault;
	vbc_dma_memory_free(dma, &dma->nodes);
	vbc_dma_memory_free(dma, &dma->data);
	dma->buffer_bytes = dma->periods = dma->dsp_data = 0;
	return dma->fault;
}

static int vbc_dma_release(void *context, struct snd_pcm_substream *stream)
{
	struct vbc_voice_dma *dma = context;
	unsigned long flags;
	int ret, release_ret;

	/* A quiesce error can itself be -ESTALE. Check stream identity directly
	 * instead of mistaking that error code for an ownership mismatch.
	 */
	if (dma->stream != stream)
		return -ESTALE;
	ret = vbc_dma_hw_free(context, stream);
	spin_lock_irqsave(&dma->lock, flags);
	dma->stream = NULL;
	spin_unlock_irqrestore(&dma->lock, flags);
	if (dma->quarantined) {
		/* Retain module/context/channel/DDR/lease until device recovery.
		 * Running is false and captured-stream callbacks have all returned.
		 */
		return dma->fault;
	}
	if (dma->channel)
		dma_release_channel(dma->channel);
	dma->channel = NULL;
	if (dma->claim_attempted) {
		release_ret = vbc_dma_error(dma->binding.release(dma->binding.context));
		if (!ret)
			ret = release_ret;
		if (release_ret) {
			/* DMA is gone, but lease/clock restoration is unconfirmed. */
			dma->quarantined = true;
			if (!dma->fault)
				dma->fault = release_ret;
			return ret;
		}
		dma->claim_attempted = false;
	}
	if (dma->owner_held) {
		module_put(dma->binding.owner);
		dma->owner_held = false;
	}
	return ret;
}

static int vbc_dma_hw_params(void *context, struct snd_pcm_substream *stream,
			     struct snd_pcm_hw_params *params)
{
	struct vbc_voice_dma *dma = context;
	u32 dsp_nodes;
	unsigned int i;
	int ret;

	if (dma->fault)
		return dma->fault;
	if (dma->stream != stream || !dma->channel || !dma->claim_attempted)
		return -ENODEV;
	if (dma->data.physical || dma->nodes.physical)
		return -EBUSY;
	if (params_rate(params) != 16000 || params_channels(params) != 1 ||
	    params_format(params) != SNDRV_PCM_FORMAT_S16_LE ||
	    params_access(params) != SNDRV_PCM_ACCESS_RW_INTERLEAVED ||
	    params_period_bytes(params) != VBC_DMA_PERIOD_BYTES ||
	    params_periods(params) < 2 || params_periods(params) > VBC_DMA_MAX_PERIODS ||
	    params_buffer_bytes(params) != params_periods(params) * VBC_DMA_PERIOD_BYTES ||
	    (params->flags & SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP))
		return -EINVAL;
	dma->buffer_bytes = params_buffer_bytes(params);
	dma->periods = params_periods(params);
	/* Reserve whole pages, but expose only the requested ALSA buffer bytes. */
	ret = vbc_dma_memory_alloc(dma, &dma->data, ALIGN(dma->buffer_bytes, 4096));
	if (ret)
		return ret;
	ret = vbc_dma_translate(dma, dma->data.physical, dma->buffer_bytes, &dma->dsp_data);
	if (ret)
		return ret;
	ret = vbc_dma_memory_alloc(dma, &dma->nodes, VBC_DMA_NODE_BYTES);
	if (ret)
		return ret;
	ret = vbc_dma_translate(dma, dma->nodes.physical, dma->nodes.bytes, &dsp_nodes);
	if (ret)
		return ret;
	memset(&dma->config, 0, sizeof(dma->config));
	dma->config.direction = DMA_MEM_TO_DEV;
	dma->config.src_addr = dma->dsp_data;
	dma->config.dst_addr = dma->binding.expected_fifo;
	dma->config.src_addr_width = DMA_SLAVE_BUSWIDTH_4_BYTES;
	dma->config.dst_addr_width = DMA_SLAVE_BUSWIDTH_4_BYTES;
	dma->config.src_maxburst = VBC_DMA_PERIOD_BYTES;
	dma->config.step = 4;
	dma->config.slave_id = dma->binding.expected_uid;
	dma->link.virt_addr = (unsigned long)dma->nodes.mapped;
	dma->link.phy_addr = dsp_nodes;
	dma->link.wrap_ptr = 0;
	sg_init_table(dma->sg, dma->periods);
	for (i = 0; i < dma->periods; i++) {
		u32 address;

		ret = vbc_dma_translate(dma, dma->data.physical + i * VBC_DMA_PERIOD_BYTES,
					VBC_DMA_PERIOD_BYTES, &address);
		if (ret || address != dma->dsp_data + i * VBC_DMA_PERIOD_BYTES)
			return ret ? ret : -ERANGE;
		sg_dma_address(&dma->sg[i]) = address;
		sg_dma_len(&dma->sg[i]) = VBC_DMA_PERIOD_BYTES;
	}
	stream->runtime->dma_area = dma->data.mapped;
	stream->runtime->dma_addr = dma->data.physical;
	stream->runtime->dma_bytes = dma->buffer_bytes;
	dma->configured = true;
	return 0;
}

static void vbc_dma_period(void *context)
{
	struct vbc_voice_dma *dma = context;
	struct snd_pcm_substream *stream;
	unsigned long flags;
	bool last;

	spin_lock_irqsave(&dma->lock, flags);
	stream = dma->running ? dma->stream : NULL;
	if (stream)
		dma->stream_callbacks++;
	spin_unlock_irqrestore(&dma->lock, flags);
	/* quiesce pins stream/context until this entire callback has returned.
	 * Never hold dma->lock while ALSA takes its stream lock and calls pointer.
	 */
	if (stream) {
		snd_pcm_period_elapsed(stream);
		spin_lock_irqsave(&dma->lock, flags);
		last = --dma->stream_callbacks == 0;
		spin_unlock_irqrestore(&dma->lock, flags);
		if (last)
			wake_up(&dma->callback_wait);
	}
}

static int vbc_dma_prepare(void *context, struct snd_pcm_substream *stream)
{
	struct vbc_voice_dma *dma = context;
	int ret;

	if (dma->fault)
		return dma->fault;
	if (dma->stream != stream || !dma->configured || dma->running)
		return -EBADFD;
	if (dma->dma_touched) {
		wait_event(dma->callback_wait, READ_ONCE(dma->stream_callbacks) == 0);
		ret = vbc_dma_quiesce(dma);
		if (ret) {
			dma->fault = ret;
			return ret;
		}
	}
	dma->dma_touched = true;
	ret = vbc_dma_error(dmaengine_slave_config(dma->channel, &dma->config));
	if (ret)
		return ret;
	dma->descriptor = dma->channel->device->device_prep_slave_sg(dma->channel,
		dma->sg, dma->periods, DMA_MEM_TO_DEV,
		SPRD_DMA_FLAGS(0, 0, SPRD_DMA_FRAG_REQ, SPRD_DMA_TRANS_INT), &dma->link);
	if (!dma->descriptor)
		return -ENOMEM;
	if (IS_ERR(dma->descriptor)) {
		ret = PTR_ERR(dma->descriptor);
		dma->descriptor = NULL;
		return ret;
	}
	if (dma->descriptor->chan != dma->channel || !dma->descriptor->tx_submit)
		return -EPROTO;
	dma->descriptor->callback = vbc_dma_period;
	dma->descriptor->callback_param = dma;
	return 0;
}

static int vbc_dma_trigger(void *context, struct snd_pcm_substream *stream, int command)
{
	struct vbc_voice_dma *dma = context;
	unsigned long flags;
	int ret = 0;

	spin_lock_irqsave(&dma->lock, flags);
	if (dma->stream != stream || !dma->channel || !dma->configured) {
		ret = -EBADFD;
		goto out;
	}
	if (command == SNDRV_PCM_TRIGGER_START) {
		if (!dma->descriptor || dma->running) {
			ret = -EBADFD;
			goto out;
		}
		dma->cookie = dmaengine_submit(dma->descriptor);
		dma->descriptor = NULL; /* DMAengine owns it after submit, even on error. */
		ret = dma_submit_error(dma->cookie);
		if (!dma->cookie)
			ret = -EIO;
		if (ret)
			goto out;
		dma->running = true;
		/* Publish shared PCM and link-list writes before enabling DMA. */
		dma_wmb();
		dma_async_issue_pending(dma->channel);
	} else if (command == SNDRV_PCM_TRIGGER_STOP) {
		dma->running = false;
		ret = vbc_dma_error(dmaengine_pause(dma->channel));
	} else {
		ret = -EINVAL;
	}
out:
	spin_unlock_irqrestore(&dma->lock, flags);
	return ret;
}

static unsigned long vbc_dma_pointer(void *context, struct snd_pcm_substream *stream)
{
	struct vbc_voice_dma *dma = context;
	struct dma_tx_state state;
	unsigned long flags, position = SNDRV_PCM_POS_XRUN;
	enum dma_status status;

	spin_lock_irqsave(&dma->lock, flags);
	if (dma->stream != stream || !dma->configured || !dma->channel)
		goto out;
	if (dma->cookie <= 0) {
		position = 0;
		goto out;
	}
	memset(&state, 0, sizeof(state));
	status = dmaengine_tx_status(dma->channel, dma->cookie, &state);
	/* Fixed SPRD driver returns current absolute DSP source address in residue,
	 * not bytes remaining. Reject queued-descriptor length and alien ranges.
	 */
	if (status == DMA_ERROR || state.residue < dma->dsp_data ||
	    state.residue > dma->dsp_data + dma->buffer_bytes ||
	    ((state.residue - dma->dsp_data) & 1))
		goto out;
	position = (state.residue - dma->dsp_data) / 2;
	if (position == dma->buffer_bytes / 2)
		position = 0;
out:
	spin_unlock_irqrestore(&dma->lock, flags);
	return position;
}

int vbc_voice_dma_create(const struct vbc_voice_dma_binding *binding,
			 struct vbc_voice_pcm_backend *backend)
{
	struct vbc_voice_dma *dma;

	BUILD_BUG_ON(DDR32 != VBC_DMA_DDR32);
	if (!backend)
		return -EINVAL;
	memset(backend, 0, sizeof(*backend));
	if (!binding || !binding->device || !binding->owner || !binding->claim || !binding->release ||
	    !binding->alloc || !binding->free || !binding->translate ||
	    !binding->expected_uid || binding->expected_uid > 255 ||
	    !binding->expected_fifo || binding->expected_fifo > U32_MAX ||
	    (binding->expected_fifo & 3))
		return -EINVAL;
	if (binding->quiesce ? (binding->native_sync.stop || binding->native_sync.terminate ||
				binding->native_sync.tasklet_function) :
		(!binding->native_sync.stop || !binding->native_sync.terminate ||
		 !binding->native_sync.tasklet_function))
		return -EINVAL;
	dma = kzalloc(sizeof(*dma), GFP_KERNEL);
	if (!dma)
		return -ENOMEM;
	dma->binding = *binding;
	dma->binding.device = get_device(binding->device);
	spin_lock_init(&dma->lock);
	init_waitqueue_head(&dma->callback_wait);
	backend->context = dma;
	backend->acquire = vbc_dma_acquire;
	backend->hw_params = vbc_dma_hw_params;
	backend->prepare = vbc_dma_prepare;
	backend->trigger = vbc_dma_trigger;
	backend->pointer = vbc_dma_pointer;
	backend->hw_free = vbc_dma_hw_free;
	backend->release = vbc_dma_release;
	return 0;
}

int vbc_voice_dma_destroy(struct vbc_voice_pcm_backend *backend)
{
	struct vbc_voice_dma *dma;

	if (!backend || backend->acquire != vbc_dma_acquire || !backend->context)
		return -EINVAL;
	dma = backend->context;
	if (dma->stream || dma->channel || dma->claim_attempted || dma->data.physical ||
	    dma->nodes.physical || dma->dma_touched || dma->quarantined || dma->owner_held)
		return -EBUSY;
	put_device(dma->binding.device);
	kfree(dma);
	memset(backend, 0, sizeof(*backend));
	return 0;
}
