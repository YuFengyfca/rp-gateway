#include <stdbool.h>
#include <stdint.h>
struct ua;
struct oc_fixture_stats {
    uint64_t a_markers, b_markers, b_quiet;
    uint32_t b_packets, digits, digit_ends, closed_clients, calls_created;
    uint32_t incoming_calls, incoming_slot, incoming_slot_headers, sticky_headers, account_slot_headers;
    uint32_t incoming_device;
};
typedef void (*oc_fixture_ready_h)(struct ua *, struct ua *, const char *, void *);
int oc_fixture_run(bool paused, bool routed, bool metadata, oc_fixture_ready_h, void *);
void oc_fixture_release_worker(void);
void oc_fixture_client_closed(void);
struct oc_fixture_stats oc_fixture_observe(void);
