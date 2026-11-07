#include "NativeGatewayRuntime.h"
#include "NativeAppleTrust.h"
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

static pthread_mutex_t library_owner = PTHREAD_MUTEX_INITIALIZER;
struct oc_gateway_runtime {
    pthread_mutex_t life;
    pthread_t owner;
    atomic_bool stop_requested;
    bool started, returned, registered, stopping, ua_stopped, exited;
    int result;
    char secret[129], source[65], source_device[65], player[65], player_device[65];
    struct oc_gateway_audio audio;
    oc_gateway_event_h event;
    void *arg;
    struct ua *ua;
    struct oc_call_queue *queue;
    oc_call_event_h client_event;
    oc_call_closed_h client_closed;
    void *client_arg;
    struct tmr poll, registration_deadline;
};
static void erase(void *data, size_t size)
{
    volatile unsigned char *bytes=data;
    while(size--) *bytes++=0;
}
static bool safe_text(const char *s, size_t min, size_t max)
{
    if(!s) return false;
    size_t n=strnlen(s,max+1);
    if(n<min||n>max) return false;
    for(size_t i=0;i<n;i++) if(!((s[i]>='a'&&s[i]<='z')||
        (s[i]>='A'&&s[i]<='Z')||(s[i]>='0'&&s[i]<='9')||s[i]=='_'||s[i]=='-')) return false;
    return true;
}
static void emit(struct oc_gateway_runtime *r,enum oc_gateway_phase phase,int error)
{
    r->event(r,phase,error,r->arg);
}
int oc_gateway_runtime_create(struct oc_gateway_runtime **out,const char *secret,
    const struct oc_gateway_audio *audio,oc_gateway_event_h event,void *arg)
{
    if(!out) return EINVAL;
    *out=NULL;
    if(!safe_text(secret,32,128)||!audio||!audio->install||!audio->close||!event||
        !safe_text(audio->source,1,64)||!safe_text(audio->source_device,1,64)||
        !safe_text(audio->player,1,64)||!safe_text(audio->player_device,1,64)) return EINVAL;
    struct oc_gateway_runtime *r=calloc(1,sizeof(*r));
    if(!r) return ENOMEM;
    int err=pthread_mutex_init(&r->life,NULL);
    if(err) {free(r);return err;}
    atomic_init(&r->stop_requested,false);
    str_ncpy(r->secret,secret,sizeof(r->secret));
    str_ncpy(r->source,audio->source,sizeof(r->source));
    str_ncpy(r->source_device,audio->source_device,sizeof(r->source_device));
    str_ncpy(r->player,audio->player,sizeof(r->player));
    str_ncpy(r->player_device,audio->player_device,sizeof(r->player_device));
    r->audio=*audio;r->event=event;r->arg=arg;
    r->audio.source=r->source;r->audio.source_device=r->source_device;
    r->audio.player=r->player;r->audio.player_device=r->player_device;
    *out=r;return 0;
}
void oc_gateway_runtime_request_stop(struct oc_gateway_runtime *r)
{
    if(r) atomic_store_explicit(&r->stop_requested,true,memory_order_release);
}
static void stop_owner(struct oc_gateway_runtime *r)
{
    if(!r->stopping) {r->stopping=true;tmr_cancel(&r->registration_deadline);emit(r,OC_GATEWAY_STOPPING,0);}
    if(r->queue) {
        int err=oc_call_queue_close(r->queue);
        if(err&&!r->result) r->result=err;
        return; /* poll retries; no globals close while the queue owns a call */
    }
    if(!r->ua_stopped) {r->ua_stopped=true;ua_stop_all(false);}
}
static void closed(void *arg)
{
    struct oc_gateway_runtime *r=arg;
    r->queue=NULL;
    r->client_closed(r->client_arg); /* revoke the Swift pointer before C frees */
    stop_owner(r);
}
static void call_event(const struct oc_call_snapshot *state,void *arg)
{
    struct oc_gateway_runtime *r=arg;
    if(r->client_event) r->client_event(state,r->client_arg);
}
int oc_gateway_runtime_registered_contact(struct oc_gateway_runtime *r,
                                         char *output,size_t capacity)
{
    if(!output||!capacity) return EINVAL;
    output[0]='\0';
    if(!r) return EINVAL;
    pthread_mutex_lock(&r->life);
    bool running=r->started&&!r->returned;
    pthread_t owner=r->owner;
    pthread_mutex_unlock(&r->life);
    if(!running) return ECANCELED;
    if(!pthread_equal(owner,pthread_self())) return EPERM;
    if(!r->registered||r->stopping||
        atomic_load_explicit(&r->stop_requested,memory_order_acquire)) return ECANCELED;
    const char *contact=ua_local_cuser(r->ua);
    if(!safe_text(contact,1,64)||strncmp(contact,"remote-native-",14)) return EPROTO;
    if(strlen(contact)>=capacity) return ENOSPC;
    str_ncpy(output,contact,capacity);
    return 0;
}
int oc_gateway_runtime_attach_client(struct oc_gateway_runtime *r,
    struct oc_call_queue **out,oc_call_event_h event,oc_call_closed_h on_closed,void *arg)
{
    if(!r||!out||!on_closed) return EINVAL;
    *out=NULL;
    pthread_mutex_lock(&r->life);
    bool running=r->started&&!r->returned;
    pthread_t thread=r->owner;
    pthread_mutex_unlock(&r->life);
    if(!running) return ECANCELED;
    if(!pthread_equal(thread,pthread_self())) return EPERM;
    if(!r->registered||r->stopping||atomic_load_explicit(&r->stop_requested,memory_order_acquire)) return ECANCELED;
    if(r->queue||r->client_closed) return EBUSY;
    r->client_event=event;r->client_closed=on_closed;r->client_arg=arg;
    int err=oc_call_queue_create(&r->queue,r->ua,call_event,closed,r);
    if(err) {r->client_event=NULL;r->client_closed=NULL;r->client_arg=NULL;return err;}
    *out=r->queue;return 0;
}
static void exited(void *arg)
{
    struct oc_gateway_runtime *r=arg;
    r->exited=true;re_cancel();
}
static void poll_owner(void *arg)
{
    struct oc_gateway_runtime *r=arg;
    if(atomic_load_explicit(&r->stop_requested,memory_order_acquire)||r->stopping) stop_owner(r);
    if(!r->exited) tmr_start(&r->poll,25,poll_owner,r);
}
static void registration_timeout(void *arg)
{
    struct oc_gateway_runtime *r=arg;
    r->result=ETIMEDOUT;stop_owner(r);
}
static void registration_event(enum bevent_ev ev,struct bevent *event,void *arg)
{
    struct oc_gateway_runtime *r=arg;
    if(bevent_get_ua(event)!=r->ua||r->stopping) return;
    if(ev==BEVENT_REGISTER_OK) {
        r->registered=true;tmr_cancel(&r->registration_deadline);
        if(atomic_load_explicit(&r->stop_requested,memory_order_acquire)) {stop_owner(r);return;}
        emit(r,OC_GATEWAY_REGISTERED,0);
    }
    else if(ev==BEVENT_REGISTER_FAIL) {
        r->registered=false;emit(r,OC_GATEWAY_DISCONNECTED,EIO);
        /* Existing account retry policy remains active. Initial registration
         * still has a real deadline; an observed failure is not ready. */
    }
}
int oc_gateway_runtime_run(struct oc_gateway_runtime *r)
{
    if(!r) return EINVAL;
    pthread_mutex_lock(&r->life);
    if(r->started) {pthread_mutex_unlock(&r->life);return EALREADY;}
    r->started=true;r->owner=pthread_self();
    pthread_mutex_unlock(&r->life);
    int err=pthread_mutex_trylock(&library_owner);
    bool owned=!err,libre=false,conf=false,core=false,ua=false,events=false,audio=false;
    char account[1024]={0};
    if(err) {r->result=EBUSY;goto done;}
    emit(r,OC_GATEWAY_STARTING,0);
    if(atomic_load_explicit(&r->stop_requested,memory_order_acquire)) {r->result=ECANCELED;goto done;}
    err=libre_init();if(err) goto done;libre=true;
    tmr_init(&r->poll);tmr_init(&r->registration_deadline);
    static const char config[]="sip_verify_server yes\nsip_cuser_random yes\nrtp_rxmode main\naudio_srate 8000\naudio_channels 1\n";
    err=conf_configure_buf((const uint8_t *)config,sizeof(config)-1);if(err) goto done;conf=true;
    log_enable_info(false);log_enable_debug(false);log_enable_color(false);
    conf_config()->sip.verify_server=true;
    /* The standalone UI normally handles SIPSESS_CONN when call_accept=no.
     * This embedded host has no such UI listener: create the incoming call
     * for our controller. The account's answermode remains manual. */
    conf_config()->call.accept=true;
    conf_config()->sip.transports=1U<<SIP_TRANSP_WSS;
    str_ncpy(conf_config()->sip.local,"127.0.0.1:0",sizeof(conf_config()->sip.local));
    conf_config()->avt.rxmode=RECEIVE_MODE_MAIN;conf_config()->avt.rtcp_mux=true;
    conf_config()->audio.srate_play=8000;conf_config()->audio.srate_src=8000;
    conf_config()->audio.channels_play=1;conf_config()->audio.channels_src=1;
    conf_config()->audio.src_fmt=AUFMT_S16LE;conf_config()->audio.play_fmt=AUFMT_S16LE;
    conf_config()->audio.enc_fmt=AUFMT_S16LE;conf_config()->audio.dec_fmt=AUFMT_S16LE;
    err=baresip_init(conf_config());if(err) goto done;core=true;
    struct sa loopback;
    err=sa_set_str(&loopback,"127.0.0.1",0);if(err) goto done;
    err=net_add_address(baresip_network(),&loopback);if(err) goto done;
    const char *modules[]={"g711","dtls_srtp","ice"};
    for(size_t i=0;i<3;i++) {err=module_load(".",modules[i]);if(err) goto done;}
    audio=true;err=r->audio.install(r->audio.arg);if(err) goto done;
    if(!ausrc_find(baresip_ausrcl(),r->source)||!auplay_find(baresip_auplayl(),r->player)) {err=ENODEV;goto done;}
    err=ua_init("OriginalCardNative",false,false,false);if(err) goto done;ua=true;
    err=sip_set_websock_path(uag_sip(),"/rp/call/ws");if(err) goto done;
    err=sip_set_websock_gateway(uag_sip(),"caufo.me",443);if(err) goto done;
    err=oc_native_tls_use_apple_trust(sip_transp_tls(uag_sip(),SIP_TRANSP_WSS),"caufo.me");if(err) goto done;
    uag_set_exit_handler(exited,r);
    err=bevent_register(registration_event,r);if(err) goto done;events=true;
    int size=snprintf(account,sizeof(account),"<sip:remote-native@works.caufo.me:443;transport=wss>;outbound=\"sip:caufo.me:443;transport=wss;lr\";auth_user=remote-native;auth_pass=%s;regint=60;pubint=0;mwi=no;answermode=manual;ptime=20;dtmfmode=rtpevent;mediaenc=dtls_srtp;medianat=ice;rtcp_mux=yes;audio_codecs=PCMU/8000/1;audio_source=%s,%s;audio_player=%s,%s",r->secret,r->source,r->source_device,r->player,r->player_device);
    if(size<0||(size_t)size>=sizeof(account)) {err=EOVERFLOW;goto done;}
    err=ua_alloc(&r->ua,account);erase(account,sizeof(account));erase(r->secret,sizeof(r->secret));if(err) goto done;
    err=ua_add_xhdr_filter(r->ua,"X-GSM-Device");if(err) goto done;
    err=ua_add_xhdr_filter(r->ua,"X-GSM-SIM");if(err) goto done;
    err=ua_add_xhdr_filter(r->ua,"X-Original-Call-ID");if(err) goto done;
    tmr_start(&r->registration_deadline,45000,registration_timeout,r);
    tmr_start(&r->poll,0,poll_owner,r);
    if(!atomic_load_explicit(&r->stop_requested,memory_order_acquire)) err=ua_register(r->ua);
    if(err) goto done;
    do {
        err=re_main(NULL);
        if(err&&!r->result) r->result=err;
        if(!r->exited) {if(!r->result) r->result=EINTR;stop_owner(r);}
        /* An unexpected loop exit must not destroy the account beneath the
         * queue. Continue draining on its owner until closure is confirmed. */
    } while(!r->exited);
done:
    if(events) bevent_unregister(registration_event);
    if(libre) {tmr_cancel(&r->poll);tmr_cancel(&r->registration_deadline);}
    if(ua) ua_close();
    if(audio) r->audio.close(r->audio.arg);
    if(core) {
        baresip_close();
        /* Static modules outlive baresip_close unless explicitly unloaded.
         * All account/audio activity has stopped before this point. */
        mod_close();
    }
    if(conf) conf_close();
    if(libre) libre_close();
    erase(account,sizeof(account));erase(r->secret,sizeof(r->secret));
    if(err&&!r->result) r->result=err;
    if(owned) pthread_mutex_unlock(&library_owner);
    emit(r,OC_GATEWAY_STOPPED,r->result);
    pthread_mutex_lock(&r->life);r->returned=true;pthread_mutex_unlock(&r->life);
    return r->result;
}
int oc_gateway_runtime_destroy(struct oc_gateway_runtime *r)
{
    if(!r) return EINVAL;
    pthread_mutex_lock(&r->life);
    if(r->started&&!r->returned) {pthread_mutex_unlock(&r->life);return EBUSY;}
    pthread_mutex_unlock(&r->life);
    pthread_mutex_destroy(&r->life);erase(r,sizeof(*r));free(r);return 0;
}
