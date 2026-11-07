"""Generated real capture plus real startup processor, hardware/socket fixture."""
import json
import subprocess
import tempfile
import hashlib
from unittest import mock
from pathlib import Path
import unittest
from build_continuous_capture import derive, derive_startup_buffer
from build_startup_audio import build
import test_native_dump_capture as capture

HERE = Path(__file__).resolve().parent
GLOBALS = '''
#include "startup_audio_buffer.h"
static bool call_preparing,warm_active_verified,warm_fresh_reported;
static uint64_t warm_active_at;
static unsigned warm_held_frames,warm_active_frames;
static int warm_try_active(void);
static int startup_release_gate(struct startup_audio_buffer *);
static uint64_t preparing_boot_ms(void);
'''
HARNESS = r'''
static unsigned scenario, gate_checks, sends, nonzero_sends, verified;
static unsigned active_at, root_at, sip_at;
static uint64_t preparing_boot_ms(void) { return elapsed; }
static int warm_try_active(void) {
    ++gate_checks;
    if(elapsed<active_at)return 0;
    ++verified;warm_active_at=elapsed;warm_active_verified=true;return 1;
}
static int dump_call_ready(void) { return elapsed>=root_at; }
static int startup_release_gate(struct startup_audio_buffer *buffer) {
    ++gate_checks;
    if(scenario==2)return -EPERM;
    if(scenario==3 || scenario==4 || elapsed<sip_at)return 0;
    assert(elapsed>=active_at && call_forwarding_ready);
    assert(!startup_audio_select_tail(buffer, 24000));
    return 1;
}
static ssize_t fixture_send(int fd,const void *data,size_t bytes,int flags) {
    assert(fd==123 && bytes && bytes<=DUMP_PERIOD*DUMP_FRAME_BYTES && flags==(MSG_DONTWAIT|MSG_NOSIGNAL));
    assert(elapsed>=active_at);
    if(call_preparing)assert(warm_active_verified);
    ++sends;bool nonzero=false;
    for(size_t i=0;i<bytes;i++)if(((const unsigned char *)data)[i])nonzero=true;
    if(nonzero) {
        assert(scenario!=2 && scenario!=3 && scenario!=4 && scenario!=5);
        assert(elapsed>=sip_at && call_forwarding_ready);++nonzero_sends;
    }
    return (ssize_t)bytes;
}
int main(void) {
    for(scenario=0;scenario<7;++scenario) {
        mode=scenario==4?32:scenario==5?13:0;
        elapsed=100;generated=0;running=false;commits=maps=unmaps=0;dump_stop=0;
        memset(calls,0,sizeof(calls));memset(ring,0,sizeof(ring));
        call_preparing=scenario!=6;call_forwarding_ready=false;warm_active_verified=false;
        warm_fresh_reported=false;warm_active_frames=warm_held_frames=0;warm_active_at=0;
        stream_fd=123;stream_bytes=0;sends=nonzero_sends=gate_checks=verified=0;
        active_at=scenario==1?12000:scenario==6?100:1000;
        root_at=active_at+500;sip_at=root_at+200;
        struct dump_report report;int ret=dump_capture(9,&report);
        fprintf(stderr,"startupCapture=%u ret=%d elapsed=%u frames=%u\n",scenario,ret,elapsed,report.frames);
        if(scenario==2)assert(ret==-EPERM && !nonzero_sends && elapsed<2000);
        else if(scenario==3 || scenario==4) {
            assert(ret==-ETIMEDOUT && !nonzero_sends && elapsed>=root_at+10000 && elapsed<=root_at+10020);
            assert(gate_checks>100);
        } else if(scenario==5)assert(ret==-ECANCELED && !sends);
        else {
            assert(!ret && nonzero_sends>100 && report.elapsed_ms>=30000);
            assert(calls[SNDRV_PCM_IOCTL_START]==1 && calls[SNDRV_PCM_IOCTL_PREPARE]==1);
            if(call_preparing)assert(verified==1 && warm_fresh_reported);
        }
        assert(calls[SNDRV_PCM_IOCTL_DROP]==1 && calls[SNDRV_PCM_IOCTL_HW_FREE]==1 && unmaps==1);
        printf("{\"scenario\":%u,\"ret\":%d,\"frames\":%u,\"sends\":%u,\"nonzeroSends\":%u}\n",scenario,ret,report.frames,sends,nonzero_sends);
    }
    return 0;
}
'''


