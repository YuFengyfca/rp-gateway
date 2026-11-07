// SPDX-License-Identifier: GPL-2.0
/* Fixed existing UD710 PCM16 energy diagnostic. No playback or raw output.
 * Preparing this program is not permission to run its explicit capture mode.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <sound/asound.h>
#include "voice_session_limits.h"
#ifdef ORIGINAL_SIM_CALL_SESSION
#if !defined(ORIGINAL_SIM_DUMP_IRQ_CAPTURE) || !defined(ORIGINAL_SIM_DUMP_STREAM)
#error Call capture requires the fixed PCM16 IRQ socket profile
#endif
static unsigned call_capture_seconds = VOICE_PROFILE_STREAM_SECONDS;
static char call_ready_path[192],call_attempt[33],call_probe_path[192];
static bool call_forwarding_ready;
static int
dump_text(const char *path,char *out,size_t size);
static int dump_call_ready(void) {
    struct stat st;char text[40];
    if(lstat(call_ready_path,&st))return errno==ENOENT ? 0:-errno;
    if(!S_ISREG(st.st_mode)||st.st_uid!=0||(st.st_mode&0777)!=0600)return -EPERM;
    if(dump_text(call_ready_path,text,sizeof(text))||strcmp(text,call_attempt))return -EPERM;
    return 1;
}
#endif
#ifdef ORIGINAL_SIM_DUMP_STREAM
#include <sys/socket.h>
#include <sys/un.h>
#endif
#ifdef __linux__
_Static_assert(sizeof(struct snd_pcm_hw_params)==608,"HW_PARAMS ABI");
_Static_assert(sizeof(struct snd_pcm_sw_params)==136,"SW_PARAMS ABI");
_Static_assert(sizeof(struct snd_pcm_info)==288,"INFO ABI");
_Static_assert(sizeof(struct snd_xferi)==24,"READI ABI");
_Static_assert(sizeof(struct snd_pcm_status)==152,"STATUS ABI");
_Static_assert(SNDRV_PCM_IOCTL_READI_FRAMES==0x80184151UL,"READI ioctl");
_Static_assert(SNDRV_PCM_IOCTL_START==0x4142UL,"START ioctl");
_Static_assert(sizeof(struct snd_pcm_sync_ptr)==136,"SYNC_PTR ABI");
_Static_assert(SNDRV_PCM_IOCTL_SYNC_PTR==0xc0884123UL,"SYNC_PTR ioctl");
#endif
/* Original e84f2784 HAL vbc_playback_dump overrides the XML profile:
 * stereo 48 kHz, 960 frames x 2 periods, PCM_IN|PCM_MMAP|PCM_NOIRQ.
 * The 3840-byte period satisfies the original kernel's 640-byte DMA step.
 * Only the PCM16 capture data mapping is read; no DMA samples are written. */
#if defined(ORIGINAL_SIM_VOICE_CAPTURE) || defined(ORIGINAL_SIM_DUMP_IRQ_CAPTURE)
/* Native voice recorder: original audio_pcm.xml voice_c profile. IRQ capture,
 * fixed PCM9 only, long enough for complete before/isolation/after bins. */
#ifdef ORIGINAL_SIM_DUMP_IRQ_CAPTURE
#define DUMP_RATE 48000U
#define DUMP_CHANNELS 2U
#define DUMP_DEVICE 16
#define DUMP_NODE "/dev/snd/pcmC0D16c"
#define DUMP_INFO "/proc/asound/card0/pcm16c/info"
#define DUMP_STATUS "/proc/asound/card0/pcm16c/sub0/status"
#define DUMP_SYSDEV "/sys/class/sound/pcmC0D16c/dev"
#define DUMP_ID "FE_ST_DUMP (*)"
#define DUMP_PERMIT "attempt=%s\nprofile=DUMP16_IRQ"
#define DUMP_TOOL "existing-dump16-irq-energy"
#else
#define DUMP_RATE 8000U
#define DUMP_CHANNELS 1U
#define DUMP_DEVICE 9
#define DUMP_NODE "/dev/snd/pcmC0D9c"
#define DUMP_INFO "/proc/asound/card0/pcm9c/info"
#define DUMP_STATUS "/proc/asound/card0/pcm9c/sub0/status"
#define DUMP_SYSDEV "/sys/class/sound/pcmC0D9c/dev"
#define DUMP_ID "FE_ST_VOICE_C (*)"
#define DUMP_PERMIT "attempt=%s\nprofile=VOICE_C"
#define DUMP_TOOL "existing-voice9-energy"
#endif
#define DUMP_PERIOD 960U
#define DUMP_BUFFER (DUMP_PERIOD*2U)
#define DUMP_FRAME_BYTES (DUMP_CHANNELS*2U)
#define DUMP_FRAMES (DUMP_RATE*20U)
#define DUMP_CAPTURE_MS 10000U
#define DUMP_SETUP_MS 2000U
#define DUMP_TOTAL_MS 12000U
#define DUMP_DIRECTORY "/data/local/tmp/original-sim-native-voice/%s"
#define DUMP_ARGUMENT "--authorized-ten-seconds"
#define DUMP_ACCESS "mmap-irq"
#ifdef ORIGINAL_SIM_CALL_SESSION
#undef DUMP_TOOL
#undef DUMP_PERMIT
#undef DUMP_ARGUMENT
#undef DUMP_CAPTURE_MS
#undef DUMP_TOTAL_MS
#undef DUMP_FRAMES
#define DUMP_TOOL "original-sim-call-capture"
#define DUMP_PERMIT "attempt=%s\nprofile=CALL_DUMP16_IRQ"
#define DUMP_ARGUMENT "--call-stream"
#define DUMP_CAPTURE_MS (call_capture_seconds*1000U)
#define DUMP_TOTAL_MS (DUMP_CAPTURE_MS+DUMP_SETUP_MS)
#define DUMP_FRAMES (DUMP_RATE*(call_capture_seconds+1U))
#endif
#define DUMP_HW_FLAGS 0
#else
#define DUMP_RATE 48000U
#define DUMP_CHANNELS 2U
#define DUMP_PERIOD 960U
#define DUMP_BUFFER (DUMP_PERIOD*2U)
#define DUMP_FRAME_BYTES (DUMP_CHANNELS*2U)
#define DUMP_FRAMES (96000U*6U) /* Safety bound, not an actual-clock assertion. */
#define DUMP_CAPTURE_MS 6000U
#define DUMP_SETUP_MS 2000U
#define DUMP_TOTAL_MS 8000U

