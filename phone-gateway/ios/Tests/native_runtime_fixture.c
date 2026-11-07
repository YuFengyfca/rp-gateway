#include "native_runtime_fixture.h"
#include "../NativeGatewayRuntime.h"
#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

static pthread_mutex_t lock=PTHREAD_MUTEX_INITIALIZER;
static struct oc_runtime_stats stats;
struct fixture { struct auplay *player; oc_runtime_ready_h ready; void *arg; bool announced; int error; };
static struct fixture connection_driver;
static struct call *observed_call;
static struct tmr observed_timer;
static unsigned observations;
static void registered_trace(enum bevent_ev,struct bevent *,void *);
static int collect_stream_debug(const char *data,size_t size,void *arg) {
    return mbuf_write_mem(arg,(const uint8_t *)data,size);
}
static void observe_stream(void *arg) {
    (void)arg;
    if(!observed_call)return;
    struct stream *stream=audio_strm(call_audio(observed_call));
    struct mbuf *buffer=mbuf_alloc(512);
    bool ice=false;
    if(buffer) {
        struct re_printf output={collect_stream_debug,buffer};
        if(!stream_debug(&output,stream)&&!mbuf_write_u8(buffer,0))
            ice=strstr((const char *)buffer->buf,"mnat: ice (connected=yes)")!=NULL;
        mem_deref(buffer);
    }
    printf("{\"phase\":\"native-stream-state\",\"ice\":%s,\"secure\":%s,\"txPackets\":%u,\"rxPackets\":%u}\n",
           ice?"true":"false",stream_is_secure(stream)?"true":"false",
           stream_metric_get_tx_n_packets(stream),stream_metric_get_rx_n_packets(stream));fflush(stdout);
    if(++observations<12)tmr_start(&observed_timer,1000,observe_stream,NULL);
}
#ifndef OC_APPLE_AUDIO_NETWORK_CHECK
struct auplay_st { struct tmr tick; auplay_write_h *write; void *arg; int16_t samples[160]; };
#endif

struct oc_runtime_stats oc_runtime_fixture_observe(void)
{
    pthread_mutex_lock(&lock);struct oc_runtime_stats result=stats;pthread_mutex_unlock(&lock);return result;
}
static double power_at(const int16_t *samples,double frequency)
{
    double r=0,i=0;
    for(unsigned n=0;n<160;n++) {double angle=6.283185307179586*frequency*n/8000;r+=samples[n]*cos(angle);i+=samples[n]*sin(angle);}
    return r*r+i*i;
}
void oc_runtime_fixture_samples(const int16_t *samples)
{
    double energy=0;
    for(unsigned n=0;n<160;n++) energy+=(double)samples[n]*samples[n];
    double rms=sqrt(energy/160);
    bool marker=rms>1000&&power_at(samples,440)/(1+power_at(samples,660))>8;
    pthread_mutex_lock(&lock);stats.frames++;stats.markers+=marker;stats.quiet+=rms<20;pthread_mutex_unlock(&lock);
}
#ifndef OC_APPLE_AUDIO_NETWORK_CHECK
static void tick(void *arg)
{
    struct auplay_st *sink=arg;struct auframe frame;
    tmr_start(&sink->tick,20,tick,sink);
    auframe_init(&frame,AUFMT_S16LE,sink->samples,160,8000,1);sink->write(&frame,sink->arg);
    if(frame.sampc!=160||frame.fmt!=AUFMT_S16LE||frame.srate!=8000||frame.ch!=1) return;
    oc_runtime_fixture_samples(sink->samples);
}
static void sink_destroy(void *arg) {struct auplay_st *sink=arg;tmr_cancel(&sink->tick);}
static int sink_alloc(struct auplay_st **out,const struct auplay *player,struct auplay_prm *prm,
                      const char *device,auplay_write_h *write,void *arg)
{
    if(!out||!player||!prm||!write||str_cmp(device,"statistics")||prm->fmt!=AUFMT_S16LE||prm->srate!=8000||prm->ch!=1||prm->ptime!=20) return EINVAL;
    struct auplay_st *sink=mem_zalloc(sizeof(*sink),sink_destroy);if(!sink) return ENOMEM;
    sink->write=write;sink->arg=arg;tmr_init(&sink->tick);tmr_start(&sink->tick,0,tick,sink);*out=sink;return 0;
}

