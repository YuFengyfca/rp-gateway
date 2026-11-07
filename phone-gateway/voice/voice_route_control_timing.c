// SPDX-License-Identifier: GPL-2.0
/* Optional metadata-only timing wrapper. The included production controller
 * is unchanged; every ioctl result and errno is returned to it unchanged.
 * No PCM device or extra control write is introduced by this wrapper.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <sound/asound.h>

typedef int (*route_timing_ioctl_fn)(int,unsigned long,void *);
static int route_real_ioctl(int fd,unsigned long op,void *arg) { return ioctl(fd,op,arg); }
static route_timing_ioctl_fn route_driver_ioctl = route_real_ioctl;
static int (*route_clock)(clockid_t,struct timespec *) = clock_gettime;
static uint64_t route_calls[5],route_ns[5],route_write_ns[8],route_begin_ns;
static bool route_clock_ok=true;
static uint64_t route_now_ns(void)
{
    struct timespec ts;
    if(route_clock(CLOCK_MONOTONIC,&ts)<0 || ts.tv_sec<0 || ts.tv_nsec<0 || ts.tv_nsec>=1000000000L) {
        route_clock_ok=false;return 0;
    }
    return (uint64_t)ts.tv_sec*1000000000ULL+(uint64_t)ts.tv_nsec;
}
static int route_timed_ioctl(int fd,unsigned long op,void *arg)
{
    unsigned int kind=op==SNDRV_CTL_IOCTL_CARD_INFO?0:op==SNDRV_CTL_IOCTL_ELEM_INFO?1:
        op==SNDRV_CTL_IOCTL_ELEM_READ?2:op==SNDRV_CTL_IOCTL_ELEM_WRITE?3:4;
    int entry_errno=errno;
    uint64_t begin=route_now_ns();
    errno=entry_errno;
    int ret=route_driver_ioctl(fd,op,arg),saved_errno=errno;
    uint64_t end=route_now_ns(),elapsed=0;
    if(route_clock_ok && end>=begin)elapsed=end-begin;
    else route_clock_ok=false;
    if(kind==3) {
        if(route_calls[kind]<8)route_write_ns[route_calls[kind]]=elapsed;
        else route_clock_ok=false;
    }
    route_calls[kind]++;route_ns[kind]+=elapsed;
    errno=saved_errno;return ret;
}
static bool route_timing_report(const char *nonce,int result)
{
    if(!nonce || strlen(nonce)!=32)return false;
    for(unsigned int i=0;i<32;i++)if(!((nonce[i]>='0'&&nonce[i]<='9')||(nonce[i]>='a'&&nonce[i]<='f')))return false;
    uint64_t end=route_now_ns();
    fprintf(stderr,"{\"phase\":\"native-route-timing\",\"attempt\":\"%s\",\"clock\":\"MONOTONIC\",\"clockOk\":%s,\"exitCode\":%d,\"startedNs\":%llu,\"endedNs\":%llu,\"calls\":[",
        nonce,route_clock_ok?"true":"false",result,(unsigned long long)route_begin_ns,(unsigned long long)end);
    for(unsigned int i=0;i<5;i++)fprintf(stderr,"%s%llu",i?",":"",(unsigned long long)route_calls[i]);
    fprintf(stderr,"],\"ns\":[");
    for(unsigned int i=0;i<5;i++)fprintf(stderr,"%s%llu",i?",":"",(unsigned long long)route_ns[i]);
    fprintf(stderr,"],\"writeNs\":[");
    for(unsigned int i=0;i<8;i++)fprintf(stderr,"%s%llu",i?",":"",(unsigned long long)route_write_ns[i]);
    fprintf(stderr,"]}\n");return true;
}

#define ioctl route_timed_ioctl
#define main route_control_main
#include "voice_route_control.c"
#undef main
#undef ioctl

int main(int argc,char **argv)
{
    route_begin_ns=route_now_ns();
    int code=route_control_main(argc,argv);
    route_timing_report(getenv("ORIGINAL_SIM_ROUTE_TIMING_NONCE"),code);
    return code;
}
