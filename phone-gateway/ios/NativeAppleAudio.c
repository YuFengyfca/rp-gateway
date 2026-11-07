#include "NativeAppleAudio.h"
#include <AudioToolbox/AudioToolbox.h>
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <string.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

#define FRAME_LIMIT 4096U
#define RATE 8000U

struct oc_apple_audio {
    pthread_mutex_t control, callbacks;
    bool control_ready, callbacks_ready, active, running, closed, faulted, quarantined;
    AudioUnit unit;
    struct ausrc *source;
    struct auplay *player;
    ausrc_read_h *read;
    auplay_write_h *write;
    void *read_arg, *write_arg;
    bool has_source, has_player;
    atomic_uint_fast64_t input_time, output_time;
    int16_t input[FRAME_LIMIT];
    atomic_uint_fast64_t input_frames, output_frames, input_skipped, output_skipped;
    atomic_int_least32_t last_os_status;
};
struct ausrc_st { struct oc_apple_audio *driver; };
struct auplay_st { struct oc_apple_audio *driver; };
/* Only the exclusive Baresip owner reads/writes this registration pointer. */
static struct oc_apple_audio *installed;
static atomic_bool unsafe_disposal;

static int os_result(struct oc_apple_audio *d, OSStatus status)
{
    if (!status) return 0;
    atomic_store(&d->last_os_status, status);
    return EIO;
}

static void silence(AudioBufferList *data)
{
    if (!data) return;
    for (UInt32 i=0; i<data->mNumberBuffers; i++)
        if (data->mBuffers[i].mData)
            memset(data->mBuffers[i].mData, 0, data->mBuffers[i].mDataByteSize);
}

static OSStatus render_output(void *arg, AudioUnitRenderActionFlags *flags,
    const AudioTimeStamp *time, UInt32 bus, UInt32 count, AudioBufferList *data)
{
    struct oc_apple_audio *d=arg;
    (void)flags; (void)time; (void)bus;
    silence(data);
    if (!data || data->mNumberBuffers!=1 || count>FRAME_LIMIT ||
        data->mBuffers[0].mNumberChannels!=1 || !data->mBuffers[0].mData ||
        data->mBuffers[0].mDataByteSize<count*sizeof(int16_t))
        return kAudioUnitErr_TooManyFramesToProcess;
    uint64_t position=atomic_fetch_add(&d->output_time,count);
    if (pthread_mutex_trylock(&d->callbacks)) {
        atomic_fetch_add(&d->output_skipped, count); return noErr;
    }
    if (d->running && d->write) {
        struct auframe frame;
        auframe_init(&frame, AUFMT_S16LE, data->mBuffers[0].mData, count, RATE, 1);
        frame.timestamp=position*1000000/RATE;
        d->write(&frame, d->write_arg);
        atomic_fetch_add(&d->output_frames, count);
    }
    else atomic_fetch_add(&d->output_skipped, count);
    pthread_mutex_unlock(&d->callbacks);
    return noErr;
}

static OSStatus render_input(void *arg, AudioUnitRenderActionFlags *flags,
    const AudioTimeStamp *time, UInt32 bus, UInt32 count, AudioBufferList *unused)
{
    struct oc_apple_audio *d=arg;
    (void)unused; (void)bus;
    if (count>FRAME_LIMIT) return kAudioUnitErr_TooManyFramesToProcess;
    uint64_t position=atomic_fetch_add(&d->input_time,count);
    if (pthread_mutex_trylock(&d->callbacks)) {
        atomic_fetch_add(&d->input_skipped, count); return noErr;
    }
    OSStatus status=noErr;
    if (d->running && d->read) {
        AudioBufferList data={.mNumberBuffers=1,
            .mBuffers={{.mNumberChannels=1, .mDataByteSize=count*sizeof(int16_t), .mData=d->input}}};
        status=AudioUnitRender(d->unit, flags, time, 1, count, &data);
        if (!status && data.mBuffers[0].mDataByteSize==count*sizeof(int16_t)) {
            struct auframe frame;
            auframe_init(&frame, AUFMT_S16LE, d->input, count, RATE, 1);
            frame.timestamp=position*1000000/RATE;
            d->read(&frame, d->read_arg);
            atomic_fetch_add(&d->input_frames, count);
        }
        else {
            if (!status) status=kAudioUnitErr_InvalidParameter;
            atomic_store(&d->last_os_status, status);
        }
    }
    else atomic_fetch_add(&d->input_skipped, count);
    pthread_mutex_unlock(&d->callbacks);
    return status;
}

/* control held. AudioOutputUnitStop is outside the callback lock: Apple may
 * wait for an in-flight callback. Callback code never acquires control. */