class StartupCaptureChecks(unittest.TestCase):
    def test_apk_packager_rejects_stale_or_mismatched_inputs_before_gradle(self):
        import build_native_gateway as packager
        source=derive_startup_buffer(derive((HERE/'native_dump_capture.c').read_text(),
                                            (HERE/'preparing_capture.c').read_text()))
        names=['native_marker_publish.c','voice_session_limits.h','voice_pcm_socket.h',
               'startup_media_release.h','startup_audio_buffer.h','startup_audio_buffer.c',
               'startup_audio_tempo.h','startup_audio_tempo.cpp']
        base=dict(startupBufferEnabled=True,experimentalDmaRearm=False,
                  binarySha256=hashlib.sha256(b'fixture-binary').hexdigest(),
                  sourceSha256=hashlib.sha256(source.encode()).hexdigest(),
                  sourceIncludesSha256={name:hashlib.sha256((HERE/name).read_bytes()).hexdigest() for name in names})
        for mode in range(8):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                directory=Path(directory);(directory/'voice_call_capture').write_bytes(b'fixture-binary')
                value=json.loads(json.dumps(base))
                if mode==0:(directory/'voice_call_capture').write_bytes(b'changed')
                if mode==1:value['startupBufferEnabled']=False
                if mode==2:value['experimentalDmaRearm']=True
                if mode==3:value['sourceSha256']='0'*64
                if mode==4:value['sourceIncludesSha256'].pop(names[0])
                if mode==5:value['sourceIncludesSha256']['../foreign']='0'*64
                if mode==6:value['sourceIncludesSha256'][names[0]]='0'*64
                (directory/'build-evidence.json').write_text(json.dumps(value))
                output=HERE/'native_call_gateway.apk' if mode==7 else directory/'candidate.apk'
                with mock.patch.object(packager.subprocess,'run',side_effect=AssertionError('Unexpected Gradle invocation')):
                    with self.assertRaises(ValueError):packager.build(directory,output)

    def test_release_metadata_nonce_permissions_stop_and_boottime(self):
        fixture = r'''
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include "startup_audio_buffer.h"
static char call_attempt[33]="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
static unsigned scenario, current, stats_calls, selections, stat_calls;
static unsigned selected_keep;
static char payload[128];
static int fake_lstat(const char *path,struct stat *st) {
    if(strstr(path,"/stop")){if(scenario==16)return 0;errno=ENOENT;return -1;}
    memset(st,0,sizeof(*st));st->st_mode=(scenario==1?S_IFLNK:S_IFDIR)|(scenario==3?0755:0700);
    st->st_uid=scenario==2?0:10145;return 0;
}
static int fake_open(const char *path,int flags) {
    assert(flags==(O_RDONLY|O_CLOEXEC|O_NOFOLLOW));
    current=strstr(path,"/media-release")?1:2;stat_calls=0;
    if((scenario==4 && current==1)||(scenario==20 && current==2)){errno=ENOENT;return -1;}
    if(scenario==5){errno=EACCES;return -1;}
    if(current==1)snprintf(payload,sizeof(payload),"%s\n",scenario==15?"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb":call_attempt);
    else if(scenario==21)snprintf(payload,sizeof(payload),"%s\nactiveBootMs=10001\n",call_attempt);
    else if(scenario==22)snprintf(payload,sizeof(payload),"%s\nactiveBootMs=1\n",call_attempt);
    else if(scenario==23)snprintf(payload,sizeof(payload),"%s\nactiveBootMs=+9000\n",call_attempt);
    else if(scenario==25)snprintf(payload,sizeof(payload),"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\nactiveBootMs=9000\n");
    else snprintf(payload,sizeof(payload),"%s\nactiveBootMs=9000%s",call_attempt,scenario==24?"":"\n");
    return 31;
}
static int fake_fstat(int fd,struct stat *st) {
    assert(fd==31);memset(st,0,sizeof(*st));
    st->st_mode=(scenario==6?S_IFDIR:S_IFREG)|(scenario==8?0644:0600);
    st->st_uid=scenario==7?0:10145;st->st_nlink=scenario==9?2:1;
    st->st_size=scenario==10?0:scenario==11?128:(off_t)strlen(payload);
    st->st_dev=3;st->st_ino=5;
    if(scenario==14 && ++stat_calls>1)++st->st_size;
    return 0;
}
static ssize_t fake_read(int fd,void *out,size_t n) {
    assert(fd==31 && n==127);size_t size=strlen(payload);memcpy(out,payload,size);
    if(scenario==13)((char *)out)[0]=0;
    return (ssize_t)size-(scenario==12?1:0);
}
static int fake_close(int fd){assert(fd==31);return 0;}
static bool preparing_nonce(const char *n){return n && strlen(n)==32 && strspn(n,"0123456789abcdef")==32;}
static bool preparing_directory(const char *p){assert(strstr(p,"/data/local/tmp/"));return scenario!=19;}
static int preparing_private_text(const char *p,char *out,size_t n) {
    snprintf(out,n,"%s",scenario==18 && strstr(p,"call.lock")?"wrong":call_attempt);return 0;
}
static int dump_text(const char *p,char *out,size_t n){assert(strstr(p,"attempt_id"));snprintf(out,n,"%s",scenario==17?"wrong":call_attempt);return 0;}
static uint64_t preparing_boot_ms(void){return scenario==26?UINT64_MAX:scenario==22?66000:10000;}
int startup_audio_select_tail(struct startup_audio_buffer *p,unsigned keep){assert(p==(void *)1);++selections;selected_keep=keep;return 0;}
int startup_audio_get_stats(const struct startup_audio_buffer *p,struct startup_audio_stats *s){assert(p==(void *)1);memset(s,0,sizeof(*s));s->queued_frames=selected_keep;++stats_calls;return 0;}
#define lstat fake_lstat
#define open fake_open
#define fstat fake_fstat
#define read fake_read
#define close fake_close
#include "startup_media_release.h"
int main(void) {
    for(scenario=0;scenario<27;++scenario) {
        selections=stats_calls=0;selected_keep=0;
        int ret=startup_release_gate((void *)1);
        if(scenario==0)assert(ret==1 && selections==1 && stats_calls==1 && selected_keep==54720);
        else {
            if(scenario==4)assert(ret==0);else assert(ret<0);
            assert(!selections && !stats_calls);
        }
    }
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix='startup-release-') as directory:
            source,binary=Path(directory)/'release.c',Path(directory)/'release'
            source.write_text(fixture)
            result=subprocess.run(['cc','-O2','-UNDEBUG','-std=c11','-Wall','-Wextra','-Werror',
                                   '-fsanitize=address,undefined','-I'+str(HERE),str(source),'-o',str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            result=subprocess.run([str(binary)],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_generated_capture_preserves_admission_pacing_and_control_timeouts(self):
        source = derive_startup_buffer(derive((HERE/'native_dump_capture.c').read_text(),
                                             (HERE/'preparing_capture.c').read_text()))
        anchor = '#if defined(ORIGINAL_SIM_VOICE_CAPTURE) || defined(ORIGINAL_SIM_DUMP_IRQ_CAPTURE)'
        source = source.replace(anchor, anchor+'\n'+GLOBALS)
        # Restrict the synthetic hardware fixture to stop advancing after the
        # forwarding gate in scenario 4, independently of control-plane time.
        harness = capture.HARNESS[:capture.HARNESS.index('int main(void)')]
        harness = harness.replace('if(mode!=10 &&', 'if(mode!=10 && (mode!=32 || elapsed<1800) &&')
        original = capture.HARNESS
        prelude = '''\n#include <sys/socket.h>
static ssize_t fixture_send(int,const void *,size_t,int);
#define send fixture_send
#define ORIGINAL_SIM_DUMP_STREAM
'''
        # check_core reuses the common clock/ioctl fixture. Replace only that
        # module-local fixture for this invocation and restore it afterwards.
        try:
            capture.HARNESS = harness+'int main(void) {return 0;}\n'
            output = capture.NativeDumpCaptureChecks.check_core(self,False,True,session=True,
                source_override=source,session_harness=HARNESS,session_prelude=prelude,
                session_build=lambda directory,path:build(directory/'linked',path,sanitizers=True))
        finally:
            capture.HARNESS = original
        rows = [json.loads(line) for line in output.splitlines() if line.startswith('{"scenario"')]
        self.assertEqual(len(rows),7)
        summaries = [json.loads(line) for line in output.splitlines() if '"phase":"native-startup-buffer-summary"' in line]
        self.assertEqual(len(summaries),7)
        self.assertTrue(summaries[0]['released'])
        self.assertGreater(summaries[1]['overwrittenFrames'],0)
        self.assertGreater(summaries[1]['boundaryTrimmedFrames'],0)
        self.assertFalse(summaries[2]['released'])


if __name__ == '__main__':
    unittest.main()
