// Owner-only public UI check. Default registration only; optional single10010 call.
// The host first confirms zero calls and no connected remote client.
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath,URL} from 'node:url';
import {createRequire} from 'node:module';
import {createHash} from 'node:crypto';
import {readPhoneState,verifyPhoneProbe,waitForCellularActive,waitForCellularIdle,parseCallSipMetadata} from './phone_call_state.mjs';
import {waitForNativeIsolation} from './call_sample_transcription.mjs';
const {chromium}=createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const base=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../../..');
const privatePath=path.join(base,'work/phone-gateway/private-dashboard-state');
const deployment=JSON.parse(fs.readFileSync(path.join(privatePath,'voice-service-deployment.json'),'utf8'));
const owner=process.argv[2],url=new URL(process.env.VOICE_URL || 'https://works.caufo.me/call/');
const remoteIncoming=process.argv[3]==='--wait-incoming-ui';
const outgoing=process.argv[3]==='--call-10010',incoming=remoteIncoming||process.argv[3]==='--wait-incoming',
  callCheck=outgoing||incoming,attempt=process.argv[4];
if((process.argv.length>3 && !callCheck) || (callCheck &&
   !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(attempt || '')))
  throw Error('Call check requires a fresh attempt UUID');
if(owner!==deployment.owner || deployment.enabled!==true || url.protocol!=='https:' ||
   !['works.caufo.me','8.138.218.226'].includes(url.hostname) || url.port ||
   url.pathname!=='/call/' || url.username || url.password || url.search || url.hash)
  throw Error('Owned public HTTPS deployment required');
const values=Object.fromEntries(fs.readFileSync(path.join(privatePath,'access.txt'),'utf8').trim().split('\n').map(line=>{
  const at=line.indexOf(': ');return [line.slice(0,at),line.slice(at+2)];
}));
const authorization='Basic '+Buffer.from(values.Username+':'+values.Password).toString('base64');
const adb=path.join(base,'work/remote-sim-tools/platform-tools/adb'),serial='S8090S00402142011746';
const read=()=>readPhoneState(adb,serial,{observed:()=>{}});
const lock=path.join(privatePath,'voice-call.lock'),ledger=path.join(privatePath,'voice-call-attempts.jsonl');
let reserved=false,dialed=false,idleConfirmed=false,cellularActiveVerified=false,page,browser,result;
let matchedCaller=false,callTimer,contactUser,terminating=false,incomingCurrent,matchingIncomingCalls=0,ignoredIncomingCalls=0;
const incomingDialogs=new Set();
async function waitForMatchingIncoming(page,waitUntilMs,snapshot,ignored,heartbeat) {
  const skipped=new Set();let nextHeartbeat=Date.now()+60000;
  while(Date.now()<waitUntilMs) {
    if(await page.locator('#connectionStatus').textContent()!=='已连接')
      throw Error('Incoming standby lost its registered connection');
    if(await page.locator('#answer').isVisible()) {
      const current=snapshot();
      if(current?.matched)return current;
      const identity=current?.id || 'unidentified';
      if(!skipped.has(identity)){skipped.add(identity);ignored();}
      // Leave an unrelated cellular call untouched. Its CANCEL/timeout hides
      // the offer; a later matching call can still use this same standby.
    }
    if(Date.now()>=nextHeartbeat){heartbeat();nextHeartbeat=Date.now()+60000;}
    await page.waitForTimeout(250);
  }
  throw Error('Incoming standby wait expired without a matching call');
}
async function verifyIncomingRinging(remoteIncoming,read) {
  // A normal remote client's control path cannot depend on a USB inspector.
  if(remoteIncoming)return;
  if(!(await read()).incoming_ringing_observed)throw Error('Cellular device is not ringing; not answered');
}
async function settleRemoteMedia(page) {
  await page.waitForFunction(()=>{
    const stream=document.querySelector('#remoteAudio')?.srcObject;
    return stream instanceof MediaStream && stream.getAudioTracks().some(track=>track.readyState==='live');
  },undefined,{timeout:15000});
  await page.waitForTimeout(5000);
  if(await page.locator('#callStatus').textContent()!=='通话中')throw Error('Remote call ended during media settling');
  // A live browser track is not evidence of cellular ACTIVE or native isolation.
  return {browserTrackLive:true,settlingMs:5000,cellularActiveVerified:false,nativeIsolationVerified:false};
}
async function waitForSipTermination(page,confirmed) {
  const until=performance.now()+12000;
  while(performance.now()<until) {
    if(confirmed() && await page.locator('#hangup').isDisabled())return {sipTerminatedVerified:true,cellularIdleVerified:false};
    await page.waitForTimeout(100);
  }
  throw Error('SIP termination not confirmed');
}
async function measureRemoteMedia() {
  const stream=document.querySelector('#remoteAudio').srcObject;
  if(!(stream instanceof MediaStream) || stream.getAudioTracks().length!==1)throw Error('No remote audio stream');
  const ctx=new AudioContext({sinkId:{type:'none'}}),source=ctx.createMediaStreamSource(stream),analyser=ctx.createAnalyser();
  source.connect(analyser);await ctx.resume();const data=new Float32Array(analyser.fftSize),values=[];
  const started=performance.now();let endedDuringObservation=false;
  try {
    while(performance.now()-started<20000) {
      if(document.querySelector('#callStatus').textContent!=='通话中' || stream.getAudioTracks()[0].readyState!=='live') {
        endedDuringObservation=true;break;
      }
      analyser.getFloatTimeDomainData(data);let energy=0;for(const v of data)energy+=v*v;
      values.push(Math.sqrt(energy/data.length));await new Promise(resolve=>setTimeout(resolve,100));
    }
  } finally {source.disconnect();await ctx.close();}
  return {samples:values.length,observedMs:performance.now()-started,endedDuringObservation,peakRms:Math.max(0,...values),
    physicalMicrophoneRequests:window.connectionCheckPhysicalMicrophones,
    syntheticMicrophoneRequests:window.connectionCheckMicrophones,audioSaved:false,intelligibleVoiceVerified:false,fullDuplexVerified:false};
}
process.on('SIGTERM',async()=>{
  if(terminating)return;terminating=true;process.exitCode=143;
  try{if(dialed && page && await page.locator('#hangup').isEnabled())await page.locator('#hangup').click({timeout:3000});}catch(_){}
  await browser?.close().catch(()=>{});
});
const sip=[],destinations=[];
const sipConfirmed=()=>sip.some(row=>row.direction==='received' && row.kind==='response' &&
  row.method==='BYE' && row.status===200 && sip.some(peer=>peer.direction==='sent' && peer.kind==='request' && peer.method==='BYE' && peer.cseq===row.cseq)) ||
  sip.some(row=>row.direction==='received' && row.kind==='request' && row.method==='BYE' &&
    sip.some(peer=>peer.direction==='sent' && peer.kind==='response' && peer.method==='BYE' && peer.status===200 && peer.cseq===row.cseq)) ||
  sip.some(row=>row.direction==='received' && row.kind==='response' && row.method==='INVITE' && row.status>=300 &&
    ![401,407].includes(row.status) && row.cseq===Math.max(...sip.filter(peer=>peer.direction==='sent' && peer.method==='INVITE').map(peer=>peer.cseq)) &&
    sip.some(peer=>peer.direction==='sent' && peer.kind==='request' && peer.method==='ACK' && peer.cseq===row.cseq));
