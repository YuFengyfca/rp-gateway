#ifndef ORIGINAL_CARD_NATIVE_GATEWAY_RUNTIME_H
#define ORIGINAL_CARD_NATIVE_GATEWAY_RUNTIME_H
#include <stddef.h>
#include "NativeCallQueue.h"

struct oc_gateway_runtime;
enum oc_gateway_phase { OC_GATEWAY_STARTING, OC_GATEWAY_REGISTERED,
    OC_GATEWAY_DISCONNECTED, OC_GATEWAY_STOPPING, OC_GATEWAY_STOPPED };
typedef void (*oc_gateway_event_h)(struct oc_gateway_runtime *,
                                  enum oc_gateway_phase, int error, void *);
/* The platform owns its audio driver objects. install/close execute on the
 * Baresip owner thread, after library init/before library close. close must
 * tolerate a partially failed install. Neither hook may run another SIP loop.
 * Names/devices are copied and strictly bounded; configuration never comes
 * from a downloaded account string. No audio driver is selected implicitly. */
struct oc_gateway_audio {
    const char *source, *source_device, *player, *player_device;
    int (*install)(void *);
    void (*close)(void *);
    void *arg;
};
/* Fixed works.caufo.me:443 /call/ws, remote-native, Apple TLS trust, ICE/DTLS,
 * manual answer and RFC4733. No credential files or caller-selected gateway.
 * create copies the secret; the embedding caller still owns its input copy. */
int oc_gateway_runtime_create(struct oc_gateway_runtime **, const char *secret,
                             const struct oc_gateway_audio *,
                             oc_gateway_event_h, void *);
/* Run once, blocking, on a dedicated worker. Process-global library ownership
 * is exclusive; a second runtime returns EBUSY before touching those libraries.
 * Callbacks, driver hooks and client attachment execute on this same worker. */
int oc_gateway_runtime_run(struct oc_gateway_runtime *);
/* Thread-safe while caller pins runtime lifetime; does not wait for shutdown. */
void oc_gateway_runtime_request_stop(struct oc_gateway_runtime *);
/* REGISTERED callback only. Wraps queue closure so the runtime cannot destroy
 * the account/global libraries before the Swift client has revoked its queue.
 * An attached client's normal shutdown also shuts down this runtime. */
int oc_gateway_runtime_attach_client(struct oc_gateway_runtime *,
    struct oc_call_queue **, oc_call_event_h, oc_call_closed_h, void *);
/* Copy the SDK's actual Contact user while registered, on the runtime owner.
 * This changes on a new runtime, independently of the stable account identity.
 * Output is cleared on failure; callers must not retain an SDK-owned pointer. */
int oc_gateway_runtime_registered_contact(struct oc_gateway_runtime *,
                                        char *output, size_t capacity);
/* Only after run returned, or before run started. Never inside a callback. */
int oc_gateway_runtime_destroy(struct oc_gateway_runtime *);
#endif
