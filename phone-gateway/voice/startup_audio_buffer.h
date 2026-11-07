/* Bounded, per-call RAM-only startup buffering. Not enabled in production. */
#ifndef ORIGINAL_SIM_STARTUP_AUDIO_BUFFER_H
#define ORIGINAL_SIM_STARTUP_AUDIO_BUFFER_H
#include <stdint.h>
#include <stddef.h>
#define STARTUP_AUDIO_RATE 48000U
#define STARTUP_AUDIO_CHANNELS 2U
#define STARTUP_AUDIO_PERIOD 960U
#define STARTUP_AUDIO_CAPACITY (2U * STARTUP_AUDIO_RATE)
struct startup_audio_buffer;
struct startup_audio_stats {
    uint64_t input_frames, output_frames, overwritten_frames, trimmed_frames;
    uint64_t waiting_frames, boundary_trimmed_frames;
    unsigned queued_frames, peak_queued_frames;
    int released, steady, failure, boundary_selected, bypassed;
};
struct startup_audio_buffer *startup_audio_create(void);
/* Before release, overflow retains the latest two seconds, with accounting.
 * After release, overflow fails rather than silently deleting speech.
 * Backend/overflow errors latch: destroy this per-call buffer, never retry. */
int startup_audio_push(struct startup_audio_buffer *, const int16_t *, unsigned);
/* Select the bounded answer-time tail once, before release. This is a timing
 * hint for cropping ringing, never independent cellular/media admission. */
int startup_audio_select_tail(struct startup_audio_buffer *, unsigned keep_frames);
/* Caller must independently enforce ACTIVE, ownership and SIP/media admission.
 * ready=0 emits silence and retains input. A transition back to 0 is rejected.
 * Returns 0 for output, 1 for startup priming silence, negative errno on failure.
 * Always produces exactly n frames on success; never sends a catch-up burst. */
int startup_audio_take(struct startup_audio_buffer *, int16_t *, unsigned, int ready);
int startup_audio_get_stats(const struct startup_audio_buffer *, struct startup_audio_stats *);
void startup_audio_destroy(struct startup_audio_buffer *);
#endif