try {
  if(callCheck) {
    await verifyPhoneProbe(adb,serial,'9e0312e1a8058125d640937df30a44f81d30e2271da33286a33fa3d075db6c42');
    if((await read()).current_call_state!=='IDLE')throw Error('Phone is busy');
    if(fs.existsSync(ledger) && fs.readFileSync(ledger,'utf8').includes(attempt))throw Error('Attempt already used');
    fs.writeFileSync(lock,attempt,{flag:'wx',mode:0o600});reserved=true;
    fs.appendFileSync(ledger,JSON.stringify({authorization:attempt,target:incoming?null:'10010',direction:incoming?'incoming':'outgoing',phase:'reserved',normalPublicUi:true,time:new Date().toISOString()})+'\n',{mode:0o600});
  }
  browser=await chromium.launch({headless:true,executablePath:'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    args:['--autoplay-policy=no-user-gesture-required']});
  const context=await browser.newContext({viewport:{width:390,height:844}});
  await context.addInitScript(({callCheck})=>{
    window.connectionCheckMicrophones=0;
    window.connectionCheckPhysicalMicrophones=0;
    navigator.mediaDevices.getUserMedia=async()=>{
      window.connectionCheckMicrophones++;
      if(!callCheck)throw new DOMException('No microphone in registration check','NotAllowedError');
      window.connectionCheckMediaPhase='creating-silent-stream';
      const ctx=new AudioContext({sinkId:{type:'none'}}),source=ctx.createConstantSource(),destination=ctx.createMediaStreamDestination();
      source.offset.value=0;source.connect(destination);source.start();
      await Promise.race([ctx.resume(),new Promise((_,reject)=>setTimeout(()=>reject(Error('Synthetic audio context did not resume')),3000))]);
      window.connectionCheckMediaPhase='silent-stream-ready';
      window.connectionCheckAudioContext=ctx;window.connectionCheckDestination=destination;return destination.stream;
    };
    addEventListener('DOMContentLoaded',()=>{document.querySelector('#remoteAudio').muted=true;});
  },{callCheck});
  page=await context.newPage();let allowBootstrap=false,bootstrapStatus=null,invitesSent=0,invitesReceived=0;
  const errors=[];page.on('pageerror',error=>errors.push(error.name));
  page.on('websocket',socket=>{
    for(const [event,direction] of [['framesent','sent'],['framereceived','received']])socket.on(event,frame=>{
      if(typeof frame.payload!=='string')return;
      if(direction==='sent' && frame.payload.startsWith('REGISTER '))
        contactUser=frame.payload.match(/^Contact:\s*<sip:([a-z0-9]{1,32})@/im)?.[1];
      const meta=parseCallSipMetadata(frame.payload);if(meta)sip.push({...meta,direction});
      if(frame.payload.startsWith('INVITE ')) {
        if(direction==='sent'){invitesSent++;destinations.push(frame.payload.match(/^INVITE sip:([^@; >]+)/)?.[1]);}
        else if(!/^To:[^\r\n]*;tag=/im.test(frame.payload)) {
          const id=frame.payload.match(/^Call-ID:\s*([^\r\n]+)/im)?.[1]?.trim();
          if(id && incomingDialogs.has(id))return;
          if(id)incomingDialogs.add(id);
          invitesReceived++;
          const from=frame.payload.match(/^From:\s*[^\r\n]*?<sip:([^@;>]+)@/im)?.[1];
          matchedCaller=Boolean(id) && /^(?:\+?86)?19057485769$/.test(from || '');
          if(matchedCaller)matchingIncomingCalls++;
          incomingCurrent={id,matched:matchedCaller};
        }
      }
    });
  });
  await page.route(url.origin+'/sms/api/voice-session',route=>allowBootstrap ?
    route.continue({headers:{...route.request().headers(),authorization}}):route.abort());
  page.on('response',response=>{if(response.url()===url.origin+'/sms/api/voice-session')bootstrapStatus=response.status();});
  const response=await page.goto(url.href,{waitUntil:'networkidle',timeout:20000});
  if(page.url()!==url.href || !response || createHash('sha256').update(await response.body()).digest('hex')!==deployment.pageSha256)
    throw Error('Public page identity differs; no credential supplied');
  allowBootstrap=true;
  await page.locator('#connect').click();
  await page.waitForFunction(()=>document.querySelector('#connectionStatus')?.textContent==='已连接',undefined,{timeout:18000});
  result={publicUrl:url.href,owner,bootstrapStatus,registered:true,
    passwordFields:await page.locator('input[type=password]').count(),
    microphoneRequests:await page.evaluate(()=>window.connectionCheckMicrophones),
    storageKeys:await page.evaluate(()=>Object.keys(localStorage).length),invitesSent,invitesReceived,pageErrors:errors};
  if(bootstrapStatus!==200 || result.passwordFields || result.microphoneRequests || result.storageKeys || invitesSent || invitesReceived || errors.length)
    throw Error('Registration check touched unexpected state');
  await page.screenshot({path:'/tmp/esim-voice-live.png'});
  if(callCheck) {
    if(incoming) {
      const waitUntilMs=Date.now()+3600000;
      if(!contactUser)throw Error('Registered contact identity unavailable');
      console.log(JSON.stringify({phase:'public-incoming-ready',attempt,contactUser,waitUntilMs,serverWindowUsed:false,physicalMicrophoneRequests:0}));
      const expected=await waitForMatchingIncoming(page,waitUntilMs,()=>incomingCurrent,
        ()=>{ignoredIncomingCalls++;console.log(JSON.stringify({phase:'public-incoming-ignored',attempt,callerMatched:false,
          ignoredIncomingCalls,answered:false,declined:false,standbyContinues:true}));},
        ()=>console.log(JSON.stringify({phase:'public-incoming-waiting',attempt,registeredUi:true,waitUntilMs,ignoredIncomingCalls})));
      if(matchingIncomingCalls!==1 || !expected.matched || destinations.length)throw Error('Unexpected incoming call count; not answered');
      await verifyIncomingRinging(remoteIncoming,read);
      dialed=true;await page.locator('#answer').click();
    } else {
      await page.locator('#number').fill('10010');dialed=true;
      await page.locator('#call').click();
    }
    callTimer=setTimeout(()=>{page?.locator('#hangup').click({timeout:3000}).catch(()=>{});},60000);
    await page.waitForFunction(()=>document.querySelector('#callStatus')?.textContent==='通话中' ||
      document.querySelector('#callStatus')?.textContent==='通话已结束' ||
      !document.querySelector('#call').disabled && document.querySelector('#callStatus')?.textContent!=='来电等待接听',undefined,{timeout:65000});
    if(await page.locator('#callStatus').textContent()!=='通话中')throw Error('Public call ended before answer');
    let nativeReady=null,remoteMediaReady=null;
    if(remoteIncoming)remoteMediaReady=await settleRemoteMedia(page);
    else {
      await waitForCellularActive({read,ended:()=>page.locator('#hangup').isDisabled()});
      cellularActiveVerified=true;
      nativeReady=await waitForNativeIsolation(adb,serial);
    }
    if(incoming)await page.evaluate(async()=>{
      const ctx=window.connectionCheckAudioContext,destination=window.connectionCheckDestination;
      if(!ctx || !destination)throw Error('Synthetic stream unavailable');
      const oscillator=ctx.createOscillator(),gain=ctx.createGain();gain.gain.value=.2;
      oscillator.connect(gain).connect(destination);const start=ctx.currentTime+.1;
      oscillator.frequency.setValueAtTime(440,start);oscillator.frequency.setValueAtTime(880,start+1.5);
      oscillator.start(start);oscillator.stop(start+3);
      try{await new Promise(resolve=>setTimeout(resolve,3250));}finally{oscillator.disconnect();gain.disconnect();}
    });
    const media=await page.evaluate(measureRemoteMedia);
    console.log(JSON.stringify({phase:'public-call-media-observed',attempt,media}));
    // The cellular caller can hang up first. Verify that termination instead
    // of clicking a disabled button and discarding the partial measurements.
    if(await page.locator('#hangup').isEnabled())await page.locator('#hangup').click({timeout:3000});
    let termination;
    if(remoteIncoming) {
      termination=await waitForSipTermination(page,sipConfirmed);
      // Inspection is optional for the call, required to release the host lock.
      try{idleConfirmed=(await read()).current_call_state==='IDLE';}catch(_){}
      termination.cellularIdleVerified=idleConfirmed;
    } else {termination=await waitForCellularIdle({read,sipConfirmed});idleConfirmed=true;}
    if((incoming ? matchingIncomingCalls!==1 || !matchedCaller || destinations.length :
       invitesReceived || !destinations.length || destinations.some(value=>value!=='10010')) || errors.length || media.syntheticMicrophoneRequests!==1)
      throw Error('Unexpected call destination, count or page error');
    Object.assign(result,{attempt,callsPlaced:outgoing?1:0,callsAccepted:incoming?1:0,direction:incoming?'incoming':'outgoing',
      callerMatched:incoming?matchedCaller:undefined,callFlowVerified:cellularActiveVerified,
      sipCallFlowVerified:true,cellularActiveVerified,nativeReady,remoteMediaReady,
      ignoredIncomingCalls:incoming?ignoredIncomingCalls:undefined,
      media:{...media,energyObserved:media.peakRms>0.001},termination,sipMetadata:sip,
      invitesSent,invitesReceived,diagnosticWindowUsed:false});
  }
  await page.locator('#disconnect').click();
  await page.waitForFunction(()=>document.querySelector('#connectionStatus')?.textContent==='已断开');
  result.disconnected=true;result.callsPlaced=outgoing?1:0;
  if(incoming)result.phase='public-incoming-result';
  console.log(JSON.stringify(result));
} catch(error) {
  const ui=page ? await page.evaluate(()=>({connection:document.querySelector('#connectionStatus')?.textContent,
    call:document.querySelector('#callStatus')?.textContent,microphones:window.connectionCheckMicrophones,
    mediaPhase:window.connectionCheckMediaPhase})).catch(()=>null):null;
  console.error(JSON.stringify({phase:'public-ui-failure',attempt,ui,sipMetadata:sip,destinations}));
  throw error;
} finally {
  clearTimeout(callTimer);
  if(callCheck && dialed && !idleConfirmed && page) {
    try {
      if(await page.locator('#hangup').isEnabled())await page.locator('#hangup').click({timeout:3000});
      await waitForCellularIdle({read,sipConfirmed});
      idleConfirmed=true;
    } catch(_) { }
  }
  await browser?.close();
  if(reserved) {
    if(!dialed || outgoing && destinations.length===0)try{idleConfirmed=(await read()).current_call_state==='IDLE';}catch(_){}
    fs.appendFileSync(ledger,JSON.stringify({authorization:attempt,phase:'finished',normalPublicUi:true,
      dialActions:outgoing&&dialed?1:0,answerActions:incoming&&dialed?1:0,cellularActiveVerified,cellularIdleVerified:idleConfirmed,
      result:result?.attempt===attempt && result.disconnected ? result : null,time:new Date().toISOString()})+'\n',{mode:0o600});
    if(idleConfirmed && fs.readFileSync(lock,'utf8')===attempt)fs.unlinkSync(lock);
  }
}
