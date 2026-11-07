#include "../NativeAppleTrust.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

#ifdef OC_NATIVE_TRUST_TEST
int main(int argc, char **argv)
{
    if (argc != 5) return EINVAL;
    const double now = strtod(argv[4], NULL);
    const int valid = oc_native_trust_test_pem(argv[1], argv[2], "native.test", now);
    const int wrong_name = oc_native_trust_test_pem(argv[1], argv[2], "wrong.native.test", now);
    const int expired = oc_native_trust_test_pem(argv[1], argv[2], "native.test", now + 60*86400);
    const int untrusted = oc_native_trust_test_pem(argv[1], argv[3], "native.test", now);
    if (!valid || wrong_name || expired || untrusted) return EACCES;
    printf("{\"case\":\"apple-trust-offline\",\"valid\":true,\"wrongNameRejected\":true,\"expiredRejected\":true,\"untrustedAnchorRejected\":true,\"systemTrustStoreModified\":false}\n");
    return 0;
}
#else
struct response { int error; unsigned code; bool complete; };
static void timeout_response(void *arg)
{
    struct response *response = arg;
    response->error = ETIMEDOUT; re_cancel();
}
static void options_response(int error, const struct sip_msg *msg, void *arg)
{
    struct response *response = arg;
    if (!error && msg && msg->scode < 200) return;
    response->error = error; response->code = msg ? msg->scode : 0;
    response->complete = true; re_cancel();
}

