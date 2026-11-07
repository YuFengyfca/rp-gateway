/* Fixed owned-gateway digital echo probe. Password and CALL command arrive on
 * stdin. Only media-check can be called; no physical audio driver is loaded.
 * Software samples stay in RAM; the sink pulls on the native owner event loop.
 */
#ifdef NDEBUG
#error "The gateway probe requires active checks"
#endif
#include "../NativeAppleTrust.h"
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

struct probe {
    struct ua *ua;
    struct call *call;
    struct re_fhs *input;
    struct tmr deadline, action, monitor;
    bool registered, invited, established, closed, stopping, exited, failed;
    bool ice, secure;
    unsigned stage, marker_frames, silent_frames, resumed_frames;
    unsigned local_sdp_events, remote_sdp_events;
    uint64_t stage_started;
    uint32_t tx_packets, rx_packets;
    double minimum_ratio;
    char command[6];
    size_t command_size;
};
static struct probe *current;

struct auplay_st {
    struct tmr timer;
    struct auplay_prm prm;
    auplay_write_h *write;
    void *arg;
    int16_t samples[1600];
    size_t count;
};

static void erase(char *data, size_t size)
{
    volatile unsigned char *p=(volatile unsigned char *)data;
    while(size--) *p++=0;
}
static void force_end(void *arg)
{
    struct probe *p=arg;
    p->failed=true;
    re_cancel();
}
static void stop(void *arg)
{
    struct probe *p=arg;
    if(p->stopping) return;
    p->stopping=true;
    tmr_cancel(&p->monitor);
    p->input=fd_close(p->input);
    tmr_start(&p->deadline,10000,force_end,p);
    if(p->call) ua_hangup(p->ua,p->call,0,NULL);
    ua_stop_all(false);
}
static void deadline(void *arg)
{
    struct probe *p=arg;
    p->failed=true;
    tmr_start(&p->action,0,stop,p);
}
static void exited(void *arg)
{
    struct probe *p=arg;
    p->exited=true;
    re_cancel();
}
static void fail(struct probe *p)
{
    p->failed=true;
    tmr_start(&p->action,0,stop,p);
}
static double power_at(const int16_t *samples,size_t count,double frequency)
{
    double real=0,imaginary=0;
    for(size_t n=0;n<count;n++) {
        double phase=6.283185307179586*frequency*n/8000;
        real+=samples[n]*cos(phase); imaginary+=samples[n]*sin(phase);
    }
    return real*real+imaginary*imaginary;
}
static int debug_write(const char *data,size_t count,void *arg)
{
    return mbuf_write_mem(arg,(const uint8_t *)data,count);
}
static bool update_media_status(struct probe *p)
{
    if(!p->call||!p->established||p->stopping) return false;
    struct stream *stream=audio_strm(call_audio(p->call));
    p->tx_packets=stream_metric_get_tx_n_packets(stream);
    p->rx_packets=stream_metric_get_rx_n_packets(stream);
    struct mbuf *debug=mbuf_alloc(512);
    if(!debug) {fail(p);return false;}
    struct re_printf print={debug_write,debug};
    int err=stream_debug(&print,stream);err|=mbuf_write_u8(debug,0);
    bool ice=!err&&strstr((const char *)debug->buf,"mnat: ice (connected=yes)")!=NULL;
    mem_deref(debug);
    bool secure=stream_is_secure(stream);
    if(ice&&!p->ice) {printf("{\"phase\":\"ice-connected\"}\n");fflush(stdout);}
    if(secure&&!p->secure) {printf("{\"phase\":\"dtls-secure\"}\n");fflush(stdout);}
    p->ice|=ice;p->secure|=secure;
    return ice&&secure;
}
static void monitor(void *arg)
{
    struct probe *p=arg;
    if(p->stopping||!p->call) return;
    (void)update_media_status(p);
    tmr_start(&p->monitor,100,monitor,p);
}
static void observe(struct auframe *frame)
{
    struct probe *p=current;
    if(!p||!p->call||!p->established||p->stopping) return;
    struct audio *audio=call_audio(p->call);
    if(!update_media_status(p)||!audio_rxaubuf_started(audio)) return;
    if(frame->fmt!=AUFMT_S16LE||frame->srate!=8000||frame->ch!=1||frame->sampc!=160) {fail(p);return;}
    double energy=0;
    const int16_t *samples=frame->sampv;
    for(size_t n=0;n<frame->sampc;n++) energy+=(double)samples[n]*samples[n];
    double rms=sqrt(energy/frame->sampc);
    uint64_t now=tmr_jiffies();
    if(p->stage==1) {
        if(now-p->stage_started>=500&&rms<20) p->silent_frames++;
        if(p->silent_frames>=15) {
            audio_mute(audio,false);
            p->stage=2;p->stage_started=now;
            printf("{\"phase\":\"muted-echo-silent\",\"frames\":%u}\n",p->silent_frames);fflush(stdout);
        }
        return;
    }
    if(rms<1000) return;
    double ratio=power_at(samples,frame->sampc,440)/(1+power_at(samples,frame->sampc,660));
    if(ratio<8) {fail(p);return;}
    if(ratio<p->minimum_ratio) p->minimum_ratio=ratio;
    if(p->stage==0&&++p->marker_frames>=30) {
        audio_mute(audio,true);
        p->stage=1;p->stage_started=now;
        printf("{\"phase\":\"secure-ice-echo\",\"markerFrames\":%u}\n",p->marker_frames);fflush(stdout);
    }
    else if(p->stage==2&&now-p->stage_started>=300&&++p->resumed_frames>=30) {
        p->stage=3;tmr_start(&p->action,0,stop,p);
    }
}
static void sink_tick(void *arg)
{
    struct auplay_st *sink=arg;
    struct auframe frame;
    tmr_start(&sink->timer,sink->prm.ptime,sink_tick,sink);
    auframe_init(&frame,AUFMT_S16LE,sink->samples,sink->count,8000,1);
    sink->write(&frame,sink->arg);
    observe(&frame);
}
static void sink_destroy(void *arg)
{
    struct auplay_st *sink=arg;
    tmr_cancel(&sink->timer);
}
static int sink_alloc(struct auplay_st **out,const struct auplay *player,
                      struct auplay_prm *prm,const char *device,
                      auplay_write_h *write,void *arg)
{
    if(!out||!player||!prm||!write||str_cmp(device,"statistics")||
       prm->fmt!=AUFMT_S16LE||prm->srate!=8000||prm->ch!=1||prm->ptime!=20) return EINVAL;
    struct auplay_st *sink=mem_zalloc(sizeof(*sink),sink_destroy);
    if(!sink) return ENOMEM;
    sink->prm=*prm;sink->count=160;sink->write=write;sink->arg=arg;
    tmr_init(&sink->timer);tmr_start(&sink->timer,0,sink_tick,sink);
    *out=sink;return 0;
}
static void event(enum bevent_ev ev,struct bevent *event_data,void *arg)
{
    struct probe *p=arg;
    if(bevent_get_ua(event_data)!=p->ua) return;
    if(p->invited&&ev==BEVENT_CALL_LOCAL_SDP) p->local_sdp_events++;
    if(p->invited&&ev==BEVENT_CALL_REMOTE_SDP) p->remote_sdp_events++;
    if(ev==BEVENT_REGISTER_OK&&!p->registered) {
        p->registered=ua_isregistered(p->ua);
        if(!p->registered) {fail(p);return;}
        printf("{\"phase\":\"registered\",\"identity\":\"remote-native\"}\n");fflush(stdout);
    }
    else if(ev==BEVENT_REGISTER_FAIL||ev==BEVENT_CALL_INCOMING) fail(p);
    else if(ev==BEVENT_CALL_ESTABLISHED) {
        if(bevent_get_call(event_data)!=p->call) {fail(p);return;}
        p->established=true;
        tmr_start(&p->monitor,0,monitor,p);
        struct sdp_media *media=stream_sdpmedia(audio_strm(call_audio(p->call)));
        struct sa public_address;sa_set_str(&public_address,"8.138.218.226",0);
        const char *candidate=sdp_media_rattr(media,"candidate");
        printf("{\"phase\":\"established\",\"target\":\"media-check\",\"remoteMediaIceCandidate\":%s,\"remoteMediaIceUfrag\":%s,\"remoteMediaDtlsFingerprint\":%s,\"defaultAddressIsPublic\":%s,\"firstCandidateIsPublic\":%s}\n",
            candidate?"true":"false",sdp_media_rattr(media,"ice-ufrag")?"true":"false",sdp_media_rattr(media,"fingerprint")?"true":"false",sa_cmp(sdp_media_raddr(media),&public_address,SA_ADDR)?"true":"false",candidate&&strstr(candidate,"8.138.218.226")?"true":"false");fflush(stdout);
    }
    else if(ev==BEVENT_CALL_CLOSED) {
        p->closed=true;p->call=NULL;
        if(p->stage!=3) p->failed=true;
        tmr_start(&p->action,0,stop,p);
    }
}
static void input(int flags,void *arg)
{
    struct probe *p=arg;
    char byte;
    if(!(flags&FD_READ)) return;
    if(read(STDIN_FILENO,&byte,1)<=0) {stop(p);return;}
    if(byte=='\n') {
        if(p->command_size!=4||memcmp(p->command,"CALL",4)||!p->registered||p->invited||p->stopping) {fail(p);return;}
        p->invited=true;
        tmr_start(&p->deadline,25000,deadline,p);
        int err=ua_connect(p->ua,&p->call,NULL,"sip:media-check@works.caufo.me:443;transport=wss",VIDMODE_OFF);
        if(err) fail(p);
    }
    else if(p->command_size<sizeof(p->command)) p->command[p->command_size++]=byte;
    else fail(p);
}
int main(void)
{
    char secret[129]={0},account[1024]={0},byte=0;
    size_t size=0;
    int err=0,result=1;
    struct probe p={0};
    struct auplay *sink=NULL;
    struct sa loopback;
    struct tls *tls=NULL;
    struct oc_native_trust_counts trust={0};
    while(read(STDIN_FILENO,&byte,1)==1&&byte!='\n') {
        if(size>=128||!((byte>='a'&&byte<='z')||(byte>='A'&&byte<='Z')||(byte>='0'&&byte<='9')||byte=='_'||byte=='-')) return EINVAL;
        secret[size++]=byte;
    }
    if(size<32||byte!='\n') return EINVAL;
    current=&p;p.minimum_ratio=1e30;
    tmr_init(&p.deadline);tmr_init(&p.action);tmr_init(&p.monitor);
    err=libre_init();if(err) goto secret_out;
    static const char configuration[]="sip_verify_server yes\nrtp_rxmode main\naudio_srate 8000\naudio_channels 1\n";
    err=conf_configure_buf((const uint8_t *)configuration,sizeof(configuration)-1);if(err) goto out;
    log_enable_info(false);log_enable_debug(false);log_enable_color(false);
    if(getenv("OC_NATIVE_MEDIA_DEBUG")&&!strcmp(getenv("OC_NATIVE_MEDIA_DEBUG"),"1")) {
        log_enable_debug(true);log_level_set(LEVEL_DEBUG);
    }
    conf_config()->sip.verify_server=true;
    conf_config()->sip.transports=1U<<SIP_TRANSP_WSS;
    str_ncpy(conf_config()->sip.local,"127.0.0.1:0",sizeof(conf_config()->sip.local));
    conf_config()->avt.rxmode=RECEIVE_MODE_MAIN;conf_config()->avt.rtcp_mux=true;
    conf_config()->audio.srate_play=8000;conf_config()->audio.srate_src=8000;
    conf_config()->audio.channels_play=1;conf_config()->audio.channels_src=1;
    conf_config()->audio.src_fmt=AUFMT_S16LE;conf_config()->audio.play_fmt=AUFMT_S16LE;
    conf_config()->audio.enc_fmt=AUFMT_S16LE;conf_config()->audio.dec_fmt=AUFMT_S16LE;
    err=baresip_init(conf_config());if(err) goto out;
    err=sa_set_str(&loopback,"127.0.0.1",0);if(err) goto out;
    err=net_add_address(baresip_network(),&loopback);if(err) goto out;
    for(size_t i=0;i<4;i++) {
        const char *modules[]={"g711","ausine","dtls_srtp","ice"};
        err=module_load(".",modules[i]);if(err) goto out;
    }
    err=auplay_register(&sink,baresip_auplayl(),"statistics-only",sink_alloc);if(err) goto out;
    err=ua_init("OriginalCardNativeDigitalEcho",false,false,false);if(err) goto out;
    err=sip_set_websock_path(uag_sip(),"/rp/call/ws");if(err) goto out;
    err=sip_set_websock_gateway(uag_sip(),"caufo.me",443);if(err) goto out;
    tls=sip_transp_tls(uag_sip(),SIP_TRANSP_WSS);
    err=oc_native_tls_use_apple_trust(tls,"caufo.me");if(err) goto out;
    uag_set_exit_handler(exited,&p);
    err=bevent_register(event,&p);if(err) goto out;
    int length=snprintf(account,sizeof(account),"<sip:remote-native@works.caufo.me:443;transport=wss>;outbound=\"sip:caufo.me:443;transport=wss;lr\";auth_user=remote-native;auth_pass=%s;regint=60;pubint=0;mwi=no;answermode=manual;ptime=20;mediaenc=dtls_srtp;medianat=ice;rtcp_mux=yes;audio_codecs=PCMU/8000/1;audio_source=ausine,440;audio_player=statistics-only,statistics",secret);
    if(length<0||(size_t)length>=sizeof(account)) {err=EOVERFLOW;goto out;}
    err=ua_alloc(&p.ua,account);erase(secret,sizeof(secret));erase(account,sizeof(account));if(err) goto out;
    err=fd_listen(&p.input,STDIN_FILENO,FD_READ,input,&p);if(err) goto out;
    tmr_start(&p.deadline,45000,deadline,&p);
    err=ua_register(p.ua);if(err) goto out;
    err=re_main(NULL);
    if(tls) (void)oc_native_tls_trust_counts(tls,&trust);
    result=err||p.failed||p.stage!=3||!p.established||!p.closed||!p.exited||!p.ice||!p.secure||!trust.accepted||trust.rejected||p.rx_packets<60||p.tx_packets<60||p.local_sdp_events<2||p.remote_sdp_events<2;
    printf("{\"phase\":\"finished\",\"passed\":%s,\"registered\":%s,\"established\":%s,\"closed\":%s,\"gracefulExit\":%s,\"iceConnected\":%s,\"dtlsSecure\":%s,\"markerFrames\":%u,\"silentFrames\":%u,\"resumedFrames\":%u,\"minimumMarkerRatio\":%.2f,\"txPackets\":%u,\"rxPackets\":%u,\"appleTrustAccepted\":%u,\"appleTrustRejected\":%u,\"localSdpEvents\":%u,\"remoteSdpEvents\":%u,\"cellularCalls\":0,\"audioHardware\":false}\n",
        result?"false":"true",p.registered?"true":"false",p.established?"true":"false",p.closed?"true":"false",p.exited?"true":"false",p.ice?"true":"false",p.secure?"true":"false",p.marker_frames,p.silent_frames,p.resumed_frames,p.minimum_ratio,p.tx_packets,p.rx_packets,trust.accepted,trust.rejected,p.local_sdp_events,p.remote_sdp_events);
out:
    current=NULL;tmr_cancel(&p.deadline);tmr_cancel(&p.action);tmr_cancel(&p.monitor);p.input=fd_close(p.input);bevent_unregister(event);
    if(!p.stopping) ua_stop_all(true);
    ua_close();sink=mem_deref(sink);baresip_close();conf_close();libre_close();
secret_out:
    erase(secret,sizeof(secret));erase(account,sizeof(account));
    if(err) fprintf(stderr,"Native digital echo setup failed: %d\n",err);
    return err?1:result;
}
