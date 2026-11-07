"""Real SoundTouch and bounded FIFO checks, synthetic samples only, no devices."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from build_startup_audio import build, HERE

HARNESS = r'''
#define _POSIX_C_SOURCE 200809L
#include "startup_audio_buffer.h"
#include <assert.h>
#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#ifdef NDEBUG
#error Evaluation requires active assertions
#endif
#define RATE STARTUP_AUDIO_RATE
#define PERIOD STARTUP_AUDIO_PERIOD
static int16_t sample(unsigned frame, unsigned kind) {
    if (!kind) return (int16_t)(1 + frame % 30000);
    double t = (double)frame / RATE;
    if (kind == 1 && (t < .5 || (t >= .62 && t < 1.2))) return 0;
    if (kind == 2 && t < .5) return 0;
    double hz = t < .62 ? 300 : t < 3 ? 440 : 600;
    return (int16_t)(10000 * sin(6.283185307179586 * hz * t));
}
static double seconds(void) {
    struct timespec t;
    assert(!clock_gettime(CLOCK_MONOTONIC, &t));
    return t.tv_sec + t.tv_nsec / 1000000000.0;
}
static void simulate(unsigned kind, unsigned chunk, unsigned release, int varied) {
    struct startup_audio_buffer *p = startup_audio_create(); assert(p);
    int16_t in[PERIOD * 2], out[PERIOD * 2];
    uint64_t lag_sum = 0, decoded = 0; unsigned lag_max = 0, first = 0, crossings = 0;
    unsigned previous_positive = 0, priming = 0, offset = 0, iteration = 0;
    double begin = seconds();
    while (offset < RATE * 15) {
        unsigned n = varied ? 1U + ((iteration++ * 7919U) % PERIOD) : chunk;
        if (n > RATE * 15 - offset) n = RATE * 15 - offset;
        for (unsigned i = 0; i < n; ++i) {
            in[i * 2] = sample(offset + i, kind);
            in[i * 2 + 1] = kind ? -in[i * 2] : -(int16_t)(1 + ((offset + i) / 30000) % 30000);
        }
        assert(!startup_audio_push(p, in, n));
        int ready = offset >= release;
        int ret = startup_audio_take(p, out, n, ready);
        if (ret < 0) fprintf(stderr, "signal=%u chunk=%u release=%u varied=%d offset=%u error=%d\n", kind, chunk, release, varied, offset, ret);
        assert(ret >= 0); if (ret) priming += n;
        for (unsigned i = 0; i < n; ++i) {
            if (!ready || ret == 1) assert(!out[i * 2] && !out[i * 2 + 1]);
            if (kind) assert(out[i * 2 + 1] == -out[i * 2]);
            if (ready && out[i * 2]) {
                if (!first) first = offset + i;
                if (offset < release + RATE / 10) {
                    if (out[i * 2] > 0 && !previous_positive) ++crossings;
                    previous_positive = out[i * 2] > 0;
                }
            }
            if (!kind && offset > RATE * 12 && out[i * 2] > 0 && out[i * 2 + 1] < 0) {
                unsigned src = ((unsigned)(-out[i * 2 + 1]) - 1U) * 30000U + (unsigned)out[i * 2] - 1U;
                assert(src <= offset + i);
                unsigned lag = offset + i - src; assert(lag <= STARTUP_AUDIO_CAPACITY);
                lag_sum += lag; ++decoded; if (lag > lag_max) lag_max = lag;
            }
        }
        offset += n;
    }
    struct startup_audio_stats s; assert(!startup_audio_get_stats(p, &s));
    assert(s.released && s.steady && !s.overwritten_frames && s.input_frames == RATE * 15);
    if (!kind) { assert(decoded > RATE * 2); assert(lag_max < RATE / 8); }
    if (kind == 1 && release == RATE) assert(crossings >= 20 && crossings <= 40);
    assert(startup_audio_take(p, out, 1, 0) == -EINVAL);
    printf("{\"signal\":%u,\"chunk\":%u,\"varied\":%d,\"releaseFrames\":%u,\"firstSignalFrame\":%u,\"prefixCrossings\":%u,\"primingFrames\":%u,\"decodedFrames\":%llu,\"meanLagFrames\":%.2f,\"maxLagFrames\":%u,\"trimmedFrames\":%llu,\"outputFrames\":%llu,\"cpuWallSeconds\":%.6f}\n",
           kind, chunk, varied, release, first, crossings, priming, (unsigned long long)decoded,
           decoded ? (double)lag_sum / decoded : 0, lag_max, (unsigned long long)s.trimmed_frames,
           (unsigned long long)s.output_frames, seconds() - begin);
    startup_audio_destroy(p);
}
static void boundaries(void) {
    int16_t in[PERIOD * 2], out[PERIOD * 2];
    for (unsigned i = 0; i < PERIOD * 2; ++i) in[i] = (int16_t)(i + 1);
    assert(startup_audio_push(NULL, in, 1) == -EINVAL);
    assert(startup_audio_take(NULL, out, 1, 0) == -EINVAL);
    assert(startup_audio_get_stats(NULL, NULL) == -EINVAL);
    startup_audio_destroy(NULL);
    struct startup_audio_buffer *p = startup_audio_create(); assert(p);
    assert(startup_audio_push(p, NULL, 1) == -EINVAL);
    assert(startup_audio_push(p, in, 0) == -EINVAL);
    assert(startup_audio_push(p, in, PERIOD + 1) == -EINVAL);
    assert(startup_audio_take(p, out, PERIOD + 1, 0) == -EINVAL);
    assert(startup_audio_take(p, out, 1, 2) == -EINVAL);
    for (unsigned i = 0; i < 150; ++i) {
        assert(!startup_audio_push(p, in, PERIOD));
        memset(out, 1, sizeof(out)); assert(!startup_audio_take(p, out, PERIOD, 0));
        for (unsigned j = 0; j < PERIOD * 2; ++j) assert(!out[j]);
    }
    struct startup_audio_stats s; assert(!startup_audio_get_stats(p, &s));
    assert(s.queued_frames == STARTUP_AUDIO_CAPACITY && s.overwritten_frames == RATE);
    assert(startup_audio_take(p, out, PERIOD, 1) >= 0);
    while (!startup_audio_push(p, in, PERIOD)) {}
    assert(startup_audio_push(p, in, PERIOD) == -ENOBUFS);
    startup_audio_destroy(p);
    p = startup_audio_create(); assert(p);
    memset(in, 0, sizeof(in));
    for (unsigned i = 0; i < 100; ++i) assert(!startup_audio_push(p, in, PERIOD));
    int result = startup_audio_take(p, out, PERIOD, 1); assert(result == 0);
    assert(!startup_audio_get_stats(p, &s));
    assert(s.trimmed_frames == STARTUP_AUDIO_CAPACITY - PERIOD && !s.waiting_frames && s.bypassed);
    startup_audio_destroy(p);
    puts("{\"boundaries\":true,\"rawAudioSaved\":false,\"audioDevicesOpened\":false}");
}
int main(void) {
    boundaries();
    for (unsigned kind = 0; kind < 3; ++kind)
        for (unsigned chunk = 80; chunk <= PERIOD; chunk *= 12)
            for (unsigned release = 0; release <= RATE; release += RATE)
                simulate(kind, chunk, release, 0);
    simulate(0, 0, RATE, 1);
    return 0;
}
'''

FAULT_HARNESS = r'''
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdlib.h>
#include "startup_audio_tempo.h"
static unsigned scenario, queued, destroyed, freed;
static size_t owned_size;
struct startup_audio_tempo { unsigned alive; };
static struct startup_audio_tempo fake;
struct startup_audio_tempo *startup_tempo_create(void) {
    if (scenario == 1) return NULL;
    fake.alive = 1; return &fake;
}
int startup_tempo_speed(struct startup_audio_tempo *p, float speed) {
    assert(p == &fake && p->alive);
    if (scenario == 2 || (scenario == 7 && speed == 1.0f)) return -EIO;
    return 0;
}
int startup_tempo_available(struct startup_audio_tempo *p) {
    assert(p == &fake && p->alive);
    return scenario == 3 ? -EIO : scenario == 8 ? 0 : (int)queued;
}
int startup_tempo_write(struct startup_audio_tempo *p, const int16_t *in, unsigned n) {
    assert(p == &fake && in && n && p->alive);
    if (scenario == 4) return -ENOMEM;
    queued += n; return 0;
}
int startup_tempo_read(struct startup_audio_tempo *p, int16_t *out, unsigned n) {
    assert(p == &fake && out && n <= queued && p->alive);
    if (scenario == 6) return -ENOMEM;
    queued -= n; for (unsigned i = 0; i < n * 2; ++i) out[i] = 99;
    return (int)n - (scenario == 5 ? 1 : 0);
}
void startup_tempo_destroy(struct startup_audio_tempo *p) {
    if (!p) return;
    assert(p == &fake && p->alive); p->alive = 0; ++destroyed;
}
static void *owned_calloc(size_t a, size_t b) {
    owned_size = a * b; return calloc(a, b);
}
static void owned_free(void *p) {
    for (size_t i = 0; i < owned_size; ++i) assert(!((unsigned char *)p)[i]);
    ++freed; free(p);
}
#define calloc owned_calloc
#define free owned_free
#include "startup_audio_buffer.c"
int main(void) {
    int16_t input[STARTUP_AUDIO_PERIOD * 2], output[STARTUP_AUDIO_PERIOD * 2];
    for (unsigned i = 0; i < STARTUP_AUDIO_PERIOD * 2; ++i) input[i] = 99;
    for (scenario = 1; scenario <= 9; ++scenario) {
        queued = destroyed = freed = 0;
        struct startup_audio_buffer *p = startup_audio_create();
        if (scenario <= 2) {
            assert(!p && freed == 1 && destroyed == (scenario == 2));
            continue;
        }
        assert(p);
        unsigned periods = scenario == 8 ? 100 : scenario == 7 ? 2 : 5;
        for (unsigned i = 0; i < periods; ++i) assert(!startup_audio_push(p, input, STARTUP_AUDIO_PERIOD));
        int result = startup_audio_take(p, output, STARTUP_AUDIO_PERIOD, 1);
        if (scenario == 9) {
            assert(result == 0);
            for (unsigned i = 0; i < 10 && !result; ++i)
                result = startup_audio_take(p, output, STARTUP_AUDIO_PERIOD, 1);
            assert(result == -EPIPE);
        } else assert(result == (scenario == 4 || scenario == 6 ? -ENOMEM : scenario == 8 ? -ELOOP : -EIO));
        assert(startup_audio_push(p, input, 1) == result);
        assert(startup_audio_take(p, output, STARTUP_AUDIO_PERIOD, 1) == result);
        for (unsigned i = 0; i < STARTUP_AUDIO_PERIOD * 2; ++i) assert(!output[i]);
        startup_audio_destroy(p); assert(freed == 1 && destroyed == 1);
    }
    scenario=10;queued=destroyed=freed=0;
    struct startup_audio_buffer *p=startup_audio_create();assert(p);
    for(unsigned block=0;block<5;++block) {
        for(unsigned i=0;i<STARTUP_AUDIO_PERIOD*2;++i)input[i]=(int16_t)(block+1);
        assert(!startup_audio_push(p,input,STARTUP_AUDIO_PERIOD));
    }
    assert(startup_audio_select_tail(NULL,1)==-EINVAL);
    assert(startup_audio_select_tail(p,0)==-EINVAL);
    assert(startup_audio_select_tail(p,STARTUP_AUDIO_CAPACITY+1)==-EINVAL);
    assert(!startup_audio_select_tail(p,STARTUP_AUDIO_PERIOD*2));
    assert(p->count==STARTUP_AUDIO_PERIOD*2 && p->pcm[p->head*2]==4);
    assert(p->pcm[(p->head+STARTUP_AUDIO_PERIOD)*2]==5);
    for(unsigned i=0;i<STARTUP_AUDIO_PERIOD*3*2;++i)assert(!p->pcm[i]);
    assert(p->stats.boundary_trimmed_frames==STARTUP_AUDIO_PERIOD*3);
    assert(startup_audio_select_tail(p,1)==-EALREADY);
    assert(startup_audio_take(p,output,STARTUP_AUDIO_PERIOD,1)==1);
    assert(startup_audio_select_tail(p,1)==-EPERM);
    startup_audio_destroy(p);assert(freed==1 && destroyed==1);
    scenario=11;queued=destroyed=freed=0;p=startup_audio_create();assert(p);
    memset(input,0,sizeof(input));
    for(unsigned block=0;block<50;++block)assert(!startup_audio_push(p,input,STARTUP_AUDIO_PERIOD));
    for(unsigned i=0;i<160;++i)input[i]=(int16_t)(i*31-2500);
    assert(!startup_audio_push(p,input,80));
    assert(!startup_audio_take(p,output,80,1));
    assert(!memcmp(input,output,160*sizeof(int16_t)) && p->stats.bypassed && p->count==0 && destroyed==1);
    for(unsigned i=0;i<STARTUP_AUDIO_PERIOD*2;++i)input[i]=(int16_t)(i*13-10000);
    assert(!startup_audio_push(p,input,STARTUP_AUDIO_PERIOD));
    assert(!startup_audio_take(p,output,STARTUP_AUDIO_PERIOD,1));
    assert(!memcmp(input,output,sizeof(input)) && !p->count);
    startup_audio_destroy(p);assert(freed==1 && destroyed==1);
    return 0;
}
'''


class StartupAudioChecks(unittest.TestCase):
    def test_backend_faults_fail_closed_and_owned_ring_is_wiped(self):
        with tempfile.TemporaryDirectory(prefix='startup-audio-faults-') as directory:
            directory = Path(directory)
            source, binary = directory / 'faults.c', directory / 'faults'
            source.write_text(FAULT_HARNESS)
            subprocess.run(['cc', '-O2', '-UNDEBUG', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-fsanitize=address,undefined', '-I' + str(HERE), str(source), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_real_processor_startup_prefix_pacing_lag_and_bounds(self):
        with tempfile.TemporaryDirectory(prefix='startup-audio-') as directory:
            directory = Path(directory)
            harness = directory / 'harness.c'
            harness.write_text(HARNESS)
            binary = build(directory, harness, sanitizers=True)
            result = subprocess.run([str(binary)], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            records = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertEqual(len(records), 14)
            self.assertTrue(records[0]['boundaries'])
            for row in records[1:]:
                if row['decodedFrames']:
                    self.assertLess(row['maxLagFrames'], 6000)
            print(json.dumps(dict(syntheticScenarios=len(records)-1,
                                  measured=[r for r in records[1:] if r['decodedFrames']],
                                  sanitized=True, productionEnabled=False)))


if __name__ == '__main__':
    unittest.main()
