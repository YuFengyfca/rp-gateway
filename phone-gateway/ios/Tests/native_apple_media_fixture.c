/* Replace hardware endpoints only. Real production Apple driver, codec,
 * DTLS/SRTP, SIP and remote Echo remain in the path. No AudioToolbox linkage. */
#include "native_runtime_fixture.h"
#include <AudioToolbox/AudioToolbox.h>
#include <assert.h>
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <time.h>

struct fixture_unit {
    AURenderCallbackStruct input, output;
    pthread_t worker, owner;
    atomic_bool stop;
    bool initialized, started;
    unsigned properties, carry_count;
    uint64_t position;
    int16_t carry[160];
};
static pthread_mutex_t statistics_lock=PTHREAD_MUTEX_INITIALIZER;
static struct oc_runtime_hardware_stats statistics;
struct oc_runtime_hardware_stats oc_runtime_fixture_hardware_observe(void)
{
    pthread_mutex_lock(&statistics_lock);
    struct oc_runtime_hardware_stats result=statistics;
    pthread_mutex_unlock(&statistics_lock);return result;
}
static struct fixture_unit *checked(AudioUnit value) {assert(value);return (struct fixture_unit *)value;}
AudioComponent AudioComponentFindNext(AudioComponent previous,const AudioComponentDescription *d)
{
    assert(!previous && d->componentType==kAudioUnitType_Output && d->componentSubType==kAudioUnitSubType_VoiceProcessingIO);
    return (AudioComponent)(uintptr_t)1;
}
OSStatus AudioComponentInstanceNew(AudioComponent component,AudioComponentInstance *out)
{
    assert(component==(AudioComponent)(uintptr_t)1);
    struct fixture_unit *u=calloc(1,sizeof(*u));assert(u);
    u->owner=pthread_self();atomic_init(&u->stop,false);*out=(AudioComponentInstance)u;
    pthread_mutex_lock(&statistics_lock);statistics.created++;pthread_mutex_unlock(&statistics_lock);return 0;
}
OSStatus AudioUnitSetProperty(AudioUnit value,AudioUnitPropertyID property,AudioUnitScope scope,
    AudioUnitElement bus,const void *data,UInt32 size)
{
    struct fixture_unit *u=checked(value);assert(!u->initialized);
    if(property==kAudioOutputUnitProperty_EnableIO) {
        assert(size==sizeof(UInt32) && *(const UInt32 *)data==1);
        assert((scope==kAudioUnitScope_Input && bus==1)||(scope==kAudioUnitScope_Output && bus==0));
    } else if(property==kAudioUnitProperty_MaximumFramesPerSlice) {
        assert(scope==kAudioUnitScope_Global && bus==0 && *(const UInt32 *)data==4096);
    } else if(property==kAudioUnitProperty_StreamFormat) {
        const AudioStreamBasicDescription *f=data;
        assert(size==sizeof(*f) && f->mSampleRate==8000 && f->mChannelsPerFrame==1 && f->mBitsPerChannel==16 && f->mBytesPerFrame==2);
        assert((scope==kAudioUnitScope_Input && bus==0)||(scope==kAudioUnitScope_Output && bus==1));
    } else if(property==kAudioUnitProperty_SetRenderCallback) {
        assert(size==sizeof(u->output) && scope==kAudioUnitScope_Input && bus==0);u->output=*(const AURenderCallbackStruct *)data;
    } else {
        assert(size==sizeof(u->input) && property==kAudioOutputUnitProperty_SetInputCallback && scope==kAudioUnitScope_Global && bus==1);
        u->input=*(const AURenderCallbackStruct *)data;
    }
    u->properties++;return 0;
}
OSStatus AudioUnitInitialize(AudioUnit value)
{
    struct fixture_unit *u=checked(value);assert(u->properties==7 && u->input.inputProc && u->output.inputProc);
    u->initialized=true;return 0;
}
static void *callbacks(void *arg)
{
    struct fixture_unit *u=arg;
    unsigned iteration=0;
    const UInt32 sizes[]={80,240,160};
    while(!atomic_load(&u->stop)) {
        UInt32 count=sizes[iteration++%3];
        AudioUnitRenderActionFlags flags=0;
        AudioTimeStamp time={.mSampleTime=(Float64)u->position,.mFlags=kAudioTimeStampSampleTimeValid};
        assert(!u->input.inputProc(u->input.inputProcRefCon,&flags,&time,1,count,NULL));
        int16_t samples[240]={0};
        AudioBufferList data={.mNumberBuffers=1,.mBuffers={{.mNumberChannels=1,.mDataByteSize=count*2,.mData=samples}}};
        assert(!u->output.inputProc(u->output.inputProcRefCon,&flags,&time,0,count,&data));
        for(UInt32 i=0;i<count;i++) {
            u->carry[u->carry_count++]=samples[i];
            if(u->carry_count==160) {oc_runtime_fixture_samples(u->carry);u->carry_count=0;}
        }
        pthread_mutex_lock(&statistics_lock);
        statistics.input_callbacks++;statistics.output_callbacks++;
        statistics.input_frames+=count;statistics.output_frames+=count;
        statistics.variable_sizes|=1U<<(count==80?0:count==160?1:2);
        if(!pthread_equal(pthread_self(),u->owner)) statistics.off_owner_callbacks+=2;
        pthread_mutex_unlock(&statistics_lock);
        u->position+=count;
        struct timespec delay={.tv_nsec=(long)count*125000};
        while(nanosleep(&delay,&delay) && !atomic_load(&u->stop)) {}
    }
    return NULL;
}
OSStatus AudioOutputUnitStart(AudioUnit value)
{
    struct fixture_unit *u=checked(value);assert(u->initialized && !u->started);
    atomic_store(&u->stop,false);assert(!pthread_create(&u->worker,NULL,callbacks,u));u->started=true;
    pthread_mutex_lock(&statistics_lock);statistics.starts++;pthread_mutex_unlock(&statistics_lock);return 0;
}
OSStatus AudioOutputUnitStop(AudioUnit value)
{
    struct fixture_unit *u=checked(value);assert(u->started && !pthread_equal(pthread_self(),u->worker));
    atomic_store(&u->stop,true);assert(!pthread_join(u->worker,NULL));u->started=false;
    pthread_mutex_lock(&statistics_lock);statistics.stops++;pthread_mutex_unlock(&statistics_lock);return 0;
}
OSStatus AudioUnitUninitialize(AudioUnit value) {struct fixture_unit *u=checked(value);assert(!u->started);u->initialized=false;return 0;}
OSStatus AudioComponentInstanceDispose(AudioComponentInstance value)
{
    struct fixture_unit *u=checked((AudioUnit)value);assert(!u->started);free(u);
    pthread_mutex_lock(&statistics_lock);statistics.disposed++;pthread_mutex_unlock(&statistics_lock);return 0;
}
OSStatus AudioUnitRender(AudioUnit value,AudioUnitRenderActionFlags *flags,const AudioTimeStamp *time,
    UInt32 bus,UInt32 count,AudioBufferList *data)
{
    (void)flags;(void)time;struct fixture_unit *u=checked(value);
    assert(bus==1 && count<=240 && data->mNumberBuffers==1 && data->mBuffers[0].mDataByteSize==count*2);
    int16_t *samples=data->mBuffers[0].mData;
    for(UInt32 i=0;i<count;i++) samples[i]=(int16_t)(12000*sin(6.283185307179586*440*(u->position+i)/8000));
    return 0;
}