#define DUMP_DEVICE 16
#define DUMP_NODE "/dev/snd/pcmC0D16c"
#define DUMP_INFO "/proc/asound/card0/pcm16c/info"
#define DUMP_STATUS "/proc/asound/card0/pcm16c/sub0/status"
#define DUMP_SYSDEV "/sys/class/sound/pcmC0D16c/dev"
#define DUMP_ID "FE_ST_DUMP (*)"
#define DUMP_DIRECTORY "/data/local/tmp/original-sim-native-dump/%s"
#define DUMP_PERMIT "attempt=%s\ntap=DAC1"
#define DUMP_ARGUMENT "--authorized-six-seconds"
#define DUMP_ACCESS "mmap-noirq"
#define DUMP_HW_FLAGS SNDRV_PCM_HW_PARAMS_NO_PERIOD_WAKEUP
#define DUMP_TOOL "existing-dump16-energy"
#endif
#define DUMP_BINS (DUMP_CAPTURE_MS/1000U)
#ifdef ORIGINAL_SIM_DUMP_IRQ_CAPTURE
static int sample_fd=-1;
static unsigned sample_bytes;
#ifdef ORIGINAL_SIM_DUMP_STREAM
static int stream_fd=-1;
static unsigned stream_bytes;
#endif
#define DUMP_SAMPLE_BYTES sample_bytes
#else
#define DUMP_SAMPLE_BYTES 0U
#endif

