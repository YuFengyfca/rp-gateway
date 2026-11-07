#!/usr/bin/env python3
"""Run one explicitly authorized, fixed-device native audio experiment.

Requires ORIGINAL_SIM_TRIAL_BASE and ORIGINAL_SIM_TRIAL_PASSWORD; candidate
modes also require an exact ORIGINAL_SIM_AUTHORIZED_HAL_SHA. The original
incoming baseline verifies the normal system/App without replacing either.
Incoming modes also require a real human's
current readiness before setting ORIGINAL_SIM_INCOMING_READY=yes. Environment
flags are operator assertions, not permission grants. Never schedule this file
or loop it automatically. Server routes remain single-use and time bounded.
Private state and credentials are excluded from the public bundle.
"""
import os,sys,json,subprocess,shlex,hashlib,time,uuid,datetime,re,traceback,fcntl,socket
from pathlib import Path
base=Path(os.environ['ORIGINAL_SIM_TRIAL_BASE']);private=base/'work/phone-gateway/private-dashboard-state'
# Keep one coordinator owner across preflight, installation and restoration.
trialLock=open(private/'native-voip-trial.lock','a')
os.fchmod(trialLock.fileno(),0o600)
fcntl.flock(trialLock,fcntl.LOCK_EX|fcntl.LOCK_NB)
adb=[str(base/'work/remote-sim-tools/platform-tools/adb'),'-P','5037','-s','S8090S00402142011746']
node='/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node'
attempt=str(uuid.uuid4());result=private/'native-voip-trial-result.json'
rows=json.loads(result.read_text()) if result.exists() else []
armed=False;trialAttempted=False;appAttempted=False;runner=None
trialStartedAt=None
preflightAttempt=None;preflightArmed=False
mediaMode=os.environ.get('ORIGINAL_SIM_TRIAL_MODE','--authorized-service-isolation')
assert mediaMode in ('--authorized-service-isolation','--authorized-service-check','--authorized-incoming','--authorized-original-incoming','--authorized-incoming-without-service-check')
originalIncomingTrial=mediaMode=='--authorized-original-incoming'
incomingWithoutServiceCheck=mediaMode=='--authorized-incoming-without-service-check'
incomingTrial=mediaMode=='--authorized-incoming' or originalIncomingTrial or incomingWithoutServiceCheck
if incomingTrial: assert os.environ.get('ORIGINAL_SIM_INCOMING_READY')=='yes', 'Human callback readiness required'
if incomingTrial and not originalIncomingTrial and not incomingWithoutServiceCheck: assert os.environ.get('ORIGINAL_SIM_SERVICE_PREFLIGHT_AUTHORIZED')=='yes', 'Separate 10010 preflight authorization required'
rollback=private/'gateway-rollback.apk';candidate=base/'outputs/phone-gateway/voice/voip_gateway.apk'
originalHal='e84f278411815bb9b7e7546a668cfe2ffb7a633a29768a897192c0d6ffaf4d41'
originalPolicy='8fa097e8ec43459b6c40dbfcf822f2af4a7aadf49a26cbeac704c95d14415b58'
normalSha='4f36017248ef1401950959bb2b92efd29189984db8d9c65d4e3134fda39c739a'
def record(phase,**data):
 row=dict(phase=phase,attempt=attempt,time=datetime.datetime.now().astimezone().isoformat(timespec='seconds'),**data);rows.append(row);result.write_text(json.dumps(rows,indent=2));result.chmod(0o600);print(json.dumps(row),flush=True)
def root(command,timeout=45):
 r=subprocess.run(adb+['shell','su','--mount-master','-c',shlex.quote(command)],capture_output=True,text=True,timeout=timeout)
 if r.returncode:raise RuntimeError('Phone command failed: '+r.stdout[-1200:]+r.stderr[-400:])
 return r.stdout.strip()
def ssh(command):
 password=os.environ['ORIGINAL_SIM_TRIAL_PASSWORD']
 assert password.isalnum()
 s='set timeout 25\nlog_user 0\nspawn ssh -tt root@8.138.218.226 {'+command+'}\nexpect "password:"\nsend -- "'+password+'\\r"\nlog_user 1\nexpect eof\nset r [wait]\nexit [lindex $r 3]\n'
 # Expand control newlines but preserve Expect's escaped carriage return.
 s=s.replace('\n','\n')
 r=subprocess.run(['/usr/bin/expect'],input=s,capture_output=True,text=True,timeout=30)
 if r.returncode:raise RuntimeError('Server command failed')
 return r.stdout.replace('\r','')
