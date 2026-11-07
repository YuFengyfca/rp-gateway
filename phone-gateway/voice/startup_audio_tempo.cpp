/* SoundTouch stays behind a C ABI; exceptions never cross capture C frames. */
#include "startup_audio_tempo.h"
#include "startup_audio_buffer.h"
#include "SoundTouch.h"
#include <cerrno>
#include <memory>
#include <new>
struct startup_audio_tempo {
    soundtouch::SoundTouch processor;
    bool failed = false;
};
extern "C" struct startup_audio_tempo *startup_tempo_create(void) {
    try {
        std::unique_ptr<startup_audio_tempo> p(new startup_audio_tempo);
        p->processor.setSampleRate(STARTUP_AUDIO_RATE);
        p->processor.setChannels(STARTUP_AUDIO_CHANNELS);
        if (!p->processor.setSetting(SETTING_USE_QUICKSEEK, 1) ||
            !p->processor.setSetting(SETTING_SEQUENCE_MS, 20) ||
            !p->processor.setSetting(SETTING_SEEKWINDOW_MS, 10) ||
            !p->processor.setSetting(SETTING_OVERLAP_MS, 5)) return nullptr;
        return p.release();
    } catch (...) { return nullptr; }
}
extern "C" int startup_tempo_speed(struct startup_audio_tempo *p, float speed) {
    if (!p || p->failed || (speed != 1.0f && speed != 1.12f)) return -EINVAL;
    try { p->processor.setTempo(speed); return 0; }
    catch (...) { p->failed = true; return -ENOMEM; }
}
extern "C" int startup_tempo_available(struct startup_audio_tempo *p) {
    if (!p || p->failed) return -EIO;
    return (int)p->processor.numSamples();
}
extern "C" int startup_tempo_write(struct startup_audio_tempo *p, const int16_t *in, unsigned n) {
    if (!p || p->failed || !in || !n || n > STARTUP_AUDIO_PERIOD) return -EINVAL;
    try { p->processor.putSamples(in, n); return 0; }
    catch (...) { p->failed = true; return -ENOMEM; }
}
extern "C" int startup_tempo_read(struct startup_audio_tempo *p, int16_t *out, unsigned n) {
    if (!p || p->failed || !out || !n || n > STARTUP_AUDIO_PERIOD) return -EINVAL;
    try { return (int)p->processor.receiveSamples(out, n); }
    catch (...) { p->failed = true; return -ENOMEM; }
}
extern "C" void startup_tempo_destroy(struct startup_audio_tempo *p) {
    if (p) p->processor.clear();
    delete p;
}
