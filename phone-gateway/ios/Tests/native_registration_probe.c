/* Fixed-identity registration check. Secret arrives over stdin, never argv.
 * No audio modules, INVITE, MESSAGE, phone call or hardware input. */
#include "../NativeAppleTrust.h"
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

struct state {
    bool registered, failed, stopping, exited;
    struct tmr deadline, stop_timer;
    struct re_fhs *input;
};
static void erase(char *data, size_t size)
{
    volatile unsigned char *p = (volatile unsigned char *)data;
    while (size--) *p++ = 0;
}
static void forced_end(void *arg)
{
    struct state *state = arg;
    state->failed = true; re_cancel();
}
static void stop(void *arg)
{
    struct state *state = arg;
    if (state->stopping) return;
    state->stopping = true;
    state->input = fd_close(state->input);
    tmr_start(&state->deadline, 10000, forced_end, state);
    ua_stop_all(false);
}
static void deadline(void *arg)
{
    struct state *state = arg;
    state->failed = true; stop(state);
}
static void exited(void *arg)
{
    struct state *state = arg;
    state->exited = true; re_cancel();
}
static void input(int flags, void *arg)
{
    char byte;
    if (!(flags & FD_READ)) return;
    if (read(STDIN_FILENO, &byte, 1) <= 0) stop(arg);
    else { ((struct state *)arg)->failed = true; stop(arg); }
}
static void event(enum bevent_ev ev, struct bevent *event_data, void *arg)
{
    struct state *state = arg;
    if (ev == BEVENT_REGISTER_OK && !state->registered) {
        state->registered = ua_isregistered(bevent_get_ua(event_data));
        if (!state->registered) { state->failed = true; tmr_start(&state->stop_timer, 0, stop, state); return; }
        printf("{\"phase\":\"registered\",\"identity\":\"remote-native\"}\n"); fflush(stdout);
    } else if (ev == BEVENT_REGISTER_FAIL || ev == BEVENT_CALL_INCOMING || ev == BEVENT_CALL_OUTGOING) {
        state->failed = true; tmr_start(&state->stop_timer, 0, stop, state);
    }
}

int main(void)
{
    char secret[129] = {0}, account[768] = {0}, byte = 0;
    size_t size = 0;
    int err = 0, result = 1;
    struct state state = {0};
    struct ua *ua = NULL;
    struct sa loopback;
    struct tls *tls = NULL;
    struct oc_native_trust_counts trust = {0};
    while (read(STDIN_FILENO, &byte, 1) == 1 && byte != '\n') {
        if (size >= 128 || !((byte >= 'a' && byte <= 'z') || (byte >= 'A' && byte <= 'Z') ||
            (byte >= '0' && byte <= '9') || byte == '_' || byte == '-')) return EINVAL;
        secret[size++] = byte;
    }
    if (size < 32 || byte != '\n') return EINVAL;
    tmr_init(&state.deadline); tmr_init(&state.stop_timer);
    err = libre_init(); if (err) goto secret_out;
    static const char configuration[] = "sip_verify_server yes\n";
    err = conf_configure_buf((const uint8_t *)configuration, sizeof(configuration)-1); if (err) goto out;
    log_enable_info(false); log_enable_debug(false); log_enable_color(false);
    conf_config()->sip.verify_server = true;
    conf_config()->sip.transports = 1U << SIP_TRANSP_WSS;
    str_ncpy(conf_config()->sip.local, "127.0.0.1:0", sizeof(conf_config()->sip.local));
    err = baresip_init(conf_config()); if (err) goto out;
    err = sa_set_str(&loopback, "127.0.0.1", 0); if (err) goto out;
    err = net_add_address(baresip_network(), &loopback); if (err) goto out;
    err = ua_init("OriginalCardNativeRegistration", false, false, false); if (err) goto out;
    err = sip_set_websock_path(uag_sip(), "/rp/call/ws"); if (err) goto out;
    err = sip_set_websock_gateway(uag_sip(), "caufo.me", 443); if (err) goto out;
    tls = sip_transp_tls(uag_sip(), SIP_TRANSP_WSS);
    err = oc_native_tls_use_apple_trust(tls, "caufo.me"); if (err) goto out;
    uag_set_exit_handler(exited, &state);
    err = bevent_register(event, &state); if (err) goto out;
    int count = snprintf(account, sizeof(account), "<sip:remote-native@works.caufo.me:443;transport=wss>;outbound=\"sip:caufo.me:443;transport=wss;lr\";auth_user=remote-native;auth_pass=%s;regint=60;pubint=0;mwi=no;answermode=manual", secret);
    if (count < 0 || (size_t)count >= sizeof(account)) { err = EOVERFLOW; goto out; }
    err = ua_alloc(&ua, account);
    erase(secret, sizeof(secret)); erase(account, sizeof(account));
    if (err) goto out;
    err = fd_listen(&state.input, STDIN_FILENO, FD_READ, input, &state); if (err) goto out;
    tmr_start(&state.deadline, 45000, deadline, &state);
    err = ua_register(ua); if (err) goto out;
    err = re_main(NULL);
    if (tls) (void)oc_native_tls_trust_counts(tls, &trust);
    result = err || state.failed || !state.registered || !state.exited || !trust.accepted || trust.rejected;
    printf("{\"phase\":\"finished\",\"registered\":%s,\"gracefulStackExit\":%s,\"appleTrustAccepted\":%u,\"appleTrustRejected\":%u,\"phoneCalls\":0,\"audioHardware\":false}\n",
        state.registered ? "true" : "false", state.exited ? "true" : "false", trust.accepted, trust.rejected);
out:
    tmr_cancel(&state.deadline); tmr_cancel(&state.stop_timer); state.input = fd_close(state.input);
    bevent_unregister(event);
    if (!state.stopping) ua_stop_all(true);
    ua_close(); baresip_close(); conf_close(); libre_close();
secret_out:
    erase(secret, sizeof(secret)); erase(account, sizeof(account));
    if (err || result) fprintf(stderr, "Native registration failed: code=%d registered=%d stopping=%d exited=%d\n", err, state.registered, state.stopping, state.exited);
    return err ? 1 : result;
}
