/* SPDX-License-Identifier: GPL-2.0 */
#ifndef ORIGINAL_SIM_VBC_VOICE_WIRE_H
#define ORIGINAL_SIM_VBC_VOICE_WIRE_H

#include <linux/types.h>
#include <linux/mutex.h>

/* Fixed TYH211U IPC metadata; no audio-buffer contents belong here. */
struct vbc_voice_ipc_header {
	unsigned long virtual_address;
	unsigned long physical_address;
	u32 bytes;
} __packed;

struct vbc_voice_wire {
	struct mutex *ipc_lock;
	struct vbc_voice_ipc_header expected;
	/* Callbacks must be bound only after fixed-image identity verification. */
	int (*read_header)(struct vbc_voice_ipc_header *header);
	int (*voice_active)(void); /* Exactly 1 active, 0 idle, negative unknown. */
	int (*copy_parameter)(void *parameter, size_t bytes);
	/* Last argument is parameter3, NOT a timeout. Binding must verify the
	 * actual mailbox implementation: old references spin indefinitely, while
	 * the inspected TYH211U image has a 1000-iteration poll limit. Neither
	 * local API success nor that limit proves timely DSP consumption.
	 */
	int (*submit)(u16 channel, u32 command, u32 parameter0,
		      u32 parameter1, u32 parameter2, s32 parameter3);
};

struct vbc_voice_wire_result {
	int error;
	bool parameter_copied;
	bool send_attempted;
	/* Local API result only: never a DSP acknowledgement or voice proof. */
	bool submission_accepted;
	/* An attempted enable may need cleanup even if submit returned an error. */
	bool enable_may_have_reached_dsp;
};

/* No retries, registration, timers or automatic invocation. Process context only.
 * The future PCM owner must handle stream ownership, deadlines and restoration.
 * Voice-state snapshots do not serialize the modem's hangup transition.
 * This helper cannot impose a time limit on a callback that does not return.
 * Callbacks must not re-enter ipc_lock; reads must be fault-safe metadata reads.
 */
int vbc_voice_mix_try_set(const struct vbc_voice_wire *wire, bool enable,
			  struct vbc_voice_wire_result *result);

#endif