def state():return json.loads(root('CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar app_process /system/bin VendorVoipProbe --call-state',15))
def voiceRegistration():
 # Fixed TYH211U, single SIM in slot 0; do not infer reachability from SIP.
 raw=root('dumpsys telephony.registry',15)
 states=[dict(re.findall(r'\b(mVoiceRegState|mDataRegState)=([^ ,}]+)',line)) for line in raw.splitlines() if 'mServiceState=' in line]
 sim=root('getprop gsm.sim.state').split(',')
 volte=root('getprop gsm.sys.volte.state').split(',')
 vowifi=root('getprop gsm.sys.vowifi.state').split(',')
 verified=(len(states)==2 and len(sim)==2 and sim[0] in ('READY','LOADED','ICCID_LOADED','IMSI') and sim[1]=='ABSENT')
 ready=(verified and states[0].get('mVoiceRegState')=='0(IN_SERVICE)' and volte[0]=='1')
 return dict(ready=ready,singleSimVerified=verified,voiceState=states[0].get('mVoiceRegState') if states else 'unknown',dataState=states[0].get('mDataRegState') if states else 'unknown',volte=volte[0] if volte else 'unknown',vowifi=vowifi[0] if vowifi else 'unknown',scope='fixed-single-sim-tyh211u',incomingReachabilityVerified=False)
def stableVoiceRegistration(phase):
 for sample in range(3):
  status=voiceRegistration();record(phase,sample=sample+1,registration=status)
  assert status['ready'],'Original SIM voice registration unavailable; incoming window not opened'
  if sample<2:time.sleep(5)
def waitForRegistrationAfterService():
 # Observe only. Do not toggle radio, retry calls, or equate data/SIP with voice.
 deadline=time.monotonic()+210;consecutive=0;sample=0
 while True:
  assert time.monotonic()-trialStartedAt<=300,'Insufficient trial lease for incoming window and restoration'
  assert state()['current_call_state']=='IDLE','Phone became busy during registration recovery'
  status=voiceRegistration();sample+=1
  assert status['singleSimVerified'] and status['voiceState'] in ('0(IN_SERVICE)','1(OUT_OF_SERVICE)'),'Untrusted registration state; incoming window not opened'
  consecutive=consecutive+1 if status['ready'] else 0
  record('incoming-registration-after-service',sample=sample,registration=status,consecutiveReady=consecutive,callsPlaced=0,settingsWritten=False)
  if consecutive==3:
   assert time.monotonic()<=deadline and time.monotonic()-trialStartedAt<=300,'Registration reads exceeded the remaining trial budget'
   return
  assert time.monotonic()+5<=deadline,'Voice registration did not recover within bounded observation'
  time.sleep(5)
def install(apk):
 assert state()['current_call_state']=='IDLE','Phone became busy before APK installation; replacement deferred'
 r=subprocess.run(adb+['install','-r',str(apk)],capture_output=True,text=True,timeout=60)
 if r.returncode or 'Success' not in r.stdout:raise RuntimeError('APK installation failed')
 subprocess.run(adb+['shell','am','start','-n','com.callagent.gateway/.MainActivity'],check=True,capture_output=True,timeout=10)
 subprocess.run(adb+['shell','input','keyevent','KEYCODE_HOME'],check=True,capture_output=True,timeout=5)
def serverIdle():
 s=ssh('asterisk -rx "database get original-sim live"; asterisk -rx "core show channels count"')
 assert 'Value: 0' in s and '0 active channels\n0 active calls' in s,'Server not idle or routing not closed'
