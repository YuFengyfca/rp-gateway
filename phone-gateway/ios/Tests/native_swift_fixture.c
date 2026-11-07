/* Loopback-only host for the real Swift client. No audio hardware/modules. */
#include "native_swift_fixture.h"
#include <pthread.h>
#include <math.h>
#include <stdint.h>
#include <time.h>
#include <string.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>
#include "core.h" /* pinned upstream fixture-only per-call header injection */
#include "test.h"
#include "call.h"

static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t gate = PTHREAD_COND_INITIALIZER;
static struct oc_fixture_stats stats;
static bool released;
static bool origin_enabled;
static unsigned origin_case;
static struct fixture fixture;
const char *test_datapath(void) { return OC_TEST_DATA_DIR; }

struct oc_fixture_stats oc_fixture_observe(void)
{
    struct oc_fixture_stats result;
    pthread_mutex_lock(&mutex); result = stats; pthread_mutex_unlock(&mutex);
    return result;
}
void oc_fixture_release_worker(void)
{
    pthread_mutex_lock(&mutex); released = true; pthread_cond_broadcast(&gate); pthread_mutex_unlock(&mutex);
}
void oc_fixture_client_closed(void)
{
    bool done;
    pthread_mutex_lock(&mutex); done = ++stats.closed_clients == 2; pthread_mutex_unlock(&mutex);
    if (done) re_cancel();
}

static double power_at(const int16_t *samples, size_t count, double frequency)
{
    double r = 0, i = 0;
    for (size_t n = 0; n < count; n++) {
        double phase = 6.283185307179586 * frequency * n / 8000;
        r += samples[n] * cos(phase); i += samples[n] * sin(phase);
    }
    return r*r + i*i;
}

static void samples(struct auframe *frame, const char *device, void *arg)
{
    const int index = !str_cmp(device, "a") ? 0 : !str_cmp(device, "b") ? 1 : -1;
    struct fixture *f = arg;
    struct call *call;
    double energy = 0;
    if (index < 0 || frame->fmt != AUFMT_S16LE || frame->srate != 8000 || frame->ch != 1) {
        fixture_abort(f, EPROTO); return;
    }
    call = ua_call(index == 0 ? f->a.ua : f->b.ua);
    if (!call || !audio_rxaubuf_started(call_audio(call))) return;
    if (!stream_is_secure(audio_strm(call_audio(call)))) { fixture_abort(f, EACCES); return; }
    const int16_t *data = frame->sampv;
    for (size_t n = 0; n < frame->sampc; n++) energy += (double)data[n]*data[n];
    if (!frame->sampc) return;
    const double rms = sqrt(energy/frame->sampc);
    bool marker = false;
    if (rms > 1000) {
        double expected = index == 0 ? 660 : 440, other = index == 0 ? 440 : 660;
        marker = power_at(data, frame->sampc, expected) / (1+power_at(data, frame->sampc, other)) > 8;
        if (!marker) { fixture_abort(f, EBADMSG); return; }
    }
    pthread_mutex_lock(&mutex);
    if (index == 0 && marker) stats.a_markers++;
    if (index == 1) {
        if (marker) stats.b_markers++;
        if (rms < 20) stats.b_quiet++;
        stats.b_packets = stream_metric_get_rx_n_packets(audio_strm(call_audio(call)));
    }
    stats.digits = f->b.n_dtmf_recv;
    pthread_mutex_unlock(&mutex);
}

struct headers { unsigned slot, slot_count, sticky_count; };
static int observe_headers(const struct pl *name, const struct pl *value, void *arg)
{
    struct headers *h = arg;
    if (!pl_strcasecmp(name, "X-GSM-SIM")) {
        h->slot_count++;
        h->slot = !pl_strcmp(value, "1") ? 1 : !pl_strcmp(value, "2") ? 2 : 99;
    }
    if (!pl_strcasecmp(name, "X-Test-Preserve") && !pl_strcmp(value, "preserved")) h->sticky_count++;
    return 0;
}

