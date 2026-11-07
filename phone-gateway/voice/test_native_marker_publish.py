"""Real filesystem atomic/no-replace publication, with host UID/fault adapters."""
from pathlib import Path
import json,os,subprocess,tempfile,unittest
HERE=Path(__file__).resolve().parent
class NativeMarkerChecks(unittest.TestCase):
    def test_actual_publisher_atomic_ownership_and_failures(self):
        admission=(HERE/'preparing_capture.c').read_text()
        pure=admission[admission.index('static bool preparing_nonce('):admission.index('static bool preparing_evidence(')]
        pure+=admission[admission.index('static int preparing_private_text('):admission.index('static bool preparing_directory(')]
        prefix=r'''#define _GNU_SOURCE
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#include <sys/stat.h>
static int fixture_lstat(const char *p,struct stat *s){int r=lstat(p,s);if(!r)s->st_uid=getenv("WRONG_UID")?123:0;return r;}
static int fixture_fstat(int fd,struct stat *s){int r=fstat(fd,s);if(!r)s->st_uid=getenv("WRONG_UID")?123:0;return r;}
static uid_t fixture_uid(void){return getenv("NOT_ROOT")?123:0;}
static ssize_t fixture_write(int fd,const void *p,size_t n){static bool interrupted;if(getenv("WRITE_FAIL")){errno=ENOSPC;return -1;}if(getenv("SHORT_WRITE")){if(!interrupted){interrupted=true;errno=EINTR;return -1;}if(n>3)n=3;}return write(fd,p,n);}
static int fixture_linkat(int d,const char *p,int out,const char *name,int flags){if(getenv("LINK_FAIL") && !strcmp(name,"early-check-request")){errno=EIO;return -1;}return linkat(d,p,out,name,flags);}
#define getuid fixture_uid
#define geteuid fixture_uid
#define lstat fixture_lstat
#define fstat fixture_fstat
#define write fixture_write
#define linkat fixture_linkat
static unsigned long long dump_now(void){return 1000;}
'''
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);sessions=root/'sessions';sessions.mkdir();code=prefix+pure+(HERE/'native_marker_publish.c').read_text()+'''\nint main(int argc,char **argv){if(argc<3)return 2;return marker_publish(argc-2,argv+2,argv[1]);}\n'''
            code=code.replace('/data/local/tmp/original-sim-native-voice/%s',str(sessions)+'/%s')
            c=root/'publish.c';binary=root/'publish';c.write_text(code)
            built=subprocess.run(['cc','-Wall','-Wextra','-Werror',str(c),'-o',str(binary)],capture_output=True,text=True);self.assertEqual(built.returncode,0,built.stderr)
            names=['early-capture-configured','early-capture-permit','early-check-request'];number=0
            def stage():
                nonlocal number
                number+=1;nonce=f'{number:032x}';d=sessions/nonce;d.mkdir(mode=0o700);(d/'owner').write_text(nonce+'\n');(d/'owner').chmod(0o600);return nonce,d
            def run(nonce,markers=names,**env):return subprocess.run([str(binary),nonce,*markers],env={**os.environ,**env},capture_output=True,text=True)
            n,d=stage();r=run(n);self.assertEqual(r.returncode,0,r.stderr)
            for name in names:self.assertEqual((d/name).read_text(),n+'\n');self.assertEqual((d/name).stat().st_mode&0o7777,0o600)
            self.assertEqual(list(d.glob('*.publish-pending')),[]);self.assertEqual(run(n).returncode,3)
            for markers in [['owner'],['stop'],['../stop'],['warm-capture-permit']*2,names+['warm-capture-permit'],['early-check-request'],list(reversed(names)),['warm-capture-permit','early-capture-configured']]:
                n,d=stage();self.assertEqual(run(n,markers).returncode,2);self.assertEqual(len(list(d.iterdir())),1)
            for mode in ['directory','owner-mode','owner-value','owner-link','existing','pending','dangling','wrong-uid','not-root']:
                n,d=stage();env={}
                if mode=='directory':d.chmod(0o755)
                if mode=='owner-mode':(d/'owner').chmod(0o644)
                if mode=='owner-value':(d/'owner').write_text('f'*32+'\n')
                if mode=='owner-link':(d/'owner').unlink();(d/'owner').symlink_to(root/'missing')
                if mode=='existing':(d/names[1]).write_text('preserve')
                if mode=='pending':(d/(names[0]+'.publish-pending')).write_text('preserve')
                if mode=='dangling':(d/names[1]).symlink_to(root/'missing')
                if mode=='wrong-uid':env['WRONG_UID']='1'
                if mode=='not-root':env['NOT_ROOT']='1'
                self.assertNotEqual(run(n,**env).returncode,0,mode);self.assertFalse((d/names[0]).exists(),mode)
                if mode=='existing':self.assertEqual((d/names[1]).read_text(),'preserve')
                if mode=='pending':self.assertEqual((d/(names[0]+'.publish-pending')).read_text(),'preserve')
            n,d=stage();self.assertEqual(run(n,SHORT_WRITE='1').returncode,0);self.assertEqual((d/names[-1]).read_text(),n+'\n')
            for env in [{'WRITE_FAIL':'1'},{'LINK_FAIL':'1'}]:
                n,d=stage();self.assertEqual(run(n,**env).returncode,3);self.assertFalse((d/names[-1]).exists());self.assertEqual(list(d.glob('*.publish-pending')),[])
            n,d=stage();children=[subprocess.Popen([str(binary),n,*names],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(4)]
            results=[(p.communicate(),p.returncode) for p in children];self.assertEqual(sum(code==0 for _,code in results),1)
            for name in names:self.assertEqual((d/name).read_text(),n+'\n')
            self.assertEqual(list(d.glob('*.publish-pending')),[])
            self.assertFalse((sessions/'pcm').exists())
if __name__=='__main__':unittest.main()