static int stop_unit(struct oc_apple_audio *d, bool dispose)
{
    pthread_mutex_lock(&d->callbacks);
    bool running=d->running; d->running=false;
    pthread_mutex_unlock(&d->callbacks);
    int err=running ? os_result(d, AudioOutputUnitStop(d->unit)) : 0;
    if (err) d->faulted=true;
    if (dispose && d->unit) {
        int uninit=os_result(d, AudioUnitUninitialize(d->unit));
        int release=os_result(d, AudioComponentInstanceDispose(d->unit));
        if (!err) err=uninit ? uninit : release;
        if (!release) d->unit=NULL;
        else if (!d->quarantined) {
            /* Disposal failure leaves Apple's callback ownership unknown.
             * Keep its context alive, silent, and reject another installation
             * in this process instead of freeing memory beneath that unit. */
            d->quarantined=true; mem_ref(d); atomic_store(&unsafe_disposal,true);
        }
    }
    return err;
}

static int prepare_unit(struct oc_apple_audio *d)
{
    if (d->unit) return 0;
    AudioComponentDescription description={.componentType=kAudioUnitType_Output,
        .componentSubType=kAudioUnitSubType_VoiceProcessingIO,
        .componentManufacturer=kAudioUnitManufacturer_Apple};
    AudioComponent component=AudioComponentFindNext(NULL, &description);
    if (!component) return ENODEV;
    OSStatus status=AudioComponentInstanceNew(component, &d->unit);
    if (status) return os_result(d, status);
    UInt32 enabled=1, maximum=FRAME_LIMIT;
    AudioStreamBasicDescription format={.mSampleRate=RATE, .mFormatID=kAudioFormatLinearPCM,
        .mFormatFlags=kAudioFormatFlagIsSignedInteger|kAudioFormatFlagIsPacked|kAudioFormatFlagsNativeEndian,
        .mBytesPerPacket=2, .mFramesPerPacket=1, .mBytesPerFrame=2,
        .mChannelsPerFrame=1, .mBitsPerChannel=16};
    AURenderCallbackStruct output={render_output,d}, input={render_input,d};
#define SET(property,scope,bus,value) do { \
    status=AudioUnitSetProperty(d->unit,property,scope,bus,&value,sizeof(value)); \
    if (status) goto failed; \
} while (0)
    SET(kAudioOutputUnitProperty_EnableIO,kAudioUnitScope_Input,1,enabled);
    SET(kAudioOutputUnitProperty_EnableIO,kAudioUnitScope_Output,0,enabled);
    SET(kAudioUnitProperty_MaximumFramesPerSlice,kAudioUnitScope_Global,0,maximum);
    SET(kAudioUnitProperty_StreamFormat,kAudioUnitScope_Input,0,format);
    SET(kAudioUnitProperty_StreamFormat,kAudioUnitScope_Output,1,format);
    SET(kAudioUnitProperty_SetRenderCallback,kAudioUnitScope_Input,0,output);
    SET(kAudioOutputUnitProperty_SetInputCallback,kAudioUnitScope_Global,1,input);
#undef SET
    status=AudioUnitInitialize(d->unit);
    if (!status) return 0;
failed:
    os_result(d,status);
    stop_unit(d,true);
    return EIO;
}

static int update_unit(struct oc_apple_audio *d)
{
    if (!d->active || d->closed || (!d->has_source && !d->has_player))
        return stop_unit(d, !d->has_source && !d->has_player);
    if (d->faulted || d->quarantined) return EIO;
    int err=prepare_unit(d);
    if (err || d->running) return err;
    /* Start may immediately call back. Publish running first; failure revokes
     * it before returning and disposes the partially started instance. */
    pthread_mutex_lock(&d->callbacks); d->running=true; pthread_mutex_unlock(&d->callbacks);
    OSStatus status=AudioOutputUnitStart(d->unit);
    if (!status) return 0;
    os_result(d,status); stop_unit(d,true); return EIO;
}

static void detach(struct oc_apple_audio *d, bool source)
{
    pthread_mutex_lock(&d->control);
    pthread_mutex_lock(&d->callbacks);
    if (source) {d->read=NULL; d->read_arg=NULL; d->has_source=false;}
    else {d->write=NULL; d->write_arg=NULL; d->has_player=false;}
    pthread_mutex_unlock(&d->callbacks);
    update_unit(d);
    pthread_mutex_unlock(&d->control);
    mem_deref(d);
}
static void source_destroy(void *arg) {struct ausrc_st *s=arg; if(s->driver) detach(s->driver,true);}
static void player_destroy(void *arg) {struct auplay_st *s=arg; if(s->driver) detach(s->driver,false);}

