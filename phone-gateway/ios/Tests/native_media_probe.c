/* Original-card native media integration probe.
 * Links pinned Baresip BSD-3-Clause test fixtures. All audio is generated;
 * no platform audio modules, real account, phone call, or audio file output.
 */
#ifdef NDEBUG
#error "Native media probe requires active checks"
#endif
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <pthread.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>
#include "test.h"
#include "call.h"
#include "../NativeCallControl.h"

const char *test_datapath(void) { return OC_TEST_DATA_DIR; }

/* Fixed storage for synthetic samples only; producers never touch test state. */
struct observation { int index; size_t count; int16_t samples[1600]; };
struct meter {
    struct fixture fixture;
    pthread_t observer_thread;
    pthread_mutex_t observation_lock;
    struct tmr observation_timer;
    struct observation observations[32];
    unsigned observation_head, observation_count, worker_observations;
    bool accepting_observations;
    int observation_error;
    unsigned good[2], frames[2];
    uint64_t samples[2];
    double minimum_ratio[2];
    struct oc_call_control *control[2];
    struct oc_call_snapshot state[2];
    unsigned stage, silent_frames, resumed_frames, mute_reverse_frames;
    uint64_t mute_started;
    struct tmr secondary_timer;
};

static void poll_secondary(void *arg)
{
    struct meter *meter = arg;
    if (meter->fixture.c.n_closed) re_cancel();
    else tmr_start(&meter->secondary_timer, 10, poll_secondary, meter);
}

static void control_event(const struct oc_call_snapshot *state, void *arg)
{
    struct meter *meter = arg;
    /* Tokens are globally unique, and the incoming leg always belongs to B. */
    const int index = state->phase == OC_INCOMING ? 1 :
        state->token == meter->state[1].token ? 1 : 0;
    meter->state[index] = *state;
    if (state->phase == OC_INCOMING) {
        if (oc_call_control_detach(meter->control[1]) != EBUSY) {
            fixture_abort(&meter->fixture, EPROTO); return;
        }
        int err = oc_call_control_answer(meter->control[1], state->token);
        if (err) fixture_abort(&meter->fixture, err);
    }
    if (meter->stage == 3 && meter->state[0].phase == OC_ACTIVE &&
        meter->state[1].phase == OC_ACTIVE) re_cancel();
    if (meter->stage == 4 && meter->state[0].phase == OC_ENDED &&
        meter->state[1].phase == OC_ENDED) re_cancel();
}

struct thread_check { struct oc_call_control *control; int result; };
static void *check_other_thread(void *arg)
{
    struct thread_check *check = arg;
    struct oc_call_snapshot state;
    check->result = oc_call_control_snapshot(check->control, &state);
    return NULL;
}

static double power_at(const int16_t *samples, size_t count,
                       unsigned sample_rate, double frequency)
{
    double r = 0, i = 0;
    for (size_t n = 0; n < count; n++) {
        const double phase = 6.283185307179586 * frequency * n / sample_rate;
        r += samples[n] * cos(phase); i += samples[n] * sin(phase);
    }
    return r * r + i * i;
}

static void analyze_samples(struct auframe *frame, const char *device, void *arg)
{
    struct meter *meter = arg;
    const int index = !str_cmp(device, "a") ? 0 : !str_cmp(device, "b") ? 1 : -1;
    if (index < 0 || frame->fmt != AUFMT_S16LE || frame->ch != 1 ||
        frame->srate != 8000 || !frame->sampc || frame->sampc > 1600) {
        fixture_abort(&meter->fixture, EPROTO); return;
    }
    const struct ua *ua = index == 0 ? meter->fixture.a.ua : meter->fixture.b.ua;
    if (!audio_rxaubuf_started(call_audio(ua_call((struct ua *)ua)))) return;
    if (!stream_is_secure(audio_strm(call_audio(ua_call((struct ua *)ua))))) {
        fixture_abort(&meter->fixture, EACCES); return;
    }
    const int16_t *samples = frame->sampv;
    double energy = 0;
    for (size_t n = 0; n < frame->sampc; n++) energy += (double)samples[n] * samples[n];
    meter->frames[index]++;
    const double rms = sqrt(energy / frame->sampc);
    if (meter->stage == 1 && index == 1) {
        if (tmr_jiffies() >= meter->mute_started + 300 && rms < 20)
            meter->silent_frames++;
        if (meter->silent_frames >= 10 && meter->mute_reverse_frames >= 20) re_cancel();
        return;
    }
    if (rms < 1000) return;
    /* A receives B's 660Hz marker, B receives A's 440Hz marker. */
    const double expected = index == 0 ? 660 : 440, other = index == 0 ? 440 : 660;
    const double ratio = power_at(samples, frame->sampc, frame->srate, expected) /
                         (1 + power_at(samples, frame->sampc, frame->srate, other));
    if (ratio < 8) { fixture_abort(&meter->fixture, EBADMSG); return; }
    meter->samples[index] += frame->sampc; meter->good[index]++;
    if (ratio < meter->minimum_ratio[index]) meter->minimum_ratio[index] = ratio;
    if (meter->stage == 0 && meter->good[0] >= 20 && meter->good[1] >= 20) re_cancel();
    if (meter->stage == 1 && index == 0) meter->mute_reverse_frames++;
    if (meter->stage == 2 && index == 1 && ++meter->resumed_frames >= 20) re_cancel();
}

