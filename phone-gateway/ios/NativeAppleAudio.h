#ifndef ORIGINAL_CARD_APPLE_AUDIO_H
#define ORIGINAL_CARD_APPLE_AUDIO_H
#include <stdbool.h>
#include <stdint.h>

struct oc_apple_audio;
struct oc_apple_audio_stats {
    uint64_t input_frames, output_frames, input_skipped, output_skipped;
    int32_t last_os_status;
    bool active, running, closed;
};
/* Create/close on the Baresip owner, after core init/before core close.
 * Registers oc-voice/default, fixed 8kHz mono S16/20ms. One shared
 * VoiceProcessingIO serves both directions. Registration does not open audio.
 * The caller must obtain microphone permission and activate AVAudioSession
 * (or wait for CallKit didActivate) before enabling this driver. */
int oc_apple_audio_create(struct oc_apple_audio **);
/* Thread safe while caller pins the handle; no AVAudioSession activation or
 * permission prompt is performed here. False suspends both directions.
 * AudioUnit failures return EIO and retain the original OSStatus in stats. */
int oc_apple_audio_set_active(struct oc_apple_audio *, bool);
int oc_apple_audio_observe(struct oc_apple_audio *, struct oc_apple_audio_stats *);
/* Revokes callbacks and releases caller ownership. Existing Baresip states
 * retain the closed object until their own destruction. Never use the handle
 * after close; the embedding wrapper serializes close with other operations. */
int oc_apple_audio_close(struct oc_apple_audio *);
#endif
