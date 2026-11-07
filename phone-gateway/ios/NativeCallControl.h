#ifndef ORIGINAL_CARD_NATIVE_CALL_CONTROL_H
#define ORIGINAL_CARD_NATIVE_CALL_CONTROL_H
#include <stdbool.h>
#include <stdint.h>

/* Baresip adapter, independent of Swift/UIKit. The embedding runtime owns
 * libre/Baresip initialization, account security/transport, audio modules and
 * the event loop. All operations and callbacks run on that same worker thread.
 * Copy callback snapshots before dispatching to another thread. Destroy and
 * attach are forbidden inside callbacks; answer/hangup/mute are permitted.
 * This adapter does not provide PushKit, CallKit or an iOS audio driver. */
struct ua;
struct oc_call_control;
enum oc_call_phase {
    OC_IDLE, OC_INCOMING, OC_OUTGOING, OC_RINGING, OC_ANSWERING,
    OC_ACTIVE, OC_ENDING, OC_ENDED
};
enum oc_incoming_device { OC_DEVICE_UNKNOWN, OC_DEVICE_ORIGINAL, OC_DEVICE_XIAOMI };
struct oc_call_snapshot {
    uint64_t token;
    enum oc_call_phase phase;
    bool muted;
    /* Signalling ACTIVE and encrypted-media readiness are separate facts. */
    bool media_secure;
    uint64_t active_milliseconds;
    char peer[256];
    /* Incoming metadata only. Zero remains unknown; never infer a device or
     * slot from the outgoing selection. The host authenticates its SIP peer. */
    enum oc_incoming_device incoming_device;
    unsigned incoming_sim_slot;
    /* Server UUID linking a wake notification to this actual incoming SIP leg.
     * Empty for absent, malformed or ambiguous wire metadata. */
    char incoming_call_id[37];
};
typedef void (*oc_call_event_h)(const struct oc_call_snapshot *, void *);

int oc_call_control_attach(struct oc_call_control **out, struct ua *ua,
                           oc_call_event_h handler, void *arg);
/* Refuses an active call; hang up and wait for its terminal event first. */
int oc_call_control_detach(struct oc_call_control *control);
int oc_call_control_snapshot(struct oc_call_control *, struct oc_call_snapshot *);
/* The caller must authorize and constrain this SIP URI to its gateway. */
int oc_call_control_dial(struct oc_call_control *, const char *uri, uint64_t *token);
/* Same authorized destination, with a per-call X-GSM-SIM header. No account
 * header is allowed to supply a conflicting slot. Zero retains generic SIP. */
int oc_call_control_dial_sim(struct oc_call_control *, const char *uri,
                             unsigned sim_slot, uint64_t *token);
int oc_call_control_answer(struct oc_call_control *, uint64_t token);
int oc_call_control_hangup(struct oc_call_control *, uint64_t token);
int oc_call_control_mute(struct oc_call_control *, uint64_t token, bool muted);
/* RFC4733 mode is selected on the account. Key-up is automatic after 120ms. */
int oc_call_control_digit(struct oc_call_control *, uint64_t token, char digit);
#endif
