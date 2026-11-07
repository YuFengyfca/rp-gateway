/* This executable replaces only the Apple AudioUnit calls. The production
 * driver and Baresip registration/allocation/lifetime code are compiled intact.
 * It never loads an AudioUnit component or opens a physical audio device. */
#include "../NativeAppleAudio.h"
#include "native_apple_audio_checks.h"
#include <AudioToolbox/AudioToolbox.h>
#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

struct fake_unit { AURenderCallbackStruct input,output; bool initialized,started; unsigned properties; };
static struct fake_unit *unit;
static unsigned api_step,fail_step,created,disposed,starts,stops;
static bool fail_stop,fail_dispose,fail_render;
static atomic_uint read_calls,write_calls;
static pthread_mutex_t gate=PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed=PTHREAD_COND_INITIALIZER;
static bool block_read,read_entered,release_read;
static bool fails(void) {return ++api_step==fail_step;}
static struct fake_unit *checked(AudioUnit value) {assert(value==(AudioUnit)unit && unit);return unit;}

AudioComponent AudioComponentFindNext(AudioComponent previous,const AudioComponentDescription *d)
{
    assert(!previous && d->componentType==kAudioUnitType_Output && d->componentSubType==kAudioUnitSubType_VoiceProcessingIO);
    return fails() ? NULL : (AudioComponent)(uintptr_t)1;
}
OSStatus AudioComponentInstanceNew(AudioComponent component,AudioComponentInstance *out)
{
    assert(component==(AudioComponent)(uintptr_t)1 && !unit);
    if(fails()) return -700;
    unit=calloc(1,sizeof(*unit));assert(unit);*out=(AudioComponentInstance)unit;created++;return 0;
}
OSStatus AudioUnitSetProperty(AudioUnit value,AudioUnitPropertyID property,AudioUnitScope scope,
    AudioUnitElement bus,const void *data,UInt32 size)
{
    struct fake_unit *u=checked(value);assert(!u->initialized);
    if(fails()) return -701;
    if(property==kAudioOutputUnitProperty_EnableIO) {
        assert(size==sizeof(UInt32) && *(const UInt32 *)data==1);
        assert((scope==kAudioUnitScope_Input && bus==1)||(scope==kAudioUnitScope_Output && bus==0));
    }
    else if(property==kAudioUnitProperty_MaximumFramesPerSlice) {
        assert(scope==kAudioUnitScope_Global && bus==0 && *(const UInt32 *)data==4096);
    }
    else if(property==kAudioUnitProperty_StreamFormat) {
        const AudioStreamBasicDescription *f=data;
        assert(size==sizeof(*f) && f->mSampleRate==8000 && f->mChannelsPerFrame==1 && f->mBitsPerChannel==16 && f->mBytesPerFrame==2);
        assert((scope==kAudioUnitScope_Input && bus==0)||(scope==kAudioUnitScope_Output && bus==1));
    }
    else if(property==kAudioUnitProperty_SetRenderCallback) {
        assert(scope==kAudioUnitScope_Input && bus==0);u->output=*(const AURenderCallbackStruct *)data;
    }
    else {
        assert(property==kAudioOutputUnitProperty_SetInputCallback && scope==kAudioUnitScope_Global && bus==1);
        u->input=*(const AURenderCallbackStruct *)data;
    }
    u->properties++;return 0;
}
OSStatus AudioUnitInitialize(AudioUnit value)
{
    struct fake_unit *u=checked(value);assert(u->properties==7 && u->input.inputProc && u->output.inputProc);
    if(fails()) return -702;
    u->initialized=true;return 0;
}
OSStatus AudioOutputUnitStart(AudioUnit value)
{
    struct fake_unit *u=checked(value);assert(u->initialized && !u->started);
    if(fails()) return -703;
    u->started=true;starts++;return 0;
}
OSStatus AudioOutputUnitStop(AudioUnit value)
{
    struct fake_unit *u=checked(value);stops++;
    if(fail_stop) return -704;
    u->started=false;return 0;
}
OSStatus AudioUnitUninitialize(AudioUnit value) {checked(value)->initialized=false;return 0;}
OSStatus AudioComponentInstanceDispose(AudioComponentInstance value)
{
    checked((AudioUnit)value);
    if(fail_dispose) return -705;
    free(unit);unit=NULL;disposed++;return 0;
}
OSStatus AudioUnitRender(AudioUnit value,AudioUnitRenderActionFlags *flags,const AudioTimeStamp *time,
    UInt32 bus,UInt32 count,AudioBufferList *data)
{
    (void)flags;(void)time;checked(value);assert(bus==1 && count<=4096 && data->mNumberBuffers==1);
    if(fail_render) return -706;
    int16_t *samples=data->mBuffers[0].mData;for(UInt32 n=0;n<count;n++) samples[n]=1234;
    return 0;
}
static void read_frame(struct auframe *frame,void *arg)
{
    assert(arg==(void *)(uintptr_t)11 && frame->fmt==AUFMT_S16LE && frame->srate==8000 && frame->ch==1 && frame->sampc==160);
    for(size_t n=0;n<frame->sampc;n++) assert(((int16_t *)frame->sampv)[n]==1234);
    atomic_fetch_add(&read_calls,1);
    pthread_mutex_lock(&gate);
    if(block_read) {read_entered=true;pthread_cond_broadcast(&changed);while(!release_read) pthread_cond_wait(&changed,&gate);}
    pthread_mutex_unlock(&gate);
}
static void write_frame(struct auframe *frame,void *arg)
{
    assert(arg==(void *)(uintptr_t)12 && frame->sampc==160 && frame->fmt==AUFMT_S16LE);
    int16_t *samples=frame->sampv;for(size_t n=0;n<frame->sampc;n++) samples[n]=2345;
    atomic_fetch_add(&write_calls,1);
}
static int bind_source(struct ausrc_st **out)
{
    struct ausrc_prm p={.srate=8000,.ch=1,.ptime=20,.fmt=AUFMT_S16LE};
    return ausrc_alloc(out,baresip_ausrcl(),"oc-voice",&p,"default",read_frame,NULL,(void *)(uintptr_t)11);
}
static int bind_player(struct auplay_st **out)
{
    struct auplay_prm p={.srate=8000,.ch=1,.ptime=20,.fmt=AUFMT_S16LE};
    return auplay_alloc(out,baresip_auplayl(),"oc-voice",&p,"default",write_frame,(void *)(uintptr_t)12);
}
static OSStatus input_tick(void)
{
    AudioUnitRenderActionFlags flags=0;AudioTimeStamp time={0};
    return unit->input.inputProc(unit->input.inputProcRefCon,&flags,&time,1,160,NULL);
}
static void output_tick(bool audible)
{
    int16_t samples[160];memset(samples,0x7f,sizeof(samples));
    AudioBufferList data={.mNumberBuffers=1,.mBuffers={{.mNumberChannels=1,.mDataByteSize=sizeof(samples),.mData=samples}}};
    AudioUnitRenderActionFlags flags=0;AudioTimeStamp time={0};
    assert(!unit->output.inputProc(unit->output.inputProcRefCon,&flags,&time,0,160,&data));
    for(unsigned n=0;n<160;n++) assert(samples[n]==(audible ? 2345 : 0));
}
static void *blocked_input(void *unused) {(void)unused;assert(!input_tick());return NULL;}
static void *unblock_input(void *unused)
{
    (void)unused;usleep(20000);pthread_mutex_lock(&gate);release_read=true;pthread_cond_broadcast(&changed);pthread_mutex_unlock(&gate);return NULL;
}
static void check_duplex_lifecycle(void)
{
    struct oc_apple_audio *d=NULL,*duplicate=NULL;struct ausrc_st *source=NULL,*other=NULL;struct auplay_st *player=NULL;
    assert(!oc_apple_audio_create(&d));assert(oc_apple_audio_create(&duplicate)==EBUSY && !duplicate);
    assert(!bind_source(&source) && !bind_player(&player));assert(!unit && !created);
    assert(bind_source(&other)==EBUSY && !other);
    assert(!oc_apple_audio_set_active(d,true) && created==1 && starts==1);
    assert(!input_tick());output_tick(true);assert(atomic_load(&read_calls)==1 && atomic_load(&write_calls)==1);
    fail_render=true;assert(input_tick()==-706);fail_render=false;
    struct oc_apple_audio_stats s;assert(!oc_apple_audio_observe(d,&s) && s.input_frames==160 && s.output_frames==160 && s.last_os_status==-706);
    assert(!oc_apple_audio_set_active(d,false));assert(!input_tick());output_tick(false);
    assert(atomic_load(&read_calls)==1 && atomic_load(&write_calls)==1);
    assert(!oc_apple_audio_set_active(d,true) && created==1 && starts==2);output_tick(true);
    block_read=true;pthread_t input,releaser;assert(!pthread_create(&input,NULL,blocked_input,NULL));
    pthread_mutex_lock(&gate);while(!read_entered) pthread_cond_wait(&changed,&gate);pthread_mutex_unlock(&gate);
    /* Output must produce silence instead of waiting behind input callback. */
    output_tick(false);
    assert(!pthread_create(&releaser,NULL,unblock_input,NULL));source=mem_deref(source);
    pthread_join(input,NULL);pthread_join(releaser,NULL);assert(unit && disposed==0);output_tick(true);
    player=mem_deref(player);assert(!unit && created==disposed);
    assert(!bind_source(&source) && unit && created==2);
    assert(!oc_apple_audio_observe(d,&s) && s.input_frames==0 && s.output_frames==0 && s.last_os_status==0);
    assert(!oc_apple_audio_close(d) && !unit);
    /* Old SDK state may be released after its driver was closed. It must not
     * unregister or stop the replacement driver's unit. */
    struct oc_apple_audio *next=NULL;struct auplay_st *next_player=NULL;
    assert(!oc_apple_audio_create(&next));assert(!oc_apple_audio_set_active(next,true));assert(!bind_player(&next_player));
    unsigned before=disposed;source=mem_deref(source);assert(disposed==before && unit);output_tick(true);
    next_player=mem_deref(next_player);assert(!oc_apple_audio_close(next));assert(!unit && created==disposed);
}
#ifndef OC_APPLE_AUDIO_SWIFT_CHECK
int main(int argc,char **argv)
{
    assert(!libre_init());assert(!baresip_init(conf_config()));
    if(argc>1) {
        struct oc_apple_audio *d=NULL;struct ausrc_st *source=NULL;assert(!oc_apple_audio_create(&d));
        assert(!oc_apple_audio_set_active(d,true));
        if(!strcmp(argv[1],"dispose")) {
            assert(!bind_source(&source));fail_dispose=true;assert(oc_apple_audio_close(d)==EIO);
            source=mem_deref(source);struct oc_apple_audio *next=NULL;assert(oc_apple_audio_create(&next)==EIO && !next);
            /* Deliberate quarantine: OS ownership unknown, context retained. */
        }
        else if(!strcmp(argv[1],"stop")) {
            assert(!bind_source(&source));fail_stop=true;assert(oc_apple_audio_set_active(d,false)==EIO);
            assert(oc_apple_audio_set_active(d,true)==EIO);fail_stop=false;
            source=mem_deref(source);assert(!oc_apple_audio_close(d));assert(!unit);
        }
        else {
            fail_step=(unsigned)strtoul(argv[1],NULL,10);assert(fail_step>=1 && fail_step<=11);
            int err=bind_source(&source);assert(err && !source && !unit);assert(!oc_apple_audio_close(d));
            fail_step=0;assert(!oc_apple_audio_create(&d));assert(!oc_apple_audio_set_active(d,true));assert(!bind_source(&source));
            source=mem_deref(source);assert(!oc_apple_audio_close(d));assert(created==disposed);
        }
    }
    else check_duplex_lifecycle();
    baresip_close();libre_close();
    printf("{\"passed\":true,\"case\":\"%s\",\"physicalAudioOpened\":false,\"productionDriverCompiled\":true,\"created\":%u,\"disposed\":%u}\n",argc>1 ? argv[1] : "duplex-lifecycle",created,disposed);
    return 0;
}
#else
static struct ausrc_st *swift_source;
static struct auplay_st *swift_player;
void oc_apple_fixture_initialize(void) {assert(!libre_init());assert(!baresip_init(conf_config()));}
void oc_apple_fixture_bind(void) {assert(!bind_source(&swift_source));assert(!bind_player(&swift_player));}
void oc_apple_fixture_tick(bool active) {assert(!input_tick());output_tick(active);}
void oc_apple_fixture_fail_dispose(void) {fail_dispose=true;}
void oc_apple_fixture_release(void) {swift_source=mem_deref(swift_source);swift_player=mem_deref(swift_player);}
void oc_apple_fixture_finish(void) {baresip_close();libre_close();}
#endif
