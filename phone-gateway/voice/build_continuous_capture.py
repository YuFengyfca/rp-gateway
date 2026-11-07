#!/usr/bin/env python3
"""Build DIALING-to-ACTIVE capture; --startup-buffer matches current production.

Without that option this reconstructs the older continuous capture backend.
This builder never installs, deploys or calls a phone.
"""
import argparse,hashlib,json,subprocess
from pathlib import Path
from build_voice_pcm_play import export_asound
CORE_SHA='18ef4e8d4653c60d4fa4d82ef8426dd26165ff71547f5a3125dd38eddfcc5fda'
ADMISSION_SHA='6f68d7654cc4c2a3b75200f1307ce4e3a5b22547916730413a8649ea84967cb6'
WARM_GLOBALS='''static bool call_preparing, warm_active_verified, capture_stream_connected, warm_admission_active;
static uint64_t warm_active_at;
static unsigned warm_held_frames, warm_rearms, warm_active_frames;
static bool warm_fresh_reported;
static char warm_directory[192];
static int warm_try_active(void);
static int warm_rearm_pcm(int,uint64_t,unsigned long,unsigned long *,unsigned long *);
'''
WARM_FUNCTIONS=r'''
static int warm_admit(const char *directory,const char *attempt) {
    char path[256],text[1024];struct stat st;
    if(!preparing_directory(directory) || !preparing_directory("/data/local/tmp/original-sim-call.lock"))return -EPERM;
    const char *markers[]={"owner","early-capture-permit","early-capture-configured","warm-capture-permit"};
    for(unsigned i=0;i<4;i++) {
        snprintf(path,sizeof(path),"%s/%s",directory,markers[i]);
        if(preparing_private_text(path,text,sizeof(text)) || strcmp(text,attempt))return -EPERM;
    }
    if(preparing_private_text("/data/local/tmp/original-sim-call.lock/owner",text,sizeof(text)) || strcmp(text,attempt))return -EPERM;
    if(dump_text("/sys/module/original_sim_call/parameters/attempt_id",text,sizeof(text)) || strcmp(text,attempt))return -EPERM;
    snprintf(path,sizeof(path),"/data/user/0/com.callagent.gateway/files/native-call-assets/%s/stop",attempt);
    if(lstat(path,&st)==0 || errno!=ENOENT)return -ECANCELED;
    for(unsigned i=0;i<2;i++) {
        snprintf(path,sizeof(path),"/proc/asound/card0/pcm5%c/sub0/status",i?'p':'c');
        if(dump_text(path,text,sizeof(text)) || !preparing_running(text))return -EBUSY;
    }
    snprintf(path,sizeof(path),"%s/early-call-state.json",directory);
    if(preparing_private_text(path,text,sizeof(text)))return -ESTALE;
    warm_admission_active=false;
    if(!preparing_evidence(text,attempt,preparing_boot_ms())) {
        /* A fast answer may overtake preparation. An ACTIVE-labelled request
         * is only a hint; independently require the unchanged production
         * ACTIVE snapshot, freshness and endpoint gates before opening PCM. */
        if(!strstr(text,"\"phase\":\"ACTIVE\",") || !dump_cached_active(directory,attempt))return -ESTALE;
        warm_admission_active=true;
    }
    return dump_stop ? -EINTR:0;
}
static int warm_try_active(void) {
    char path[256],text[1024];struct stat st;
    if(warm_active_verified)return 1;
    snprintf(path,sizeof(path),"%s/capture-configured",warm_directory);
    if(lstat(path,&st))return errno==ENOENT ? 0:-errno;
    if(preparing_private_text(path,text,sizeof(text)) || strcmp(text,call_attempt))return -EPERM;
    if(!dump_cached_active(warm_directory,call_attempt))return -ESTALE;
    for(unsigned i=0;i<2;i++) {
        snprintf(path,sizeof(path),"/proc/asound/card0/pcm5%c/sub0/status",i?'p':'c');
        if(dump_text(path,text,sizeof(text)) || !preparing_running(text))return -EBUSY;
    }
    int socket_error=dump_stream_open(call_attempt);if(socket_error)return socket_error;
    warm_active_at=dump_now();if(warm_active_at==UINT64_MAX)return -EIO;
    warm_active_verified=true;
    printf("{\"phase\":\"native-capture-warm-active-verified\",\"uptimeMs\":%llu,\"heldFrames\":%u}\n",(unsigned long long)warm_active_at,warm_held_frames);fflush(stdout);
    return 1;
}
static int warm_rearm_pcm(int fd,uint64_t until,unsigned long boundary,unsigned long *app,unsigned long *last_hw) {
    char path[256],text[1024];struct stat st;struct snd_pcm_sync_ptr sync;bool accepted;int ret;
    snprintf(path,sizeof(path),"/data/user/0/com.callagent.gateway/files/native-call-assets/%s/stop",call_attempt);
    if(lstat(path,&st)==0 || errno!=ENOENT)return -ECANCELED;
    if(!dump_cached_active(warm_directory,call_attempt))return -ESTALE;
    for(unsigned i=0;i<2;i++) {
        snprintf(path,sizeof(path),"/proc/asound/card0/pcm5%c/sub0/status",i?'p':'c');
        if(dump_text(path,text,sizeof(text)) || !preparing_running(text))return -EBUSY;
    }
    ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_DROP,NULL,until,&accepted);if(ret)return ret;
    ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_PREPARE,NULL,until,&accepted);if(ret)return ret;
    memset(&sync,0,sizeof(sync));sync.flags=SNDRV_PCM_SYNC_PTR_APPL|SNDRV_PCM_SYNC_PTR_AVAIL_MIN;
    ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_SYNC_PTR,&sync,until,&accepted);if(ret)return ret;
    if(sync.s.status.state!=SNDRV_PCM_STATE_PREPARED || sync.c.control.appl_ptr>=boundary || sync.s.status.hw_ptr>=boundary)return -EIO;
    *app=sync.c.control.appl_ptr;*last_hw=sync.s.status.hw_ptr;
    ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_START,NULL,until,&accepted);if(ret)return ret;
    ++warm_rearms;
    printf("{\"phase\":\"native-capture-warm-dma-rearmed\",\"uptimeMs\":%llu,\"rearms\":%u,\"uninterruptedCapture\":false}\n",(unsigned long long)dump_now(),warm_rearms);fflush(stdout);
    return 0;
}

'''
def derive(core,admission,*,experimental_dma_rearm=False):
    assert hashlib.sha256(core.encode()).hexdigest()==CORE_SHA
    assert hashlib.sha256(admission.encode()).hexdigest()==ADMISSION_SHA
    # The rearm candidate failed on the device and was followed by an unexplained
    # reboot. Keep its reproducible source, but exclude it from default builds.
    assert isinstance(experimental_dma_rearm,bool)
    warm_globals=WARM_GLOBALS;warm_functions=WARM_FUNCTIONS
    if not experimental_dma_rearm:
        warm_globals=warm_globals.replace(', warm_rearms','').replace('static int warm_rearm_pcm(int,uint64_t,unsigned long,unsigned long *,unsigned long *);\n','')
        warm_functions=warm_functions[:warm_functions.index('static int warm_rearm_pcm(')]
    core=core.replace('static unsigned call_capture_seconds = VOICE_PROFILE_STREAM_SECONDS;',warm_globals+'static unsigned call_capture_seconds = VOICE_PROFILE_STREAM_SECONDS;')
    pure=admission[admission.index('static bool preparing_nonce('):admission.index('static void preparing_signal(')]
    anchor='int main(int argc,char **argv) {';assert core.count(anchor)==1
    core=core.replace(anchor,pure+warm_functions+'\n#include \"native_marker_publish.c\"\n'+anchor)
    anchor='    if(argc==2 && !strcmp(argv[1],\"--build-info\")) {'
    assert anchor in core
    core=core.replace(anchor,'    if(argc>=4 && !strcmp(argv[1],\"--publish-markers\"))return marker_publish(argc-3,argv+3,argv[2]);\n'+anchor)
    # A warm candidate is admitted only by explicit root-owned preparation markers.
    anchor='''#ifdef ORIGINAL_SIM_CALL_SESSION
    if(!dump_cached_active(directory,argv[2])) {'''
    replacement='''#ifdef ORIGINAL_SIM_CALL_SESSION
    snprintf(path,sizeof(path),"%s/warm-capture-permit",directory);
    if(!lstat(path,&st)) {
        int gate=warm_admit(directory,argv[2]);if(gate){ret=gate;goto done;}
        call_preparing=true;snprintf(warm_directory,sizeof(warm_directory),"%s",directory);
        printf("{\\"phase\\":\\"native-capture-warm-admitted\\",\\"admissionState\\":\\"%s\\",\\"uptimeMs\\":%llu}\\n",warm_admission_active?"ACTIVE":"DIALING",(unsigned long long)dump_now());fflush(stdout);
    }else if(errno!=ENOENT)goto done;
    if(!call_preparing && !dump_cached_active(directory,argv[2])) {'''
    assert anchor in core;core=core.replace(anchor,replacement)
    anchor='''    printf("{\\"phase\\":\\"native-capture-active-verified\\",\\"uptimeMs\\":%llu}\\n",(unsigned long long)dump_now());fflush(stdout);
    {int gate_result=dump_wait_configured(directory,argv[2]);if(gate_result){ret=gate_result;goto done;}}
    printf("{\\"phase\\":\\"native-capture-configured-verified\\",\\"uptimeMs\\":%llu}\\n",(unsigned long long)dump_now());fflush(stdout);'''
    assert anchor in core;core=core.replace(anchor,'    if(!call_preparing) {\n'+anchor+'\n    }')
    anchor='    fd=open(DUMP_NODE,O_RDWR|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW);'
    assert core.count(anchor)==1;core=core.replace(anchor,'    if(call_preparing){int gate=warm_admit(directory,argv[2]);if(gate){ret=gate;goto done;}}\n'+anchor)
    core=core.replace('    snprintf(path,sizeof(path),"%s/capture.claimed",directory);','    snprintf(path,sizeof(path),"%s/%s",directory,call_preparing?"warm-capture.claimed":"capture.claimed");')
    socket_call='int error=dump_stream_open(argv[2]);if(error){ret=error;goto done;}'
    assert socket_call in core
    core=core.replace(socket_call,'if(!call_preparing){'+socket_call+'}')
    anchor='    if(getsockopt(stream_fd,SOL_SOCKET,SO_PEERCRED,&peer,&size)<0)return -errno;'
    assert anchor in core
    core=core.replace(anchor,'    capture_stream_connected=true;\n'+anchor)
    # The modem/DSP can pause DMA while switching from ringing to ACTIVE.
    # Recheck the control plane on every bounded loop, independently of frames;
    # otherwise the playback client and a starved capture wait on each other.
    anchor='        if(now==UINT64_MAX){ret=-EIO;goto out;}'
    assert core.count(anchor)==1
    core=core.replace(anchor,anchor+'\n        if(call_preparing && !warm_active_verified) {\n            int gate=warm_try_active();if(gate<0){ret=gate;goto out;}\n        }')
    # Passive hardware progress timestamps distinguish a route reset from a
    # control-plane wait without reopening PCM or collecting sample payloads.
    core=core.replace('    unsigned long app=0,last_hw=0;','    unsigned long app=0,last_hw=0;\n    uint64_t warm_last_advance_ms=0;bool warm_stalled=false;unsigned warm_progress_events=0;')
    core=core.replace('    bin_started=capture_begin;until=begin+DUMP_TOTAL_MS;','    warm_last_advance_ms=capture_begin;\n    bin_started=capture_begin;until=begin+DUMP_TOTAL_MS;')
    stalled='        if(call_preparing && !warm_stalled && warm_progress_events<4 && now>=warm_last_advance_ms && now-warm_last_advance_ms>=80U) {\n            warm_stalled=true;++warm_progress_events;\n            printf("{\\"phase\\":\\"native-capture-hardware-stalled\\",\\"uptimeMs\\":%llu,\\"lastAdvanceUptimeMs\\":%llu,\\"frames\\":%u}\\n",(unsigned long long)now,(unsigned long long)warm_last_advance_ms,report->frames);fflush(stdout);\n        }\n'
    anchor='        while(report->bins<DUMP_BINS && now>=capture_begin+(report->bins+1)*1000U) {'
    assert core.count(anchor)==1;core=core.replace(anchor,stalled+anchor)
    resumed='            if(hwptr!=last_hw) {\n                if(call_preparing && warm_stalled) {\n                    printf("{\\"phase\\":\\"native-capture-hardware-resumed\\",\\"uptimeMs\\":%llu,\\"lastAdvanceUptimeMs\\":%llu}\\n",(unsigned long long)now,(unsigned long long)warm_last_advance_ms);fflush(stdout);\n                }\n                warm_stalled=false;warm_last_advance_ms=now;'
    core=core.replace('            if(hwptr!=last_hw) {',resumed)
    if experimental_dma_rearm:
        core=core.replace('    unsigned long app=0,last_hw=0;','    unsigned long app=0,last_hw=0;\n    uint64_t last_progress_ms=0;bool warm_rearm_attempted=false;')
        core=core.replace('    bin_started=capture_begin;until=begin+DUMP_TOTAL_MS;','    bin_started=capture_begin;last_progress_ms=capture_begin;until=begin+DUMP_TOTAL_MS;')
        rearm_gate='        if(call_preparing && warm_active_verified && !warm_rearm_attempted && now>=warm_active_at &&\n           now-warm_active_at<=1000U && now>=last_progress_ms && now-last_progress_ms>=80U) {\n            warm_rearm_attempted=true;\n            report->stage="warm-dma-rearm";\n            ret=warm_rearm_pcm(fd,until,sw.boundary,&app,&last_hw);if(ret)goto out;\n            last_progress_ms=dump_now();if(last_progress_ms==UINT64_MAX){ret=-EIO;goto out;}\n        }\n'
        anchor='        while(report->bins<DUMP_BINS && now>=capture_begin+(report->bins+1)*1000U) {'
        assert core.count(anchor)==1;core=core.replace(anchor,rearm_gate+anchor)
        core=core.replace('            if(hwptr!=last_hw) {','            if(hwptr!=last_hw) {\n                last_progress_ms=now;')
    # Hardware acquisition remains continuous. Nothing enters the App socket
    # before the independent ACTIVE/configuration gate, including synthetic zero.
    anchor='''        if(frames) {
#ifdef ORIGINAL_SIM_CALL_SESSION
            if(!call_forwarding_ready) {'''
    replacement='''        if(frames) {
            bool allow_stream=true;
#ifdef ORIGINAL_SIM_CALL_SESSION
            if(call_preparing && !warm_active_verified) {
                allow_stream=false;
                if(!allow_stream) {
                    warm_held_frames+=frames;
                    if(now<capture_begin || now-capture_begin>=65000U){ret=-ETIMEDOUT;goto out;}
                    memset(samples,0,frames*DUMP_FRAME_BYTES);
                }
            }
            if(call_preparing && warm_active_verified && !warm_fresh_reported) {
                if(frames>=DUMP_PERIOD-warm_active_frames)warm_active_frames=DUMP_PERIOD;
                else warm_active_frames+=frames;
                if(warm_active_frames==DUMP_PERIOD) {
                    warm_fresh_reported=true;
                    printf("{\\\"phase\\\":\\\"native-capture-warm-fresh-after-active\\\",\\\"uptimeMs\\\":%llu,\\\"newFrames\\\":%u}\\n",(unsigned long long)now,warm_active_frames);fflush(stdout);
                }
            }
            if(allow_stream && !call_forwarding_ready) {'''
    assert anchor in core;core=core.replace(anchor,replacement)
    core=core.replace('if(dump_now()>=capture_begin+10000U)', 'if(dump_now()>=(call_preparing?warm_active_at:capture_begin)+10000U)')
    anchor='if(stream_fd>=0 && (ret=dump_stream_write(samples,frames*DUMP_FRAME_BYTES,until)))';assert anchor in core
    core=core.replace(anchor,'if(allow_stream && stream_fd>=0 && (ret=dump_stream_write(samples,frames*DUMP_FRAME_BYTES,until)))')
    core=core.replace('    alarm(0);\n    printf("{\\"phase\\":\\"native-dump-finished', '    alarm(0);\n    printf("{\\"phase\\":\\"native-capture-warm-summary\\",\\"preparing\\":%s,\\"heldFrames\\":%u,\\"activeVerified\\":%s,\\"socketConnected\\":%s,\\"rawSaved\\":false}\\n",call_preparing?"true":"false",warm_held_frames,warm_active_verified?"true":"false",capture_stream_connected?"true":"false");\n    printf("{\\"phase\\":\\"native-dump-finished')
    return core

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('kernel-source','unifdef','zig','build-dir'):p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--experimental-warm-dma-rearm',action='store_true',help='Failed device trial; diagnostic reconstruction only')
    p.add_argument('--startup-buffer','--experimental-startup-buffer',dest='experimental_startup_buffer',action='store_true',help='Current RAM buffer and confirmed-media protocol; old option retained as an alias')
    a=p.parse_args();root=Path(__file__).resolve().parent;out=a.build_dir.resolve();out.mkdir(parents=True,exist_ok=True)
    if a.experimental_startup_buffer and a.experimental_warm_dma_rearm:p.error('Rejected DMA rearm is not part of the startup-buffer candidate')
    source=derive((root/'native_dump_capture.c').read_text(),(root/'preparing_capture.c').read_text(),experimental_dma_rearm=a.experimental_warm_dma_rearm)
    if a.experimental_startup_buffer:source=derive_startup_buffer(source)
    generated=out/'continuous_capture.c';generated.write_text(source)
    header=out/'include/sound/asound.h';header.parent.mkdir(parents=True,exist_ok=True);header.write_text(export_asound(a.kernel_source/'include/uapi/sound/asound.h',a.unifdef))
    binary=out/'voice_call_capture';cmd=[str(a.zig.resolve()),'cc','-target','aarch64-linux-musl','-static','-O2','-g','-Wall','-Wextra','-Werror','-DORIGINAL_SIM_DUMP_IRQ_CAPTURE','-DORIGINAL_SIM_DUMP_STREAM','-DORIGINAL_SIM_CALL_SESSION','-I'+str(root),'-I'+str(out/'include'),str(generated),'-lm','-o',str(binary)]
    commands=[cmd]
    if a.experimental_startup_buffer:
        import shutil
        from build_startup_audio import build
        built=build(out/'startup-buffer',generated,'android',a.zig,extra_cflags=tuple(cmd[cmd.index('-DORIGINAL_SIM_DUMP_IRQ_CAPTURE'):cmd.index(str(generated))]))
        shutil.copyfile(built,binary)
        commands=json.loads((out/'startup-buffer/build-evidence.json').read_text())['commands']
    else:subprocess.run(cmd,check=True)
    includes=['native_marker_publish.c','voice_session_limits.h','voice_pcm_socket.h']
    if a.experimental_startup_buffer:includes+=['startup_media_release.h','startup_audio_buffer.h','startup_audio_buffer.c','startup_audio_tempo.h','startup_audio_tempo.cpp']
    evidence=dict(sourceSha256=hashlib.sha256(source.encode()).hexdigest(),binarySha256=hashlib.sha256(binary.read_bytes()).hexdigest(),productionCoreSha256=CORE_SHA,admissionSourceSha256=ADMISSION_SHA,markerSourceSha256=hashlib.sha256((root/'native_marker_publish.c').read_bytes()).hexdigest(),command=commands[-1],commands=commands,sourceIncludesSha256={name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in includes},phoneExecuted=False,rawAudioSaved=False,initialFramesPreserved=False,experimentalDmaRearm=a.experimental_warm_dma_rearm,startupBufferEnabled=a.experimental_startup_buffer,deviceMediaVerified=False)
    (out/'build-evidence.json').write_text(json.dumps(evidence,indent=2)+'\n');print(json.dumps(evidence))
