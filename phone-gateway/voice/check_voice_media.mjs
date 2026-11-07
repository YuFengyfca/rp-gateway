// Default: internal Echo only. Real calls require authorization; standing 10010
// authorization still uses a new single-use UUID for each diagnostic.
// Generated audio input only; never uses a physical microphone.
import { createRequire } from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {createHash} from 'node:crypto';
import {transcribeMemorySample,waitForNativeIsolation} from './call_sample_transcription.mjs';
const execute = promisify(execFile);
import {readPhoneState, verifyPhoneProbe, waitForCellularActive,waitForCellularIdle,waitForTestWindow,waitForIncomingAnswer,readBrowserTestWindow,markPlaybackCheck,readPlaybackMetadata,collectMediaSamples,readOwnedAudioOutputs,readOwnedAudioInputs,readNativePcmMetadata,nativeDialEvidenceAllowed,nativeIncomingEvidenceAllowed,captureLoopbackInputAllowed,captureLoopbackOutputsAllowed,assessCaptureLoopback,nativeDumpEvidenceAllowed,nativeVoiceEvidenceAllowed,startHalEventCapture,startCallControlCapture,parseCallSipMetadata,createCallPhaseTrace} from './phone_call_state.mjs';
const { chromium } = createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
// An optional experiment on the owned browser; production pages keep their
// existing default. Shorter gathering must still pass ICE and media assertions.
const iceGatheringBudget=process.env.VOICE_ICE_GATHERING_TIMEOUT_MS || '5000';
if(!['500','5000'].includes(iceGatheringBudget)) throw Error('Unsupported ICE gathering budget');
const iceGatheringTimeout=Number(iceGatheringBudget);
const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'original-sim-media-'));
const wav = path.join(folder, 'tone.wav');
const mode = process.argv[2] || '--echo';
if (!['--echo','--remote-tone-check','--incoming-media-check','--authorized-one-call','--authorized-incoming','--registration-check','--authorized-service-check','--authorized-service-isolation','--authorized-native-pcm-service','--authorized-native-pcm-incoming','--authorized-capture-loopback','--authorized-capture-dac1-loopback','--authorized-native-dump-service','--authorized-native-dump-mic-service','--authorized-native-dump-mic-v1-service','--authorized-native-dump-mic-vbcif-service','--authorized-native-dump-mic-ap01-service','--authorized-native-dump-mic-vbcif-ap01-service','--authorized-native-dump-analog-mic-vbcif-ap01-service','--authorized-native-voice-service'].includes(mode)) throw Error('Unknown call mode');
const nativeVoiceTrial = mode === '--authorized-native-voice-service';
const nativeDumpAnalogMic = mode === '--authorized-native-dump-analog-mic-vbcif-ap01-service';
const nativeDumpAp01 = ['--authorized-native-dump-mic-ap01-service','--authorized-native-dump-mic-vbcif-ap01-service','--authorized-native-dump-analog-mic-vbcif-ap01-service'].includes(mode);
const nativeDumpVbcif = nativeDumpAnalogMic || mode === '--authorized-native-dump-mic-vbcif-service' || mode === '--authorized-native-dump-mic-vbcif-ap01-service';
const nativeDumpUpstream = mode === '--authorized-native-dump-mic-v1-service';
const nativeDumpMicTrial = mode === '--authorized-native-dump-mic-service' || nativeDumpUpstream || nativeDumpVbcif || nativeDumpAp01;
const nativeDumpTrial = nativeVoiceTrial || mode === '--authorized-native-dump-service' || nativeDumpMicTrial;
const nativeIncoming = mode === '--authorized-native-pcm-incoming';
const nativePcmTrial = mode === '--authorized-native-pcm-service' || nativeIncoming;
const captureLoopbackDac1 = mode === '--authorized-capture-dac1-loopback';
const captureLoopback = mode === '--authorized-capture-loopback' || captureLoopbackDac1;
const speakerIsolation = mode === '--authorized-service-isolation' || captureLoopback;
const serviceCheck = nativeDumpTrial || mode === '--authorized-service-check' || speakerIsolation || mode === '--authorized-native-pcm-service';
const registrationOnly = mode === '--registration-check';
const incoming = mode === '--authorized-incoming' || mode === '--incoming-media-check' || nativeIncoming;
const clientTone = incoming || mode === '--remote-tone-check';
const liveCall = mode === '--authorized-incoming' || mode === '--authorized-one-call' || serviceCheck || nativeIncoming;
const probeContact = process.env.VOICE_PROBE_CONTACT || '';
if (probeContact && !/^mc[a-f0-9]{8}$/.test(probeContact)) throw Error('Invalid media probe contact');
const rate = 48000, seconds = 90;
const bytes = Buffer.alloc(44 + rate * seconds * 2);
bytes.write('RIFF', 0); bytes.writeUInt32LE(bytes.length - 8, 4); bytes.write('WAVEfmt ', 8);
bytes.writeUInt32LE(16, 16); bytes.writeUInt16LE(1, 20); bytes.writeUInt16LE(1, 22);
bytes.writeUInt32LE(rate, 24); bytes.writeUInt32LE(rate * 2, 28); bytes.writeUInt16LE(2, 32);
bytes.writeUInt16LE(16, 34); bytes.write('data', 36); bytes.writeUInt32LE(bytes.length - 44, 40);
for (let i = 0; i < rate * seconds; i++) {
  const time = i / rate;
  // Keep generated tones available through ICE gathering, which can consume
  // the first seconds of capture before the server has answered.
  const sample = liveCall || clientTone ? 0 : Math.sin(2 * Math.PI * (time % 4 < 2 ? 440 : 880) * time) * 7000;
  bytes.writeInt16LE(Math.round(sample), 44 + i * 2);
}
fs.writeFileSync(wav, bytes);
const base = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const phoneSerial = 'S8090S00402142011746';
const adb = path.join(base,'work/remote-sim-tools/platform-tools/adb');
const authorization = liveCall ? process.argv[3] : undefined;
if (liveCall && !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(authorization || ''))
  throw Error('A new one-call authorization UUID is required');
const target = incoming ? null : serviceCheck ? '10010' : liveCall ? '+8619057485769' : 'media-check';
const nativeCallAttempt=process.env.ORIGINAL_SIM_LIVE_CALL_ATTEMPT;
const nativeCallSession=nativeCallAttempt!==undefined;
if(nativeCallSession && (!['--authorized-service-check','--authorized-incoming'].includes(mode) || nativeCallAttempt!==authorization))
  throw Error('Live call observation must belong to one service/incoming check');
const nativeCallIncoming=nativeCallSession && incoming;
const streamAttempt=process.env.ORIGINAL_SIM_CAPTURE_STREAM_ATTEMPT;
const saveNativeStream=streamAttempt!==undefined;
if(saveNativeStream && (!nativeVoiceTrial || target!=='10010' || streamAttempt!==authorization)) throw Error('Invalid native stream sample identity');
const memoryTranscribeAttempt=process.env.ORIGINAL_SIM_CALL_TRANSCRIBE_ATTEMPT;
const memoryTranscribe=memoryTranscribeAttempt!==undefined;
if(memoryTranscribe && (!nativeCallSession || incoming || target!=='10010' || memoryTranscribeAttempt!==authorization))
  throw Error('Memory transcription is restricted to the owned native10010 lifecycle');
