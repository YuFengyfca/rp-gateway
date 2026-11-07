#!/usr/bin/env python3
"""Exercise the real WAV/parser/playback C with faulting userspace callbacks.

The small ALSA structs below are host flow fixtures, not ABI evidence. The
separate ARM64 build asserts the actual pinned UAPI layout/ioctl numbers.
No phone, audio device, recording, or kernel module is used by these tests.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest


def read_client_source():
    folder=Path(__file__).parent
    return (folder/'voice_pcm_play.c').read_text().replace('#include "voice_session_limits.h"',(folder/'voice_session_limits.h').read_text())


PRELUDE = r'''
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#ifndef EBADFD
#define EBADFD 77
#endif
#define SNDRV_PCM_HW_PARAM_ACCESS 0
#define SNDRV_PCM_HW_PARAM_FORMAT 1
#define SNDRV_PCM_HW_PARAM_SUBFORMAT 2
#define SNDRV_PCM_HW_PARAM_FIRST_MASK 0
#define SNDRV_PCM_HW_PARAM_FIRST_INTERVAL 8
#define SNDRV_PCM_HW_PARAM_SAMPLE_BITS 8
#define SNDRV_PCM_HW_PARAM_FRAME_BITS 9
#define SNDRV_PCM_HW_PARAM_CHANNELS 10
#define SNDRV_PCM_HW_PARAM_RATE 11
#define SNDRV_PCM_HW_PARAM_PERIOD_SIZE 13
#define SNDRV_PCM_HW_PARAM_PERIOD_BYTES 14
#define SNDRV_PCM_HW_PARAM_PERIODS 15
#define SNDRV_PCM_HW_PARAM_BUFFER_SIZE 17
#define SNDRV_PCM_HW_PARAM_BUFFER_BYTES 18
#define SNDRV_PCM_ACCESS_RW_INTERLEAVED 3
#define SNDRV_PCM_FORMAT_S16_LE 2
#define SNDRV_PCM_SUBFORMAT_STD 0
#define SNDRV_PCM_VERSION 0x2000e
#define SNDRV_PCM_IOCTL_HW_REFINE 1
#define SNDRV_PCM_IOCTL_HW_PARAMS 2
#define SNDRV_PCM_IOCTL_SW_PARAMS 3
#define SNDRV_PCM_IOCTL_PREPARE 4
#define SNDRV_PCM_IOCTL_WRITEI_FRAMES 5
#define SNDRV_PCM_IOCTL_DRAIN 6
#define SNDRV_PCM_IOCTL_DROP 7
#define SNDRV_PCM_IOCTL_HW_FREE 8
#define SNDRV_PCM_IOCTL_STATUS 9
#define SNDRV_PCM_STATE_OPEN 0
#define SNDRV_PCM_STATE_SETUP 1
#define SNDRV_PCM_STATE_PREPARED 2
#define SNDRV_PCM_STATE_RUNNING 3
#define SNDRV_PCM_STATE_XRUN 4
#define SNDRV_PCM_STATE_DRAINING 5
#define SNDRV_PCM_STATE_PAUSED 6
#define SNDRV_PCM_STATE_SUSPENDED 7
#define SNDRV_PCM_STATE_DISCONNECTED 8
struct snd_mask { unsigned bits[8]; };
struct snd_interval { unsigned min,max,integer; };
struct snd_pcm_hw_params { struct snd_mask masks[3];struct snd_interval intervals[12];unsigned rmask; };
struct snd_pcm_sw_params { unsigned long period_step,avail_min,xfer_align,start_threshold,stop_threshold,boundary;unsigned proto; };
struct snd_xferi { long result;void *buf;unsigned long frames; };
struct snd_pcm_status { int state; };
static int fake_ioctl(int,unsigned long,void *);
static int fake_poll(struct pollfd *,unsigned long,int);
static int fake_clock(int,struct timespec *);
static int fake_sleep(const struct timespec *,struct timespec *);
#define ioctl fake_ioctl
#define poll fake_poll
#define clock_gettime fake_clock
#define nanosleep fake_sleep
'''


HARNESS = r'''
static unsigned calls[10],elapsed,clock_fail,poll_calls,sleep_calls,write_progress;
static unsigned fail_call,late_call,write_fault,poll_fault,status_fault,drain_error,drop_error,free_error;
static int injected_error;
static unsigned char audio[160000];
static int fake_clock(int c,struct timespec *out) {
    assert(c==CLOCK_MONOTONIC);
    if(clock_fail)return -1;
    out->tv_sec=elapsed/1000;out->tv_nsec=(elapsed%1000)*1000000UL;return 0;
}
static int fake_sleep(const struct timespec *in,struct timespec *out) {
    (void)out;assert(in->tv_nsec==1000000);++sleep_calls;++elapsed;return 0;
}
static int fake_poll(struct pollfd *p,unsigned long n,int ms) {
    assert(p->fd==9 && p->events==POLLOUT && n==1 && ms==20);++poll_calls;elapsed+=20;
    p->revents=0;
    if(poll_fault==1) {errno=EINTR;return -1;}
    if(poll_fault==2) {errno=EIO;return -1;}
    if(poll_fault==3)p->revents=POLLHUP;
    if(poll_fault==4)p->revents=POLLNVAL;
    if(poll_fault==5)p->revents=POLLERR;
    if(poll_fault==6)stop_requested=SIGTERM;
    return 1;
}
static int fake_ioctl(int fd,unsigned long req,void *arg) {
    assert(fd==9 && req>0 && req<10);++calls[req];
    if(req==late_call)elapsed=VOICE_LIMIT_MS+1;
    if(req==fail_call) {errno=injected_error;return -1;}
    if(req==SNDRV_PCM_IOCTL_HW_REFINE || req==SNDRV_PCM_IOCTL_HW_PARAMS) {
        struct snd_pcm_hw_params *p=arg;
        assert(p->masks[0].bits[0]==(1U<<SNDRV_PCM_ACCESS_RW_INTERLEAVED));
        assert(p->masks[1].bits[0]==(1U<<SNDRV_PCM_FORMAT_S16_LE));
        assert(p->intervals[SNDRV_PCM_HW_PARAM_RATE-8].min==16000);
        assert(p->intervals[SNDRV_PCM_HW_PARAM_PERIOD_SIZE-8].min==320);
        assert(p->intervals[SNDRV_PCM_HW_PARAM_BUFFER_SIZE-8].min==1280);
    } else if(req==SNDRV_PCM_IOCTL_SW_PARAMS) {
        struct snd_pcm_sw_params *p=arg;
        assert(p->avail_min==320 && p->start_threshold==1280 && p->stop_threshold==1280);
        assert(p->boundary>=1280 && p->boundary<=(unsigned long)LONG_MAX && p->proto==SNDRV_PCM_VERSION);
    } else if(req==SNDRV_PCM_IOCTL_WRITEI_FRAMES) {
        struct snd_xferi *p=arg;assert(p->buf==audio+write_progress*2 && p->frames>0 && p->frames<=320);
        if(write_fault==1 && calls[req]==1) {errno=EAGAIN;return -1;}
        if(write_fault==2 && calls[req]==1) {errno=EINTR;return -1;}
        if(write_fault==3 && calls[req]==1) {p->result=-EAGAIN;return 0;}
        if(write_fault==4 && calls[req]==1) {p->result=-EINTR;return 0;}
        if(write_fault==5 && calls[req]==1) {p->result=0;return 0;}
        if(write_fault==6) {p->result=-EPIPE;return 0;}
        if(write_fault==7) {p->result=(long)p->frames+1;return 0;}
        if(write_fault==8) {errno=EPIPE;return -1;}
        if(write_fault==9) {p->result=0;return 0;}
        p->result=write_fault==10?1:(long)p->frames;write_progress+=(unsigned)p->result;
    } else if(req==SNDRV_PCM_IOCTL_STATUS) {
        struct snd_pcm_status *p=arg;
        if(!calls[SNDRV_PCM_IOCTL_DRAIN]) {
            p->state=status_fault==1?SNDRV_PCM_STATE_XRUN:status_fault==2?SNDRV_PCM_STATE_OPEN:SNDRV_PCM_STATE_RUNNING;
        } else {
            p->state=status_fault==3?SNDRV_PCM_STATE_XRUN:status_fault==4?SNDRV_PCM_STATE_DISCONNECTED:
                status_fault==5?SNDRV_PCM_STATE_RUNNING:status_fault==6?SNDRV_PCM_STATE_DRAINING:
                calls[req]<4?SNDRV_PCM_STATE_DRAINING:SNDRV_PCM_STATE_SETUP;
        }
    } else if(req==SNDRV_PCM_IOCTL_DRAIN) {
        assert(calls[req]==1);
        errno=drain_error?drain_error:EAGAIN;return -1;
    } else if(req==SNDRV_PCM_IOCTL_DROP && drop_error) {errno=drop_error;return -1;}
    else if(req==SNDRV_PCM_IOCTL_HW_FREE && free_error) {errno=free_error;return -1;}
    return 0;
}
static void reset(void) {
    memset(calls,0,sizeof(calls));elapsed=clock_fail=poll_calls=sleep_calls=write_progress=0;
    fail_call=late_call=write_fault=poll_fault=status_fault=drain_error=drop_error=free_error=0;
    stop_requested=0;injected_error=EIO;
}
static void le16(unsigned char *p,unsigned v) {p[0]=v;p[1]=v>>8;}
static void le32(unsigned char *p,unsigned v) {le16(p,v);le16(p+2,v>>16);}
static size_t make_wave(unsigned char *b,unsigned frames) {
    memset(b,0,44+frames*2);memcpy(b,"RIFF",4);le32(b+4,36+frames*2);memcpy(b+8,"WAVEfmt ",8);
    le32(b+16,16);le16(b+20,1);le16(b+22,1);le32(b+24,16000);le32(b+28,32000);le16(b+32,2);le16(b+34,16);
    memcpy(b+36,"data",4);le32(b+40,frames*2);return 44+frames*2;
}
static int faulting_source(void *context,unsigned offset,const unsigned char **data,unsigned *frames,uint64_t deadline) {
    int ret=voice_wave_read(context,offset,data,frames,deadline);assert(!ret);
    if(write_fault==20)return -ENODATA;if(write_fault==21)return 1;if(write_fault==22)*data=NULL;
    if(write_fault==23)*frames=0;if(write_fault==24)*frames=321;if(write_fault==25)elapsed=VOICE_LIMIT_MS+1;
    return 0;
}
int main(void) {
    unsigned cases=0,i;int ret;struct voice_report r;struct voice_wave w={audio,1600};
    unsigned char wav[128*1024];size_t bytes;
#define CASE() do {++cases;reset();} while(0)
    CASE();assert(!voice_play_fd(9,&w,&r) && r.drained && r.accepted_frames==1600 && calls[6]==1 && calls[8]==1 && !calls[7]);
    for(i=1;i<=5;i++) {CASE();write_fault=i;assert(!voice_play_fd(9,&w,&r) && r.drained && r.accepted_frames==1600 && poll_calls);}
    CASE();write_fault=10;assert(!voice_play_fd(9,&w,&r) && r.accepted_frames==1600 && calls[5]==1600);
    for(i=6;i<=8;i++) {CASE();write_fault=i;assert(voice_play_fd(9,&w,&r)==(i==7?-EIO:-EPIPE) && !r.drained && calls[7]==1 && calls[8]==1 && !calls[6]);}
    CASE();write_fault=9;assert(voice_play_fd(9,&w,&r)==-ETIMEDOUT && !r.accepted_frames && calls[7]==1 && calls[8]==1);
    for(i=1;i<=4;i++) {CASE();fail_call=i;assert(voice_play_fd(9,&w,&r)==-EIO && !calls[5] && calls[8]==(i>=3) && calls[7]==(i==4));}
    for(i=1;i<=6;i++) {CASE();late_call=i;assert(voice_play_fd(9,&w,&r)==-ETIMEDOUT && calls[8]==(i>=2) && calls[7]==(i>=4));}
    for(i=1;i<=6;i++) {CASE();poll_fault=i;write_fault=1;ret=voice_play_fd(9,&w,&r);
        assert(ret==(i==1?0:i==2?-EIO:i==3||i==4?-ENODEV:i==5?-EPIPE:-ECANCELED));}
    for(i=1;i<=6;i++) {CASE();status_fault=i;ret=voice_play_fd(9,&w,&r);
        assert(ret==(i==1||i==3?-EPIPE:i==6?-ETIMEDOUT:-EBADFD));assert(!r.drained && calls[7]==1 && calls[8]==1);
        if(i<=2)assert(!calls[6]);}
    CASE();fail_call=9;assert(voice_play_fd(9,&w,&r)==-EIO && calls[7]==1 && calls[8]==1 && !calls[6]);
    CASE();drain_error=EINTR;assert(voice_play_fd(9,&w,&r)==-EINTR && calls[6]==1 && calls[7]==1 && calls[8]==1);
    CASE();drain_error=EIO;assert(voice_play_fd(9,&w,&r)==-EIO && calls[7]==1 && calls[8]==1);
    CASE();free_error=EIO;assert(voice_play_fd(9,&w,&r)==-EIO && r.drained && r.cleanup_error==-EIO);
    CASE();write_fault=8;drop_error=EIO;free_error=EPERM;assert(voice_play_fd(9,&w,&r)==-EPIPE && r.cleanup_error==-EIO && calls[8]==1);
    CASE();write_fault=8;drop_error=EBADFD;assert(voice_play_fd(9,&w,&r)==-EPIPE && !r.cleanup_error);
    for(i=0;i<3;i++) {CASE();stop_requested=i==0?SIGALRM:i==1?SIGINT:SIGHUP;assert(voice_play_fd(9,&w,&r)==(i==0?-ETIMEDOUT:-ECANCELED) && !calls[1]);}
    CASE();clock_fail=1;assert(voice_play_fd(9,&w,&r)==-EINVAL && !calls[1]);
    CASE();assert(voice_play_fd(9,NULL,&r)==-EINVAL && !calls[1]);
    CASE();assert(voice_play_fd(9,&w,NULL)==-EINVAL && !calls[1]);
    for(i=0;i<3;i++) {CASE();struct voice_wave bad=w;if(i==0)bad.data=NULL;if(i==1)bad.frames=0;if(i==2)bad.frames=321;
        assert(voice_play_fd(9,&bad,&r)==-EINVAL && !calls[1]);}
    for(i=0;i<3;i++) {CASE();bytes=make_wave(wav,i==0?320:i==1?1600:48000);assert(!voice_parse_wave(wav,bytes,&w) && w.data==wav+44 && w.frames*2==bytes-44);}
    for(i=0;i<13;i++) {CASE();bytes=make_wave(wav,1600);
        if(i==0)wav[0]=0;if(i==1)wav[8]=0;if(i==2)wav[4]=0;if(i==3)le32(wav+16,0xffffffff);
        if(i==4)le16(wav+20,3);if(i==5)le16(wav+22,2);if(i==6)le32(wav+24,8000);if(i==7)le32(wav+28,1);
        if(i==8)le16(wav+32,4);if(i==9)le16(wav+34,8);if(i==10)le32(wav+40,3199);
        if(i==11){bytes=make_wave(wav,321);}if(i==12){bytes=make_wave(wav,48320);}
        assert(voice_parse_wave(wav,bytes,&w)==-EINVAL);}
    CASE();bytes=make_wave(wav,320);assert(voice_parse_wave(wav,bytes,NULL)==-EINVAL);
    CASE();assert(voice_parse_wave(NULL,44,&w)==-EINVAL);
    CASE();bytes=make_wave(wav,320);assert(voice_parse_wave(wav,43,&w)==-EINVAL);
    CASE();bytes=make_wave(wav,320);assert(voice_parse_wave(wav,VOICE_FILE_LIMIT+1,&w)==-EINVAL);
    for(i=20;i<=25;i++) {CASE();w=(struct voice_wave){audio,1600};struct voice_source source={&w,1600,faulting_source};
        write_fault=i;ret=voice_play_source(9,&source,&r);
        assert(ret==(i==20?-ENODATA:i==25?-ETIMEDOUT:-EIO) && !calls[5] && calls[7]==1 && calls[8]==1);}
    for(i=0;i<5;i++) {CASE();struct voice_source source={&w,1600,voice_wave_read};
        if(i==0)source.read=NULL;if(i==1)source.frames=0;if(i==2)source.frames=VOICE_STREAM_MAX_FRAMES+320;if(i==3)source.frames=321;
        assert(voice_play_source(9,i==4?NULL:&source,&r)==-EINVAL && !calls[1]);}
    CASE();w=(struct voice_wave){audio,VOICE_STREAM_MAX_FRAMES};struct voice_source source={&w,w.frames,voice_wave_read};
    assert(!voice_play_source(9,&source,&r) && r.accepted_frames==80000 && r.drained);
    printf("%u real client flow/parser scenarios passed\n",cases);return 0;
}
'''


TARGET_PRELUDE = r'''
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#define SNDRV_CTL_IOCTL_CARD_INFO 123
struct snd_ctl_card_info { int card;char id[16],driver[16],name[32]; };
static int target_open(const char *,int);
static ssize_t target_read(int,void *,size_t);
static int target_close(int);
static int target_stat(int,struct stat *);
static int target_ioctl(int,unsigned long,void *);
#define open target_open
#define read target_read
#define close target_close
#define fstat target_stat
#define ioctl target_ioctl
'''


TARGET_HARNESS = r'''
static const char *attempt="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
static unsigned mode,read_open,controls,closed,held,reads_after_pin,ioctls;
static const char *text;
static int target_open(const char *path,int flags) {
    assert((flags&O_NOFOLLOW) && (flags&O_CLOEXEC));
    if(!strcmp(path,"/dev/snd/controlC1")) {
        ++controls;assert(!held && (flags&O_NONBLOCK));
        if(mode==10){errno=EACCES;return -1;}held=1;return 100;
    }
    assert(!read_open);read_open=1;
    if(!strcmp(path,"/sys/module/original_sim_voice/parameters/attempt_id")) {
        if(held)++reads_after_pin;
        text=mode==1 || (mode==18 && held)?"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb":attempt;
    } else if(!strcmp(path,"/sys/module/original_sim_voice/initstate"))text=mode==2?"going":"live";
    else if(!strcmp(path,"/proc/asound/card1/id"))text=mode==3?"other":"RemoteSIMVoice";
    else if(!strcmp(path,"/sys/class/sound/pcmC1D0p/dev"))
        text=mode==4?"115:29":mode==5?"116:29x":mode==19 && held?"116:30":"116:29";
    else if(!strcmp(path,"/sys/class/sound/controlC1/dev"))text=mode==8?"115:28":mode==9?"116:28x":"116:28";
    else assert(!"Unexpected path: no PCM/control alternative is permitted");
    if(mode==6){read_open=0;errno=ENOENT;return -1;}
    return 10;
}
static ssize_t target_read(int fd,void *out,size_t count) {
    size_t bytes=strlen(text);assert(fd==10 && read_open && count>bytes);
    if(mode==7){errno=EIO;return -1;}memcpy(out,text,bytes);return (ssize_t)bytes;
}
static int target_close(int fd) {
    if(fd==100){assert(held);held=0;++closed;}else {assert(fd==10 && read_open);read_open=0;}
    return 0;
}
static int target_stat(int fd,struct stat *out) {
    assert(fd==100 && held);memset(out,0,sizeof(*out));out->st_mode=mode==11?S_IFREG:S_IFCHR;
    out->st_rdev=makedev(116,mode==12?27:28);if(mode==13){errno=EIO;return -1;}return 0;
}
static int target_ioctl(int fd,unsigned long request,void *out) {
    struct snd_ctl_card_info *p=out;assert(fd==100 && held && request==SNDRV_CTL_IOCTL_CARD_INFO);++ioctls;
    if(mode==14){errno=EIO;return -1;}p->card=mode==15?2:1;
    strcpy(p->id,mode==16?"Other":"RemoteSIMVoice");strcpy(p->driver,"RemoteSIMVoice");strcpy(p->name,mode==17?"Other":"Remote SIM Voice");
    return 0;
}
int main(void) {
    dev_t expected;unsigned cases=0;
    for(mode=0;mode<=19;mode++) {
        read_open=controls=closed=held=reads_after_pin=ioctls=0;int fd=voice_pin_card(1,attempt,&expected);++cases;
        if(!mode) {assert(fd==100 && held && reads_after_pin==1 && expected==makedev(116,29));target_close(fd);}
        else {assert(fd<0 && !held);if(mode>=11)assert(closed==1);}
        assert(!read_open && !held && controls<=1 && ioctls<=1);
        if(mode<10 && mode)assert(!controls);
    }
    mode=0;controls=0;
    assert(voice_pin_card(0,attempt,&expected)==-EINVAL && !controls);++cases;
    assert(voice_pin_card(32,attempt,&expected)==-EINVAL && !controls);++cases;
    assert(voice_pin_card(1,"aaaa",&expected)==-EINVAL && !controls);++cases;
    assert(voice_pin_card(1,"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa;",&expected)==-EINVAL && !controls);++cases;
    printf("%u real card identity/pinning scenarios passed\n",cases);return 0;
}
'''


STREAM_PRELUDE = r'''
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#define VOICE_PERIOD 320U
#define VOICE_INPUT_GAP_MS 250U
#define VOICE_FIRST_INPUT_MS 2000U
static volatile sig_atomic_t stop_requested;
'''


STREAM_HARNESS = r'''
static void make_pipe(int fds[2]) {
    assert(!pipe(fds));int flags=fcntl(fds[0],F_GETFL);assert(flags>=0 && !fcntl(fds[0],F_SETFL,flags|O_NONBLOCK));
}
static void close_pipe(int fds[2]) { assert(!close(fds[0]));if(fds[1]>=0)assert(!close(fds[1])); }
int main(void) {
    unsigned cases=0,i,n;const unsigned char *data=NULL;unsigned char samples[1280];int fds[2],r;uint64_t start;
    for(i=0;i<sizeof(samples);i++)samples[i]=(unsigned char)(i*7+11);
    make_pipe(fds);struct voice_stream stream={.fd=fds[0]};
    assert(write(fds[1],samples,sizeof(samples))==sizeof(samples));
    assert(!voice_stream_read(&stream,0,&data,&n,voice_now()+1000) && n==320 && !memcmp(data,samples,640));++cases;
    assert(!voice_stream_read(&stream,17,&data,&n,voice_now()+1000) && n==303 && !memcmp(data,samples+34,n*2));++cases;
    assert(voice_stream_read(&stream,321,&data,&n,voice_now()+1000)==-EINVAL);++cases;
    assert(!voice_stream_read(&stream,320,&data,&n,voice_now()+1000) && n==320 && !memcmp(data,samples+640,640));++cases;
    assert(voice_stream_read(&stream,0,&data,&n,voice_now()+1000)==-EINVAL);++cases;
    close_pipe(fds);
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};close(fds[1]);fds[1]=-1;
    assert(voice_stream_read(&stream,0,&data,&n,voice_now()+1000)==-ENODATA && !stream.loaded);++cases;close_pipe(fds);
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};assert(write(fds[1],samples,117)==117);close(fds[1]);fds[1]=-1;
    assert(voice_stream_read(&stream,0,&data,&n,voice_now()+1000)==-ENODATA && !stream.loaded);++cases;close_pipe(fds);
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};start=voice_now();
    assert(voice_stream_read(&stream,0,&data,&n,start+3000)==-ETIMEDOUT && voice_now()-start>=2000 && voice_now()-start<3000);++cases;close_pipe(fds);
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};start=voice_now();
    assert(voice_stream_read(&stream,0,&data,&n,start+60)==-ETIMEDOUT && voice_now()-start<500);++cases;close_pipe(fds);
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};stop_requested=SIGTERM;
    assert(voice_stream_read(&stream,0,&data,&n,voice_now()+1000)==-ECANCELED);++cases;
    stop_requested=SIGALRM;assert(voice_stream_read(&stream,0,&data,&n,voice_now()+1000)==-ETIMEDOUT);++cases;
    stop_requested=0;close_pipe(fds);
    stream=(struct voice_stream){.fd=-1};assert(voice_stream_read(&stream,0,&data,&n,voice_now()+1000)==-EBADF);++cases;
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};
    assert(write(fds[1],samples,1)==1);
    pid_t child=fork();assert(child>=0);
    if(!child) {
        close(fds[0]);struct timespec pause={.tv_nsec=10000000};nanosleep(&pause,NULL);
        assert(write(fds[1],samples+1,639)==639);close(fds[1]);_exit(0);
    }
    close(fds[1]);fds[1]=-1;
    assert(!voice_stream_read(&stream,0,&data,&n,voice_now()+1000) && n==320 && !memcmp(data,samples,640));
    assert(waitpid(child,&r,0)==child && WIFEXITED(r) && !WEXITSTATUS(r));++cases;close_pipe(fds);
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};child=fork();assert(child>=0);
    if(!child) {close(fds[0]);struct timespec pause={.tv_nsec=350000000};nanosleep(&pause,NULL);
        assert(write(fds[1],samples,640)==640);close(fds[1]);_exit(0);}
    close(fds[1]);fds[1]=-1;start=voice_now();
    assert(!voice_stream_read(&stream,0,&data,&n,start+3000) && voice_now()-start>=350 && n==320);
    assert(waitpid(child,&r,0)==child && WIFEXITED(r) && !WEXITSTATUS(r));++cases;close_pipe(fds);
    make_pipe(fds);stream=(struct voice_stream){.fd=fds[0]};assert(write(fds[1],samples,640)==640);
    assert(!voice_stream_read(&stream,0,&data,&n,voice_now()+3000));start=voice_now();
    assert(voice_stream_read(&stream,320,&data,&n,start+3000)==-ETIMEDOUT && voice_now()-start>=250 && voice_now()-start<1000);
    ++cases;close_pipe(fds);
    printf("%u real nonblocking pipe input scenarios passed\n",cases);return 0;
}
'''


CLI_PRELUDE = r'''
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#define SNDRV_CTL_IOCTL_CARD_INFO 10
#define SNDRV_PCM_IOCTL_INFO 11
#define SNDRV_PCM_STREAM_PLAYBACK 0
struct snd_ctl_card_info { int card;char id[16],driver[16],name[32]; };
struct snd_pcm_info { int card,device,stream;char id[64]; };
static int cli_open(const char *,int);
static ssize_t cli_read(int,void *,size_t);
static int cli_close(int);
static int cli_fcntl(int,int,...);
#define open cli_open
#define read cli_read
#define close cli_close
#define fcntl cli_fcntl
#define geteuid() 0
#define main voice_client_main
static int voice_socket_connect(const char *attempt,const char *uid) {
    (void)attempt;(void)uid;return -EPERM;
}
'''


CLI_HARNESS = r'''
#undef main
static unsigned cli_mode,cli_bytes,cli_opens,cli_now,cli_sets;
static int cli_open(const char *p,int flags) { (void)p;(void)flags;++cli_opens;errno=ENOENT;return -1; }
static ssize_t cli_read(int fd,void *out,size_t count) {
    assert(fd==0);
    if(cli_mode==0)return 0;
    if(cli_mode==1) {if(cli_bytes)return 0;memset(out,0,17);cli_bytes=17;return 17;}
    if(cli_mode==2) {errno=EAGAIN;return -1;}
    if(cli_mode==3 && !cli_bytes) {cli_bytes=1;errno=EINTR;return -1;}
    assert(count==640);memset(out,0,640);cli_bytes+=640;return 640;
}
static int cli_close(int fd) {(void)fd;assert(!"No descriptor should have opened");return -1;}
static int cli_fcntl(int fd,int request,...) {
    assert(fd==0);if(cli_mode==4){errno=EBADF;return -1;}
    if(request==F_GETFL)return 0;assert(request==F_SETFL);++cli_sets;return 0;
}
static int fake_ioctl(int fd,unsigned long req,void *p) {(void)fd;(void)req;(void)p;assert(!"No audio ioctl permitted");return -1;}
static int fake_clock(int c,struct timespec *p) {assert(c==CLOCK_MONOTONIC);p->tv_sec=cli_now/1000;p->tv_nsec=(cli_now%1000)*1000000UL;return 0;}
static int fake_poll(struct pollfd *p,unsigned long n,int timeout) {assert(n==1 && p->fd==0 && timeout==20);cli_now+=20;return 0;}
static int fake_sleep(const struct timespec *p,struct timespec *q) {(void)p;(void)q;return 0;}
int main(void) {
    unsigned cases=0,i;char *args[]={"client","--stream","1","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","320"};
    for(cli_mode=0;cli_mode<=4;cli_mode++) {
        cli_bytes=cli_opens=cli_now=cli_sets=0;stop_requested=0;
        assert(voice_client_main(5,args)==1);++cases;
        assert(cli_opens==(cli_mode==3?1:0));
        if(cli_mode!=4)assert(cli_sets==2);
    }
    char *bad[]={"0","321","80001","-1","bad"};
    for(i=0;i<5;i++) {args[4]=bad[i];cli_opens=cli_bytes=cli_sets=0;
        assert(voice_client_main(5,args)==1 && !cli_opens && !cli_bytes && !cli_sets);++cases;}
    printf("%u real CLI pre-audio input-gate scenarios passed\n",cases);return 0;
}
'''


class VoicePCMClientChecks(unittest.TestCase):
    def test_call_profile_plays_thirty_seconds_and_cancels_without_drain(self):
        source=read_client_source();source=source[source.index('#define VOICE_RATE'):source.index('#ifndef VOICE_PCM_TEST')]
        harness=HARNESS[:HARNESS.index('int main(void)')].replace('audio[160000]','audio[960000]')
        harness+=r'''
static unsigned stop_at;
static int paced_source(void *context,unsigned offset,const unsigned char **data,unsigned *frames,uint64_t deadline) {
    (void)context;(void)deadline;elapsed=offset/16;
    if(stop_at && offset>=stop_at)stop_requested=SIGTERM;
    *data=audio+offset*2;*frames=320;return 0;
}
int main(void) {
    struct voice_source s={NULL,480000,paced_source};struct voice_report r;
    (void)make_wave;(void)faulting_source;(void)voice_play_fd;(void)voice_parse_wave;
    reset();assert(!voice_play_source(9,&s,&r));assert(r.accepted_frames==480000 && r.drained && r.elapsed_ms>=29980);
    reset();stop_at=160000;assert(voice_play_source(9,&s,&r)==-ECANCELED);
    assert(r.accepted_frames==160000 && !r.drained && calls[7]==1 && calls[8]==1);
    puts("Thirty-second streaming and cancellation beyond old deadlines passed");return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix='voice-call-flow-') as directory:
            path=Path(directory);(path/'client.c').write_text('#define ORIGINAL_SIM_CALL_SESSION\n'+PRELUDE+source+harness)
            subprocess.run(['/usr/bin/clang','-std=gnu11','-Wall','-Wextra','-Werror','-fsanitize=address,undefined','-g',str(path/'client.c'),'-o',str(path/'client')],check=True)
            result=subprocess.run([str(path/'client')],capture_output=True,text=True,check=True);print(result.stdout.strip())

    def test_socket_identity_and_failures_before_any_audio(self):
        header = Path(__file__).with_name("voice_pcm_socket.h").read_text()
        prelude = r'''
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#ifndef SOCK_CLOEXEC
#define SOCK_CLOEXEC 0x80000
#define SOCK_NONBLOCK 0x800
#endif
#ifndef SO_PEERCRED
#define SO_PEERCRED 17
struct ucred { int pid;unsigned uid,gid; };
#endif
static int mode,opened,closed;
static int check_socket(int family,int type,int protocol) {
    assert(family==AF_UNIX && type==(SOCK_STREAM|SOCK_CLOEXEC|SOCK_NONBLOCK) && !protocol);
    ++opened;if(mode==1){errno=EMFILE;return -1;}return 42;
}
static int check_connect(int fd,const struct sockaddr *address,socklen_t size) {
    const struct sockaddr_un *a=(const struct sockaddr_un *)address;
    assert(fd==42 && a->sun_family==AF_UNIX && !a->sun_path[0]);
    assert(!strcmp(a->sun_path+1,"original-sim-pcm-0123456789abcdef0123456789abcdef"));
    assert(size==offsetof(struct sockaddr_un,sun_path)+1+strlen(a->sun_path+1));
    if(mode==2){errno=EACCES;return -1;}
    if(mode>=3 && mode<=7 || mode==11){errno=EINPROGRESS;return -1;}
    if(mode==12 || mode==13){errno=mode==12?EAGAIN:EINTR;return -1;}return 0;
}
static int check_poll(struct pollfd *p,nfds_t count,int milliseconds) {
    assert(count==1 && p->fd==42 && p->events==POLLOUT && milliseconds==2000);
    if(mode==3)return 0;if(mode==4){errno=EINTR;return -1;}p->revents=POLLOUT;return 1;
}
static int check_get(int fd,int level,int name,void *out,socklen_t *length) {
    assert(fd==42 && level==SOL_SOCKET);
    if(name==SO_ERROR){
        if(mode==6){errno=EBADF;return -1;}
        *(int *)out=mode==5?ECONNREFUSED:0;
        *length=mode==7?0:sizeof(int);return 0;
    }
    assert(name==SO_PEERCRED);
    if(mode==10){errno=EACCES;return -1;}
    ((struct ucred *)out)->uid=mode==8?12346:12345;
    *length=mode==9?0:sizeof(struct ucred);return 0;
}
static int check_close(int fd){assert(fd==42);++closed;return 0;}
#define socket check_socket
#define connect check_connect
#define poll check_poll
#define getsockopt check_get
#define close check_close
'''
        # The actual connector is compiled; only OS boundary calls are mocked.
        prelude = prelude.replace("#include <stdio.h>", "#include <stdio.h>\n#include <stddef.h>")
        prelude = prelude.replace("if(mode>=3 && mode<=7 || mode==11)", "if((mode>=3 && mode<=7) || mode==11)")
        harness = r'''
int main(void) {
    const char *attempt="0123456789abcdef0123456789abcdef";
    int errors[]={0,-EMFILE,-EACCES,-ETIMEDOUT,-EINTR,-ECONNREFUSED,-EBADF,-EIO,-EPERM,-EPERM,-EACCES,0,-EAGAIN,-EINTR};
    unsigned cases=0,i;
    for(mode=0;mode<14;++mode){opened=closed=0;
        int result=voice_socket_connect(attempt,"12345");
        assert(result==(errors[mode]?errors[mode]:42));assert(opened==1);
        assert(closed==(errors[mode] && mode!=1));++cases;
    }
    const char *uids[]={"","0","9999","-12345","+12345","12345;id","2147483648","99999999999"};
    for(i=0;i<sizeof(uids)/sizeof(uids[0]);++i){opened=0;
        assert(voice_socket_connect(attempt,uids[i])==-EINVAL && !opened);++cases;}
    const char *attempts[]={"","0123456789abcdef0123456789abcde","A123456789abcdef0123456789abcdef","0123456789abcdef0123456789abcdef0"};
    for(i=0;i<sizeof(attempts)/sizeof(attempts[0]);++i){opened=0;
        assert(voice_socket_connect(attempts[i],"12345")==-EINVAL && !opened);++cases;}
    printf("%u real socket connector identity/failure scenarios passed\n",cases);return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix="voice-socket-host-") as directory:
            path = Path(directory)
            source = path / "socket.c"
            source.write_text(prelude + header + harness)
            binary = path / "socket"
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-fsanitize=address,undefined", "-g", str(source), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], check=True, capture_output=True, text=True, timeout=10)
            self.assertIn("26 real socket connector identity/failure scenarios passed", result.stdout)
            print(result.stdout.strip())

    def test_actual_client_with_faulting_callbacks(self):
        source = read_client_source()
        source = source[source.index("#define VOICE_RATE"):source.index("#ifndef VOICE_PCM_TEST")]
        with tempfile.TemporaryDirectory(prefix="voice-pcm-host-") as directory:
            path = Path(directory)
            harness = path / "client.c"
            harness.write_text(PRELUDE + source + HARNESS)
            binary = path / "client"
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-fsanitize=address,undefined", "-g", str(harness), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], check=True, capture_output=True, text=True)
            self.assertRegex(result.stdout, r"\d+ real client flow/parser scenarios passed")
            print(result.stdout.strip())

    def test_actual_stream_reader_with_real_pipes(self):
        source = read_client_source()
        timing = source[source.index("static uint64_t voice_now"):source.index("static int voice_ioctl")]
        reader = source[source.index("struct voice_stream {"):source.index("static int voice_read_text")]
        with tempfile.TemporaryDirectory(prefix="voice-pipe-host-") as directory:
            path = Path(directory)
            harness = path / "pipe.c"
            harness.write_text(STREAM_PRELUDE + timing + reader + STREAM_HARNESS)
            binary = path / "pipe"
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-fsanitize=address,undefined", "-g", str(harness), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], check=True, capture_output=True, text=True, timeout=10)
            self.assertIn("15 real nonblocking pipe input scenarios passed", result.stdout)
            print(result.stdout.strip())

    def test_stream_cli_cannot_open_audio_before_first_complete_period(self):
        source = read_client_source()
        source = source[source.index("#define VOICE_RATE"):].replace("#ifndef VOICE_PCM_TEST\n", "")
        source = source.rsplit("#endif", 1)[0]
        with tempfile.TemporaryDirectory(prefix="voice-cli-host-") as directory:
            path = Path(directory)
            harness = path / "cli.c"
            harness.write_text(PRELUDE + CLI_PRELUDE + source + CLI_HARNESS)
            binary = path / "cli"
            subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-fsanitize=address,undefined", "-g", str(harness), "-o", str(binary)], check=True)
            result = subprocess.run([str(binary)], check=True, capture_output=True, text=True, timeout=10)
            self.assertIn("10 real CLI pre-audio input-gate scenarios passed", result.stdout)
            print(result.stdout.splitlines()[-1])

    def test_card_identity_is_rechecked_while_module_pinned(self):
        source = read_client_source()
        source = source[source.index("static int voice_read_text"):source.index("static void voice_signal")]
        limits=Path(__file__).with_name('voice_session_limits.h').read_text()
        for session in [False,True]:
            with self.subTest(session=session),tempfile.TemporaryDirectory(prefix="voice-card-host-") as directory:
                path = Path(directory)
                harness = path / "card.c"
                prelude=TARGET_PRELUDE.replace('original_sim_voice','original_sim_call') if session else TARGET_PRELUDE
                profile='#define ORIGINAL_SIM_CALL_SESSION\n' if session else ''
                body=TARGET_HARNESS.replace('original_sim_voice','original_sim_call') if session else TARGET_HARNESS
                harness.write_text(profile+limits+prelude+source+body)
                binary = path / "card"
                subprocess.run(["/usr/bin/clang", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                                "-fsanitize=address,undefined", "-g", str(harness), "-o", str(binary)], check=True)
                result = subprocess.run([str(binary)], check=True, capture_output=True, text=True)
                self.assertIn("24 real card identity/pinning scenarios passed", result.stdout)
                print(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