def derive_startup_buffer(source):
    """Add optional buffering without changing any default admission or routes."""
    anchor='#include "voice_session_limits.h"';assert source.count(anchor)==1
    source=source.replace(anchor,anchor+'\n#include "startup_audio_buffer.h"\nstatic int startup_release_gate(struct startup_audio_buffer *);\nstatic uint64_t preparing_boot_ms(void);')
    anchor='    int16_t samples[DUMP_PERIOD*DUMP_CHANNELS];';assert source.count(anchor)==1
    source=source.replace(anchor,anchor+'\n    struct startup_audio_buffer *startup=NULL;bool startup_released=false,startup_signal_reported=false;uint64_t startup_wait_since=0;')
    anchor='    memset(report,0,sizeof(*report));memset(samples,0,sizeof(samples));';assert source.count(anchor)==1
    source=source.replace(anchor,anchor+'\n    startup=startup_audio_create();if(!startup){ret=-ENOMEM;goto out;}')
    anchor='        if(frames) {\n            bool allow_stream=true;';assert source.count(anchor)==1
    source=source.replace(anchor,'''        if(frames) {
            if(!startup_signal_reported)for(unsigned channel_sample=0;channel_sample<frames*DUMP_CHANNELS;channel_sample++)if(samples[channel_sample]) {
                startup_signal_reported=true;
                printf("{\\"phase\\":\\"native-startup-first-input-signal\\",\\"observedBootMs\\":%llu,\\"observedMonotonicMs\\":%llu,\\"sampleIndexInBlock\\":%u,\\"activeVerified\\":%s,\\"forwardingReady\\":%s,\\"mediaReleased\\":%s}\\n",
                    (unsigned long long)preparing_boot_ms(),(unsigned long long)now,channel_sample/DUMP_CHANNELS,
                    (!call_preparing || warm_active_verified)?"true":"false",call_forwarding_ready?"true":"false",startup_released?"true":"false");
                fflush(stdout);break;
            }
            ret=startup_audio_push(startup,samples,frames);if(ret)goto out;
            bool allow_stream=true;''')
    anchor='#ifdef ORIGINAL_SIM_DUMP_STREAM\n            if(allow_stream && stream_fd>=0';assert source.count(anchor)==1
    # Do not tie SIP confirmation/cancellation timeouts to new DMA frames.
    # A control gate must still advance or fail when hardware stops producing.
    start=source.index('            if(allow_stream && !call_forwarding_ready) {')
    end=source.index('\n#endif',start)
    source=source[:start]+source[end:]
    release='''        if(!call_forwarding_ready && (!call_preparing || warm_active_verified)) {
            int ready=dump_call_ready();if(ready<0){ret=ready;goto out;}
            if(ready) {
                call_forwarding_ready=true;
                printf("{\\"phase\\":\\"native-call-forwarding-ready\\",\\"uptimeMs\\":%llu}\\n",(unsigned long long)now);fflush(stdout);
            } else if(now>=(call_preparing?warm_active_at:capture_begin)+10000U){ret=-ETIMEDOUT;goto out;}
        }
        if(call_forwarding_ready && !startup_released) {
                if(!startup_wait_since)startup_wait_since=now;
                int gate=startup_release_gate(startup);if(gate<0){ret=gate;goto out;}
                if(gate)startup_released=true;
                else if(now<startup_wait_since || now-startup_wait_since>=10000U){ret=-ETIMEDOUT;goto out;}
        }
'''
    source=source.replace(anchor,'            ret=startup_audio_take(startup,samples,frames,startup_released?1:0);if(ret<0)goto out;\n            ret=0;\n'+anchor)
    anchor='        if(now==UINT64_MAX){ret=-EIO;goto out;}';assert source.count(anchor)==1
    source=source.replace(anchor,anchor+'\n'+release)
    anchor='    return ret ? ret : report->cleanup_error;';assert source.count(anchor)==1
    report='''    if(startup) {
        struct startup_audio_stats buffered;
        if(!startup_audio_get_stats(startup,&buffered)) {
            printf("{\\"phase\\":\\"native-startup-buffer-summary\\",\\"inputFrames\\":%llu,\\"outputFrames\\":%llu,\\"overwrittenFrames\\":%llu,\\"trimmedFrames\\":%llu,\\"boundaryTrimmedFrames\\":%llu,\\"waitingFrames\\":%llu,\\"queuedFrames\\":%u,\\"released\\":%s,\\"steady\\":%s,\\"bypassed\\":%s,\\"failure\\":%d,\\"rawSaved\\":false}\\n",
                (unsigned long long)buffered.input_frames,(unsigned long long)buffered.output_frames,
                (unsigned long long)buffered.overwritten_frames,(unsigned long long)buffered.trimmed_frames,
                (unsigned long long)buffered.boundary_trimmed_frames,(unsigned long long)buffered.waiting_frames,
                buffered.queued_frames,buffered.released?"true":"false",buffered.steady?"true":"false",buffered.bypassed?"true":"false",buffered.failure);
            fflush(stdout);
        }
        startup_audio_destroy(startup);
    }
'''
    source=source.replace(anchor,report+anchor)
    anchor='#include "native_marker_publish.c"';assert source.count(anchor)==1
    source=source.replace(anchor,anchor+'\n#include "startup_media_release.h"')
    return source

if __name__=='__main__':main()