int main(int argc, char **argv)
{
    struct sip_request *request = NULL;
    struct response response = {0};
    struct oc_native_trust_counts counts = {0};
    struct tls *tls = NULL;
    struct sa loopback;
    struct tmr timeout;
    bool wrong_name = argc == 2 && !strcmp(argv[1], "--wrong-name");
    bool gateway_route = argc == 2 && !strcmp(argv[1], "--gateway-route");
    int err = 0, result = 1, stage = 0;
    tmr_init(&timeout);
    if (argc != 1 && !wrong_name && !gateway_route) return EINVAL;
    if ((err = libre_init())) return err;
    static const char config[] = "sip_verify_server yes\n";
    err = conf_configure_buf((const uint8_t *)config, sizeof(config)-1);
    if (err) goto out;
    log_enable_info(false); log_enable_debug(false); log_enable_color(false);
    conf_config()->sip.verify_server = true;
    conf_config()->sip.transports = 1U << SIP_TRANSP_WSS;
    str_ncpy(conf_config()->sip.local, "127.0.0.1:0", sizeof(conf_config()->sip.local));
    err = baresip_init(conf_config()); if (err) goto out;
    err = sa_set_str(&loopback, "127.0.0.1", 0); if (err) goto out;
    err = net_add_address(baresip_network(), &loopback); if (err) goto out;
    err = ua_init("OriginalCardNativeTransportCheck", false, false, false); if (err) goto out;
    stage = 1;
    if (sip_set_websock_path(uag_sip(), "https://invalid") != EINVAL ||
        sip_set_websock_path(uag_sip(), "/call/ws\r\nInjected: value") != EINVAL) goto out;
    stage = 2;
    if (sip_set_websock_gateway(uag_sip(), "127.0.0.1", 443) != EINVAL ||
        sip_set_websock_gateway(uag_sip(), "works.caufo.me\r\nInjected: yes", 443) != EINVAL ||
        sip_set_websock_gateway(uag_sip(), "works..caufo.me", 443) != EINVAL ||
        sip_set_websock_gateway(uag_sip(), "caufo.me", 0) != EINVAL) goto out;
    err = sip_set_websock_path(uag_sip(), "/rp/call/ws"); if (err) goto out;
    if (gateway_route) {
        err = sip_set_websock_gateway(uag_sip(), "caufo.me", 443);
        if (err) goto out;
    }
    stage = 3;
    tls = sip_transp_tls(uag_sip(), SIP_TRANSP_WSS);
    if (!tls || sip_transp_tls(uag_sip(), SIP_TRANSP_WS)) goto out;
    stage = 4;
    err = oc_native_tls_use_apple_trust(tls, wrong_name ? "wrong.native.test" : "caufo.me");
    if (err) goto out;
    stage = 5;
    if (oc_native_tls_use_apple_trust(tls, "caufo.me") != EALREADY) goto out;
    stage = 6;
    /* Deliberately no auth object: a challenge cannot trigger credential guessing. */
    err = sip_requestf(&request, uag_sip(), true, "OPTIONS",
        "sip:remote@caufo.me:443;transport=wss", NULL, NULL, NULL, options_response, &response,
        "To: <sip:remote@works.caufo.me>\r\n"
        "From: <sip:native-check@invalid>;tag=%08x\r\n"
        "Call-ID: %08x@native-check.invalid\r\n"
        "CSeq: 1 OPTIONS\r\nContent-Length: 0\r\n\r\n", rand_u32(), rand_u32());
    if (err) goto out;
    stage = 7;
    tmr_start(&timeout, 20000, timeout_response, &response);
    err = re_main(NULL);
    tmr_cancel(&timeout);
    if (err || !response.complete) goto out;
    err = oc_native_tls_trust_counts(tls, &counts); if (err) goto out;
    if (wrong_name) {
        if (!response.error || !counts.rejected || counts.accepted || response.code) goto out;
    } else {
        if (response.error || response.code != 401 || !counts.accepted || counts.rejected) goto out;
        if (sip_set_websock_path(uag_sip(), "/another") != EBUSY) goto out;
        if (sip_set_websock_gateway(uag_sip(), "caufo.me", 443) != EBUSY) goto out;
    }
    if (gateway_route) {
        request = mem_deref(request);
        response = (struct response){0};
        /* A reverse proxy's private Contact URI must use the existing named
           WSS flow, not open localhost or change the TLS hostname to an IP. */
        err = sip_requestf(&request, uag_sip(), true, "OPTIONS",
            "sip:remote@127.0.0.1:18888;transport=wss", NULL, NULL, NULL, options_response, &response,
            "To: <sip:remote@works.caufo.me>\r\n"
            "From: <sip:native-check@invalid>;tag=%08x\r\n"
            "Call-ID: %08x@native-check.invalid\r\n"
            "CSeq: 2 OPTIONS\r\nContent-Length: 0\r\n\r\n", rand_u32(), rand_u32());
        if (err) goto out;
        tmr_start(&timeout, 20000, timeout_response, &response);
        err = re_main(NULL); tmr_cancel(&timeout);
        if (err || !response.complete || response.error || response.code != 401) goto out;
        err = oc_native_tls_trust_counts(tls, &counts); if (err) goto out;
        if (counts.accepted != 1 || counts.rejected) goto out;
    }
    printf("{\"case\":\"%s\",\"optionsCode\":%u,\"appleTrustAccepted\":%u,\"appleTrustRejected\":%u,\"registered\":false,\"credentialAttempts\":0,\"phoneCalls\":0,\"microphone\":false,\"audioSaved\":false}\n",
        wrong_name ? "native-wss-wrong-name" : gateway_route ? "native-wss-fixed-gateway" : "native-wss-options", response.code, counts.accepted, counts.rejected);
    result = 0;
out:
    tmr_cancel(&timeout);
    if (result && tls) (void)oc_native_tls_trust_counts(tls, &counts);
    mem_deref(request);
    ua_stop_all(true); ua_close(); baresip_close(); conf_close(); libre_close();
    if (result) fprintf(stderr, "Native transport probe failed: stage=%d error=%d complete=%d responseError=%d code=%u accepted=%u rejected=%u\n",
        stage, err, response.complete, response.error, response.code, counts.accepted, counts.rejected);
    return result;
}
#endif