static volatile sig_atomic_t dump_stop;
struct dump_report {
    unsigned frames,bins,peak;
    unsigned blocks,repeated_blocks;
    unsigned hardware_position_changes,stable_position_advances;
    bool no_period_wakeup_supported;
    uint64_t square_sum;
    uint64_t elapsed_ms;
    int cleanup_error;
    bool started;
    const char *stage;
};
static uint64_t dump_now(void) {
    struct timespec t;
    if(clock_gettime(CLOCK_MONOTONIC,&t))return UINT64_MAX;
    return (uint64_t)t.tv_sec*1000+(uint64_t)t.tv_nsec/1000000;
}
static int dump_deadline(uint64_t until) {
    uint64_t now=dump_now();
    if(dump_stop)return dump_stop==SIGALRM ? -ETIMEDOUT : -ECANCELED;
    return now==UINT64_MAX ? -EIO : now>=until ? -ETIMEDOUT : 0;
}
#ifdef ORIGINAL_SIM_DUMP_STREAM
static int dump_stream_write(const void *data,size_t bytes,uint64_t until) {
    const unsigned char *p=data;size_t offset=0;
    uint64_t deadline=dump_now()+100;
    if(until<deadline)deadline=until;
    while(offset<bytes) {
        int error=dump_deadline(deadline);if(error)return error;
        ssize_t n=send(stream_fd,p+offset,bytes-offset,MSG_DONTWAIT|MSG_NOSIGNAL);
        if(n>0){offset+=(size_t)n;stream_bytes+=(unsigned)n;continue;}
        if(n<0 && errno==EINTR)continue;
        if(n<0 && (errno==EAGAIN || errno==EWOULDBLOCK)) {
            struct pollfd event={.fd=stream_fd,.events=POLLOUT};
            if(poll(&event,1,5)<0 && errno!=EINTR)return -errno;
            if(event.revents&(POLLERR|POLLHUP|POLLNVAL))return -EPIPE;
            continue;
        }
        return n<0 ? -errno:-EPIPE;
    }
    return 0;
}
#endif
static int dump_ioctl(int fd,unsigned long request,void *value,uint64_t until,bool *accepted) {
    int ret,late;
    *accepted=false;
    ret=dump_deadline(until);if(ret)return ret;
    ret=ioctl(fd,request,value);ret=ret<0 ? -errno : 0;
    *accepted=ret==0; /* Ownership is retained even if a successful ioctl ran late. */
    late=dump_deadline(until);return late ? late : ret;
}
static void dump_mask(struct snd_pcm_hw_params *p,unsigned key,unsigned value) {
    struct snd_mask *m=&p->masks[key-SNDRV_PCM_HW_PARAM_FIRST_MASK];
    memset(m,0,sizeof(*m));m->bits[value/32]=1U<<(value%32);
}
static void dump_interval(struct snd_pcm_hw_params *p,unsigned key,unsigned value) {
    struct snd_interval *i=&p->intervals[key-SNDRV_PCM_HW_PARAM_FIRST_INTERVAL];
    memset(i,0,sizeof(*i));i->min=i->max=value;i->integer=1;
}
static void dump_params(struct snd_pcm_hw_params *p) {
    unsigned i;
    memset(p,0,sizeof(*p));
    for(i=0;i<sizeof(p->masks)/sizeof(p->masks[0]);i++)memset(&p->masks[i],255,sizeof(p->masks[i]));
    for(i=0;i<sizeof(p->intervals)/sizeof(p->intervals[0]);i++)p->intervals[i].max=UINT_MAX;
    p->rmask=UINT_MAX;p->flags=DUMP_HW_FLAGS;
    dump_mask(p,SNDRV_PCM_HW_PARAM_ACCESS,SNDRV_PCM_ACCESS_MMAP_INTERLEAVED);
    dump_mask(p,SNDRV_PCM_HW_PARAM_FORMAT,SNDRV_PCM_FORMAT_S16_LE);
    dump_mask(p,SNDRV_PCM_HW_PARAM_SUBFORMAT,SNDRV_PCM_SUBFORMAT_STD);
    dump_interval(p,SNDRV_PCM_HW_PARAM_SAMPLE_BITS,16);
    dump_interval(p,SNDRV_PCM_HW_PARAM_FRAME_BITS,16*DUMP_CHANNELS);
    dump_interval(p,SNDRV_PCM_HW_PARAM_CHANNELS,DUMP_CHANNELS);
    dump_interval(p,SNDRV_PCM_HW_PARAM_RATE,DUMP_RATE);
    dump_interval(p,SNDRV_PCM_HW_PARAM_PERIOD_SIZE,DUMP_PERIOD);
    dump_interval(p,SNDRV_PCM_HW_PARAM_PERIOD_BYTES,DUMP_PERIOD*DUMP_FRAME_BYTES);
    dump_interval(p,SNDRV_PCM_HW_PARAM_PERIODS,2);
    dump_interval(p,SNDRV_PCM_HW_PARAM_BUFFER_SIZE,DUMP_BUFFER);
    dump_interval(p,SNDRV_PCM_HW_PARAM_BUFFER_BYTES,DUMP_BUFFER*DUMP_FRAME_BYTES);
}
static void dump_clear(void *memory,size_t bytes) {
    volatile unsigned char *p=memory;
    while(bytes--)*p++=0;
}
static int dump_capture(int fd,struct dump_report *report) {
    struct snd_pcm_hw_params hw;
    struct snd_pcm_sw_params sw;
    struct snd_pcm_status status;
    int16_t samples[DUMP_PERIOD*DUMP_CHANNELS];
    void *mapped=MAP_FAILED;struct snd_pcm_sync_ptr sync;
    unsigned long app=0,last_hw=0;
    uint64_t begin=dump_now(),capture_begin=0,until,bin_squares=0,bin_started=0;
    uint64_t recent[8]={0},block_hash=1469598103934665603ULL;
    int64_t bin_sum=0;uint64_t channel_squares[2]={0};unsigned channel_peak[2]={0};
    unsigned bin_frames=0,bin_peak=0,block_frames=0,bin_blocks=0,bin_repeated=0;
    unsigned bin_position_changes=0,bin_stable_advances=0;
    bool configured=false,prepare_attempted=false,accepted=false;
    int ret;
    if(!report || begin==UINT64_MAX)return -EINVAL;
    memset(report,0,sizeof(*report));memset(samples,0,sizeof(samples));
    until=begin+DUMP_SETUP_MS;dump_params(&hw);
    report->stage="hw-refine";ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_HW_REFINE,&hw,until,&accepted);if(ret)goto out;
    report->stage="hw-params";ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_HW_PARAMS,&hw,until,&configured);if(ret)goto out;
    report->no_period_wakeup_supported=(hw.info&SNDRV_PCM_INFO_NO_PERIOD_WAKEUP)!=0;
    report->stage="data-mmap";mapped=mmap(NULL,DUMP_BUFFER*DUMP_FRAME_BYTES,PROT_READ,MAP_SHARED,fd,0);
    if(mapped==MAP_FAILED){ret=-errno;goto out;}
    if((ret=dump_deadline(until)))goto out;
    memset(&sw,0,sizeof(sw));sw.period_step=1;sw.avail_min=DUMP_PERIOD;sw.xfer_align=1;
    sw.start_threshold=1;sw.stop_threshold=DUMP_BUFFER;sw.boundary=DUMP_BUFFER;
    while(sw.boundary<=((unsigned long)LONG_MAX-DUMP_BUFFER)/2)sw.boundary*=2;
    sw.proto=SNDRV_PCM_VERSION;
    report->stage="sw-params";ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_SW_PARAMS,&sw,until,&accepted);if(ret)goto out;
    prepare_attempted=true;
    report->stage="prepare";ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_PREPARE,NULL,until,&accepted);if(ret)goto out;
    memset(&sync,0,sizeof(sync));sync.flags=SNDRV_PCM_SYNC_PTR_APPL|SNDRV_PCM_SYNC_PTR_AVAIL_MIN;
    ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_SYNC_PTR,&sync,until,&accepted);if(ret)goto out;
    app=sync.c.control.appl_ptr;last_hw=sync.s.status.hw_ptr;
    if(app>=sw.boundary){ret=-EIO;goto out;}
    report->stage="start";ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_START,NULL,until,&accepted);
    report->started=accepted;if(ret)goto out;
    capture_begin=dump_now();if(capture_begin==UINT64_MAX){ret=-EIO;goto out;}
    bin_started=capture_begin;until=begin+DUMP_TOTAL_MS;
    printf("{\"phase\":\"native-dump-started\",\"uptimeMs\":%llu,\"device\":%u}\n",(unsigned long long)capture_begin,DUMP_DEVICE);fflush(stdout);
    while(report->bins<DUMP_BINS) {
        unsigned frames=0;
        unsigned left=DUMP_FRAMES-report->frames,i;
        uint64_t now=dump_now();
        if(now==UINT64_MAX){ret=-EIO;goto out;}
        while(report->bins<DUMP_BINS && now>=capture_begin+(report->bins+1)*1000U) {
            uint64_t bin_ended=capture_begin+(report->bins+1)*1000U;
            printf("{\"phase\":\"native-dump-energy\",\"second\":%u,\"frames\":%u,\"rms\":%.9f,\"peak\":%.9f,\"mean\":%.9f,\"channelRms\":[%.9f"
#if DUMP_CHANNELS == 2
              ",%.9f"
#endif
              "],\"channelPeak\":[%.9f"
#if DUMP_CHANNELS == 2
              ",%.9f"
#endif
              "],\"hardwareRingPositionChanges\":%u,\"hwAdvancesAtStableRingPosition\":%u,\"checkedBlocks\":%u,\"repeatedBlocks\":%u,\"startedUptimeMs\":%llu,\"uptimeMs\":%llu}\n",
              report->bins++,bin_frames,bin_frames ? sqrt((double)bin_squares/(bin_frames*DUMP_CHANNELS))/32768.0 : 0.0,
              bin_peak/32768.0,bin_frames ? (double)bin_sum/(bin_frames*DUMP_CHANNELS)/32768.0 : 0.0,
              bin_frames ? sqrt((double)channel_squares[0]/bin_frames)/32768.0:0.0,
#if DUMP_CHANNELS == 2
              bin_frames ? sqrt((double)channel_squares[1]/bin_frames)/32768.0:0.0,
#endif
              channel_peak[0]/32768.0,
#if DUMP_CHANNELS == 2
              channel_peak[1]/32768.0,
#endif
              bin_position_changes,bin_stable_advances,bin_blocks,bin_repeated,(unsigned long long)bin_started,(unsigned long long)bin_ended);
            bin_started=bin_ended;fflush(stdout);bin_frames=0;bin_squares=0;bin_peak=0;
            bin_sum=0;bin_blocks=0;bin_repeated=0;bin_position_changes=0;bin_stable_advances=0;
            memset(channel_squares,0,sizeof(channel_squares));memset(channel_peak,0,sizeof(channel_peak));
        }
        if(report->bins==DUMP_BINS)break;
        if(!left){ret=-EOVERFLOW;goto out;}
        report->stage="sync-read";memset(&sync,0,sizeof(sync));
        sync.flags=SNDRV_PCM_SYNC_PTR_HWSYNC|SNDRV_PCM_SYNC_PTR_APPL|SNDRV_PCM_SYNC_PTR_AVAIL_MIN;
        ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_SYNC_PTR,&sync,until,&accepted);
        if(ret)goto out;
        if(sync.s.status.state!=SNDRV_PCM_STATE_RUNNING){ret=-EBADFD;goto out;}
        if(sync.c.control.appl_ptr!=app || sync.s.status.hw_ptr>=sw.boundary){ret=-EIO;goto out;}
        {
            unsigned long hwptr=sync.s.status.hw_ptr;
            if(hwptr!=last_hw) {
                if(hwptr%DUMP_BUFFER!=last_hw%DUMP_BUFFER){report->hardware_position_changes++;bin_position_changes++;}
                else {report->stable_position_advances++;bin_stable_advances++;}
                last_hw=hwptr;
            }
            unsigned long available=hwptr>=app ? hwptr-app : sw.boundary-app+hwptr;
            unsigned offset=(unsigned)(app%DUMP_BUFFER);
            if(available>DUMP_BUFFER){ret=-EPIPE;goto out;}
            frames=available>DUMP_PERIOD ? DUMP_PERIOD:(unsigned)available;
            if(frames>DUMP_BUFFER-offset)frames=DUMP_BUFFER-offset;
            if(frames>left)frames=left;
            if(frames) {
                memcpy(samples,(const unsigned char *)mapped+offset*DUMP_FRAME_BYTES,frames*DUMP_FRAME_BYTES);
                app+=frames;if(app>=sw.boundary)app-=sw.boundary;
                memset(&sync,0,sizeof(sync));sync.flags=SNDRV_PCM_SYNC_PTR_AVAIL_MIN;
                sync.c.control.appl_ptr=app;
                ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_SYNC_PTR,&sync,until,&accepted);if(ret)goto out;
                if(sync.s.status.state!=SNDRV_PCM_STATE_RUNNING){ret=-EBADFD;goto out;}
            }
        }
        if(frames) {
#ifdef ORIGINAL_SIM_CALL_SESSION
            if(!call_forwarding_ready) {
                int ready=dump_call_ready();if(ready<0){ret=ready;goto out;}
                if(ready) {
                    call_forwarding_ready=true;
                    printf("{\"phase\":\"native-call-forwarding-ready\",\"uptimeMs\":%llu}\n",(unsigned long long)dump_now());fflush(stdout);
                } else {
                    if(dump_now()>=capture_begin+10000U){ret=-ETIMEDOUT;goto out;}
                    memset(samples,0,frames*DUMP_FRAME_BYTES);
                }
            }
#endif
#ifdef ORIGINAL_SIM_DUMP_STREAM
            if(stream_fd>=0 && (ret=dump_stream_write(samples,frames*DUMP_FRAME_BYTES,until)))goto out;
#endif
#ifdef ORIGINAL_SIM_DUMP_IRQ_CAPTURE
            if(sample_fd>=0) {
                size_t bytes=frames*DUMP_FRAME_BYTES,offset=0;
                while(offset<bytes) {
                    ssize_t written;
                    if((ret=dump_deadline(until)))goto out;
                    written=write(sample_fd,(const unsigned char *)samples+offset,bytes-offset);
                    if(written<0 && errno==EINTR)continue;
                    if(written<=0){ret=written<0 ? -errno:-EIO;goto out;}
                    offset+=(size_t)written;sample_bytes+=(unsigned)written;
                }
            }
#endif
            report->frames+=frames;bin_frames+=frames;
            for(i=0;i<frames*DUMP_CHANNELS;i++) {
                int value=samples[i];unsigned magnitude=(unsigned)(value<0 ? -value : value);
                uint64_t square=(uint64_t)((int64_t)value*value);
                report->square_sum+=square;bin_squares+=square;
                bin_sum+=value;channel_squares[i%DUMP_CHANNELS]+=square;
                if(magnitude>channel_peak[i%DUMP_CHANNELS])channel_peak[i%DUMP_CHANNELS]=magnitude;
                if(magnitude>report->peak)report->peak=magnitude;
                if(magnitude>bin_peak)bin_peak=magnitude;
                block_hash^=(uint16_t)value;block_hash*=1099511628211ULL;
                if(++block_frames==DUMP_PERIOD*DUMP_CHANNELS) {
                    unsigned j,available=report->blocks<8 ? report->blocks:8;
                    bool repeated=false;
                    for(j=0;j<available;j++)if(recent[j]==block_hash)repeated=true;
                    if(repeated){report->repeated_blocks++;bin_repeated++;}
                    recent[report->blocks%8]=block_hash;report->blocks++;bin_blocks++;
                    block_frames=0;block_hash=1469598103934665603ULL;
                }
            }
            dump_clear(samples,sizeof(samples));continue;
        }
        {
            struct pollfd event={.fd=fd,.events=POLLIN};
            if(dump_deadline(until)){ret=-ETIMEDOUT;goto out;}
            ret=poll(&event,1,5);
            if(ret<0 && errno!=EINTR){ret=-errno;goto out;}
            if(event.revents&(POLLERR|POLLHUP|POLLNVAL)){ret=-EPIPE;goto out;}
        }
    }
    memset(&status,0,sizeof(status));
    report->stage="final-status";ret=dump_ioctl(fd,SNDRV_PCM_IOCTL_STATUS,&status,until,&accepted);if(ret)goto out;
    if(status.state!=SNDRV_PCM_STATE_RUNNING){ret=-EBADFD;goto out;}
    report->elapsed_ms=dump_now()-capture_begin;
    if(!report->frames)ret=-ENODATA;
    else if(report->elapsed_ms<DUMP_CAPTURE_MS || report->elapsed_ms>DUMP_CAPTURE_MS+200)ret=-ERANGE;