#endif
static int install(void *arg)
{
    struct fixture *f=arg;pthread_mutex_lock(&lock);stats.installed++;pthread_mutex_unlock(&lock);
#ifdef OC_APPLE_AUDIO_NETWORK_CHECK
    (void)f;int error=0;
#else
    int error=module_load(".","ausine");
    if(!error) error=auplay_register(&f->player,baresip_auplayl(),"statistics-only",sink_alloc);
    #endif
    if(!error) error=bevent_register(registered_trace,NULL);
    return error;
}
static void close_audio(void *arg)
{
    tmr_cancel(&observed_timer);observed_call=mem_deref(observed_call);
    bevent_unregister(registered_trace);
#ifdef OC_APPLE_AUDIO_NETWORK_CHECK
    (void)arg;
#else
    struct fixture *f=arg;f->player=mem_deref(f->player);module_unload("ausine");
#endif
    pthread_mutex_lock(&lock);stats.closed++;pthread_mutex_unlock(&lock);
}
int oc_runtime_fixture_driver_install(void)
{
    pthread_mutex_lock(&lock);
    stats.frames=stats.markers=stats.quiet=stats.received_invites=stats.last_invite_response=0;
    pthread_mutex_unlock(&lock);
    return install(&connection_driver);
}
void oc_runtime_fixture_driver_close(void) {close_audio(&connection_driver);}
static void sip_trace(bool tx,enum sip_transp tp,const struct sa *src,const struct sa *dst,
                      const uint8_t *packet,size_t length,void *arg)
{
    (void)tp;(void)src;(void)dst;(void)arg;
    if((tx&&length>=7&&!memcmp(packet,"INVITE ",7)) ||
       (!tx&&length>=12&&!memcmp(packet,"SIP/2.0 ",8))) {
        unsigned code=tx?0:(packet[8]-'0')*100+(packet[9]-'0')*10+packet[10]-'0';
        bool secure=false,ice=false,fingerprint=false;
        for(size_t i=0;i<length;i++) {
            if(i+9<=length&&!memcmp(packet+i,"RTP/SAVP",8)) secure=true;
            if(i+12<=length&&!memcmp(packet+i,"a=ice-ufrag:",12)) ice=true;
            if(i+14<=length&&!memcmp(packet+i,"a=fingerprint:",14)) fingerprint=true;
        }
        printf("{\"phase\":\"native-sip-metadata\",\"outgoingInvite\":%s,\"code\":%u,\"secureSDP\":%s,\"ice\":%s,\"fingerprint\":%s}\n",
               tx?"true":"false",code,secure?"true":"false",ice?"true":"false",fingerprint?"true":"false");fflush(stdout);
        /* SDP routing/protocol fields only; never SIP auth, ICE passwords,
         * peer numbers, certificate material, or message bodies. */
        for(size_t i=0;i+4<=length;i++) {
            if(memcmp(packet+i,"\r\n\r\n",4))continue;
            size_t start=i+4;
            while(start<length) {
                size_t end=start;while(end<length&&packet[end]!='\r'&&packet[end]!='\n')end++;
                size_t size=end-start;
                if(size>=2 && ((size>=8&&!memcmp(packet+start,"m=audio ",8)) ||
                   !memcmp(packet+start,"c=",2) ||
                   (size>=12&&!memcmp(packet+start,"a=candidate:",12)) ||
                   (size>=8&&!memcmp(packet+start,"a=setup:",8)))) {
                    printf("{\"phase\":\"native-sdp-route\",\"tx\":%s,\"line\":\"",tx?"true":"false");
                    for(size_t n=0;n<size&&n<512;n++) {
                        unsigned char c=packet[start+n];
                        if(c=='\"'||c=='\\')putchar('\\');
                        if(c>=32&&c<127)putchar(c);
                    }
                    puts("\"}");fflush(stdout);
                }
                start=end;while(start<length&&(packet[start]=='\r'||packet[start]=='\n'))start++;
            }
            break;
        }
    }
    if(!tx&&length>=7&&!memcmp(packet,"INVITE ",7)) {
        pthread_mutex_lock(&lock);stats.received_invites++;pthread_mutex_unlock(&lock);
        puts("{\"phase\":\"native-sip-invite-received\"}");fflush(stdout);
    }
    if(tx&&length>=12&&!memcmp(packet,"SIP/2.0 ",8)) {
        bool invite=false;
        for(size_t i=0;i+7<length;i++) {
            if(strncasecmp((const char *)packet+i,"\r\nCSeq:",7)) continue;
            for(size_t n=i+7;n+8<=length&&n-i<128&&packet[n]!='\n';n++)
                if(!memcmp(packet+n,"INVITE\r\n",8)) {invite=true;break;}
            break;
        }
        if(invite) {
            unsigned code=(packet[8]-'0')*100+(packet[9]-'0')*10+packet[10]-'0';
            pthread_mutex_lock(&lock);stats.last_invite_response=code;pthread_mutex_unlock(&lock);
            printf("{\"phase\":\"native-sip-invite-response\",\"code\":%u}\n",code);fflush(stdout);
        }
    }
}
static void event(struct oc_gateway_runtime *runtime,enum oc_gateway_phase phase,int error,void *arg)
{
    struct fixture *f=arg;
    if(phase==OC_GATEWAY_REGISTERED&&!f->announced) {
        sip_set_trace_handler(uag_sip(),sip_trace);
        f->announced=true;f->error=f->ready(runtime,f->arg);
        if(f->error) oc_gateway_runtime_request_stop(runtime);
    }
    if(phase==OC_GATEWAY_STOPPED&&error&&!f->error) f->error=error;
}
static void registered_trace(enum bevent_ev ev,struct bevent *data,void *arg)
{
    (void)arg;
    if(ev==BEVENT_REGISTER_OK) sip_set_trace_handler(uag_sip(),sip_trace);
    if(ev==BEVENT_CALL_ESTABLISHED&&!observed_call) {
        observed_call=mem_ref(bevent_get_call(data));observations=0;
        tmr_init(&observed_timer);tmr_start(&observed_timer,0,observe_stream,NULL);
    }
    if(ev==BEVENT_CALL_CLOSED&&bevent_get_call(data)==observed_call) {
        tmr_cancel(&observed_timer);observed_call=mem_deref(observed_call);
    }
}
static void unexpected_close(void *arg) {(void)arg;}
int oc_runtime_fixture_run(oc_runtime_ready_h ready,void *arg)
{
    char secret[129]={0},byte=0;size_t count=0;int error;
    while(read(STDIN_FILENO,&byte,1)==1&&byte!='\n') {
        if(count>=128||!((byte>='a'&&byte<='z')||(byte>='A'&&byte<='Z')||(byte>='0'&&byte<='9')||byte=='_'||byte=='-')) return EINVAL;
        secret[count++]=byte;
    }
    if(count<32||byte!='\n'||!ready) return EINVAL;
    struct fixture fixture={.ready=ready,.arg=arg};struct oc_gateway_runtime *runtime=NULL;
    struct oc_gateway_audio audio={"ausine","440","statistics-only","statistics",install,close_audio,&fixture};
    error=oc_gateway_runtime_create(&runtime,secret,&audio,event,&fixture);
    volatile char *p=secret;for(size_t i=0;i<sizeof(secret);i++) p[i]=0;
    if(error) return error;
    struct oc_call_queue *rejected=NULL;
    if(oc_gateway_runtime_attach_client(runtime,&rejected,NULL,unexpected_close,NULL)!=ECANCELED||rejected) {
        oc_gateway_runtime_destroy(runtime);return EPROTO;
    }
    pthread_mutex_lock(&lock);stats.unstarted_rejected++;pthread_mutex_unlock(&lock);
    error=oc_gateway_runtime_run(runtime);
    if(oc_gateway_runtime_attach_client(runtime,&rejected,NULL,unexpected_close,NULL)!=ECANCELED||rejected) error=EPROTO;
    else {pthread_mutex_lock(&lock);stats.stopped_rejected++;pthread_mutex_unlock(&lock);}
    int destroyed=oc_gateway_runtime_destroy(runtime);
    return error?error:fixture.error?fixture.error:destroyed;
}