static bool valid(int format, uint32_t rate, uint8_t channels, uint32_t ptime, const char *device)
{ return format==AUFMT_S16LE && rate==RATE && channels==1 && ptime==20 && !str_cmp(device,"default"); }
static void begin_binding(struct oc_apple_audio *d)
{
    if (d->has_source || d->has_player || d->faulted || d->quarantined) return;
    /* The previous unit was disposed after its last binding. Statistics and
     * clocks belong to this call, not all calls made by the connection. */
    atomic_store(&d->input_frames,0); atomic_store(&d->output_frames,0);
    atomic_store(&d->input_skipped,0); atomic_store(&d->output_skipped,0);
    atomic_store(&d->input_time,0); atomic_store(&d->output_time,0);
    atomic_store(&d->last_os_status,0);
}
static int source_alloc(struct ausrc_st **out,const struct ausrc *source,struct ausrc_prm *prm,
    const char *device,ausrc_read_h *read,ausrc_error_h *error,void *arg)
{
    (void)error;
    if (!out || !source || !prm || !read || !installed || !valid(prm->fmt,prm->srate,prm->ch,prm->ptime,device)) return EINVAL;
    struct oc_apple_audio *d=installed;
    struct ausrc_st *state=mem_zalloc(sizeof(*state),source_destroy);
    if (!state) return ENOMEM;
    pthread_mutex_lock(&d->control);
    int err=d->closed ? ECANCELED : d->has_source ? EBUSY : 0;
    if (!err) {
        begin_binding(d);
        state->driver=mem_ref(d);
        pthread_mutex_lock(&d->callbacks); d->read=read; d->read_arg=arg; d->has_source=true; pthread_mutex_unlock(&d->callbacks);
        err=update_unit(d);
    }
    pthread_mutex_unlock(&d->control);
    if (err) mem_deref(state); else *out=state;
    return err;
}
static int player_alloc(struct auplay_st **out,const struct auplay *player,struct auplay_prm *prm,
    const char *device,auplay_write_h *write,void *arg)
{
    if (!out || !player || !prm || !write || !installed || !valid(prm->fmt,prm->srate,prm->ch,prm->ptime,device)) return EINVAL;
    struct oc_apple_audio *d=installed;
    struct auplay_st *state=mem_zalloc(sizeof(*state),player_destroy);
    if (!state) return ENOMEM;
    pthread_mutex_lock(&d->control);
    int err=d->closed ? ECANCELED : d->has_player ? EBUSY : 0;
    if (!err) {
        begin_binding(d);
        state->driver=mem_ref(d);
        pthread_mutex_lock(&d->callbacks); d->write=write; d->write_arg=arg; d->has_player=true; pthread_mutex_unlock(&d->callbacks);
        err=update_unit(d);
    }
    pthread_mutex_unlock(&d->control);
    if (err) mem_deref(state); else *out=state;
    return err;
}
static void destroy(void *arg)
{
    struct oc_apple_audio *d=arg;
    if (d->callbacks_ready) pthread_mutex_destroy(&d->callbacks);
    if (d->control_ready) pthread_mutex_destroy(&d->control);
}
int oc_apple_audio_create(struct oc_apple_audio **out)
{
    if (!out) return EINVAL;
    *out=NULL;
    if (installed) return EBUSY;
    if (atomic_load(&unsafe_disposal)) return EIO;
    struct oc_apple_audio *d=mem_zalloc(sizeof(*d),destroy);
    if (!d) return ENOMEM;
    int err=pthread_mutex_init(&d->control,NULL);
    if (err) goto failed;
    d->control_ready=true;
    err=pthread_mutex_init(&d->callbacks,NULL);
    if (err) goto failed;
    d->callbacks_ready=true;
    atomic_init(&d->input_frames,0); atomic_init(&d->output_frames,0);
    atomic_init(&d->input_time,0); atomic_init(&d->output_time,0);
    atomic_init(&d->input_skipped,0); atomic_init(&d->output_skipped,0); atomic_init(&d->last_os_status,0);
    err=ausrc_register(&d->source,baresip_ausrcl(),"oc-voice",source_alloc);
    if (!err) err=auplay_register(&d->player,baresip_auplayl(),"oc-voice",player_alloc);
    if (err) goto failed;
    installed=d; *out=d; return 0;
failed:
    d->source=mem_deref(d->source); d->player=mem_deref(d->player); mem_deref(d); return err;
}
int oc_apple_audio_set_active(struct oc_apple_audio *d,bool active)
{
    if (!d) return EINVAL;
    pthread_mutex_lock(&d->control);
    int err=d->closed ? ECANCELED : 0;
    if (!err) {d->active=active; err=update_unit(d);}
    pthread_mutex_unlock(&d->control); return err;
}
int oc_apple_audio_observe(struct oc_apple_audio *d,struct oc_apple_audio_stats *out)
{
    if (!d || !out) return EINVAL;
    pthread_mutex_lock(&d->control);
    *out=(struct oc_apple_audio_stats){.input_frames=atomic_load(&d->input_frames),
        .output_frames=atomic_load(&d->output_frames),.input_skipped=atomic_load(&d->input_skipped),
        .output_skipped=atomic_load(&d->output_skipped),.last_os_status=atomic_load(&d->last_os_status),
        .active=d->active,.running=d->running,.closed=d->closed};
    pthread_mutex_unlock(&d->control); return 0;
}
int oc_apple_audio_close(struct oc_apple_audio *d)
{
    if (!d) return 0;
    pthread_mutex_lock(&d->control); d->closed=true; d->active=false;
    int err=stop_unit(d,true);
    pthread_mutex_lock(&d->callbacks); d->read=NULL; d->write=NULL; d->read_arg=NULL; d->write_arg=NULL; pthread_mutex_unlock(&d->callbacks);
    if (installed==d) installed=NULL;
    d->source=mem_deref(d->source); d->player=mem_deref(d->player);
    pthread_mutex_unlock(&d->control); mem_deref(d); return err;
}