out:
    dump_clear(samples,sizeof(samples));
    if(prepare_attempted && ioctl(fd,SNDRV_PCM_IOCTL_DROP,NULL)<0 && errno!=EBADFD)report->cleanup_error=-errno;
    if(mapped!=MAP_FAILED && munmap(mapped,DUMP_BUFFER*DUMP_FRAME_BYTES)<0 && !report->cleanup_error)report->cleanup_error=-errno;
    if(configured && ioctl(fd,SNDRV_PCM_IOCTL_HW_FREE,NULL)<0 && !report->cleanup_error)report->cleanup_error=-errno;
    if(!report->elapsed_ms && capture_begin)report->elapsed_ms=dump_now()-capture_begin;
    return ret ? ret : report->cleanup_error;
}

static int dump_text(const char *path,char *out,size_t size) {
    int fd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);ssize_t n;
    if(fd<0)return -errno;
    n=read(fd,out,size-1);close(fd);
    if(n<=0 || (size_t)n>=size-1)return -EIO;
    out[n]=0;while(n && (out[n-1]=='\n'||out[n-1]=='\r'))out[--n]=0;
    return 0;
}
static int dump_metadata(dev_t *expected) {
    char text[1024],tail;unsigned major_n,minor_n;
    if(dump_text("/proc/asound/card0/id",text,sizeof(text)) || strcmp(text,"sprdphonesc2730"))return -ESTALE;
    if(dump_text(DUMP_INFO,text,sizeof(text)) || !strstr(text,"\nid: " DUMP_ID "\n"))return -ESTALE;
    if(dump_text(DUMP_STATUS,text,sizeof(text)) || strcmp(text,"closed"))return -EBUSY;
    if(dump_text("/proc/asound/card0/pcm0c/sub0/status",text,sizeof(text)) || strcmp(text,"closed"))return -EBUSY;
    if(dump_text(DUMP_SYSDEV,text,sizeof(text)) ||
       sscanf(text,"%u:%u%c",&major_n,&minor_n,&tail)!=2 || major_n!=116)return -ESTALE;
    *expected=makedev(major_n,minor_n);return 0;
}
static int dump_active(void) {
    int fds[2],status;pid_t child;char output[512];ssize_t n;size_t used=0;
    if(pipe(fds))return 0;
    child=fork();if(child<0){close(fds[0]);close(fds[1]);return 0;}
    if(!child) {
        close(fds[0]);if(dup2(fds[1],STDOUT_FILENO)<0)_exit(125);close(fds[1]);
#ifdef ORIGINAL_SIM_CALL_SESSION
        if(setenv("CLASSPATH",call_probe_path,1))_exit(125);
#else
        if(setenv("CLASSPATH","/data/local/tmp/phone-vendor-voip-probe.jar",1))_exit(125);
#endif
        execl("/system/bin/timeout","timeout","3","/system/bin/app_process","/system/bin","VendorVoipProbe","--check-active-call",(char *)NULL);_exit(125);
    }
    close(fds[1]);while(used<sizeof(output)-1 && (n=read(fds[0],output+used,sizeof(output)-1-used))>0)used+=(size_t)n;
    close(fds[0]);output[used]=0;
    return waitpid(child,&status,0)==child && WIFEXITED(status) && WEXITSTATUS(status)==0 &&
      !strcmp(output,"{\"single_active_call\":true,\"audio_objects_created\":false,\"settings_written\":false}\n");
}
#ifdef ORIGINAL_SIM_CALL_SESSION
static uint64_t dump_boot_now(void) {
    struct timespec time;
    /* Android elapsedRealtime and CLOCK_BOOTTIME both include suspend time.
     * Capture durations continue to use the existing monotonic clock. */
    if(clock_gettime(CLOCK_BOOTTIME,&time) || time.tv_sec<0)return UINT64_MAX;
    return (uint64_t)time.tv_sec*1000U+(uint64_t)time.tv_nsec/1000000U;
}
static int dump_cached_active(const char *directory,const char *attempt) {
    char path[192],text[256],canonical[256],nonce[33];struct stat st;
    unsigned long long verified;int fd,used=0;ssize_t bytes;uint64_t now;
    if(snprintf(path,sizeof(path),"%s/capture-active-state.json",directory)>=(int)sizeof(path))return 0;
    fd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);if(fd<0)return 0;
    if(fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_uid!=0||(st.st_mode&07777)!=0600||
       st.st_size<2||st.st_size>=(off_t)sizeof(text)){close(fd);return 0;}
    bytes=read(fd,text,sizeof(text)-1);close(fd);
    if(bytes!=st.st_size || text[bytes-1]!='\n')return 0;
    text[bytes-1]=0;
    if(strlen(text)!=(size_t)bytes-1)return 0;
    if(sscanf(text,"{\"single_active_call\":true,\"audio_objects_created\":false,\"settings_written\":false,\"verified_elapsed_ms\":%llu,\"attempt\":\"%32[0-9a-f]\"}%n",&verified,nonce,&used)!=2 || used!=bytes-1)return 0;
    snprintf(canonical,sizeof(canonical),"{\"single_active_call\":true,\"audio_objects_created\":false,\"settings_written\":false,\"verified_elapsed_ms\":%llu,\"attempt\":\"%s\"}",verified,attempt);
    if(strcmp(text,canonical))return 0;
    now=dump_boot_now();
    if(!verified || now==UINT64_MAX || now<verified || now-verified>1000U)return 0;
    printf("{\"phase\":\"native-capture-independent-cache-accepted\",\"verifiedElapsedMs\":%llu,\"acceptedElapsedMs\":%llu,\"ageMs\":%llu}\n",
      verified,(unsigned long long)now,(unsigned long long)(now-verified));fflush(stdout);
    return 1;
}
/* Run the independent Telecom check while the controller prepares routing.
 * No PCM or audio socket opens before this nonce-owned configuration gate.
 */
