#include "startup_audio_buffer.h"
#include "startup_audio_tempo.h"
#include <errno.h>
#include <stdlib.h>
#include <string.h>
struct startup_audio_buffer {
    int16_t pcm[STARTUP_AUDIO_CAPACITY * STARTUP_AUDIO_CHANNELS];
    unsigned head, count, last_push_frames;
    struct startup_audio_tempo *tempo;
    struct startup_audio_stats stats;
};
static void wipe(void *p, size_t n) {
    volatile unsigned char *b = p;
    while (n--) *b++ = 0;
}
struct startup_audio_buffer *startup_audio_create(void) {
    struct startup_audio_buffer *p = calloc(1, sizeof(*p));
    if (!p) return NULL;
    p->tempo = startup_tempo_create();
    if (!p->tempo || startup_tempo_speed(p->tempo, 1.12f)) {
        startup_audio_destroy(p);
        return NULL;
    }
    return p;
}
static void discard(struct startup_audio_buffer *p, unsigned n) {
    for (unsigned i = 0; i < n; ++i)
        wipe(p->pcm + ((p->head + i) % STARTUP_AUDIO_CAPACITY) * STARTUP_AUDIO_CHANNELS,
             STARTUP_AUDIO_CHANNELS * sizeof(int16_t));
    p->head = (p->head + n) % STARTUP_AUDIO_CAPACITY;
    p->count -= n;
}
static int zero_head(const struct startup_audio_buffer *p, unsigned n) {
    if (n > p->count) return 0;
    for (unsigned i = 0; i < n; ++i)
        for (unsigned c = 0; c < STARTUP_AUDIO_CHANNELS; ++c)
            if (p->pcm[((p->head + i) % STARTUP_AUDIO_CAPACITY) * STARTUP_AUDIO_CHANNELS + c]) return 0;
    return 1;
}
int startup_audio_select_tail(struct startup_audio_buffer *p, unsigned keep_frames) {
    if (!p || !keep_frames || keep_frames > STARTUP_AUDIO_CAPACITY) return -EINVAL;
    if (p->stats.failure) return p->stats.failure;
    if (p->stats.released) return -EPERM;
    if (p->stats.boundary_selected) return -EALREADY;
    if (p->count > keep_frames) {
        unsigned removed = p->count - keep_frames;
        discard(p, removed);
        p->stats.boundary_trimmed_frames += removed;
    }
    p->stats.boundary_selected = 1;
    return 0;
}
int startup_audio_push(struct startup_audio_buffer *p, const int16_t *in, unsigned n) {
    if (!p || !in || !n || n > STARTUP_AUDIO_PERIOD) return -EINVAL;
    if (p->stats.failure) return p->stats.failure;
    if (p->count + n > STARTUP_AUDIO_CAPACITY) {
        if (p->stats.released) { p->stats.failure = -ENOBUFS; return -ENOBUFS; }
        unsigned excess = p->count + n - STARTUP_AUDIO_CAPACITY;
        discard(p, excess);
        p->stats.overwritten_frames += excess;
    }
    for (unsigned i = 0; i < n; ++i)
        memcpy(p->pcm + ((p->head + p->count + i) % STARTUP_AUDIO_CAPACITY) * STARTUP_AUDIO_CHANNELS,
               in + i * STARTUP_AUDIO_CHANNELS, STARTUP_AUDIO_CHANNELS * sizeof(int16_t));
    p->count += n;
    p->last_push_frames = n;
    p->stats.input_frames += n;
    if (p->count > p->stats.peak_queued_frames) p->stats.peak_queued_frames = p->count;
    return 0;
}
int startup_audio_take(struct startup_audio_buffer *p, int16_t *out, unsigned n, int ready) {
    int16_t scratch[STARTUP_AUDIO_PERIOD * STARTUP_AUDIO_CHANNELS] = {0};
    if (!p || !out || !n || n > STARTUP_AUDIO_PERIOD || (ready != 0 && ready != 1)) return -EINVAL;
    memset(out, 0, n * STARTUP_AUDIO_CHANNELS * sizeof(int16_t));
    if (p->stats.failure) return p->stats.failure;
    if (!ready) return p->stats.released ? -EINVAL : 0;
    if (!p->stats.released) {
        p->stats.released = 1;
        /* Only before handing input to the processor. Deleting raw silence
         * behind a streaming processor can starve its pending output. */
        while (p->count >= n + 240U && zero_head(p, 240U)) {
            discard(p, 240U);
            p->stats.trimmed_frames += 240U;
        }
        /* If every older frame is exact silence, no useful backlog exists.
         * Keep the latest acquired block bit-for-bit and bypass time scaling
         * for this call; do not impose its permanent look-ahead on live audio. */
        if (n <= p->last_push_frames && p->count >= n && zero_head(p, p->count - n)) {
            unsigned silence = p->count - n;
            discard(p, silence); p->stats.trimmed_frames += silence;
            p->stats.bypassed = p->stats.steady = 1;
            startup_tempo_destroy(p->tempo); p->tempo = NULL;
        }
    }
    int result = 0, available;
    if (p->stats.bypassed) {
        if (p->count < n) { result = -EPIPE; goto done; }
        for (unsigned i = 0; i < n; ++i)
            memcpy(out + i * STARTUP_AUDIO_CHANNELS,
                   p->pcm + ((p->head + i) % STARTUP_AUDIO_CAPACITY) * STARTUP_AUDIO_CHANNELS,
                   STARTUP_AUDIO_CHANNELS * sizeof(int16_t));
        discard(p, n); p->stats.output_frames += n;
        goto done;
    }
    /* Processing is block-based even at nominal tempo. Prime two complete
     * periods before first output so an immediate answer or variable input
     * chunk cannot drain the processor between its output windows. */
    unsigned needed = n + (p->stats.output_frames ? 0U : STARTUP_AUDIO_PERIOD * 2U);
    unsigned feeds = 0;
    while ((available = startup_tempo_available(p->tempo)) >= 0 && (unsigned)available < needed) {
        if (++feeds > 16) { result = -ELOOP; goto done; }
        if (!p->count) {
            /* Startup may need look-ahead. A later starvation is a real media
             * failure, never silently replace ongoing speech with zeros. */
            if (p->stats.output_frames) result = -EPIPE;
            else { p->stats.waiting_frames += n; result = 1; }
            goto done;
        }
        if (p->count <= STARTUP_AUDIO_PERIOD * 2U && !p->stats.steady) {
            result = startup_tempo_speed(p->tempo, 1.0f);
            if (result) goto done;
            p->stats.steady = 1;
        }
        unsigned add = p->count > STARTUP_AUDIO_PERIOD ? STARTUP_AUDIO_PERIOD : p->count;
        for (unsigned i = 0; i < add; ++i)
            memcpy(scratch + i * STARTUP_AUDIO_CHANNELS,
                   p->pcm + ((p->head + i) % STARTUP_AUDIO_CAPACITY) * STARTUP_AUDIO_CHANNELS,
                   STARTUP_AUDIO_CHANNELS * sizeof(int16_t));
        result = startup_tempo_write(p->tempo, scratch, add);
        if (result) goto done;
        discard(p, add);
    }
    if (available < 0) { result = available; goto done; }
    result = startup_tempo_read(p->tempo, out, n);
    if (result < 0) goto done;
    if ((unsigned)result != n) { result = -EIO; goto done; }
    p->stats.output_frames += n;
    result = 0;
done:
    wipe(scratch, sizeof(scratch));
    if (result < 0) {
        p->stats.failure = result;
        memset(out, 0, n * STARTUP_AUDIO_CHANNELS * sizeof(int16_t));
    }
    return result;
}
int startup_audio_get_stats(const struct startup_audio_buffer *p, struct startup_audio_stats *out) {
    if (!p || !out) return -EINVAL;
    *out = p->stats;
    out->queued_frames = p->count;
    /* This is raw FIFO occupancy, not total processor latency. Measure delay
     * from distinguishable input positions, including hidden look-ahead. */
    return 0;
}
void startup_audio_destroy(struct startup_audio_buffer *p) {
    if (!p) return;
    startup_tempo_destroy(p->tempo);
    wipe(p, sizeof(*p));
    free(p);
}
