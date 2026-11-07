// SPDX-License-Identifier: GPL-2.0
// One-second diagnostic. No raw sink, socket, forwarding or playback.
#define _GNU_SOURCE
#include <errno.h>
#include <unistd.h>
static ssize_t preparing_forbid_audio_write(int fd,const void *data,size_t size) {
    (void)fd;(void)data;(void)size;errno=EPERM;return -1;
}
#include "preparing_capture_core.c"
#undef write

static bool preparing_nonce(const char *value) {
    if(!value || strlen(value)!=32)return false;
    for(unsigned i=0;i<32;i++)if(!((value[i]>='0'&&value[i]<='9')||(value[i]>='a'&&value[i]<='f')))return false;
    return true;
}
static bool preparing_evidence(const char *text,const char *attempt,uint64_t now) {
    unsigned long long began,ended;char nonce[33],canonical[384];int used=0;
    if(!preparing_nonce(attempt) || now==UINT64_MAX ||
       sscanf(text,"{\"preparing_call_verified\":true,\"phase\":\"DIALING\",\"original_hal_verified\":true,\"began_elapsed_ms\":%llu,\"checked_elapsed_ms\":%llu,\"attempt\":\"%32[0-9a-f]\"}%n",&began,&ended,nonce,&used)!=3 ||
       used!=(int)strlen(text) || strcmp(nonce,attempt) || began>ended || ended-began>1000 || ended>now || now-ended>250)return false;
    int n=snprintf(canonical,sizeof(canonical),"{\"preparing_call_verified\":true,\"phase\":\"DIALING\",\"original_hal_verified\":true,\"began_elapsed_ms\":%llu,\"checked_elapsed_ms\":%llu,\"attempt\":\"%s\"}",began,ended,nonce);
    return n>0 && (size_t)n<sizeof(canonical) && !strcmp(canonical,text);
}
static bool preparing_running(const char *text) {
    return text && !strncmp(text,"state: RUNNING\n",sizeof("state: RUNNING\n")-1);
}
static int preparing_private_text(const char *path,char *out,size_t size) {
    struct stat before,after;int fd=open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW);ssize_t n;int ret=-EPERM;
    if(fd<0)return -errno;
    if(fstat(fd,&before) || !S_ISREG(before.st_mode) || before.st_uid!=0 ||
       (before.st_mode&0777)!=0600 || before.st_size<=0 || (uint64_t)before.st_size>=size)goto done;
    n=read(fd,out,size);
    if(n!=before.st_size || fstat(fd,&after) || before.st_ino!=after.st_ino ||
       before.st_size!=after.st_size || memchr(out,0,(size_t)n))goto done;
    if(out[n-1]=='\n')n--;
    out[n]=0;ret=0;