def verifyOriginalConfiguration():
 sums=root('sha256sum /vendor/lib/hw/audio.primary.ud710.so /vendor/etc/primary_audio_policy_configuration.xml').splitlines()
 assert len(sums)==2 and sums[0].split()[0]==originalHal and sums[1].split()[0]==originalPolicy,'Original system identity differs'
 profile=json.loads(root('CLASSPATH=/data/local/tmp/phone-device-probe.jar app_process /system/bin DeviceProbe --profile-installed'))
 assert profile['trial'] is False and profile['playback_usage']==-1,'Ordinary App profile required for baseline'
 path=subprocess.check_output(adb+['shell','pm','path','com.callagent.gateway'],text=True,timeout=10).strip().removeprefix('package:')
 assert root('sha256sum '+shlex.quote(path)).split()[0]==normalSha,'Ordinary App binary differs'
 leases=root('for p in /data/local/tmp/original-sim-voip-policy-trial /data/local/tmp/original-sim-radio-refresh; do if [ -e "$p" ]; then echo present; else echo absent; fi; done')
 assert leases.splitlines()==['absent','absent'],'Another device experiment still owns a lease'
 record('original-baseline-identity-verified',originalHal=True,originalPolicy=True,normalApp=True,leasesAbsent=True,settingsWritten=False)