static void receive_samples(struct auframe *frame, const char *device, void *arg)
{
    struct meter *meter = arg;
    int index = !str_cmp(device, "a") ? 0 : !str_cmp(device, "b") ? 1 : -1;
    pthread_mutex_lock(&meter->observation_lock);
    if (!meter->accepting_observations) goto out;
    if (index < 0 || frame->fmt != AUFMT_S16LE || frame->ch != 1 || frame->srate != 8000 ||
            !frame->sampc || frame->sampc > 1600) { meter->observation_error = EPROTO; goto out; }
    if (meter->observation_count == 32) { meter->observation_error = ENOBUFS; goto out; }
    unsigned slot = (meter->observation_head + meter->observation_count) % 32;
    struct observation *sample = &meter->observations[slot];
    sample->index = index; sample->count = frame->sampc;
    memcpy(sample->samples, frame->sampv, frame->sampc * sizeof(int16_t));
    meter->observation_count++;
    if (!pthread_equal(meter->observer_thread, pthread_self())) meter->worker_observations++;
out:
    pthread_mutex_unlock(&meter->observation_lock);
}

static void poll_observations(void *arg)
{
    struct meter *meter = arg;
    tmr_start(&meter->observation_timer, 10, poll_observations, meter);
    for (unsigned n = 0; n < 32; n++) {
        struct observation sample;
        pthread_mutex_lock(&meter->observation_lock);
        int err = meter->observation_error;
        bool available = meter->observation_count != 0;
        if (available) {
            sample = meter->observations[meter->observation_head];
            meter->observation_head = (meter->observation_head + 1) % 32;
            meter->observation_count--;
        }
        pthread_mutex_unlock(&meter->observation_lock);
        if (err) { fixture_abort(&meter->fixture, err); return; }
        if (!available) return;
        struct auframe frame;
        auframe_init(&frame, AUFMT_S16LE, sample.samples, sample.count, 8000, 1);
        analyze_samples(&frame, sample.index ? "b" : "a", meter);
    }
}

