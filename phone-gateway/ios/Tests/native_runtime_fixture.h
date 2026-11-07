#include <stdint.h>
#include <stddef.h>
struct oc_gateway_runtime;
struct oc_runtime_stats { uint64_t frames, markers, quiet, installed, closed, unstarted_rejected, stopped_rejected, received_invites, last_invite_response; };
typedef int (*oc_runtime_ready_h)(struct oc_gateway_runtime *, void *);
/* Reads one bounded secret from stdin; only the Swift test chooses media-check.
 * All sounds are synthetic and the sink only computes statistics in memory. */
int oc_runtime_fixture_run(oc_runtime_ready_h, void *);
struct oc_runtime_stats oc_runtime_fixture_observe(void);
int oc_runtime_fixture_driver_install(void);
void oc_runtime_fixture_driver_close(void);

/* Network fixture only: these counters observe substituted hardware calls,
 * never real microphones. Production driver and SIP media remain unchanged. */
struct oc_runtime_hardware_stats {
    uint64_t created, disposed, starts, stops, input_callbacks, output_callbacks;
    uint64_t input_frames, output_frames, variable_sizes, off_owner_callbacks;
};
struct oc_runtime_hardware_stats oc_runtime_fixture_hardware_observe(void);
void oc_runtime_fixture_samples(const int16_t *samples);
