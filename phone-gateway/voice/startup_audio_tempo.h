#ifndef ORIGINAL_SIM_STARTUP_AUDIO_TEMPO_H
#define ORIGINAL_SIM_STARTUP_AUDIO_TEMPO_H
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
struct startup_audio_tempo;
struct startup_audio_tempo *startup_tempo_create(void);
int startup_tempo_speed(struct startup_audio_tempo *, float);
int startup_tempo_available(struct startup_audio_tempo *);
int startup_tempo_write(struct startup_audio_tempo *, const int16_t *, unsigned);
int startup_tempo_read(struct startup_audio_tempo *, int16_t *, unsigned);
void startup_tempo_destroy(struct startup_audio_tempo *);
#ifdef __cplusplus
}
#endif
#endif
