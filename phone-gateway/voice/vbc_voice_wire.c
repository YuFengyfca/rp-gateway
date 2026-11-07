// SPDX-License-Identifier: GPL-2.0
/* Fixed protocol from sprd-linux/ud710_bsp 4aaa077fed8900894184c368fc764ab54bb50121.
 * This is a backend building block, not a loadable module or PCM endpoint.
 * Firmware support and end-to-end voice remain unverified.
 */
#include <linux/kernel.h>
#include <linux/errno.h>
#include <linux/preempt.h>
#include <linux/irqflags.h>
#include <linux/string.h>
#include <linux/byteorder/generic.h>
#include "vbc_voice_wire.h"

struct vbc_mix_payload {
	__le16 enable;
	__le16 mode;
} __packed;

static bool vbc_header_valid(const struct vbc_voice_ipc_header *header)
{
	return header->virtual_address >= 0xffffff8000000000UL &&
		!(header->virtual_address & 3) &&
		header->physical_address &&
		header->physical_address <= 0xffffffffUL &&
		!(header->physical_address & 3) && header->bytes == 1024;
}

int vbc_voice_mix_try_set(const struct vbc_voice_wire *wire, bool enable,
			  struct vbc_voice_wire_result *result)
{
	struct vbc_voice_ipc_header first, second;
	struct vbc_mix_payload payload;
	int ret, active;

	BUILD_BUG_ON(sizeof(unsigned long) != 8);
	BUILD_BUG_ON(sizeof(struct vbc_voice_ipc_header) != 20);
	BUILD_BUG_ON(sizeof(struct vbc_mix_payload) != 4);
	if (!result)
		return -EINVAL;
	memset(result, 0, sizeof(*result));
	ret = -EINVAL;
	if (!wire || !wire->ipc_lock || !wire->read_header ||
	    !wire->voice_active || !wire->copy_parameter || !wire->submit)
		goto done;
	ret = -EWOULDBLOCK;
	if (in_atomic() || irqs_disabled())
		goto done;
	ret = -ENODEV;
	if (!vbc_header_valid(&wire->expected))
		goto done;
	/* Cleanup remains possible after the voice scene has stopped. */
	if (enable) {
		active = wire->voice_active();
		ret = active == 0 ? -EPERM : -ENODATA;
		if (active != 1)
			goto done;
	}
	ret = -EBUSY;
	if (!mutex_trylock(wire->ipc_lock))
		goto done;
	ret = wire->read_header(&first);
	if (ret) {
		if (ret > 0)
			ret = -EIO;
		goto unlock;
	}
	ret = wire->read_header(&second);
	if (ret) {
		if (ret > 0)
			ret = -EIO;
		goto unlock;
	}
	ret = -ESTALE;
	if (memcmp(&first, &second, sizeof(first)) ||
	    memcmp(&first, &wire->expected, sizeof(first)))
		goto unlock;
	/* Recheck inside the IPC critical section before changing shared memory. */
	if (enable) {
		active = wire->voice_active();
		ret = active == 0 ? -EPERM : -ENODATA;
		if (active != 1)
			goto unlock;
	}
	payload.enable = cpu_to_le16(enable ? 1 : 0);
	payload.mode = cpu_to_le16(1); /* UPLINK_ONLY: fixed, no arbitrary mode. */
	ret = wire->copy_parameter(&payload, sizeof(payload));
	if (ret) {
		if (ret > 0)
			ret = -EIO;
		goto unlock;
	}
	result->parameter_copied = true;
	result->send_attempted = true;
	result->enable_may_have_reached_dsp = enable;
	ret = wire->submit(0, 9, 39, 0xffffffffU,
			   (u32)first.physical_address, 0);
	if (ret > 0)
		ret = -EIO;
	result->submission_accepted = ret == 0;
unlock:
	mutex_unlock(wire->ipc_lock);
done:
	result->error = ret;
	return ret;
}