const dtmfAttempt=process.env.ORIGINAL_SIM_NATIVE_DTMF_ATTEMPT;
const nativeServiceDtmf=dtmfAttempt!==undefined;
if(nativeServiceDtmf && (!saveNativeStream || !nativeVoiceTrial || target!=='10010' || dtmfAttempt!==authorization)) throw Error('Native audio digit is restricted to its owned10010 stream');
let lock, ledger;
if (liveCall) {
  const directory = path.join(base, 'work/phone-gateway/private-dashboard-state');
  ledger = path.join(directory, 'voice-call-attempts.jsonl');
  const prior = fs.existsSync(ledger) ? fs.readFileSync(ledger, 'utf8') : '';
  if (prior.includes(authorization)) throw Error('Authorization already consumed; call was not repeated');
  lock = path.join(directory, 'voice-call.lock');
  fs.writeFileSync(lock, authorization, {flag:'wx', mode:0o600});
  fs.appendFileSync(ledger, JSON.stringify({authorization,target,direction:incoming?'incoming':'outgoing',phase:'reserved',time:new Date().toISOString()})+'\n', {mode:0o600});
}
let browser;
let outcome;
let page;
let deadline;
let cellularActiveVerified = false;
let lastObservedCellularState;
let isolationTask, isolationResult, isolationClock;
let nativeDumpTask,nativeDumpResult;
let nativeDtmfTask,nativeDtmfResult;
let playbackMetadata;
let hangupVerification;
let ownedAudioOutputs;
let ownedAudioInputs;
let halEventCapture,halEvents;
let callControlCapture,callControlEvents;
let terminating=false;
process.on('SIGTERM',async()=>{
  if(terminating) return;
  terminating=true;
  // Owned diagnostic browser only. Closing it rejects a pending wait and
  // allows the ordinary finally block to release its call and ledger lock.
  try {if(page) await page.evaluate(()=>window.mediaCheckUser?.hangup());} catch (_) {}
  try {await browser?.close();} catch (_) {}
});
const destinations = [], responses = [], errors = [];
const signaling=[];let droppedSignals=0;
function recordSignaling(direction,payload) {
  const metadata=parseCallSipMetadata(String(payload));
  if(!metadata) return;
  if(signaling.length>=64) {droppedSignals++;return;}
  const event={phase:'sip-call-signaling',direction,timeMs:Date.now(),...metadata};
  signaling.push(event);console.log(JSON.stringify(event));
}
try {
  if (liveCall) {
    await verifyPhoneProbe(adb,phoneSerial,'9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42');
    const initial = await readPhoneState(adb,phoneSerial);
    if (initial.current_call_state !== 'IDLE') throw Error('Cellular device is not idle');
    if (speakerIsolation) {
      const expected=createHash('sha256').update(fs.readFileSync(path.join(base,'outputs/phone-gateway/voice/speaker_isolation.sh'))).digest('hex');
      const {stdout}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','sha256sum','/data/local/tmp/phone-speaker-isolation.sh'],{timeout:5000,maxBuffer:512});
      if (stdout.trim()!==expected+'  /data/local/tmp/phone-speaker-isolation.sh') throw Error('Speaker isolation script differs from reviewed source');
    }
  }
  if(serviceCheck) {
    const {stdout}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','cat','/proc/uptime'],{timeout:5000,maxBuffer:128});
    const uptime=stdout.trim().match(/^(\d+\.\d+) \d+\.\d+$/);
    if(!uptime) throw Error('Unable to establish HAL event freshness boundary');
    halEventCapture=startHalEventCapture(adb,phoneSerial,{minimumUptimeSeconds:Number(uptime[1])});
    console.log(JSON.stringify({phase:'hal-event-capture-start',...await halEventCapture.ready}));
  }
  if(incoming && liveCall) {
    const {stdout}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','cat','/proc/uptime'],{timeout:5000,maxBuffer:128});
    const uptime=stdout.trim().match(/^(\d+\.\d+) \d+\.\d+$/);
    if(!uptime) throw Error('Unable to establish call-control freshness boundary');
    callControlCapture=startCallControlCapture(adb,phoneSerial,{minimumUptimeSeconds:Number(uptime[1])});
    console.log(JSON.stringify({phase:'call-control-capture-start',...await callControlCapture.ready}));
  }
  const credentialText = fs.readFileSync(path.join(base, 'work/phone-gateway/private-dashboard-state/voice-access.txt'), 'utf8');
  const credentials = Object.fromEntries(credentialText.trim().split('\n').map(line => {
    const split = line.indexOf(': '); return [line.slice(0, split), line.slice(split + 2)];
  }));
  const url = process.env.VOICE_URL || 'https://works.caufo.me:18443/call/';
  browser = await chromium.launch({headless: process.env.HEADLESS !== '0',
    executablePath: '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    args: ['--host-resolver-rules=MAP works.caufo.me 127.0.0.1', '--use-fake-device-for-media-stream',
           '--use-fake-ui-for-media-stream', `--use-file-for-fake-audio-capture=${wav}`,
           '--autoplay-policy=no-user-gesture-required']});
  if(terminating) throw Error('Owned diagnostic cancelled during browser startup');
  page = await browser.newPage();
  await page.exposeFunction('emitMediaCheckTrace',event=>{
    // The browser-side factory permits only fixed phases and numeric times.
    if(event && Object.keys(event).length===2 && typeof event.phase==='string' &&
      /^(incoming-received|answer-start|answer-completed|answer-failed|session-answered|session-ended|ice-new|ice-gathering|ice-complete)$/.test(event.phase) &&
      Number.isSafeInteger(event.timeMs) && event.timeMs>=0)
      console.log(JSON.stringify({phase:'browser-call-phase',event}));
  });
  page.on('pageerror', error => errors.push(error.message));
  page.on('websocket', socket => {
    socket.on('framereceived', frame => {
      const payload = String(frame.payload);
      recordSignaling('received',payload);
      const status = payload.match(/^SIP\/2\.0 (\d+) ([^\r\n]+)/);
      if (status && /CSeq: \d+ INVITE\r\n/i.test(payload)) responses.push({status:Number(status[1]), reason:status[2]});
    });
    socket.on('framesent', frame => {
    recordSignaling('sent',frame.payload);
    const match = String(frame.payload).match(/^INVITE sip:([^@]+)@/);
    if (match) destinations.push(match[1]);
    });
  });
  await page.addInitScript({content:'window.collectMediaSamples = '+collectMediaSamples.toString()+';'});
  await page.addInitScript({content:'window.mediaCheckCallTrace = ('+createCallPhaseTrace.toString()+')({emit:event=>window.emitMediaCheckTrace(event)});'});
  await page.addInitScript(codec => {
    const Native = window.RTCPeerConnection;
    window.mediaCheckPeers = [];
    window.RTCPeerConnection = class extends Native {
      constructor(...args) {
        super(...args); window.mediaCheckPeers.push(this);
        this.addEventListener('icegatheringstatechange',()=>window.mediaCheckCallTrace.record('ice-'+this.iceGatheringState));
      }
      async createOffer(options) {
        if (codec) for (const transceiver of this.getTransceivers()) {
          const codecs = RTCRtpSender.getCapabilities('audio').codecs.filter(item => item.mimeType === `audio/${codec}`);
          if (transceiver.sender.track?.kind === 'audio' && codecs.length) transceiver.setCodecPreferences(codecs);
        }
        return super.createOffer(options);
      }
    };
  }, process.env.MEDIA_CODEC || null);
  deadline = setTimeout(async () => {
    try { await page.evaluate(() => window.mediaCheckUser?.hangup()); } catch (_) { }
    await browser.close();
  }, nativeCallIncoming ? 350000 : nativeCallSession ? 110000 : nativeIncoming ? 85000 : incoming ? 350000 : 65000);
  // The gateway page has ongoing status requests; page network idleness is
  // unrelated to SIP readiness. DOM availability and registration are gated
  // separately below before any INVITE.
  await page.goto(url, {waitUntil:'domcontentloaded', timeout:20000});
  await page.evaluate(async credentials => {
    const {SimpleUser} = await import('./sip/platform/web/index.js');
    const {UserAgent} = await import('./sip/index.js');
    const remoteAudio = document.getElementById('remoteAudio'); remoteAudio.muted = true;
    window.mediaCheckUser = new SimpleUser(`wss://${location.host}/call/ws`, {
      media:{constraints:{audio:{echoCancellation:false, noiseSuppression:false, autoGainControl:false}, video:false},
             remote:{audio:remoteAudio}},
      userAgentOptions:{uri:UserAgent.makeURI(`sip:${credentials.user}@${location.hostname}`),
                       authorizationUsername:credentials.user, authorizationPassword:credentials.password,
                       contactName:credentials.probeContact,
                       logBuiltinEnabled:false,
                       sessionDescriptionHandlerFactoryOptions:{iceGatheringTimeout:credentials.iceGatheringTimeout,peerConnectionConfiguration:{
                         iceServers:[{urls:'stun:stun.cloudflare.com:3478'}]}}},
      delegate:{onRegistered:() => window.mediaCheckRegistered = true,
                onCallReceived:async () => {
                  window.mediaCheckCallTrace.record('incoming-received');
                  window.mediaCheckReceived = (window.mediaCheckReceived || 0) + 1;
                  window.mediaCheckReceivedAtMs = Date.now();
                  if (!credentials.incoming || window.mediaCheckReceived !== 1 ||
                      (credentials.nativeIncoming && (!Number.isSafeInteger(window.mediaCheckIncomingUntilMs) ||
                        window.mediaCheckReceivedAtMs > window.mediaCheckIncomingUntilMs))) { await window.mediaCheckUser.decline(); return; }
                  window.mediaCheckCallTrace.record('answer-start');
                  try {
                    await window.mediaCheckUser.answer();
                    window.mediaCheckCallTrace.record('answer-completed');
                  } catch (_) {
                    window.mediaCheckCallTrace.record('answer-failed');
                    window.mediaCheckAnswerFailed=true;
                    window.mediaCheckEnded=true;
                  }
                },
                onCallAnswered:() => {
                  window.mediaCheckCallTrace.record('session-answered');
                  window.mediaCheckAnswered = true;
                  window.mediaCheckAnsweredAtMs = Date.now();
                  const session=window.mediaCheckUser.session;
                  const delegate=session?.delegate || {};
                  if(session) session.delegate={...delegate,onBye:request=>{
                    if(delegate.onBye) {
                      delegate.onBye(request);
                      window.mediaCheckRemoteBye=true;
                    } else request.accept().then(()=>window.mediaCheckRemoteBye=true);
                  }};
                },
                onCallHangup:() => {
                  window.mediaCheckCallTrace.record('session-ended');
                  window.mediaCheckEnded = true;
                }}
    });
    await window.mediaCheckUser.connect(); await window.mediaCheckUser.register();
  }, {user:credentials['Remote username'], password:credentials['Remote password'],incoming,nativeIncoming:nativeIncoming || nativeCallIncoming,probeContact,iceGatheringTimeout});
  await page.waitForFunction(() => window.mediaCheckRegistered === true);
  if (registrationOnly) {
    console.log(JSON.stringify({phase:'registration-only-connected',realSimCalls:0}));
    await page.waitForTimeout(15000);
    await page.evaluate(async()=>{
      await window.mediaCheckUser.unregister();
      await window.mediaCheckUser.disconnect();
    });
    outcome={registrationOnly:true,realSimCalls:0,realMicrophone:false,measurementCompleted:false};
    console.log(JSON.stringify(outcome));
  } else {
  if (liveCall) fs.appendFileSync(ledger, JSON.stringify({authorization,phase:incoming?'waiting-incoming':'invite-starting',time:new Date().toISOString()})+'\n');
  if(incoming && !liveCall) {
    const until=Date.now()+30000;
    await page.evaluate(value=>{window.mediaCheckIncomingUntilMs=value;},until);
    console.log(JSON.stringify({phase:'internal-admission-ready',safeDeadlineMs:until,realSimCalls:0}));
  }
  if (incoming) console.log(JSON.stringify({phase:'incoming-client-registered',probeContact,realSimCalls:0,iceGatheringTimeout}));
  else await page.evaluate(async target => {
    window.mediaCheckDialActions = (window.mediaCheckDialActions || 0) + 1;
    await window.mediaCheckUser.call(`sip:${target}@${location.hostname}`);
  }, target);
  let answerTimeout=incoming ? 185000 : liveCall ? 50000 : 15000;
  if (incoming && liveCall) {
    const owner = Object.fromEntries(fs.readFileSync(path.join(base,'work/phone-gateway/private-dashboard-state/access.txt'),'utf8')
      .trim().split('\n').filter(line=>line.includes(': ')).map(line=>{
        const i=line.indexOf(': ');return [line.slice(0,i),line.slice(i+2)];
      }));
    const auth='Basic '+Buffer.from(owner.Username+':'+owner.Password).toString('base64');
    answerTimeout=await waitForTestWindow({attempt:authorization,
      read:()=>readBrowserTestWindow(page,auth)});
    if(nativeIncoming) answerTimeout=Math.min(answerTimeout,30000);
    const synchronizedAtMs=Date.now();
    if(nativeIncoming || nativeCallIncoming) await page.evaluate(until=>{window.mediaCheckIncomingUntilMs=until;},synchronizedAtMs+answerTimeout);
    console.log(JSON.stringify({phase:'server-window-confirmed',remainingMs:answerTimeout,
      synchronizedAtMs,safeDeadlineMs:synchronizedAtMs+answerTimeout}));
  }
  if(nativeIncoming || nativeCallIncoming || (incoming && !liveCall)) {
    const until=await page.evaluate(()=>window.mediaCheckIncomingUntilMs);
    console.log(JSON.stringify({phase:'incoming-answer-timing',...await waitForIncomingAnswer(page,until,{maximumAdmissionMs:nativeCallIncoming ? 180000:30000})}));
  } else await page.waitForFunction(() => window.mediaCheckAnswered === true || window.mediaCheckEnded === true, undefined, {timeout:answerTimeout});
  if(await page.evaluate(()=>window.mediaCheckAnswerFailed===true)) throw Error('Browser failed to answer incoming call');
  if (!await page.evaluate(() => window.mediaCheckAnswered === true)) throw Error('Call ended before answer');
  if (liveCall) {
    if(incoming) {
      // Start after SIP answer, so the bounded 70s collector covers the call
      // rather than expiring during the 180s incoming window. This observes
      // only subsequent HAL events; it cannot reconstruct earlier startup.
      const {stdout}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','cat','/proc/uptime'],{timeout:5000,maxBuffer:128});
      const uptime=stdout.trim().match(/^(\d+\.\d+) \d+\.\d+$/);
      if(!uptime) throw Error('Unable to establish incoming HAL event freshness boundary');
      halEventCapture=startHalEventCapture(adb,phoneSerial,{minimumUptimeSeconds:Number(uptime[1])});
      console.log(JSON.stringify({phase:'hal-event-capture-start',scope:'after-incoming-sip-answer',...await halEventCapture.ready}));
    }
    await waitForCellularActive({read:() => readPhoneState(adb,phoneSerial),
      ended:() => page.evaluate(() => window.mediaCheckEnded === true),
      observed:value => {
        if (value.current_call_state !== lastObservedCellularState)
          console.log(JSON.stringify({phase:'cellular-state',state:value.current_call_state,
            activeVerified:value.call_active_verified}));
        lastObservedCellularState=value.current_call_state;
      }});
    cellularActiveVerified = true;
    console.log(JSON.stringify({phase:'cellular-active-confirmed',cellularActiveVerified:true}));
    if(nativeDumpTrial) {
      // Finite native capture/uplink must not start while WebRTC is still
      // negotiating. Otherwise the helper can expire before any RTP exists.
      await page.waitForFunction(() => window.mediaCheckPeers.some(peer => ['connected','completed'].includes(peer.iceConnectionState)), undefined, {timeout:10000});
      const nonce=authorization.replaceAll('-','');
      const script='/data/local/tmp/'+(nativeVoiceTrial ? 'original-sim-native-voice/':'original-sim-native-dump/')+nonce+'/trial.sh';
      console.log(JSON.stringify({phase:'native-dump-task-start',attempt:authorization}));
      nativeDumpTask=execute(adb,['-P','5037','-s',phoneSerial,'shell','su','-c',
        "'/system/bin/sh "+script+(nativeVoiceTrial ? " --active-ten-second-check ":nativeDumpAnalogMic ? " --active-six-second-analog-mic-vbcif-ap01-check ":nativeDumpAp01 ? (nativeDumpVbcif ? " --active-six-second-mic-vbcif-ap01-check ":" --active-six-second-mic-ap01-check "):nativeDumpVbcif ? " --active-six-second-mic-vbcif-check ":nativeDumpUpstream ? " --active-six-second-mic-v1-check ":nativeDumpMicTrial ? " --active-six-second-mic-check ":" --active-six-second-check ")+nonce+"'"],{timeout:nativeVoiceTrial ? 25000:18000,maxBuffer:8192})
        .then(value=>({ok:true,rows:value.stdout.trim().split('\n').map(line=>JSON.parse(line))}),
          error=>({ok:false,message:error.message,exitCode:error.code ?? null,
            processKilled:error.killed===true,exitSignal:error.signal ?? null,
            stdout:typeof error.stdout==='string' ? error.stdout.slice(0,8192) : '',
            stderr:typeof error.stderr==='string' ? error.stderr.slice(0,2048) : ''}))
        .catch(error=>({ok:false,message:'Malformed native metadata: '+error.message}));
      if(nativeServiceDtmf) nativeDtmfTask=(async()=>{
        const directory='/data/local/tmp/original-sim-native-voice/'+nonce;
        const expectedHelper='/data/local/tmp/original-sim-native-pcm/'+nonce+'/voice_pcm_play';
        const until=Date.now()+8000;
        while(Date.now()<until) {
          if(await page.evaluate(()=>window.mediaCheckEnded===true)) throw Error('Call ended before native digit');
          const command=`set -eu
[ "$(cat ${directory}/owner)" = ${nonce} ]
[ "$(cat /sys/module/original_sim_voice/parameters/attempt_id)" = ${nonce} ]
[ -f ${directory}/duplex-owner ] || exit 0
owner=$(cat ${directory}/duplex-owner);pid=\${owner%:*};start=\${owner#*:}
[ "$(sed 's/.*) //' /proc/$pid/stat | cut -d' ' -f20)" = "$start" ]
[ "$(readlink /proc/$pid/exe)" = ${expectedHelper} ]
[ "$(sha256sum /proc/$pid/exe | cut -d' ' -f1)" = 89c819f59d890258b4fa565b660d7f1b44f1233198a00322b99cf15fbb2f1e1a ]
for card in /proc/asound/card[1-9] /proc/asound/card[12][0-9] /proc/asound/card3[01];do
 [ -f "$card/id" ] || continue
 [ "$(cat "$card/id")" = RemoteSIMVoice ] || continue
 [ "$(head -n 1 "$card/pcm0p/sub0/status")" = 'state: RUNNING' ] || continue
 grep -Eq "^owner_pid[[:space:]]*:[[:space:]]*$pid$" "$card/pcm0p/sub0/status" || exit 2
 echo owned-native-playing
done`;
          // Quote one root shell argument; all substituted paths use fixed
          // prefixes and the already validated hexadecimal experiment nonce.
          const quoted="'"+command.replaceAll("'","'\\''")+"'";
          const {stdout}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','su','--mount-master','-c',quoted],{timeout:3000,maxBuffer:256});
          if(stdout.trim()==='owned-native-playing') {
            const sent=await page.evaluate(async()=>{
              const peer=window.mediaCheckPeers.find(p=>['connected','completed'].includes(p.iceConnectionState));
              const sender=peer?.getSenders().find(s=>s.track?.kind==='audio');
              if(!sender || window.mediaCheckEnded) throw Error('Native digit sender unavailable');
              const prior=sender.track,ctx=new AudioContext({sinkId:{type:'none'}});
              if(ctx.sinkId?.type!=='none') {await ctx.close();throw Error('Silent context required');}
              await ctx.resume();
              const destination=ctx.createMediaStreamDestination(),gain=ctx.createGain();gain.gain.value=.15;gain.connect(destination);
              const tones=[697,1209].map(f=>{const o=ctx.createOscillator();o.frequency.value=f;o.connect(gain);return o;});
              const track=destination.stream.getAudioTracks()[0];
              try {
                await sender.replaceTrack(track);
                const at=ctx.currentTime+.05;for(const o of tones){o.start(at);o.stop(at+.25);}
                await new Promise(resolve=>setTimeout(resolve,400));
                return {digit:'1',method:'in-band-pcm',durationMs:250,frequencies:[697,1209],sentAtMs:Date.now()};
              } finally {await sender.replaceTrack(prior);track.stop();for(const o of tones)o.disconnect();gain.disconnect();await ctx.close();}
            });
            console.log(JSON.stringify({phase:'native-service-audio-digit',...sent}));return {ok:true,...sent};
          }
          await new Promise(resolve=>setTimeout(resolve,100));
        }
        throw Error('Owned native playback was not ready for the audio digit');
      })().catch(error=>({ok:false,message:error.message}));
    }

  }
  if ((liveCall || clientTone) && !nativePcmTrial) {
    await page.waitForFunction(() => window.mediaCheckPeers.some(peer => ['connected','completed'].includes(peer.iceConnectionState)), undefined, {timeout:10000});
  }
  if (nativePcmTrial) {
    // The candidate owns the finite five-second sink and ends this SIP/GSM
    // pair itself. Do not demand the old fourteen-second HAL measurement.
    if(nativeIncoming) {
      await page.waitForFunction(() => window.mediaCheckPeers.some(peer => ['connected','completed'].includes(peer.iceConnectionState)), undefined, {timeout:10000});
      await page.waitForTimeout(300);
      await page.evaluate(async()=>{
        const peer=window.mediaCheckPeers.find(item=>['connected','completed'].includes(item.iceConnectionState));
        const sender=peer?.getSenders().find(item=>item.track?.kind==='audio');
        if(!sender) throw Error('No connected tone sender');
        const ctx=new AudioContext({sinkId:{type:'none'}});
        if(ctx.sinkId?.type!=='none') {await ctx.close();throw Error('Silent output unavailable');}
        const prior=sender.track,destination=ctx.createMediaStreamDestination();
        const oscillator=ctx.createOscillator(),gain=ctx.createGain();
        gain.gain.value=0.21;oscillator.connect(gain);gain.connect(destination);
        const track=destination.stream.getAudioTracks()[0];
        try {
          await ctx.resume();await sender.replaceTrack(track);
          const start=ctx.currentTime+0.1;
          oscillator.frequency.setValueAtTime(440,start);oscillator.frequency.setValueAtTime(880,start+1.5);
          oscillator.start(start);oscillator.stop(start+3);
          await new Promise(resolve=>setTimeout(resolve,3250));
        } finally {
          try {await sender.replaceTrack(prior);} finally {track.stop();oscillator.disconnect();gain.disconnect();await ctx.close();}
        }
      });
    }
    await page.waitForFunction(() => window.mediaCheckEnded === true, undefined, {timeout:15000});
    const nativePcm = await readNativePcmMetadata(adb,phoneSerial,authorization);
    hangupVerification = await waitForCellularIdle({read:()=>readPhoneState(adb,phoneSerial),
      sipConfirmed:()=>page.evaluate(()=>window.mediaCheckRemoteBye===true)});
    if(halEventCapture) halEvents=await halEventCapture.stop();
    // A Digest challenge can send multiple INVITEs for one dial action.
    // The server's single-use window independently admits only one GSM leg.
    const dialActions=await page.evaluate(()=>window.mediaCheckDialActions || 0);
    const receivedCalls=await page.evaluate(()=>window.mediaCheckReceived || 0);
    // A native startup failure can end the call before ICE completes. Read
    // its actual finite result instead of hiding it behind an ICE timeout.
    console.log(JSON.stringify({phase:'native-pcm-observation',nativePcm,cellularActiveVerified,hangupVerification,dialActions}));
    assert.ok(nativeIncoming ? nativeIncomingEvidenceAllowed(destinations,dialActions,receivedCalls) :
      nativeDialEvidenceAllowed(destinations,dialActions),'Wrong native call direction, destination or count');
    assert.equal(errors.length,0);
    assert.equal(nativePcm.localExecutionPassed,true,'Native PCM local execution/drain/cleanup failed');
    assert.equal(nativePcm.rtpInputVerified,true,'Insufficient actual decoded RTP input');
    outcome={nativePcmDiagnostic:true,nativePcm,cellularActiveVerified,hangupVerification,
      realSimCalls:1,dialActions,direction:nativeIncoming?'incoming':'outgoing',receivedCalls,
      browserPhysicalMicrophone:false,clientGeneratedTone:nativeIncoming,recordingSaved:false,
      independentCellularDownlinkVerified:false,remoteVoiceVerified:false,halEvents};
    console.log(JSON.stringify({phase:'native-pcm-local-execution-result',...outcome}));
  } else {
  if (serviceCheck || (incoming && liveCall)) {
    await markPlaybackCheck(adb,phoneSerial,authorization);
    ownedAudioOutputs=await readOwnedAudioOutputs(adb,phoneSerial);
    console.log(JSON.stringify({phase:'owned-audio-output-readonly',metadata:ownedAudioOutputs}));
    // Capture fallback may replace a recorder between dumps. Missing input
    // attribution remains unknown; it must never invent a source or hang up a
    // working call simply because this optional metadata read was unavailable.
    try {ownedAudioInputs=await readOwnedAudioInputs(adb,phoneSerial);}
    catch (_) {ownedAudioInputs={ownInputAssociated:false,sampleOriginVerified:false,status:'snapshot-unavailable'};}
    console.log(JSON.stringify({phase:'owned-audio-input-readonly',metadata:ownedAudioInputs}));
    if(nativeDumpTrial) assert.ok(captureLoopbackOutputsAllowed(ownedAudioOutputs) &&
      ownedAudioInputs?.cellularActiveVerified===true && ownedAudioInputs?.ownInputAssociated===false &&
      Array.isArray(ownedAudioInputs?.ownedInputs) && ownedAudioInputs.ownedInputs.length===0,
      'Native dump candidate must not own Android recording or playback objects');
    // Device metadata only: no PCM node is opened, and no samples are read.
    const command='for ctl in "VBC_MUX_ADC0" "VBC_MUX_ADC1" "VBC_MUX_ADC2" "VBC_MUX_ADC3" "S_VOICE_CAP_C SWITCH" "VBC_DSP_MAINMIC_PATH_SEL" "Mic Function" "ADCL Mixer MainMICADCL Switch" "ADCR Mixer AuxMICADCR Switch" "AUD ADC0L Switch" "AUD ADC0R Switch" "Speaker Function" "Speaker Mute" "SPKL Mixer DACLSPKL Switch" "SPKL Gain SPKL Playback Volume"; do /system/bin/tinymix "$ctl"; done; for node in /proc/asound/card0/pcm0c/sub0/status /proc/asound/card0/pcm0p/sub0/status /proc/asound/card0/pcm3p/sub0/status /proc/asound/card0/pcm5p/sub0/status /proc/asound/card0/pcm6p/sub0/status /proc/asound/card0/pcm6c/sub0/status /proc/asound/card0/pcm9c/sub0/status; do echo "$node"; if [ -r "$node" ]; then head -n 5 "$node"; else echo unavailable; fi; done; for node in /proc/asound/card0/pcm6p/sub0/hw_params /proc/asound/card0/pcm6p/sub0/sw_params /proc/asound/card0/pcm9c/sub0/hw_params /proc/asound/card0/pcm9c/sub0/sw_params; do echo "$node"; if [ -r "$node" ]; then head -n 16 "$node"; else echo unavailable; fi; done';
    const {stdout}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','su','-c',"'"+command+"'"],{timeout:5000,maxBuffer:8192});
    console.log(JSON.stringify({phase:'call-route-readonly',metadata:stdout.trim().split('\n')}));
  }
  if (speakerIsolation) {
    if(captureLoopback && !captureLoopbackInputAllowed(ownedAudioInputs))
      throw Error('Capture loopback requires the owned source6/type18 input; mixer was not changed');
    if(captureLoopback && !captureLoopbackOutputsAllowed(ownedAudioOutputs))
      throw Error('Passive capture trial must have no owned playback output; mixer was not changed');
    const sentAtMs=Date.now();
    const {stdout:uptimeText}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','cat','/proc/uptime'],{timeout:3000,maxBuffer:128});
    const receivedAtMs=Date.now();
    const match=uptimeText.trim().match(/^(\d+\.\d+) \d+\.\d+$/);
    if(!match || receivedAtMs-sentAtMs>1000) throw Error('Cannot bound speaker-isolation clock alignment');
    isolationClock={sentAtMs,receivedAtMs,deviceUptimeMs:Math.round(Number(match[1])*1000)};
    console.log(JSON.stringify({phase:'speaker-isolation-clock',...isolationClock}));
    const script=captureLoopback ? '/data/local/tmp/phone-capture-loopback.sh' : '/data/local/tmp/phone-speaker-isolation.sh';
    const nonce=captureLoopback ? ' '+authorization.replaceAll('-','') : '';
    const isolationMode=captureLoopbackDac1 ? '--active-6s-dac1-check' : '--active-6s-check';
    isolationTask=execute(adb,['-P','5037','-s',phoneSerial,'shell','su','-c',
      "'/system/bin/sh "+script+" "+isolationMode+nonce+"'"],{timeout:20000,maxBuffer:4096})
      .then(result=>({ok:true,phases:result.stdout.trim().split('\n').map(line=>JSON.parse(line))}),error=>({ok:false,message:error.message}))
      .catch(error=>({ok:false,message:'Malformed isolation metadata: '+error.message}));
  }
  let memorySampleClock,memoryTranscription,memoryIsolationReady;
  if(memoryTranscribe) {
    memoryIsolationReady=await waitForNativeIsolation(adb,phoneSerial);
    const sentAtMs=Date.now();
    const {stdout}=await execute(adb,['-P','5037','-s',phoneSerial,'shell','cat','/proc/uptime'],{timeout:3000,maxBuffer:128});
    const receivedAtMs=Date.now(),match=stdout.trim().match(/^(\d+\.\d+) \d+\.\d+$/);
    if(!match || receivedAtMs-sentAtMs>1000) throw Error('Memory sample clock alignment unavailable');
    memorySampleClock={sentAtMs,receivedAtMs,deviceUptimeMs:Math.round(Number(match[1])*1000)};
  }
  const levels = await page.evaluate(async ({live,sendTone,incoming,serviceCheck,saveNativeStream,nativeCallSession,memoryTranscribe}) => {
    const stream = window.mediaCheckUser.remoteMediaStream;
    if (!stream?.getAudioTracks().some(track => track.enabled && track.readyState === 'live')) throw Error('No enabled live remote audio track');
    // Consume the generated Echo stream without a physical output device.
    // This in-memory diagnostic is disabled for real calls.
    const chunks = [];
    const recorder = live && !saveNativeStream && !memoryTranscribe ? null : new MediaRecorder(stream);
    let memoryRecordingEnded;
    if (recorder) {
      recorder.ondataavailable = event => chunks.push(event.data);
      if(memoryTranscribe) memoryRecordingEnded=new Promise(resolve=>{
        recorder.onstop=()=>{window.nativeMemorySampleWindow.endedAtMs=Date.now();resolve();};
        window.nativeMemorySampleWindow={startedAtMs:Date.now()};
        setTimeout(()=>{if(recorder.state!=='inactive')recorder.stop();},8000);
      });
      recorder.start();
    }
    const ctx = new AudioContext({sinkId:{type:'none'}});
    if (ctx.sinkId?.type !== 'none') { await ctx.close(); throw Error('Silent output sink is unavailable'); }
    await ctx.resume();
    const source = ctx.createMediaStreamSource(stream), analyser = ctx.createAnalyser();
    const quiet = ctx.createGain(); quiet.gain.value = 0;
    source.connect(analyser); analyser.connect(quiet); quiet.connect(ctx.destination);
    const samples = new Float32Array(analyser.fftSize);
    let toneTask, toneFailure;
    async function transmitTone() {
      const peer = window.mediaCheckPeers.find(item => ['connected','completed'].includes(item.iceConnectionState));
      const sender = peer?.getSenders().find(item => item.track?.kind === 'audio');
      if (!sender) throw Error('Connected audio sender unavailable');
      const prior = sender.track;
      const destination = ctx.createMediaStreamDestination();
      const oscillator = ctx.createOscillator(), gain = ctx.createGain();
      gain.gain.value = 0.21;
      oscillator.connect(gain); gain.connect(destination);
      const track = destination.stream.getAudioTracks()[0];
      try {
        await sender.replaceTrack(track);
        const start = ctx.currentTime + 0.1;
        oscillator.frequency.setValueAtTime(440,start);
        oscillator.frequency.setValueAtTime(880,start+1.5);
        oscillator.start(start); oscillator.stop(start+3);
        await new Promise(resolve => setTimeout(resolve,3250));
      } finally {
        await sender.replaceTrack(prior); track.stop(); oscillator.disconnect(); gain.disconnect();
      }
    }
    window.mediaCheckSampleTimes=[];
    const measured=await window.collectMediaSamples({count:nativeCallSession && !incoming ? 300 : incoming || serviceCheck ? 140 : 65,
      maximumSamples:nativeCallSession && !incoming ? 300 : 140,
      alive:()=>!live || (!window.mediaCheckEnded &&
        stream.getAudioTracks().some(track=>track.enabled && track.readyState==='live') &&
        window.mediaCheckPeers.some(peer=>['connected','completed'].includes(peer.iceConnectionState))),
      sample:step=>{
        window.mediaCheckSampleTimes[step]=Date.now();
        if(sendTone && step===(incoming ? 70 : 5)) toneTask=transmitTone().catch(error=>{toneFailure=error;});
        analyser.getFloatTimeDomainData(samples);
        return Math.sqrt(samples.reduce((sum,x)=>sum+x*x,0)/samples.length);
      },pause:ms=>new Promise(resolve=>setTimeout(resolve,ms))});
    const values=measured.values;
    if (toneTask) await toneTask;
    if (toneFailure) throw toneFailure;
    window.mediaCheckDiagnostics = {contextTime:ctx.currentTime, contextState:ctx.state,
      measurementCompleted:measured.completed,measuredSamples:values.length,
      peakRms:values.length ? Math.max(...values) : null,callEnded:window.mediaCheckEnded===true,
      tracks:stream.getAudioTracks().map(track => ({enabled:track.enabled, muted:track.muted, state:track.readyState}))};
    await ctx.close();
    if(!measured.completed) throw Error('Call or media ended before measurement completed');
    if (recorder) {
      if(memoryTranscribe) await memoryRecordingEnded;
      else await new Promise(resolve => { recorder.onstop = resolve; recorder.stop(); });
      const blob = new Blob(chunks);
      chunks.length=0;
      window.mediaCheckDiagnostics.recordingBytes = blob.size;
      const offline = new OfflineAudioContext(1, 1, saveNativeStream || memoryTranscribe ? 16000:48000);
      if (blob.size > 200) {
        const decoded = await offline.decodeAudioData(await blob.arrayBuffer());
        const pcm = decoded.getChannelData(0);
        if(saveNativeStream || memoryTranscribe) {
          if(decoded.sampleRate!==16000 || pcm.length>(memoryTranscribe ? 160000:320000)) throw Error('Remote sample bound exceeded');
          const wav=new Uint8Array(44+pcm.length*2),view=new DataView(wav.buffer);
          const word=(offset,text)=>{for(let i=0;i<text.length;i++)wav[offset+i]=text.charCodeAt(i);};
          word(0,'RIFF');view.setUint32(4,wav.length-8,true);word(8,'WAVEfmt ');view.setUint32(16,16,true);
          view.setUint16(20,1,true);view.setUint16(22,1,true);view.setUint32(24,16000,true);view.setUint32(28,32000,true);
          view.setUint16(32,2,true);view.setUint16(34,16,true);word(36,'data');view.setUint32(40,pcm.length*2,true);
          for(let i=0;i<pcm.length;i++)view.setInt16(44+i*2,Math.max(-32768,Math.min(32767,Math.round(pcm[i]*32768))),true);
          let encoded='';for(let i=0;i<wav.length;i+=8192)encoded+=String.fromCharCode(...wav.subarray(i,i+8192));
          window.nativeStreamSample=btoa(encoded);
        }
        if(!memoryTranscribe) values.push(Math.sqrt(pcm.reduce((sum, value) => sum + value * value, 0) / pcm.length));
      }
    }
    return values;
  }, {live:liveCall,sendTone:clientTone,incoming,serviceCheck,saveNativeStream,nativeCallSession,memoryTranscribe});
  let remoteSample;
  if(saveNativeStream) {
    const encoded=await page.evaluate(()=>window.nativeStreamSample);
    if(typeof encoded!=='string' || encoded.length>900000) throw Error('Remote native sample unavailable');
    const bytes=Buffer.from(encoded,'base64');
    if(bytes.length<1000 || bytes.length>640044 || bytes.toString('ascii',0,4)!=='RIFF') throw Error('Remote native sample invalid');
    const file=path.join(base,'work/phone-gateway/private-dashboard-state','native-stream-'+authorization.replaceAll('-','')+'.wav');
    fs.writeFileSync(file,bytes,{mode:0o600,flag:'wx'});
    remoteSample={path:file,bytes:bytes.length,sha256:createHash('sha256').update(bytes).digest('hex'),rate:16000,channels:1};
  }
  if (isolationTask) {
    isolationResult=await isolationTask;
    console.log(JSON.stringify({phase:'speaker-isolation-result',...isolationResult}));
    if (!isolationResult.ok || !isolationResult.phases.some(row=>row.phase==='speaker-restored') ||
        (captureLoopback && !isolationResult.phases.some(row=>row.phase==='capture-loopback-restored'))) throw Error('Speaker isolation or restoration was not confirmed');
  }
  if(nativeDumpTask) {
    nativeDumpResult=await nativeDumpTask;
    console.log(JSON.stringify({phase:nativeVoiceTrial ? 'native-voice-result':'native-dump-result',...nativeDumpResult}));
    assert.ok(nativeVoiceTrial ? nativeVoiceEvidenceAllowed(nativeDumpResult):nativeDumpEvidenceAllowed(nativeDumpResult,nativeDumpAnalogMic ? 'analog-microphone':nativeDumpMicTrial ? 'microphone':'speaker',nativeDumpUpstream ? 'mixer':'endpoint',nativeDumpVbcif ? 'vbcif':'original',nativeDumpAp01 ? 'ap01':'original'),'Native dump capture or restoration was not confirmed');
  }
  const stats = await page.evaluate(async () => {
    const rows = [];
    for (const peer of window.mediaCheckPeers) for (const report of (await peer.getStats()).values()) {
      if (report.type === 'candidate-pair') rows.push({type:report.type, state:report.state,
        requestsSent:report.requestsSent, responsesReceived:report.responsesReceived,
        requestsReceived:report.requestsReceived, responsesSent:report.responsesSent});
      if (['media-source','inbound-rtp','outbound-rtp','transport'].includes(report.type))
        rows.push({type:report.type, packetsReceived:report.packetsReceived, packetsSent:report.packetsSent,
                   bytesReceived:report.bytesReceived, bytesSent:report.bytesSent, dtlsState:report.dtlsState,
                   audioLevel:report.audioLevel, totalAudioEnergy:report.totalAudioEnergy,
                   totalSamplesDuration:report.totalSamplesDuration,
                   packetsDiscarded:report.packetsDiscarded, concealedSamples:report.concealedSamples});
      if (report.type === 'codec') rows.push({type:'codec', mimeType:report.mimeType,
        clockRate:report.clockRate, payloadType:report.payloadType});
    }
    for (const peer of window.mediaCheckPeers) rows.push({iceState:peer.iceConnectionState,
      localCandidates:(peer.localDescription?.sdp || '').split('\r\n').filter(line => line.startsWith('a=candidate:')),
      remoteCandidates:(peer.remoteDescription?.sdp || '').split('\r\n').filter(line => line.startsWith('a=candidate:'))});
    return rows;
  });
  if(serviceCheck || (incoming && liveCall)) {
    const state=await readPhoneState(adb,phoneSerial);
    playbackMetadata={cellularActiveVerified:state.call_active_verified,
      ...await readPlaybackMetadata(adb,phoneSerial,authorization)};
    console.log(JSON.stringify({phase:'call-hal-readonly',metadata:playbackMetadata}));
  }
  await page.evaluate(async () => {
    if(window.mediaCheckEnded) return;
    const session=window.mediaCheckUser.session;
    if(session?.state==='Established') {
      window.mediaCheckByeSent=true;
      // Keep transport alive until the request delegate receives a final reply.
      await session.bye({requestDelegate:{
        onAccept:response=>window.mediaCheckByeStatus=response.message.statusCode,
        onReject:response=>window.mediaCheckByeStatus=response.message.statusCode
      }});
    } else await window.mediaCheckUser.hangup();
  });
  await page.waitForFunction(() => window.mediaCheckEnded === true);
  if(liveCall) hangupVerification=await waitForCellularIdle({
    read:()=>readPhoneState(adb,phoneSerial),sipConfirmed:()=>page.evaluate(()=>
      window.mediaCheckRemoteBye===true ||
      (window.mediaCheckByeSent===true && window.mediaCheckByeStatus>=200 && window.mediaCheckByeStatus<300))});
  if(halEventCapture) halEvents=await halEventCapture.stop();
  if(callControlCapture) callControlEvents=await callControlCapture.stop();
  if(memoryTranscribe) {
    const sample=await page.evaluate(()=>{
      const result={encoded:window.nativeStreamSample,window:window.nativeMemorySampleWindow};
      delete window.nativeStreamSample;delete window.nativeMemorySampleWindow;return result;
    });
    if(typeof sample.encoded!=='string' || sample.encoded.length>430000) throw Error('Memory transcription sample unavailable');
    const raw=Buffer.from(sample.encoded,'base64');sample.encoded=undefined;
    memoryTranscription={...await transcribeMemorySample(raw,{executable:process.env.ORIGINAL_SIM_ASR_EXECUTABLE,
      model:process.env.ORIGINAL_SIM_ASR_MODEL}),window:sample.window,clock:memorySampleClock,isolationReady:memoryIsolationReady};
  }
  const diagnostics = await page.evaluate(() => window.mediaCheckDiagnostics);
  const sampleTimes=await page.evaluate(()=>window.mediaCheckSampleTimes || []);
  const dialActions=await page.evaluate(()=>window.mediaCheckDialActions || 0);
  if(nativeServiceDtmf) {nativeDtmfResult=await nativeDtmfTask;assert.equal(nativeDtmfResult?.ok,true,'Native service audio digit did not complete');}
  const candidateOutcome = {destinations, responses, clientGeneratedTone:clientTone || nativeServiceDtmf,
    nativeServiceAudioDigit:nativeDtmfResult,
    dialActions,
    signaling,droppedSignals,
    callPhaseTrace:await page.evaluate(()=>window.mediaCheckCallTrace.snapshot()),
    ownedAudioOutputs,
    ownedAudioInputs,
    halEvents,
    callControlEvents,
    playbackMetadata,
    hangupVerification,
    isolationResult,
    remoteSample,remoteRecordingSaved:saveNativeStream,memoryTranscription,
    nativeVoiceDiagnostic:nativeVoiceTrial,nativeVoiceResult:nativeVoiceTrial ? nativeDumpResult:undefined,
    nativeDumpDiagnostic:nativeDumpTrial && !nativeVoiceTrial,nativeDumpResult:nativeVoiceTrial ? undefined:nativeDumpResult,
    nativeDumpIsolation:nativeDumpTrial ? (nativeDumpAnalogMic ? 'analog-microphone':nativeDumpMicTrial ? 'microphone':'speaker'):undefined,
    nativeDumpBridge:nativeDumpTrial ? (nativeDumpAp01 ? 'ap01':'original'):undefined,
    nativeDumpSource:nativeDumpTrial ? (nativeDumpVbcif ? 'vbcif':'original'):undefined,
    nativeDumpPoint:nativeDumpTrial ? (nativeDumpUpstream ? 'mixer':'endpoint'):undefined,
    captureLoopbackTap:captureLoopback ? (captureLoopbackDac1 ? 'DAC1' : 'DAC0') : null,
    measuredSamples:levels.length,
    levelWindows:serviceCheck ? Array.from({length:Math.ceil(levels.length/10)},(_,index)=>{
      const values=levels.slice(index*10,index*10+10);
      return {second:index,startedAtMs:sampleTimes[index*10],endedAtMs:sampleTimes[Math.min(index*10+9,sampleTimes.length-1)],
        peakRms:Math.max(...values),meanRms:values.reduce((sum,value)=>sum+value,0)/values.length};
    }) : undefined,
    preTonePeakRms:incoming ? Math.max(...levels.slice(0,70)) : undefined,
    peakRms:Math.max(...levels), stats, diagnostics, errors, cellularActiveVerified,lastObservedCellularState,
    direction:incoming ? 'incoming':'outgoing',receivedCalls:incoming ? await page.evaluate(()=>window.mediaCheckReceived):0,
    realSimCalls:liveCall ? 1 : 0, serviceDownlinkCheck:serviceCheck, nativeCallSession, realMicrophone:false};
  if (incoming) {
    assert.equal(destinations.length,0);
    assert.equal(await page.evaluate(() => window.mediaCheckReceived),1);
  } else assert.ok(destinations.length > 0 && destinations.every(value => value === target));
  if(serviceCheck) assert.ok(nativeDialEvidenceAllowed(destinations,dialActions),
    'Service measurement must contain one10010 dial action');
  assert.equal(errors.length, 0);
  assert.ok(stats.some(row => row.type === 'transport' && row.dtlsState === 'connected'));
  assert.ok(stats.some(row => row.type === 'inbound-rtp' && row.packetsReceived > 50));
  const audio = stats.find(row => row.type === 'inbound-rtp');
  const decodedRms = audio?.totalSamplesDuration > 0 ? Math.sqrt(audio.totalAudioEnergy / audio.totalSamplesDuration) : 0;
  if (!liveCall) assert.ok(Math.max(candidateOutcome.peakRms, decodedRms) > 0.01, 'No decoded audio signal returned through Echo');
  if(captureLoopback) candidateOutcome.captureAssessment=assessCaptureLoopback({
    clock:isolationClock,isolation:isolationResult,windows:candidateOutcome.levelWindows,
    inputs:ownedAudioInputs,outputs:ownedAudioOutputs,halEvents,tap:candidateOutcome.captureLoopbackTap});
  candidateOutcome.experimentCompleted=true;
  candidateOutcome.independentCellularDownlinkVerified=false;
  candidateOutcome.intelligibleVoiceVerified=false;
  candidateOutcome.fullDuplexVerified=false;
  candidateOutcome.recordingSaved=saveNativeStream || nativeVoiceTrial && nativeDumpResult?.rows?.some(row=>row.phase==='native-dump-finished' && row.audioSaved===true)===true;
  outcome=candidateOutcome;
  console.log(JSON.stringify({...candidateOutcome,stats:stats.filter(row=>row.type!=='candidate-pair' || row.state==='succeeded')}));
  } // ordinary media measurement
  }
} finally {
  try {
    clearTimeout(deadline);
    if(halEventCapture && !halEvents) console.log(JSON.stringify({phase:'hal-event-capture-final',...await halEventCapture.stop()}));
    if(nativeDumpTask && !nativeDumpResult) console.log(JSON.stringify({phase:'native-dump-cleanup',...await nativeDumpTask}));
    if (isolationTask && !isolationResult) console.log(JSON.stringify({phase:'speaker-isolation-cleanup',...await isolationTask}));
    if (!outcome) console.log(JSON.stringify({destinations,responses,errors,cellularActiveVerified,lastObservedCellularState,
      signaling,droppedSignals,
      measurementCompleted:false,realMicrophone:false}));
    if (page) try { await page.evaluate(() => window.mediaCheckUser?.hangup()); } catch (_) { }
    if (!outcome && page) console.log(JSON.stringify(await page.evaluate(() => ({
      connection:document.getElementById('connectionStatus')?.textContent,
      login:document.getElementById('loginStatus')?.textContent,
      call:document.getElementById('callStatus')?.textContent,
      hangup:{byeSent:window.mediaCheckByeSent===true,byeStatus:window.mediaCheckByeStatus ?? null,
        remoteBye:window.mediaCheckRemoteBye===true},
      diagnostics:window.mediaCheckDiagnostics,
      callPhaseTrace:window.mediaCheckCallTrace?.snapshot(),answerFailed:window.mediaCheckAnswerFailed===true
    })).catch(() => ({page:'unavailable'}))));
    await browser?.close();
    if (liveCall) {
      let idleConfirmed=hangupVerification?.cellularIdleVerified===true;
      if(!idleConfirmed) try {idleConfirmed=(await readPhoneState(adb,phoneSerial)).current_call_state==='IDLE';} catch (_) { }
      fs.appendFileSync(ledger, JSON.stringify({authorization,phase:outcome ? 'observed' : 'uncertain',time:new Date().toISOString(),outcome,idleConfirmed})+'\n');
      if (idleConfirmed && fs.readFileSync(lock,'utf8') === authorization) fs.unlinkSync(lock);
      if (!idleConfirmed) console.log(JSON.stringify({phase:'cleanup-unconfirmed-lock-retained',authorization}));
    }
    fs.rmSync(folder, {recursive:true, force:true});
  } finally {
    if(callControlCapture && !callControlEvents)
      console.log(JSON.stringify({phase:'call-control-capture-final',...await callControlCapture.stop()}));
  }
}