done:close(fd);return ret;
}
static bool preparing_directory(const char *path) {
    struct stat st;return !lstat(path,&st) && S_ISDIR(st.st_mode) && st.st_uid==0 && (st.st_mode&0777)==0700;
}
static uint64_t preparing_boot_ms(void) {
    struct timespec t;if(clock_gettime(CLOCK_BOOTTIME,&t) || t.tv_sec<0)return UINT64_MAX;
    return (uint64_t)t.tv_sec*1000U+(uint64_t)t.tv_nsec/1000000U;
}
static void preparing_signal(int value) { dump_stop=value; }
int main(int argc,char **argv) {
    char directory[192],path[256],text[512],status[1024];struct stat st;struct snd_pcm_info info;
    struct dump_report report={0};dev_t expected;int fd=-1,claim=-1,ret=-EPERM;
    if(argc==2 && !strcmp(argv[1],"--print-profile")) {
        puts("{\"profile\":\"preparing-pcm16-energy\",\"captureMs\":1000,\"rawSink\":false,\"network\":false,\"playback\":false}");return 0;
    }
    if(argc==2 && !strcmp(argv[1],"--inspect-only")) {
        ret=dump_metadata(&expected);printf("{\"metadataReady\":%s,\"pcmOpened\":false}\n",ret?"false":"true");return ret?2:0;
    }
    if(argc!=3 || strcmp(argv[1],"--probe") || getuid()!=0 || geteuid()!=0 || !preparing_nonce(argv[2]))return 2;
    struct sigaction action={0};action.sa_handler=preparing_signal;sigemptyset(&action.sa_mask);
    if(sigaction(SIGINT,&action,NULL)||sigaction(SIGTERM,&action,NULL)||sigaction(SIGHUP,&action,NULL)||sigaction(SIGALRM,&action,NULL))return 2;
    alarm(4);
    snprintf(directory,sizeof(directory),"/data/local/tmp/original-sim-native-voice/%s",argv[2]);
    if(!preparing_directory(directory) || !preparing_directory("/data/local/tmp/original-sim-call.lock"))goto done;
    snprintf(path,sizeof(path),"%s/owner",directory);
    if(preparing_private_text(path,text,sizeof(text)) || strcmp(text,argv[2]))goto done;
    if(preparing_private_text("/data/local/tmp/original-sim-call.lock/owner",text,sizeof(text)) || strcmp(text,argv[2]))goto done;
    if(dump_text("/sys/module/original_sim_call/parameters/attempt_id",text,sizeof(text)) || strcmp(text,argv[2]))goto done;
    snprintf(path,sizeof(path),"%s/early-capture-permit",directory);
    if(preparing_private_text(path,text,sizeof(text)) || strcmp(text,argv[2]))goto done;
    snprintf(path,sizeof(path),"%s/early-capture-configured",directory);
    if(preparing_private_text(path,text,sizeof(text)) || strcmp(text,argv[2]))goto done;
    snprintf(path,sizeof(path),"/data/user/0/com.callagent.gateway/files/native-call-assets/%s/stop",argv[2]);
    if(lstat(path,&st)==0 || errno!=ENOENT){ret=-ECANCELED;goto done;}
    snprintf(path,sizeof(path),"%s/early-call-state.json",directory);
    if(preparing_private_text(path,text,sizeof(text)) || !preparing_evidence(text,argv[2],preparing_boot_ms()))goto done;
    if(dump_text("/proc/asound/card0/pcm5c/sub0/status",status,sizeof(status)) || !preparing_running(status))goto done;
    if(dump_text("/proc/asound/card0/pcm5p/sub0/status",status,sizeof(status)) || !preparing_running(status))goto done;
    if(dump_metadata(&expected) || dump_stop || !preparing_evidence(text,argv[2],preparing_boot_ms()))goto done;
    snprintf(path,sizeof(path),"%s/early-capture.claimed",directory);
    claim=open(path,O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600);if(claim<0)goto done;close(claim);claim=-1;
    printf("{\"phase\":\"preparing-capture-admitted\",\"attempt\":\"%s\",\"bootMs\":%llu,\"monotonicMs\":%llu,\"probe\":%s}\n",argv[2],(unsigned long long)preparing_boot_ms(),(unsigned long long)dump_now(),text);fflush(stdout);
    if(dump_stop || !preparing_evidence(text,argv[2],preparing_boot_ms()))goto done;
    fd=open(DUMP_NODE,O_RDWR|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW);if(fd<0){ret=-errno;goto done;}
    if(fstat(fd,&st)||!S_ISCHR(st.st_mode)||st.st_rdev!=expected){ret=-ESTALE;goto done;}
    memset(&info,0,sizeof(info));
    if(ioctl(fd,SNDRV_PCM_IOCTL_INFO,&info)||info.card!=0||info.device!=DUMP_DEVICE||info.stream!=SNDRV_PCM_STREAM_CAPTURE||strncmp((char *)info.id,DUMP_ID,sizeof(info.id))){ret=-ESTALE;goto done;}
    ret=dump_capture(fd,&report);
done:
    if(fd>=0 && close(fd)<0 && !ret)ret=-errno;
    if(claim>=0)close(claim);
    alarm(0);
    printf("{\"phase\":\"preparing-capture-finished\",\"result\":%d,\"stage\":\"%s\",\"started\":%s,\"frames\":%u,\"elapsedMs\":%llu,\"cleanupError\":%d,\"rawSaved\":false,\"networkForwarded\":false}\n",ret,report.stage?report.stage:"admission",report.started?"true":"false",report.frames,(unsigned long long)report.elapsed_ms,report.cleanup_error);
    return ret?3:0;
}
