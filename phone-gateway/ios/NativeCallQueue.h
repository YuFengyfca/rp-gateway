#ifndef ORIGINAL_CARD_NATIVE_CALL_QUEUE_H
#define ORIGINAL_CARD_NATIVE_CALL_QUEUE_H
#include "NativeCallControl.h"
struct oc_call_queue;
enum oc_call_operation { OC_DIAL, OC_ANSWER, OC_HANGUP, OC_MUTE, OC_DIGIT, OC_SNAPSHOT };
struct oc_call_command {
    enum oc_call_operation operation;
    uint64_t token;
    bool muted;
    char digit;
    /* Zero is the generic SIP/fixture path; gateway callers require 1 or 2. */
    unsigned sim_slot;
    char uri[513];
};
typedef void (*oc_call_result_h)(int error, const struct oc_call_snapshot *, void *);
typedef void (*oc_call_closed_h)(void *);
/* Create on the running Baresip worker. Only one queue may control an account.
 * Successful submissions receive exactly one completion on that worker;
 * synchronous rejection never invokes completion. Capacity is 64 pending.
 * close cancels pending commands; an already executing command may complete.
 * The queue closes its call and releases its controller before closed_h.
 * It frees itself AFTER closed_h returns. The owner must revoke the shared
 * pointer in closed_h and serialize all producer access against that callback.
 * Swift NativeCallClient implements that lifetime protocol with one lock.
 * closed_h may request that the host loop stop. Close global libraries only
 * after this callback AND the host event loop have returned. */
int oc_call_queue_create(struct oc_call_queue **, struct ua *,
                         oc_call_event_h, oc_call_closed_h, void *);
int oc_call_queue_submit(struct oc_call_queue *, const struct oc_call_command *,
                         oc_call_result_h, void *);
int oc_call_queue_close(struct oc_call_queue *);
#endif