static int run_marker_case(enum rtp_receive_mode mode, bool dtls)
{
    struct meter meter = {0};
    struct fixture *f = &meter.fixture;
    struct auplay *sink = NULL;
    int err = 0;
    char account[512], parameters[384];
    const char *module = dtls ? "dtls_srtp" : "srtp";
    const char *encryption = dtls ? "dtls_srtp" : "srtp-mand";
    const char *mux = dtls ? ";rtcp_mux=yes" : "";
    uint64_t token = 0, second_token = 0;
    uint32_t packets_before = 0, packets_after = 0;
    uint64_t first_duration = 0;
    meter.observer_thread = pthread_self();
    err = pthread_mutex_init(&meter.observation_lock, NULL);
    if (err) return err;
    meter.accepting_observations = true;
    tmr_init(&meter.observation_timer);
    meter.minimum_ratio[0] = meter.minimum_ratio[1] = 1e30;
    tmr_init(&meter.secondary_timer);
    conf_config()->avt.rxmode = mode;
    conf_config()->avt.rtcp_mux = dtls;
    err = module_load(".", module); TEST_ERR(err);
    err = module_load(".", "ausine"); TEST_ERR(err);
    re_snprintf(parameters, sizeof(parameters), ";ptime=20;mediaenc=%s%s;dtmfmode=rtpevent;audio_source=ausine,440;audio_player=mock-auplay,a", encryption, mux);
    fixture_init_prm(f, parameters);
    f->b.ua = mem_deref(f->b.ua);
    re_snprintf(account, sizeof(account), "B <sip:b@127.0.0.1>;regint=0;ptime=20;mediaenc=%s%s;dtmfmode=rtpevent;audio_source=ausine,660;audio_player=mock-auplay,b", encryption, mux);
    err = ua_alloc(&f->b.ua, account);
    TEST_ERR(err);
    err = mock_auplay_register(&sink, baresip_auplayl(), receive_samples, &meter); TEST_ERR(err);
    tmr_start(&meter.observation_timer, 0, poll_observations, &meter);
    f->behaviour = BEHAVIOUR_NOTHING; f->estab_action = ACTION_NOTHING;
    err = oc_call_control_attach(&meter.control[0], f->a.ua, control_event, &meter); TEST_ERR(err);
    err = oc_call_control_attach(&meter.control[1], f->b.ua, control_event, &meter); TEST_ERR(err);
    {
        struct oc_call_control *duplicate = NULL;
        struct thread_check check = {.control = meter.control[0], .result = 0};
        pthread_t other;
        ASSERT_EQ(EALREADY, oc_call_control_attach(&duplicate, f->a.ua, NULL, NULL));
        err = pthread_create(&other, NULL, check_other_thread, &check); TEST_ERR(err);
        err = pthread_join(other, NULL); TEST_ERR(err);
        ASSERT_EQ(EPERM, check.result);
    }
    {
        struct pl name = PL("x-gSm-sIm"), value = PL("2");
        err = ua_add_custom_hdr(f->a.ua, &name, &value); TEST_ERR(err);
        ASSERT_EQ(EALREADY, oc_call_control_dial_sim(meter.control[0], f->buri, 1, &token));
        ASSERT_EQ(0, list_count(ua_calls(f->a.ua)));
        err = ua_rm_custom_hdr(f->a.ua, &name); TEST_ERR(err);
        uag_set_nodial(true);
        int refused = oc_call_control_dial_sim(meter.control[0], f->buri, 1, &token);
        uag_set_nodial(false);
        ASSERT_EQ(EACCES, refused);
        ASSERT_EQ(0, list_count(account_custom_hdrs(ua_account(f->a.ua))));
    }
    err = oc_call_control_dial(meter.control[0], f->buri, &token); TEST_ERR(err);
    err = re_main_timeout(7000);
    if (err) {
        for (unsigned i = 0; i < 2; i++) {
            struct ua *u = i ? f->b.ua : f->a.ua;
            struct stream *stream = audio_strm(call_audio(ua_call(u)));
            re_fprintf(stderr, "marker-timeout profile=%s mode=%s peer=%u frames=%u markers=%u packets=%u errors=%u secure=%u bufferStarted=%u\n",
                encryption, rtp_receive_mode_str(mode), i, meter.frames[i], meter.good[i],
                stream_metric_get_rx_n_packets(stream), stream_metric_get_rx_n_err(stream),
                stream_is_secure(stream), audio_rxaubuf_started(call_audio(ua_call(u))));
        }
    }
    TEST_ERR(err); TEST_ERR(f->err);
    ASSERT_EQ(1, f->a.n_established); ASSERT_EQ(1, f->b.n_established);
    ASSERT_TRUE(f->a.n_mediaenc >= 1 && f->b.n_mediaenc >= 1);
    ASSERT_TRUE(f->a.n_rtpestab >= 1 && f->b.n_rtpestab >= 1);
    ASSERT_TRUE(meter.good[0] >= 20 && meter.good[1] >= 20);
    ASSERT_STREQ(encryption, account_mediaenc(ua_account(f->a.ua)));
    ASSERT_STREQ(encryption, account_mediaenc(ua_account(f->b.ua)));
    ASSERT_EQ(dtls, account_rtcp_mux(ua_account(f->a.ua)));
    ASSERT_EQ(dtls, account_rtcp_mux(ua_account(f->b.ua)));
    if (dtls) {
        ASSERT_TRUE(sdp_media_rattr(stream_sdpmedia(audio_strm(call_audio(ua_call(f->a.ua)))), "rtcp-mux") != NULL);
        ASSERT_TRUE(sdp_media_rattr(stream_sdpmedia(audio_strm(call_audio(ua_call(f->b.ua)))), "rtcp-mux") != NULL);
    }
    ASSERT_EQ(OC_ACTIVE, meter.state[0].phase); ASSERT_EQ(OC_ACTIVE, meter.state[1].phase);
    ASSERT_EQ(DTMFMODE_RTP_EVENT, account_dtmfmode(ua_account(f->a.ua)));
    ASSERT_EQ(EBUSY, oc_call_control_dial(meter.control[0], f->buri, &second_token));
    ASSERT_EQ(EBUSY, oc_call_control_detach(meter.control[0]));
    ASSERT_EQ(ESTALE, oc_call_control_hangup(meter.control[0], meter.state[1].token));
    ASSERT_EQ(EALREADY, oc_call_control_answer(meter.control[0], token));
    ASSERT_EQ(EINVAL, oc_call_control_digit(meter.control[0], token, 'x'));
    meter.stage = 6;
    re_snprintf(account, sizeof(account), "C <sip:c@127.0.0.1>;regint=0;mediaenc=%s%s;audio_source=ausine,880;audio_player=mock-auplay,a", encryption, mux);
    err = ua_alloc(&f->c.ua, account); TEST_ERR(err);
    f->c.peer = &f->a;
    err = ua_connect(f->c.ua, NULL, NULL, f->buri, VIDMODE_OFF); TEST_ERR(err);
    tmr_start(&meter.secondary_timer, 10, poll_secondary, &meter);
    err = re_main_timeout(4000); TEST_ERR(err); TEST_ERR(f->err);
    ASSERT_EQ(486, f->c.close_scode);
    ASSERT_EQ(OC_ACTIVE, meter.state[0].phase); ASSERT_EQ(OC_ACTIVE, meter.state[1].phase);
    meter.stage = 1; meter.mute_started = tmr_jiffies();
    packets_before = stream_metric_get_rx_n_packets(audio_strm(call_audio(ua_call(f->b.ua))));
    err = oc_call_control_mute(meter.control[0], token, true); TEST_ERR(err);
    err = re_main_timeout(4000); TEST_ERR(err); TEST_ERR(f->err);
    packets_after = stream_metric_get_rx_n_packets(audio_strm(call_audio(ua_call(f->b.ua))));
    ASSERT_TRUE(meter.silent_frames >= 10 && meter.mute_reverse_frames >= 20);
    ASSERT_TRUE(packets_after >= packets_before + 10);
    ASSERT_TRUE(meter.state[0].muted);
    meter.stage = 2;
    err = oc_call_control_mute(meter.control[0], token, false); TEST_ERR(err);
    err = re_main_timeout(4000); TEST_ERR(err); TEST_ERR(f->err);
    ASSERT_TRUE(meter.resumed_frames >= 20 && !meter.state[0].muted);
    meter.stage = 5; f->dtmf_digits = "5";
    err = oc_call_control_digit(meter.control[0], token, '5'); TEST_ERR(err);
    ASSERT_EQ(EBUSY, oc_call_control_digit(meter.control[0], token, '6'));
    err = re_main_timeout(4000); TEST_ERR(err); TEST_ERR(f->err);
    ASSERT_EQ(1, f->b.n_dtmf_recv);
    {
        struct oc_call_snapshot state;
        err = oc_call_control_snapshot(meter.control[0], &state); TEST_ERR(err);
        ASSERT_TRUE(state.active_milliseconds >= 700 && state.media_secure);
        first_duration = state.active_milliseconds;
    }
    meter.stage = 4;
    err = oc_call_control_hangup(meter.control[0], token); TEST_ERR(err);
    if (meter.state[0].phase != OC_ENDED || meter.state[1].phase != OC_ENDED) {
        err = re_main_timeout(4000); TEST_ERR(err); TEST_ERR(f->err);
    }
    ASSERT_EQ(OC_ENDED, meter.state[0].phase); ASSERT_EQ(OC_ENDED, meter.state[1].phase);
    ASSERT_TRUE(meter.state[0].active_milliseconds >= first_duration);
    ASSERT_TRUE(!meter.state[0].media_secure);
    meter.stage = 3;
    err = oc_call_control_dial(meter.control[0], f->buri, &second_token); TEST_ERR(err);
    err = re_main_timeout(4000); TEST_ERR(err); TEST_ERR(f->err);
    ASSERT_TRUE(second_token > token);
    ASSERT_EQ(ESTALE, oc_call_control_hangup(meter.control[0], token));
    ASSERT_EQ(OC_ACTIVE, meter.state[0].phase);
    ASSERT_TRUE(meter.state[0].active_milliseconds < first_duration);
    meter.stage = 4;
    err = oc_call_control_hangup(meter.control[0], second_token); TEST_ERR(err);
    if (meter.state[0].phase != OC_ENDED || meter.state[1].phase != OC_ENDED) {
        err = re_main_timeout(4000); TEST_ERR(err); TEST_ERR(f->err);
    }
    ASSERT_EQ(OC_ENDED, meter.state[0].phase); ASSERT_EQ(OC_ENDED, meter.state[1].phase);
    pthread_mutex_lock(&meter.observation_lock);
    unsigned worker_observations_snapshot = meter.worker_observations;
    pthread_mutex_unlock(&meter.observation_lock);
    re_printf("{\"receiveMode\":\"%s\",\"mediaEncryption\":\"%s\",\"rtcpMux\":%s,\"workerObservationFrames\":%u,\"srtpBothDirections\":true,\"controlDialAnswerHangup\":true,\"staleTokenRejected\":true,\"secondaryLegRejected\":true,\"wrongThreadRejected\":true,\"rtpDigitReceived\":true,\"mutedSilentFrames\":%u,\"muteReverseMarkerFrames\":%u,\"mutedRtpPackets\":%u,\"unmutedMarkerFrames\":%u,\"aMarkerFrames\":%u,\"bMarkerFrames\":%u,\"aDecodedSamples\":%llu,\"bDecodedSamples\":%llu,\"aMinimumMarkerRatio\":%.3f,\"bMinimumMarkerRatio\":%.3f,\"audioSaved\":false,\"hardwareAudio\":false}\n",
        rtp_receive_mode_str(mode), encryption, dtls ? "true" : "false", worker_observations_snapshot, meter.silent_frames, meter.mute_reverse_frames,
        packets_after - packets_before, meter.resumed_frames,
        meter.good[0], meter.good[1],
        (unsigned long long)meter.samples[0], (unsigned long long)meter.samples[1],
        meter.minimum_ratio[0], meter.minimum_ratio[1]);
out:
    pthread_mutex_lock(&meter.observation_lock);
    meter.accepting_observations = false;
    pthread_mutex_unlock(&meter.observation_lock);
    tmr_cancel(&meter.observation_timer);
    tmr_cancel(&meter.secondary_timer);
    for (unsigned i = 0; i < 2; i++) {
        if (meter.control[i]) {
            struct oc_call_snapshot state;
            if (!oc_call_control_snapshot(meter.control[i], &state) &&
                state.token && state.phase != OC_ENDED)
                (void)oc_call_control_hangup(meter.control[i], state.token);
            int cleanup = oc_call_control_detach(meter.control[i]);
            if (!err) err = cleanup;
        }
    }
    if (f->magic == MAGIC) fixture_close(f);
    mem_deref(sink); module_unload("ausine"); module_unload(module);
    pthread_mutex_destroy(&meter.observation_lock);
    return err ? err : f->err;
}

int main(void)
{
    struct sa loopback;
    int err = libre_init();
    if (err) return err;
    log_enable_info(false); log_enable_debug(false); log_enable_color(false);
    re_thread_async_init(2);
    static const char config[] = "ausrc_format s16\n";
    err = conf_configure_buf((const uint8_t *)config, sizeof(config) - 1);
    if (!err) err = baresip_init(conf_config());
    if (!err) err = sa_set_str(&loopback, "127.0.0.1", 0);
    if (!err) err = net_add_address(baresip_network(), &loopback);
    if (!err) {
        str_ncpy(conf_config()->sip.local, "127.0.0.1:0", sizeof(conf_config()->sip.local));
        err = run_marker_case(RECEIVE_MODE_MAIN, false);
        if (!err) err = run_marker_case(RECEIVE_MODE_THREAD, false);
        if (!err) err = run_marker_case(RECEIVE_MODE_MAIN, true);
        if (!err) err = run_marker_case(RECEIVE_MODE_THREAD, true);
    }
    ua_stop_all(true); ua_close(); baresip_close(); conf_close();
    re_thread_async_close(); libre_close();
    return err;
}