static void events(enum bevent_ev ev, struct bevent *event, void *arg)
{
    (void)arg;
    if (origin_enabled && ev == BEVENT_CALL_OUTGOING && bevent_get_ua(event) == fixture.a.ua) {
        /* Wire-only fixture, before send_invite. These are not authenticated
         * production source assertions; the PBX has separate source tests. */
        struct list headers = LIST_INIT;
        const char *device[] = {"original", "xiaomi", "constructor", "original", NULL, "original", "xiaomi", NULL, "original", "xiaomi"};
        const char *slot[] = {"1", "2", "3", "1", NULL, "2", NULL, "1", "2", "1"};
        const char *identity[] = {
            "69a5f621-53ba-44f0-9e73-395cbb51cd11", "02beb842-899b-40d4-ab4c-1682efa1ce22",
            "not-a-call", "69a5f621-53ba-44f0-9e73-395cbb51cd11", NULL,
            "02beb842-899b-40d4-ab4c-1682efa1ce22", "69A5F621-53BA-44F0-9E73-395CBB51CD11",
            "69a5f621-53ba-54f0-9e73-395cbb51cd11", "69a5f621-53ba-44f0-9e73-395cbb51cd11",
            "69a5f621-53ba-44f0-9e73-395cbb51cd11,02beb842-899b-40d4-ab4c-1682efa1ce22"
        };
        unsigned n = origin_case++;
        int error = n >= sizeof(device)/sizeof(*device) ? EPROTO : 0;
        if (!error && device[n]) error = custom_hdrs_add(&headers, "x-gSm-DeViCe", "%s", device[n]);
        if (!error && slot[n]) error = custom_hdrs_add(&headers, "X-GSM-SIM", "%s", slot[n]);
        if (!error && (n == 3 || n == 8)) error = custom_hdrs_add(&headers, "X-GSM-Device", "%s", "xiaomi");
        if (!error && (n == 3 || n == 9)) error = custom_hdrs_add(&headers, "x-gsm-sim", "%s", "2");
        if (!error && identity[n]) error = custom_hdrs_add(&headers, "x-ORIGINAL-call-id", "%s", identity[n]);
        if (!error && (n == 3 || n == 8)) error = custom_hdrs_add(&headers, "X-Original-Call-ID", "%s", identity[n]);
        if (!error) call_set_custom_hdrs(bevent_get_call(event), &headers);
        list_flush(&headers);
        if (error) fixture_abort(&fixture, error);
    }
    struct headers incoming = {0}, account = {0};
    bool received = ev == BEVENT_CALL_INCOMING && bevent_get_ua(event) == fixture.b.ua;
    if (received) {
        custom_hdrs_apply(call_get_custom_hdrs(bevent_get_call(event)), observe_headers, &incoming);
        custom_hdrs_apply(account_custom_hdrs(ua_account(fixture.a.ua)), observe_headers, &account);
    }
    pthread_mutex_lock(&mutex);
    if (ev == BEVENT_CALL_OUTGOING) stats.calls_created++;
    if (ev == BEVENT_CALL_DTMF_END && bevent_get_ua(event) == fixture.b.ua) stats.digit_ends++;
    if (received) {
        stats.incoming_calls++;
        stats.incoming_slot = incoming.slot;
        stats.incoming_slot_headers = incoming.slot_count;
        stats.sticky_headers = incoming.sticky_count;
        stats.account_slot_headers = account.slot_count;
        const char *uri = call_localuri(bevent_get_call(event));
        stats.incoming_device = !str_cmp(uri, "sip:990110010@works.caufo.me") ? 1 :
            !str_cmp(uri, "sip:990210010@works.caufo.me") ? 2 : 0;
    }
    pthread_mutex_unlock(&mutex);
}

