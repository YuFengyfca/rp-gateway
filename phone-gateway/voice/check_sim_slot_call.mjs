// Exactly one authorized 10010 call through the current public page. No recording or real microphone.
import fs from 'node:fs';import path from 'node:path';import assert from 'node:assert/strict';
import {createRequire} from 'node:module';import {fileURLToPath} from 'node:url';import {execFile,spawn} from 'node:child_process';import {promisify} from 'node:util';import {randomUUID,createHash} from 'node:crypto';
import {readPhoneState} from './phone_call_state.mjs';
import {compareXiaomiQuietOutput,readXiaomiVoiceState} from './xiaomi_quiet_output.mjs';
const slot=process.argv[2];assert(['1','2'].includes(slot));
const quiet=process.argv[3]==='--xiaomi-quiet';
const quietControl=process.argv[3]==='--xiaomi-quiet-control',experiment=quiet||quietControl;
const silentUplink=process.argv[3]==='--xiaomi-silent-uplink';
const ownerDeath=process.argv[3]==='--xiaomi-quiet-owner-death';
const automaticQuiet=process.argv[3]==='--xiaomi-quiet-production'||ownerDeath||silentUplink;
const timing=process.argv[3]==='--xiaomi-timing';
const remoteOriginal=process.argv[3]==='--original-remote';
const xiaomi=process.argv[3]==='--xiaomi'||timing||experiment||automaticQuiet;assert(process.argv[3]===undefined||xiaomi||remoteOriginal);
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../../..'),privateDir=path.join(root,'work/phone-gateway/private-dashboard-state');
const adb=path.join(root,'work/remote-sim-tools/platform-tools/adb'),serial=xiaomi?'d6bb9d80':'S8090S00402142011746',run=promisify(execFile);
const control=process.env.ORIGINAL_SIM_PBX_CONTROL;
const remoteCommand=async command=>{assert(remoteOriginal&&typeof control==='string'&&path.isAbsolute(control)&&control.length<300);return(await run('/usr/bin/ssh',['-S',control,'-o','BatchMode=yes','-o','ConnectTimeout=8','root@8.138.218.226',command],{timeout:22000,maxBuffer:262144})).stdout.trim();};
const remoteStatus=async()=>JSON.parse(await remoteCommand('python3 /opt/original-sim-voice/read_gateway_status.py --gateway gsmgateway --observe-live'));
const remoteIdle=async()=>/^(?:0 active channels\n0 active calls)(?:\n|$)/.test(await remoteCommand("/usr/sbin/asterisk -rx 'core show channels count'"));
const read=async()=>{
 if(remoteOriginal)throw Error('Independent cellular ACTIVE is unavailable without ADB; never synthesize it');
 if(!xiaomi)return readPhoneState(adb,serial,{observed:()=>{}});
 const {stdout}=await run(adb,['-s',serial,'shell','dumpsys','telecom'],{timeout:6000,maxBuffer:1048576});
 const calls=stdout.split('mCallAudioManager:',1)[0];
 if(!calls.includes('mCalls:'))throw Error('Missing current Telecom calls section');
 return {current_call_state:/mCalls:\s*$/.test(calls)?'IDLE':/\bstate=ACTIVE\b/.test(calls)?'ACTIVE':'UNKNOWN'};
},attempt=randomUUID(),lock=path.join(privateDir,'voice-call.lock');
const state=JSON.parse(fs.readFileSync(path.join(privateDir,'voice-service-deployment.json')));
const access=Object.fromEntries(fs.readFileSync(path.join(privateDir,'access.txt'),'utf8').trim().split('\n').map(line=>{const i=line.indexOf(': ');return [line.slice(0,i),line.slice(i+2)];}));
const {chromium}=createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
let beforeRemoteStatus;
if(remoteOriginal){assert(await remoteIdle());const contacts=await remoteCommand("/usr/sbin/asterisk -rx 'pjsip show contacts'");assert(!/Contact:\s+(?:remote|remote-native|xiaomi-media-[0-9a-f]+)\//m.test(contacts),'Preserve existing remote connections');beforeRemoteStatus=await remoteStatus();assert.equal(beforeRemoteStatus.state,'IDLE');}
else assert.equal((await read()).current_call_state,'IDLE');fs.writeFileSync(lock,attempt,{flag:'wx',mode:0o600});
let mark;let browser,page,deadline,capture,captureClosed,captured='',captureFailure,captureOverflow=false,dialed=false,idle=true,record={attempt,startedAt:new Date().toISOString(),device:serial,requestedSlot:Number(slot),target:'10010',callsPlaced:0,physicalMicrophoneRequests:0,audioSaved:false,signaling:[]};
let terminating=false;process.on('SIGTERM',async()=>{if(terminating)return;terminating=true;try{await page?.locator('#hangup').click({timeout:2000});}catch(_){}try{await browser?.close();}catch(_){}});
if(remoteOriginal){record.beforeRemoteStatus=beforeRemoteStatus;record.independentCellularActiveAvailable=false;record.actualPhoneAccountVerified=false;}
async function accountLog(){
 if(xiaomi){
  if(captureFailure||captureOverflow||capture.exitCode!==null)throw Error('Owned phone log capture unavailable');
  const start=captured.indexOf('Making GSM call to 10010');
  return start<0?'':captured.slice(start);
 }
 return (await run(adb,['-s',serial,'shell',`logcat -d -v brief -T "${mark}" -s GsmCallManager:I`],{timeout:8000,maxBuffer:262144})).stdout;
}
try {
 if(automaticQuiet||timing){ record.quietBefore=await readXiaomiVoiceState(adb,serial);assert.equal(record.quietBefore.muted,false); }
 if(xiaomi){
  // This handset's unrelated system logs can overwrite logcat within seconds.
  // Stream the owned tags before any dial, rather than reading the ring later.
  capture=spawn(adb,['-s',serial,'logcat','-T','1','-v',timing?'epoch':'brief','-s','GsmCallManager:I',...(timing?['CallOrchestrator:I','SipCall:I','RtpSession:I','GatewayPCM:I']:[])]);
  captureClosed=new Promise(resolve=>capture.once('close',resolve));
  capture.on('error',error=>{captureFailure=error.message;});
  capture.stdout.on('data',data=>{if(captured.length+data.length>262144)captureOverflow=true;else captured+=data.toString();});
  capture.stderr.on('data',data=>{captureFailure=data.toString().slice(0,120);});
 }
 browser=await chromium.launch({headless:true,executablePath:'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',args:['--autoplay-policy=no-user-gesture-required','--mute-audio']});
 const context=await browser.newContext({viewport:{width:390,height:844}});
 await context.addInitScript(quiet=>{
   const Peer=RTCPeerConnection;window.callCheckPeers=[];window.RTCPeerConnection=class extends Peer{constructor(config){super(config);window.callCheckPeers.push(this);}};
   const Actual=AudioContext;window.AudioContext=class extends Actual{constructor(options={}){super({...options,sinkId:{type:'none'}});}};
   window.syntheticGetUserMedia=async()=>{const ctx=new AudioContext(),out=ctx.createMediaStreamDestination();if(quiet){const source=ctx.createOscillator(),gain=ctx.createGain();source.frequency.value=440;gain.gain.value=.12;source.connect(gain);gain.connect(out);source.start();}else{const source=ctx.createConstantSource();source.offset.value=0;source.connect(out);source.start();}await ctx.resume();return out.stream;};
   const devices=navigator.mediaDevices;Object.defineProperty(Object.getPrototypeOf(devices),'getUserMedia',{value:window.syntheticGetUserMedia,configurable:true,writable:true});Object.defineProperty(navigator,'mediaDevices',{value:devices,configurable:true});
 },(experiment||automaticQuiet)&&!silentUplink);
 if(timing)await context.addInitScript(()=>{
  const events=window.callTiming=[];window.timingMark=(kind,extra={})=>{if(events.length<120)events.push({kind,atMs:performance.now(),...extra});};
  const Socket=WebSocket;window.WebSocket=class extends Socket{constructor(...args){super(...args);this.addEventListener('message',e=>{if(typeof e.data==='string'&&/^CSeq:.* INVITE\s*$/im.test(e.data)){const code=e.data.match(/^SIP\/2\.0 (\d+)/)?.[1];if(code)window.timingMark('sip-'+code);}})}};
  const Peer=RTCPeerConnection;window.RTCPeerConnection=class extends Peer{constructor(config){super(config);this.addEventListener('connectionstatechange',()=>window.timingMark('peer-'+this.connectionState));this.addEventListener('track',()=>window.timingMark('remote-track'));}};
  document.addEventListener('click',e=>{if(e.target.closest('#call'))window.timingMark('call-click');},true);
  addEventListener('DOMContentLoaded',()=>{const audio=document.querySelector('#remoteAudio');let input,context,source,timer;
   const attach=async()=>{if(!(audio.srcObject instanceof MediaStream)||!audio.srcObject.getAudioTracks().length||input===audio.srcObject)return;input=audio.srcObject;
    try{context=new AudioContext();const analyser=context.createAnalyser();analyser.fftSize=512;source=context.createMediaStreamSource(input);source.connect(analyser);await context.resume();window.timingMark('energy-probe-running',{contextState:context.state});
     timer=setInterval(()=>{const samples=new Float32Array(analyser.fftSize);analyser.getFloatTimeDomainData(samples);const rms=Math.sqrt(samples.reduce((n,x)=>n+x*x,0)/samples.length);if(rms>.005){window.timingMark('first-remote-energy',{rms});clearInterval(timer);source.disconnect();context.close().catch(()=>{});}},10);
    }catch(error){window.timingMark('energy-probe-error',{error:error.name});}
   };audio.addEventListener('loadedmetadata',()=>{window.timingMark('audio-metadata');attach();});audio.addEventListener('playing',()=>window.timingMark('element-playing'));
  });
 });
 const login=await context.request.post('https://works.caufo.me/sms/api/calls/login',{headers:{'X-Phone-Gateway':'1','Origin':'https://works.caufo.me'},data:{username:access.Username,password:access.Password}});assert.equal(login.status(),200);
 page=await context.newPage();const sentSlots=[],statuses=[];
 const signal=(direction,payload)=>{if(typeof payload!=='string')return;const cseq=payload.match(/^CSeq:\s*([0-9]+)\s+(INVITE|ACK|BYE|CANCEL)\s*$/im);if(!cseq)return;if(record.signaling.length>=100)throw Error('Signaling observation exceeded bound');const item={direction,at:new Date().toISOString(),start:payload.split('\r\n',1)[0].replace(/sip:[^ @]+@/g,'sip:callee@'),method:cseq[2],sequence:Number(cseq[1]),callId:payload.match(/^Call-ID:\s*([^\r\n]+)\s*$/im)?.[1]};if(payload.includes('\r\nv=0'))item.mediaDescription=payload.split('\r\n').filter(line=>/^m=audio |^c=|^a=(sendrecv|sendonly|recvonly|inactive|msid|mid|rtpmap|candidate):?/.test(line)).map(line=>line.startsWith('a=msid:')?'a=msid:[present]':line);record.signaling.push(item);if(direction==='sent'&&payload.startsWith('INVITE ')){const target=payload.match(/^INVITE sip:([^@; >]+)/)?.[1];if(target!==(xiaomi?'9902':'9901')+'10010')throw Error('Unexpected device route or number');record.wireTarget=target;record.deviceRouteVerified=true;if(!record.browserDialogId){record.browserDialogId=item.callId;console.log(JSON.stringify({phase:'owned-browser-dialog',attempt,callId:item.callId}));}}};
 page.on('websocket',socket=>{socket.on('framesent',frame=>{signal('sent',frame.payload);if(typeof frame.payload==='string'&&frame.payload.startsWith('INVITE '))sentSlots.push(frame.payload.match(/^X-GSM-SIM:\s*([12])\s*$/im)?.[1]||'missing');});socket.on('framereceived',frame=>{signal('received',frame.payload);if(typeof frame.payload==='string'&&frame.payload.startsWith('SIP/2.0'))statuses.push(frame.payload.split('\r\n',1)[0]);});});
 const response=await page.goto('https://works.caufo.me/call/');assert.equal(createHash('sha256').update(await response.body()).digest('hex'),state.pageSha256);
 assert(await page.evaluate(()=>navigator.mediaDevices.getUserMedia===window.syntheticGetUserMedia),'Synthetic microphone binding was not retained');
 await page.locator('#connect').click();await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接',undefined,{timeout:18000});
 const deviceButton=page.locator(`[data-call-device="${xiaomi?'xiaomi':'original'}"]`);
 if(!await deviceButton.isVisible())await page.locator('details.account > summary').click();
 await deviceButton.click();
 assert.equal(await page.locator('details.account').getAttribute('open'),null,'Device choice must close the account menu');
 record.selectedDevice=xiaomi?'xiaomi':'original';
 if(await page.locator("#callSimToggle").count())await page.locator("#callSimToggle").click();await page.locator(`[data-call-sim="${slot}"]`).click();for(const digit of '10010')await page.locator(`[data-dial="${digit}"]`).click();
 if(!remoteOriginal){mark=(await run(adb,['-s',serial,'shell','date','+%m-%d_%H:%M:%S.000'],{timeout:5000})).stdout.trim().replace('_',' ');assert(/^\d\d-\d\d \d\d:\d\d:\d\d\.000$/.test(mark));}
 if(xiaomi)captured='';
 dialed=true;idle=false;record.dialActions=1;await page.locator('#call').click();deadline=setTimeout(()=>page?.locator('#hangup').click({timeout:2000}).catch(()=>{}),60000);
 await page.waitForFunction(()=>document.querySelector('#callStatus').textContent==='通话中'||document.querySelector('#callStatus').textContent==='通话已结束',undefined,{timeout:50000});
 assert.equal(await page.locator('#callStatus').textContent(),'通话中');
 assert(sentSlots.length>0&&sentSlots.every(value=>value===slot));record.slotHeaderVerified=true;
 if(!remoteOriginal){record.cellularActiveVerified=(await read()).current_call_state==='ACTIVE';assert(record.cellularActiveVerified);record.callsPlaced=1;}
 else record.cellularActiveVerified=false;
 if(automaticQuiet){
  for(let i=0;i<20;i++){record.quietDuring=await readXiaomiVoiceState(adb,serial);if(record.quietDuring.muted)break;await page.waitForTimeout(100);}
  assert.equal(record.quietDuring.muted,true,'Owned output mute not confirmed');
  const dump=(await run(adb,['-s',serial,'shell','dumpsys','media.audio_flinger'],{timeout:8000,maxBuffer:1048576})).stdout;
  fs.writeFileSync(path.join(privateDir,'xiaomi-quiet-production-audio.txt'),dump,{mode:0o600});
 }
 record.receiveBeforeTrackWait=await page.evaluate(()=>{const a=document.querySelector('#remoteAudio');return {tracks:a.srcObject?.getAudioTracks().length||0,readyState:a.readyState,paused:a.paused};});
 await page.waitForFunction(()=>{const a=document.querySelector('#remoteAudio');return a.srcObject instanceof MediaStream&&a.srcObject.getAudioTracks().some(t=>t.readyState==='live');},undefined,{timeout:12000});
 record.media=experiment?await compareXiaomiQuietOutput({page,adb,serial,attempt,folder:privateDir,record,muteRequested:quiet}):await page.evaluate(async duration=>{const ctx=new AudioContext(),stream=document.querySelector('#remoteAudio').srcObject;if(!(stream instanceof MediaStream))throw Error('Missing media');const source=ctx.createMediaStreamSource(stream),analyser=ctx.createAnalyser();source.connect(analyser);await ctx.resume();const values=[];const began=performance.now();while(performance.now()-began<duration){if(document.querySelector('#callStatus').textContent!=='通话中')throw Error('Call ended during media observation');const data=new Float32Array(analyser.fftSize);analyser.getFloatTimeDomainData(data);values.push(Math.sqrt(data.reduce((a,v)=>a+v*v,0)/data.length));await new Promise(r=>setTimeout(r,100));}source.disconnect();await ctx.close();return {observedMs:performance.now()-began,peakRms:Math.max(...values),samples:values.length};},silentUplink?35000:6000);
 if(timing)record.browserTiming=await page.evaluate(()=>({clock:'performance.now in this page',resolutionMs:10,firstEnergyIsNotFirstIntelligibleSpeech:true,events:window.callTiming}));
 record.receivePlayback=await page.evaluate(async()=>{const a=document.querySelector('#remoteAudio'),before=a.currentTime;await new Promise(resolve=>setTimeout(resolve,300));const stats=await Promise.all((window.callCheckPeers||[]).map(p=>p.getStats()));return {peerDirections:(window.callCheckPeers||[]).flatMap(p=>p.getTransceivers().map(t=>t.currentDirection)),receivedPackets:stats.reduce((sum,items)=>sum+[...items.values()].filter(s=>s.type==='inbound-rtp').reduce((n,s)=>n+(s.packetsReceived||0),0),0),sameElement:a===document.querySelector('#remoteAudio'),streamTracks:a.srcObject?.getAudioTracks().length||0,paused:a.paused,muted:a.muted,volume:a.volume,readyState:a.readyState,timeAdvanced:a.currentTime>before,physicalOutputVerified:false,testRunnerOutputSilenced:true};});assert(record.receivePlayback.sameElement&&record.receivePlayback.streamTracks>0&&!record.receivePlayback.paused&&!record.receivePlayback.muted&&record.receivePlayback.volume===1&&record.receivePlayback.readyState>=2&&record.receivePlayback.timeAdvanced&&record.receivePlayback.peerDirections.every(d=>d==='sendrecv')&&record.receivePlayback.receivedPackets>100,'Receive audio element must actually play with fresh inbound RTP and bidirectional negotiation');
 if(!remoteOriginal){const logs=await accountLog();const actual=[...logs.matchAll(/SIM_SLOT_ACTUAL slot=([12]) matches=(true|false)/g)].map(row=>({slot:Number(row[1]),matches:row[2]==='true'}));assert.deepEqual(actual,[{slot:Number(slot),matches:true}]);record.actualPhoneAccountVerified=true;record.callsPlaced=1;}record.mediaCheckPassed=true;
 if(ownerDeath){
  record.ownerDeath={beforeProcesses:(await run(adb,['-s',serial,'shell','ps','-A','-o','PID,PPID,UID,NAME'],{timeout:8000})).stdout};
  assert.equal((await read()).current_call_state,'ACTIVE');
  await run(adb,['-s',serial,'shell','am','force-stop','com.callagent.gateway'],{timeout:8000});
  for(let i=0;i<30;i++){record.quietAfterOwnerDeath=await readXiaomiVoiceState(adb,serial);if(record.quietAfterOwnerDeath.muted===record.quietBefore.muted)break;await page.waitForTimeout(150);}
  assert.equal(record.quietAfterOwnerDeath.muted,record.quietBefore.muted,'App-death output restoration failed');
  record.ownerDeath.afterProcesses=(await run(adb,['-s',serial,'shell','ps','-A','-o','PID,PPID,UID,NAME'],{timeout:8000})).stdout;
  assert(!record.ownerDeath.afterProcesses.includes('com.callagent.gateway'));
  if((await read()).current_call_state!=='IDLE'){
   await run(adb,['-s',serial,'shell','input','keyevent','KEYCODE_ENDCALL'],{timeout:8000});
   record.ownerDeath.ownedCellularCleanupRequested=true;
  }
 }
 if(timing){record.quietDuring=await readXiaomiVoiceState(adb,serial);assert.equal(record.quietDuring.muted,true,'Actual handset output was not muted');}
 record.hangupRequestedAt=new Date().toISOString();record.statusBeforeHangup=await page.locator('#callStatus').textContent();if(await page.locator('#hangup').isEnabled())await page.locator('#hangup').click();record.statusAfterHangup=await page.locator('#callStatus').textContent();clearTimeout(deadline);for(let i=0;i<20;i++){if(remoteOriginal?await remoteIdle():(await read()).current_call_state==='IDLE'){idle=true;break;}await page.waitForTimeout(250);}assert(idle);
 if(remoteOriginal){const status=await remoteStatus();record.afterRemoteStatus=status;assert.equal(status.state,'IDLE');assert(Number(status.audioAtMs)>=Number(beforeRemoteStatus.elapsedMs)&&Number(status.audioAtMs)<=Number(status.elapsedMs),'Media snapshot must belong to this observation interval');assert(Number(status.txPackets)>=100&&Number(status.rxPackets)>=100);assert.equal(status.writeFailures,'0');assert.equal(status.captureSource,'NATIVE_CALL_DUMP16');record.remoteFreshMediaVerified=true;record.callsPlaced=1;}
 record.cellularIdleVerified=!remoteOriginal;if(remoteOriginal){record.gatewayIdleVerified=true;record.independentCellularIdleAvailable=false;record.cleanupOwnershipReleased=false;}
 if(ownerDeath){await run(adb,['-s',serial,'shell','am','start','-n','com.callagent.gateway/.MainActivity'],{timeout:10000});record.ownerDeath.restartRequested=true;}
 if(automaticQuiet||timing){for(let i=0;i<20;i++){record.quietAfter=await readXiaomiVoiceState(adb,serial);if(record.quietAfter.muted===record.quietBefore.muted)break;await page.waitForTimeout(100);}assert.equal(record.quietAfter.muted,record.quietBefore.muted);assert.equal(record.quietAfter.volume,record.quietBefore.volume);}
 await page.locator('details.account summary').click();await page.locator('#disconnect').click();await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已断开');record.disconnected=true;record.sipStatuses=statuses;record.success=true;
} catch(error){record.success=false;record.failure=error.message;if(page)try{record.receiveFailure=await page.evaluate(()=>{const a=document.querySelector('#remoteAudio');return {status:document.querySelector('#callStatus').textContent,element:{tracks:a.srcObject?.getAudioTracks().map(t=>({readyState:t.readyState,enabled:t.enabled,muted:t.muted}))||[],paused:a.paused,readyState:a.readyState,currentTime:a.currentTime},peers:(window.callCheckPeers||[]).map(pc=>({connection:pc.connectionState,signaling:pc.signalingState,receivers:pc.getReceivers().map(r=>({kind:r.track.kind,readyState:r.track.readyState,muted:r.track.muted})),directions:pc.getTransceivers().map(t=>({direction:t.direction,currentDirection:t.currentDirection}))}))};});}catch(_){}throw error;}
finally {
 clearTimeout(deadline);
 if(ownerDeath&&record.ownerDeath&&!record.ownerDeath.restartRequested)try{await run(adb,['-s',serial,'shell','am','start','-n','com.callagent.gateway/.MainActivity'],{timeout:10000});record.ownerDeath.finallyRestartRequested=true;}catch(error){record.ownerDeath.restartFailure=error.message.slice(0,120);}
 if(dialed&&mark)try{const logs=await accountLog();record.actualAccountObservations=[...logs.matchAll(/SIM_SLOT_ACTUAL slot=([12]) matches=(true|false)/g)].map(row=>({slot:Number(row[1]),matches:row[2]==='true'}));record.cellularDialObserved=logs.includes('Outgoing GSM call to');record.callsPlaced=record.cellularDialObserved?1:record.callsPlaced;}catch(error){record.accountObservationFailure=error.message.slice(0,120);}
 if(dialed&&!idle&&page){try{if(await page.locator('#hangup').isEnabled())await page.locator('#hangup').click({timeout:3000});for(let i=0;i<12;i++){if(remoteOriginal?await remoteIdle():(await read()).current_call_state==='IDLE'){idle=true;break;}await page.waitForTimeout(500);}}catch(_){}}
 if(timing&&dialed){
  const body=captured.slice(Math.max(0,captured.indexOf('Making GSM call to 10010'))),events=[],helperStages=[];
  for(const line of body.split('\n')){const row=line.match(/^\s*(\d+\.\d+)\s+\d+\s+\d+\s+[VDIWEF]\s+[^:]+:\s*(.*)$/);if(!row)continue;const text=row[2];let kind;if(text.startsWith('{'))try{const value=JSON.parse(text);if(['client_ready','handset_output_muted','audio_initialized','voice_tx_route_verified','handset_output_restored'].includes(value.event))helperStages.push({event:value.event,helperElapsedMs:value.elapsed_ms,leaseElapsedMs:value.lease_elapsed_ms,stateReadBackend:value.state_read_backend,pid:value.pid});}catch(_){}
   if(text==='GSM call active')kind='gsm-active-callback';else if(text.startsWith('Sent 200 OK for inbound call '))kind='sip-200-sent';else if(text.startsWith('Starting RTP session:'))kind='rtp-start-entered';else if(text.includes('"event":"audio_initialized"'))kind='audio-objects-initialized';else if(text==='RTP session started')kind='rtp-workers-started';else if(text.startsWith('Sent NAT punch-through packet'))kind='rtp-zero-keepalive-sent';
   if(kind)events.push({kind,phoneEpochMs:Number(row[1])*1000});
  }
  const time=kind=>events.find(e=>e.kind===kind)?.phoneEpochMs;record.phoneTiming={clock:'same phone logcat epoch',events,helperStages,audioInitLogAfterSip200Ms:time('audio-objects-initialized')-time('sip-200-sent'),audioInitLogAfterActiveCallbackMs:time('audio-objects-initialized')-time('gsm-active-callback'),crossDeviceClocksNotCorrelated:true,initializationIsNotFirstCaptureFrame:true};
 }
 if(page)try{await page.context().request.post('https://works.caufo.me/sms/api/calls/logout',{headers:{'X-Phone-Gateway':'1','Origin':'https://works.caufo.me'},data:{}});}catch(_){}
 await browser?.close();if(capture){capture.kill('SIGTERM');await captureClosed;}record.cellularIdleVerified=idle&&!remoteOriginal;if(remoteOriginal){record.gatewayIdleVerified=idle;record.independentCellularIdleAvailable=false;record.cleanupOwnershipReleased=false;}record.checkedAt=new Date().toISOString();fs.appendFileSync(path.join(privateDir,'voice-call-attempts.jsonl'),JSON.stringify({...record,phase:'sim-slot-call-finished'})+'\n',{mode:0o600});fs.writeFileSync(path.join(privateDir,remoteOriginal?'original-remote-call-current.json':silentUplink?'xiaomi-silent-uplink-current.json':ownerDeath?'xiaomi-quiet-owner-death-current.json':automaticQuiet?'xiaomi-quiet-production-current.json':quietControl?'xiaomi-quiet-control-current.json':quiet?'xiaomi-quiet-call-current.json':`${xiaomi?'xiaomi-':''}sim-slot-${slot}-call-current.json`),JSON.stringify(record,null,2)+'\n',{mode:0o600});
 if(idle||!dialed)if(fs.readFileSync(lock,'utf8')===attempt)fs.unlinkSync(lock);console.log(JSON.stringify(record));
}