def passiveServicePreflight():
 # A registered IMS status is insufficient: prove a real, bounded 10010 call
 # on the loaded candidate before asking the human to dial into a new window.
 global runner,preflightAttempt,preflightArmed
 assert os.environ.get('ORIGINAL_SIM_SERVICE_PREFLIGHT_AUTHORIZED')=='yes'
 assert state()['current_call_state']=='IDLE','Phone busy before passive preflight'
 serverIdle();preflightAttempt=str(uuid.uuid4());preflightArmed=True
 record('candidate-service-preflight-window',serviceAttempt=preflightAttempt,
   result=ssh('python3 /opt/original-sim-voice/arm_call_test.py arm '+preflightAttempt+' --direction outgoing --service-check').strip())
 media=private/'native-voip-media.jsonl'
 with media.open('a') as f:
  media.chmod(0o600)
  f.write(json.dumps(dict(phase='attempt-start',attempt=preflightAttempt,parentAttempt=attempt,
    mode='candidate-passive-preflight',time=datetime.datetime.now().astimezone().isoformat(timespec='seconds')))+'\n');f.flush()
  runner=subprocess.Popen([node,str(base/'outputs/phone-gateway/voice/check_voice_media.mjs'),'--authorized-service-check',preflightAttempt],
    env=dict(os.environ,VOICE_URL='https://works.caufo.me:18463/call/'),stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
  record('candidate-service-preflight-started',serviceAttempt=preflightAttempt,pid=runner.pid)
  runner.wait(timeout=110)
 record('candidate-service-preflight-terminal',serviceAttempt=preflightAttempt,exitCode=runner.returncode)
 assert runner.returncode==0,'Candidate 10010 preflight failed; incoming window not opened'
 record('candidate-service-preflight-closed',serviceAttempt=preflightAttempt,
   result=ssh('python3 /opt/original-sim-voice/arm_call_test.py close '+preflightAttempt).strip())
 preflightArmed=False
 assert state()['current_call_state']=='IDLE','Phone not idle after passive preflight'
 serverIdle()
 sums=root('sha256sum /vendor/lib/hw/audio.primary.ud710.so /vendor/etc/primary_audio_policy_configuration.xml').splitlines()
 assert sums[0].split()[0]==os.environ['ORIGINAL_SIM_AUTHORIZED_HAL_SHA'],'Trial HAL changed during preflight'
 assert sums[1].split()[0]=='4463ef5c637a21d0c34fa45c471d22ece751d4a7c9846e52ec8c034e000cbd9f','Trial policy changed during preflight'
 record('candidate-passive-preflight-passed',serviceAttempt=preflightAttempt)
def prepareIncomingRoute():
 if originalIncomingTrial:
  verifyOriginalConfiguration()
  stableVoiceRegistration('original-incoming-registration-before-arm')
 elif incomingWithoutServiceCheck:
  # This comparison changes only the reviewed audio candidate, without the
  # preparatory SIM call that preceded earlier incoming experiments. It still
  # needs separate human consent to load the candidate and accept a new call.
  stableVoiceRegistration('native-incoming-registration-without-service-check')
  assert state()['current_call_state']=='IDLE','Phone busy before direct incoming comparison'
  serverIdle()
  sums=root('sha256sum /vendor/lib/hw/audio.primary.ud710.so /vendor/etc/primary_audio_policy_configuration.xml').splitlines()
  assert len(sums)==2 and sums[0].split()[0]==os.environ['ORIGINAL_SIM_AUTHORIZED_HAL_SHA'],'Trial HAL changed before incoming window'
  assert sums[1].split()[0]=='4463ef5c637a21d0c34fa45c471d22ece751d4a7c9846e52ec8c034e000cbd9f','Trial policy changed before incoming window'
  record('incoming-service-preflight-skipped',callsPlaced=0,reason='authorized-audio-comparison-without-preparatory-call')
 else:
  passiveServicePreflight()
  waitForRegistrationAfterService()
success=False;restored=False
try:
 if not originalIncomingTrial:
  assert os.environ.get('ORIGINAL_SIM_AUTHORIZED_HAL_SHA')=='d3ed748fc754493d5d7b6736fa0ed6e749196a4cd66d78f7a00127553c02250b', 'New standby candidate authorization required'
  assert hashlib.sha256((base/'outputs/phone-gateway/voice/voip_audio_hal.so').read_bytes()).hexdigest()==os.environ['ORIGINAL_SIM_AUTHORIZED_HAL_SHA']
  assert hashlib.sha256(rollback.read_bytes()).hexdigest()==normalSha
  assert hashlib.sha256(candidate.read_bytes()).hexdigest()=='63d57617607bd9a76c38779197c2bd237ce4c9708ba1706c3b6532063d264f3d'
 # Check the fixed browser transport before changing the phone. Browser SIP
 # registration is still verified again after the candidate is installed.
 with socket.create_connection(('127.0.0.1',18463),timeout=3):pass
 record('browser-tunnel-listener-verified',callsPlaced=0)
 assert state()['current_call_state']=='IDLE','Phone not idle before trial';serverIdle()
 assert not (private/'voice-call.lock').exists(),'Another voice attempt owns the lock'
 if originalIncomingTrial:verifyOriginalConfiguration()
 if incomingTrial:stableVoiceRegistration('incoming-registration-before-load')
 record('repaired-trial-preflight',callsPlaced=0,mediaMode=mediaMode)
 if not originalIncomingTrial:
  trialAttempted=True
  trialStartedAt=time.monotonic()
  enabled=json.loads(root('/system/bin/sh /data/local/tmp/phone-trial-voip-policy.sh --enable-native-trial'))
  record('repaired-native-enabled',result=enabled)
  before=root('sha256sum /data/user/0/com.callagent.gateway/shared_prefs/gateway.xml').split()[0]
  appAttempted=True;install(candidate)
  assert before==root('sha256sum /data/user/0/com.callagent.gateway/shared_prefs/gateway.xml').split()[0]
  profile=json.loads(root('CLASSPATH=/data/local/tmp/phone-device-probe.jar app_process /system/bin DeviceProbe --profile-installed'))
  assert profile['trial'] is True and profile['playback_usage']==2
  record('repaired-candidate-installed',configurationPreserved=True,appSha=hashlib.sha256(candidate.read_bytes()).hexdigest(),profile=profile)
 registered=False
 for _ in range(12):
  try:
   s=ssh('python3 /opt/original-sim-voice/read_gateway_status.py')
  except RuntimeError:
   record('awaiting-gateway-registration',tryNumber=_+1);time.sleep(2);continue
  values=[json.loads(x) for x in s.splitlines() if x.startswith('{')]
  if values and values[-1].get('state')=='IDLE' and values[-1].get('defaultDialer')=='true' and values[-1].get('captureGranted')=='true' and 0<=values[-1].get('preflightAgeMs',-1)<=60000:
   registered=True;record('original-gateway-registered' if originalIncomingTrial else 'candidate-registered',status=values[-1]);break
  time.sleep(2)
 assert registered,'Gateway not freshly reachable'
 if incomingTrial and not originalIncomingTrial:stableVoiceRegistration('incoming-registration-after-load')
 subprocess.run([node,str(base/'outputs/phone-gateway/voice/check_voice_media.mjs'),'--registration-check'],env=dict(os.environ,VOICE_URL='https://works.caufo.me:18463/call/'),check=True,capture_output=True,text=True,timeout=50)
 assert state()['current_call_state']=='IDLE','Phone not idle before trial';serverIdle()
 record('browser-registration-verified',callsPlaced=0)
 if incomingTrial:prepareIncomingRoute()
 armed=True
 record('single-incoming-window' if incomingTrial else 'single-service-window',result=ssh('python3 /opt/original-sim-voice/arm_call_test.py arm '+attempt+(' --direction incoming' if incomingTrial else ' --direction outgoing --service-check')).strip())
 media=private/'native-voip-media.jsonl'
 with media.open('a') as f:
  media.chmod(0o600)
  f.write(json.dumps(dict(phase='attempt-start',attempt=attempt,time=datetime.datetime.now().astimezone().isoformat(timespec='seconds')))+'\n');f.flush()
  runner=subprocess.Popen([node,str(base/'outputs/phone-gateway/voice/check_voice_media.mjs'),'--authorized-incoming' if incomingTrial else mediaMode,attempt],env=dict(os.environ,VOICE_URL='https://works.caufo.me:18463/call/'),stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
  record('service-runner-started',pid=runner.pid)
  runner.wait(timeout=350 if incomingTrial else 110)
 record('service-runner-terminal',exitCode=runner.returncode)
 success=runner.returncode==0
except BaseException as error:
 frame=traceback.extract_tb(error.__traceback__)[-1]
 record('repaired-trial-error',error=str(error),errorType=type(error).__name__,errorLocation=dict(file=Path(frame.filename).name,line=frame.lineno,function=frame.name))
finally:
 if preflightArmed:
  try:record('candidate-service-preflight-cleanup-closed',serviceAttempt=preflightAttempt,result=ssh('python3 /opt/original-sim-voice/arm_call_test.py close '+preflightAttempt).strip())
  except Exception as e:record('preflight-window-close-error',errorType=type(e).__name__)
 if armed:
  try:record('service-window-closed',result=ssh('python3 /opt/original-sim-voice/arm_call_test.py close '+attempt).strip())
  except Exception as e:record('window-close-error',error=str(e))
 if runner and runner.poll() is None:
  try:runner.wait(timeout=70)
  except subprocess.TimeoutExpired:record('runner-still-live',pid=runner.pid)
 idle=False
 for _ in range(20 if trialAttempted else 0):
  try:idle=state()['current_call_state']=='IDLE'
  except Exception:idle=False
  if idle:break
  time.sleep(2)
 if not trialAttempted:
  record('trial-not-loaded',restorationRequired=False)
  if originalIncomingTrial:
   try:
    verifyOriginalConfiguration();serverIdle()
    assert state()['current_call_state']=='IDLE','Original baseline cleanup is not idle'
    record('original-baseline-final-verified',systemChanges=False,phoneState='IDLE')
   except BaseException as e:
    success=False;record('original-baseline-final-unconfirmed',errorType=type(e).__name__)
 elif not idle:record('restore-deferred-until-idle')
 else:
  try:
   record('repaired-system-restored',result=json.loads(root('/system/bin/sh /data/local/tmp/phone-trial-voip-policy.sh --restore')))
   sums=root('sha256sum /vendor/lib/hw/audio.primary.ud710.so /vendor/etc/primary_audio_policy_configuration.xml').splitlines()
   assert sums[0].split()[0]==originalHal and sums[1].split()[0]==originalPolicy
   if appAttempted:install(rollback)
   profile=json.loads(root('CLASSPATH=/data/local/tmp/phone-device-probe.jar app_process /system/bin DeviceProbe --profile-installed'))
   assert profile['trial'] is False and profile['playback_usage']==-1
   path=subprocess.check_output(adb+['shell','pm','path','com.callagent.gateway'],text=True,timeout=10).strip().removeprefix('package:')
   assert root('sha256sum '+shlex.quote(path)).split()[0]==normalSha
   restored=True;record('repaired-final-restored',normalApkVerified=True,originalHalVerified=True,originalPolicyVerified=True,phoneState=state()['current_call_state'])
  except BaseException as e:record('restoration-error',error=str(e))
 record('trial-finished',serviceMeasurementCompleted=success,restoreRequired=trialAttempted,restoreVerified=restored if trialAttempted else None,fullDuplexVerified=False)
sys.exit(0 if success and (restored or originalIncomingTrial) else 1)