static int dump_wait_configured(const char *directory,const char *attempt) {
    char path[192],text[1024];struct stat st;
    uint64_t began=dump_now();
    if(began==UINT64_MAX)return -EIO;
    if(snprintf(path,sizeof(path),"%s/capture-configured",directory)>=(int)sizeof(path))return -ENAMETOOLONG;
    for(;;) {
        uint64_t now=dump_now();
        if(dump_stop)return -EINTR;
        if(now==UINT64_MAX)return -EIO;
        if(now<began || now-began>=5000U)return -ETIMEDOUT;
        if(!lstat(path,&st)) {
            if(!S_ISREG(st.st_mode)||st.st_uid!=0||(st.st_mode&0777)!=0600)return -EPERM;
            if(dump_text(path,text,sizeof(text)) || strcmp(text,attempt))return -EPERM;
            /* A completed probe cannot authorize endpoints that have since
             * closed. Cancellation still prevents admission after this wait. */
            if(dump_text("/proc/asound/card0/pcm5c/sub0/status",text,sizeof(text)) ||
               strncmp(text,"state: RUNNING\n",sizeof("state: RUNNING\n")-1))return -EBUSY;
            if(dump_text("/proc/asound/card0/pcm5p/sub0/status",text,sizeof(text)) ||
               strncmp(text,"state: RUNNING\n",sizeof("state: RUNNING\n")-1))return -EBUSY;
            return dump_stop ? -EINTR:0;
        }
        if(errno!=ENOENT)return -errno;
        struct timespec pause={.tv_sec=0,.tv_nsec=10000000};
        if(nanosleep(&pause,NULL) && errno!=EINTR)return -errno;
    }
}
#endif
#ifdef ORIGINAL_SIM_DUMP_STREAM
static int dump_stream_open(const char *attempt) {
    struct sockaddr_un address={.sun_family=AF_UNIX};
    struct ucred peer={0};socklen_t size=sizeof(peer);
    int n=snprintf(address.sun_path+1,sizeof(address.sun_path)-1,"original-sim-capture-%s",attempt);
    if(n<0 || (size_t)n>=sizeof(address.sun_path)-1)return -EINVAL;
    stream_fd=socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC,0);
    if(stream_fd<0)return -errno;
    // The abstract listener must already be owned by the fixed gateway UID.
    if(connect(stream_fd,(struct sockaddr *)&address,(socklen_t)(offsetof(struct sockaddr_un,sun_path)+1+n))<0)return -errno;
    if(getsockopt(stream_fd,SOL_SOCKET,SO_PEERCRED,&peer,&size)<0)return -errno;
    return size==sizeof(peer) && peer.uid==10145 ? 0:-EPERM;
}
#endif
static void dump_signal(int signal_n){dump_stop=signal_n;}
int main(int argc,char **argv) {
    char directory[160],path[192],permit[128];dev_t expected;
    struct stat st;struct snd_pcm_info info;struct dump_report report={0};
    struct sigaction action={.sa_handler=dump_signal};int fd=-1,claim=-1,ret=-EINVAL;unsigned i;
    if(argc==2 && !strcmp(argv[1],"--build-info")) {
        printf("{\"tool\":\"%s\",\"captureMillisecondsMax\":%u,\"sampleFramesMax\":%u,\"device\":%u,\"audioSaved\":false,\"pcmOpened\":false}\n",DUMP_TOOL,DUMP_CAPTURE_MS,DUMP_FRAMES,DUMP_DEVICE);return 0;
    }
    if(argc==2 && !strcmp(argv[1],"--inspect-only")) {
        ret=dump_metadata(&expected);printf("{\"metadataReady\":%s,\"pcmOpened\":false,\"settingsWritten\":false}\n",ret ? "false":"true");return ret ? 2:0;
    }
#ifdef ORIGINAL_SIM_CALL_SESSION
    if(argc!=4 || strcmp(argv[1],DUMP_ARGUMENT) || getuid()!=0 || strlen(argv[2])!=32)return 2;
    {char *end;unsigned long seconds;errno=0;seconds=strtoul(argv[3],&end,10);
      if(errno || !argv[3][0] || *end || seconds<1 || seconds>VOICE_PROFILE_STREAM_SECONDS)return 2;
      call_capture_seconds=(unsigned)seconds;}
#else
    if(argc!=3 || strcmp(argv[1],DUMP_ARGUMENT) || getuid()!=0 || strlen(argv[2])!=32)return 2;
#endif
    for(i=0;i<32;i++)if(!((argv[2][i]>='0'&&argv[2][i]<='9')||(argv[2][i]>='a'&&argv[2][i]<='f')))return 2;
    sigemptyset(&action.sa_mask);
    if(sigaction(SIGINT,&action,NULL)||sigaction(SIGTERM,&action,NULL)||sigaction(SIGHUP,&action,NULL)||sigaction(SIGALRM,&action,NULL))return 2;
    alarm(DUMP_TOTAL_MS/1000U+1U);
    snprintf(directory,sizeof(directory),DUMP_DIRECTORY,argv[2]);
    if(lstat(directory,&st)||!S_ISDIR(st.st_mode)||st.st_uid!=0||(st.st_mode&0777)!=0700)goto done;
#ifdef ORIGINAL_SIM_CALL_SESSION
    snprintf(call_ready_path,sizeof(call_ready_path),"%s/forwarding-ready",directory);
    snprintf(call_probe_path,sizeof(call_probe_path),"%s/probe.jar",directory);
    memcpy(call_attempt,argv[2],33);
#endif
    snprintf(path,sizeof(path),"%s/permit",directory);
    if(lstat(path,&st)||!S_ISREG(st.st_mode)||st.st_uid!=0||(st.st_mode&0777)!=0600)goto done;
    snprintf(permit,sizeof(permit),DUMP_PERMIT,argv[2]);
    {char text[128];if(dump_text(path,text,sizeof(text))||strcmp(text,permit))goto done;}
#ifdef ORIGINAL_SIM_CALL_SESSION
    if(!dump_cached_active(directory,argv[2])) {
        printf("{\"phase\":\"native-capture-independent-cold-check\",\"uptimeMs\":%llu}\n",(unsigned long long)dump_now());fflush(stdout);
        if(!dump_active())goto done;
    }
#else
    if(!dump_active())goto done;
#endif
#ifdef ORIGINAL_SIM_CALL_SESSION
    printf("{\"phase\":\"native-capture-active-verified\",\"uptimeMs\":%llu}\n",(unsigned long long)dump_now());fflush(stdout);
    {int gate_result=dump_wait_configured(directory,argv[2]);if(gate_result){ret=gate_result;goto done;}}
    printf("{\"phase\":\"native-capture-configured-verified\",\"uptimeMs\":%llu}\n",(unsigned long long)dump_now());fflush(stdout);
#endif
    if(dump_stop || dump_metadata(&expected))goto done;
    snprintf(path,sizeof(path),"%s/capture.claimed",directory);
    claim=open(path,O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600);if(claim<0)goto done;close(claim);claim=-1;
#ifdef ORIGINAL_SIM_DUMP_IRQ_CAPTURE
#ifdef ORIGINAL_SIM_DUMP_STREAM
    snprintf(path,sizeof(path),"%s/stream-permit",directory);
    {char text[128];
      if(lstat(path,&st)||!S_ISREG(st.st_mode)||st.st_uid!=0||(st.st_mode&0777)!=0600||dump_text(path,text,sizeof(text))||strcmp(text,argv[2]))goto done;
      int error=dump_stream_open(argv[2]);if(error){ret=error;goto done;}
    }
#endif
    snprintf(path,sizeof(path),"%s/audio-sample-permit",directory);
    if(lstat(path,&st)==0) {
#ifdef ORIGINAL_SIM_CALL_SESSION
        ret=-EPERM;goto done; /* Live call profile never persists raw audio. */
#else
        char text[128];
        if(!S_ISREG(st.st_mode)||st.st_uid!=0||(st.st_mode&0777)!=0600||dump_text(path,text,sizeof(text))||strcmp(text,argv[2]))goto done;
        snprintf(path,sizeof(path),"%s/audio.pcm",directory);
        sample_fd=open(path,O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600);
        if(sample_fd<0){ret=-errno;goto done;}
#endif
    } else if(errno!=ENOENT)goto done;
#endif
    fd=open(DUMP_NODE,O_RDWR|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW);if(fd<0){ret=-errno;goto done;}
    if(fstat(fd,&st)||!S_ISCHR(st.st_mode)||st.st_rdev!=expected){ret=-ESTALE;goto done;}
    memset(&info,0,sizeof(info));
    if(ioctl(fd,SNDRV_PCM_IOCTL_INFO,&info)||info.card!=0||info.device!=DUMP_DEVICE||info.stream!=SNDRV_PCM_STREAM_CAPTURE||strncmp((char *)info.id,DUMP_ID,sizeof(info.id))){ret=-ESTALE;goto done;}
    ret=dump_capture(fd,&report);
done:
#ifdef ORIGINAL_SIM_DUMP_STREAM
    if(stream_fd>=0){close(stream_fd);stream_fd=-1;}
    printf("{\"phase\":\"native-capture-stream-finished\",\"bytes\":%u,\"recordingSaved\":false}\n",stream_bytes);
#endif
    if(fd>=0 && close(fd)<0 && !ret)ret=-errno;
    if(claim>=0)close(claim);
#ifdef ORIGINAL_SIM_DUMP_IRQ_CAPTURE
    if(sample_fd>=0) {
        if(fsync(sample_fd)<0 && !ret)ret=-errno;
        if(close(sample_fd)<0 && !ret)ret=-errno;
        sample_fd=-1;
    }
#endif
    alarm(0);
    printf("{\"phase\":\"native-dump-finished\",\"result\":%d,\"stage\":\"%s\",\"frames\":%u,\"bins\":%u,\"captureElapsedMs\":%llu,\"cleanupError\":%d,\"configuredRate\":%u,\"channels\":%u,\"periodFrames\":%u,\"bufferPeriods\":2,\"access\":\"%s\",\"noPeriodWakeupSupported\":%s,\"clockVerified\":false,\"audioSaved\":%s,\"sampleBytes\":%u,\"voiceVerified\":false}\n",
      ret,report.stage ? report.stage:"admission",report.frames,report.bins,(unsigned long long)report.elapsed_ms,report.cleanup_error,DUMP_RATE,DUMP_CHANNELS,DUMP_PERIOD,DUMP_ACCESS,report.no_period_wakeup_supported ? "true":"false",DUMP_SAMPLE_BYTES ? "true":"false",DUMP_SAMPLE_BYTES);
    return ret ? 3:0;
}
