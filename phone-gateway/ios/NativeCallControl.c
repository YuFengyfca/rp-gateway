#include "NativeCallControl.h"
#include <errno.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

struct oc_call_control {
    struct oc_call_control *next;
    struct ua *ua;
    struct call *call;
    struct tmr digit_timer;
    struct oc_call_snapshot state;
    oc_call_event_h handler;
    void *arg;
    bool digit_down;
    bool active_seen;
    uint64_t active_since;
};
/* Baresip itself is process-global. Its single event-loop thread owns this
 * registry, including creation/destruction; no locks in realtime callbacks. */
static struct oc_call_control *controls;
static pthread_t owner;
static unsigned callback_depth;
static uint64_t next_token;

static int check_thread(const struct oc_call_control *c)
{
    return c && pthread_equal(owner, pthread_self()) ? 0 : EPERM;
}

static void read_snapshot(struct oc_call_control *c, struct oc_call_snapshot *out)
{
    *out = c->state;
    if (c->call && c->active_seen)
        out->active_milliseconds = tmr_jiffies() - c->active_since;
    out->media_secure = c->call && stream_is_secure(audio_strm(call_audio(c->call)));
}

static void publish(struct oc_call_control *c)
{
    struct oc_call_snapshot snapshot;
    if (!c->handler) return;
    read_snapshot(c, &snapshot);
    callback_depth++;
    c->handler(&snapshot, c->arg);
    callback_depth--;
}

static void release_digit(void *arg)
{
    struct oc_call_control *c = arg;
    if (c->digit_down && c->call) (void)call_send_digit(c->call, KEYCODE_REL);
    c->digit_down = false;
}

struct incoming_origin {
    unsigned devices, slots, slot, identities;
    enum oc_incoming_device device;
    char identity[37];
};
static bool valid_call_identity(const struct pl *value)
{
    if (value->l != 36) return false;
    for (size_t i = 0; i < 36; i++) {
        const char c = value->p[i];
        if (i == 8 || i == 13 || i == 18 || i == 23) { if (c != '-') return false; }
        else if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
    }
    return value->p[14] == '4' && strchr("89ab", value->p[19]) != NULL;
}
static int read_origin(const struct pl *name, const struct pl *value, void *arg)
{
    struct incoming_origin *origin = arg;
    if (!pl_strcasecmp(name, "X-GSM-Device")) {
        origin->devices++;
        origin->device = !pl_strcmp(value, "original") ? OC_DEVICE_ORIGINAL :
            !pl_strcmp(value, "xiaomi") ? OC_DEVICE_XIAOMI : OC_DEVICE_UNKNOWN;
    }
    else if (!pl_strcasecmp(name, "X-GSM-SIM")) {
        origin->slots++;
        origin->slot = !pl_strcmp(value, "1") ? 1 : !pl_strcmp(value, "2") ? 2 : 0;
    }
    else if (!pl_strcasecmp(name, "X-Original-Call-ID")) {
        origin->identities++;
        if (valid_call_identity(value)) {
            memcpy(origin->identity, value->p, 36); origin->identity[36] = '\0';
        }
    }
    return 0;
}

static void handle_event(enum bevent_ev ev, struct bevent *event, void *unused)
{
    struct oc_call_control *c;
    struct call *call = bevent_get_call(event);
    struct ua *ua = bevent_get_ua(event);
    (void)unused;
    if (!call || !pthread_equal(owner, pthread_self())) return;
    for (c = controls; c && c->ua != ua; c = c->next) {}
    if (!c) return;
    if (ev == BEVENT_CALL_INCOMING || ev == BEVENT_CALL_OUTGOING) {
        if (c->call && c->call != call) {
            /* A second leg must not replace or clean up the primary call. */
            ua_hangup(ua, call, 486, "Busy Here");
            return;
        }
        if (!c->call) {
            if (next_token == UINT64_MAX) {
                ua_hangup(ua, call, 500, "Session unavailable"); return;
            }
            c->call = mem_ref(call);
            c->active_seen = false; c->active_since = 0;
            memset(&c->state, 0, sizeof(c->state));
            c->state.token = ++next_token;
            c->state.phase = ev == BEVENT_CALL_INCOMING ? OC_INCOMING : OC_OUTGOING;
            if (ev == BEVENT_CALL_INCOMING) {
                struct incoming_origin origin = {0};
                (void)custom_hdrs_apply(call_get_custom_hdrs(call), read_origin, &origin);
                if (origin.devices == 1) c->state.incoming_device = origin.device;
                if (origin.slots == 1) c->state.incoming_sim_slot = origin.slot;
                if (origin.identities == 1)
                    memcpy(c->state.incoming_call_id, origin.identity, sizeof(origin.identity));
            }
            str_ncpy(c->state.peer, call_peeruri(call), sizeof(c->state.peer));
            publish(c);
        }
        return;
    }
    if (call != c->call) return;
    if (c->state.phase == OC_ENDING && ev != BEVENT_CALL_CLOSED) return;
    switch (ev) {
    case BEVENT_CALL_RINGING:
        if (c->state.phase != OC_OUTGOING) return;
        c->state.phase = OC_RINGING; break;
    case BEVENT_CALL_ESTABLISHED:
        if (!c->active_seen) { c->active_seen = true; c->active_since = tmr_jiffies(); }
        c->state.phase = OC_ACTIVE; break;
    case BEVENT_CALL_MENC: break;
    case BEVENT_CALL_CLOSED: {
        struct call *ended = c->call;
        read_snapshot(c, &c->state);
        tmr_cancel(&c->digit_timer); c->digit_down = false;
        c->call = NULL; c->state.phase = OC_ENDED; c->state.muted = false;
        publish(c); mem_deref(ended); return;
    }
    default: return;
    }
    publish(c);
}