int oc_fixture_run(bool paused, bool routed, bool metadata, oc_fixture_ready_h ready, void *arg)
{
    struct auplay *sink = NULL;
    struct sa loopback;
    int err = 0;
    pthread_mutex_lock(&mutex);
    stats = (struct oc_fixture_stats){0}; released = !paused;
    origin_enabled = metadata; origin_case = 0;
    pthread_mutex_unlock(&mutex);
    memset(&fixture, 0, sizeof(fixture));
    err = libre_init();
    if (err) return err;
    log_enable_info(false); log_enable_debug(false); log_enable_color(false);
    re_thread_async_init(2);
    static const char config[] = "ausrc_format s16\n";
    err = conf_configure_buf((const uint8_t *)config, sizeof(config)-1); TEST_ERR(err);
    err = baresip_init(conf_config()); TEST_ERR(err);
    err = sa_set_str(&loopback, "127.0.0.1", 0); TEST_ERR(err);
    err = net_add_address(baresip_network(), &loopback); TEST_ERR(err);
    str_ncpy(conf_config()->sip.local, "127.0.0.1:0", sizeof(conf_config()->sip.local));
    err = module_load(".", "srtp"); TEST_ERR(err);
    err = module_load(".", "ausine"); TEST_ERR(err);
    err = fixture_init_priv(&fixture, ";ptime=20;mediaenc=srtp-mand;dtmfmode=rtpevent;audio_source=ausine,440;audio_player=mock-auplay,a"); TEST_ERR(err);
    fixture.b.ua = mem_deref(fixture.b.ua);
    err = ua_alloc(&fixture.b.ua, "B <sip:b@127.0.0.1>;regint=0;ptime=20;mediaenc=srtp-mand;dtmfmode=rtpevent;audio_source=ausine,660;audio_player=mock-auplay,b"); TEST_ERR(err);
    if (routed) {
        /* Exact production destination from Swift, sent ONLY to this process's
         * explicit loopback next hop. The fallback UA accepts both prefixes. */
        char proxy[256];
        re_snprintf(proxy, sizeof(proxy), "sip:127.0.0.1:%u;lr", sa_port(&fixture.laddr_udp));
        err = account_set_outbound(ua_account(fixture.a.ua), proxy, 0); TEST_ERR(err);
        ua_set_catchall(fixture.b.ua, true);
    }
    err = ua_add_xhdr_filter(fixture.b.ua, "X-GSM-SIM"); TEST_ERR(err);
    err = ua_add_xhdr_filter(fixture.b.ua, "X-GSM-Device"); TEST_ERR(err);
    err = ua_add_xhdr_filter(fixture.b.ua, "X-Original-Call-ID"); TEST_ERR(err);
    err = ua_add_xhdr_filter(fixture.b.ua, "X-Test-Preserve"); TEST_ERR(err);
    {
        const struct pl name = PL("X-Test-Preserve"), value = PL("preserved");
        err = ua_add_custom_hdr(fixture.a.ua, &name, &value); TEST_ERR(err);
    }
    fixture.behaviour = BEHAVIOUR_NOTHING; fixture.estab_action = ACTION_NOTHING;
    fixture.exp_closed = fixture.exp_estab = UINT32_MAX;
    fixture.dtmf_digits = "56"; /* One tested digit must not stop the host loop. */
    err = mock_auplay_register(&sink, baresip_auplayl(), samples, &fixture); TEST_ERR(err);
    err = bevent_register(events, NULL); TEST_ERR(err);
    ready(fixture.a.ua, fixture.b.ua, fixture.buri, arg);
    pthread_mutex_lock(&mutex);
    while (!released) {
        struct timespec deadline;
        clock_gettime(CLOCK_REALTIME, &deadline); deadline.tv_sec += 15;
        if (pthread_cond_timedwait(&gate, &mutex, &deadline)) break;
    }
    bool gate_open = released;
    pthread_mutex_unlock(&mutex);
    if (!gate_open) return ETIMEDOUT;
    err = re_main_timeout(15000);
    /* Do not destroy a library still held by an unconfirmed queue. */
    if (oc_fixture_observe().closed_clients != 2) return err ? err : EBUSY;
out:
    bevent_unregister(events);
    if (fixture.magic == MAGIC) fixture_close(&fixture);
    mem_deref(sink); module_unload("ausine"); module_unload("srtp");
    baresip_close(); conf_close(); re_thread_async_close(); libre_close();
    return err ? err : fixture.err;
}
