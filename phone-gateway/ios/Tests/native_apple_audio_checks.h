#ifndef ORIGINAL_CARD_APPLE_AUDIO_CHECKS_H
#define ORIGINAL_CARD_APPLE_AUDIO_CHECKS_H
#include <stdbool.h>
void oc_apple_fixture_initialize(void);
void oc_apple_fixture_bind(void);
void oc_apple_fixture_tick(bool active);
void oc_apple_fixture_fail_dispose(void);
void oc_apple_fixture_release(void);
void oc_apple_fixture_finish(void);
#endif