int oc_call_control_attach(struct oc_call_control **out, struct ua *ua,
                           oc_call_event_h handler, void *arg)
{
    struct oc_call_control *c;
    int err;
    if (!out || !ua) return EINVAL;
    *out = NULL;
    if (controls && !pthread_equal(owner, pthread_self())) return EPERM;
    if (callback_depth || list_count(ua_calls(ua))) return EBUSY;
    for (c = controls; c; c = c->next) if (c->ua == ua) return EALREADY;
    c = calloc(1, sizeof(*c));
    if (!c) return ENOMEM;
    if (!controls) {
        owner = pthread_self();
        err = bevent_register(handle_event, NULL);
        if (err) { free(c); return err; }
    }
    c->ua = mem_ref(ua); c->handler = handler; c->arg = arg;
    tmr_init(&c->digit_timer);
    c->next = controls; controls = c; *out = c;
    return 0;
}

int oc_call_control_detach(struct oc_call_control *c)
{
    struct oc_call_control **link;
    int err = check_thread(c);
    if (err) return err;
    if (callback_depth || c->call || list_count(ua_calls(c->ua))) return EBUSY;
    for (link = &controls; *link && *link != c; link = &(*link)->next) {}
    if (!*link) return EINVAL;
    *link = c->next;
    tmr_cancel(&c->digit_timer); mem_deref(c->ua); free(c);
    if (!controls) bevent_unregister(handle_event);
    return 0;
}

int oc_call_control_snapshot(struct oc_call_control *c, struct oc_call_snapshot *out)
{
    int err = check_thread(c);
    if (err) return err;
    if (!out) return EINVAL;
    read_snapshot(c, out);
    return 0;
}

int oc_call_control_dial(struct oc_call_control *c, const char *uri, uint64_t *token)
{
    return oc_call_control_dial_sim(c, uri, 0, token);
}

static int reject_slot_header(const struct pl *name, const struct pl *value, void *arg)
{
    (void)value; (void)arg;
    return pl_strcasecmp(name, "X-GSM-SIM") ? 0 : EALREADY;
}

int oc_call_control_dial_sim(struct oc_call_control *c, const char *uri,
                             unsigned sim_slot, uint64_t *token)
{
    struct pl name = PL("X-GSM-SIM");
    struct pl value;
    int err = check_thread(c);
    if (err) return err;
    if (!token || !uri || sim_slot > 2 || strlen(uri) > 512 ||
        (strncmp(uri, "sip:", 4) && strncmp(uri, "sips:", 5))) return EINVAL;
    for (const unsigned char *p = (const unsigned char *)uri; *p; p++)
        if (*p <= 32 || *p == 127 || *p == '"' || *p == '<' || *p == '>') return EINVAL;
    *token = 0;
    if (c->call || list_count(ua_calls(c->ua))) return EBUSY;
    /* ua_call_alloc synchronously copies the account headers into this call.
     * Remove only our temporary header before yielding the owning event loop,
     * including on connect failure. Do not replace the whole account list. */
    err = custom_hdrs_apply(account_custom_hdrs(ua_account(c->ua)), reject_slot_header, NULL);
    if (err) return err;
    if (sim_slot) {
        pl_set_str(&value, sim_slot == 1 ? "1" : "2");
        err = ua_add_custom_hdr(c->ua, &name, &value);
        if (err) return err;
    }
    err = ua_connect(c->ua, NULL, NULL, uri, VIDMODE_OFF);
    if (sim_slot) (void)ua_rm_custom_hdr(c->ua, &name);
    if (!err) *token = c->state.token;
    return err;
}

static int check_call(struct oc_call_control *c, uint64_t token)
{
    int err = check_thread(c);
    if (err) return err;
    if (!c->call) return ENOTCONN;
    return token && token == c->state.token ? 0 : ESTALE;
}

int oc_call_control_answer(struct oc_call_control *c, uint64_t token)
{
    int err = check_call(c, token);
    if (err) return err;
    if (c->state.phase != OC_INCOMING) return EALREADY;
    c->state.phase = OC_ANSWERING;
    err = ua_answer(c->ua, c->call, VIDMODE_OFF);
    if (err && c->state.token == token && c->state.phase == OC_ANSWERING)
        c->state.phase = OC_INCOMING;
    if (c->call && c->state.token == token) publish(c);
    return err;
}

int oc_call_control_hangup(struct oc_call_control *c, uint64_t token)
{
    int err = check_call(c, token);
    if (err) return err;
    if (c->state.phase == OC_ENDING) return EALREADY;
    tmr_cancel(&c->digit_timer); release_digit(c);
    c->state.phase = OC_ENDING;
    ua_hangup(c->ua, c->call, 0, NULL);
    if (c->call && c->state.token == token) publish(c);
    return 0;
}

int oc_call_control_mute(struct oc_call_control *c, uint64_t token, bool muted)
{
    int err = check_call(c, token);
    if (err) return err;
    if (c->state.phase != OC_ACTIVE) return ENOTCONN;
    audio_mute(call_audio(c->call), muted);
    c->state.muted = audio_ismuted(call_audio(c->call));
    if (c->state.muted != muted) return EIO;
    publish(c);
    return 0;
}

int oc_call_control_digit(struct oc_call_control *c, uint64_t token, char digit)
{
    int err = check_call(c, token);
    if (err) return err;
    if (c->state.phase != OC_ACTIVE) return ENOTCONN;
    if (!digit || !strchr("0123456789*#ABCD", digit)) return EINVAL;
    if (c->digit_down) return EBUSY;
    err = call_send_digit(c->call, digit);
    if (err) return err;
    c->digit_down = true;
    tmr_start(&c->digit_timer, 120, release_digit, c);
    return 0;
}
