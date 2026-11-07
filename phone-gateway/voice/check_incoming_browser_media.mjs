// Internal PBX -> actual public page -> PBX Echo only. No cellular call,
// notification or physical microphone. The host verifies AOR availability.
import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {createHash} from 'node:crypto';
const attempt=process.argv[2];assert(/^[0-9a-f]{8}-[0-9a-f-]{27}$/.test(attempt||''));
const declineOnly=process.argv[3]==='--decline-phone';
const liveCellular=process.argv[3]==='--cellular-downlink'||declineOnly;
const phoneBridge=process.argv[3]==='--phone-bridge'||liveCellular;assert(process.argv[3]===undefined||process.argv[3]==='--pbx-echo'||phoneBridge);
const useWebKit=process.argv[4]==='--webkit';assert(process.argv[4]===undefined||useWebKit);
const turnICE=process.env.ORIGINAL_SIM_TURN_ICE?JSON.parse(process.env.ORIGINAL_SIM_TURN_ICE):null;
if(turnICE)assert(Array.isArray(turnICE)&&turnICE.length===1&&turnICE[0].urls==='turn:8.138.218.226:19998?transport=tcp'&&typeof turnICE[0].username==='string'&&typeof turnICE[0].credential==='string');
const caller='check-'+attempt.slice(0,8);
const dir=path.resolve('work/phone-gateway/private-dashboard-state');
const access=Object.fromEntries(fs.readFileSync(path.join(dir,'access.txt'),'utf8').trim().split('\n').map(line=>{const i=line.indexOf(': ');return [line.slice(0,i),line.slice(i+2)];}));
const sha=JSON.parse(fs.readFileSync(path.join(dir,'voice-service-deployment.json'))).pageSha256;
const {chromium,webkit}=createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const record={attempt,caller,browserEngine:useWebKit?'Playwright WebKit (macOS build)':'Chromium',startedAt:new Date().toISOString(),cellularCallsPlaced:0,physicalMicrophones:0,audioSaved:false,signaling:[],mediaErrors:[]};
let browser,page,matched=false,answered=false,latest,callTimeout,cancelled=false;
process.on('SIGTERM',()=>{cancelled=true;});
const declinePermission=declineOnly?new Promise(resolve=>process.stdin.once('data',data=>resolve(data.toString().trim()==='decline'))):null;
try{
 browser=useWebKit?await webkit.launch({headless:true}):await chromium.launch({headless:true,executablePath:'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',args:['--autoplay-policy=no-user-gesture-required','--mute-audio']});
 const context=await browser.newContext({viewport:{width:390,height:844}});
 await context.exposeBinding('__mediaDiagnosticError',(_,value)=>{if(record.mediaErrors.length<20)record.mediaErrors.push(value);});
 await context.addInitScript(({useWebKit,turnICE})=>{
  window.mediaDiagnosticErrors=[];
  const remember=(stage,error)=>{const value={stage,name:error?.name||'Error',message:String(error?.message||'').split('\n')[0].replace(/[A-Za-z0-9+/]{32,}={0,2}/g,'[withheld]').slice(0,160)};window.mediaDiagnosticErrors.push(value);window.__mediaDiagnosticError(value).catch(()=>{});};
  window.mediaDiagnosticPeers=[];const ActualPC=RTCPeerConnection;window.RTCPeerConnection=new Proxy(ActualPC,{construct(target,args,newTarget){try{if(turnICE)args=[{...(args[0]||{}),iceServers:turnICE,iceTransportPolicy:'relay'}];const peer=Reflect.construct(target,args,newTarget);window.mediaDiagnosticPeers.push(peer);return peer;}catch(error){remember('RTCPeerConnection',error);throw error;}}});
  for(const method of ['addTrack','addTransceiver']){const actual=RTCPeerConnection.prototype[method];RTCPeerConnection.prototype[method]=function(...args){try{return actual.apply(this,args);}catch(error){remember(method,error);throw error;}};}
  for(const method of ['setRemoteDescription','setLocalDescription','createAnswer','createOffer']){const actual=RTCPeerConnection.prototype[method];RTCPeerConnection.prototype[method]=function(...args){return actual.apply(this,args).catch(error=>{remember(method,error);throw error;});};}
  if(useWebKit){const actualPlay=HTMLMediaElement.prototype.play;HTMLMediaElement.prototype.play=function(){this.volume=0;return actualPlay.call(this);};const actualConnect=AudioNode.prototype.connect;AudioNode.prototype.connect=function(target,...args){if(target instanceof AudioDestinationNode)return target;return actualConnect.call(this,target,...args);};}
  const Actual=AudioContext;window.AudioContext=class extends Actual{constructor(options={}){super({...options,sinkId:{type:'none'}});}};
  window.syntheticGetUserMedia=async()=>{try{const c=new AudioContext(),o=c.createOscillator(),g=c.createGain(),d=c.createMediaStreamDestination();o.frequency.value=440;g.gain.value=.12;o.connect(g);g.connect(d);o.start();await c.resume();return d.stream;}catch(error){remember('synthetic-getUserMedia',error);throw error;}};
  // WebKit can discard an unretained MediaDevices JS wrapper and its instance
  // expando. Patch the prototype and retain this wrapper; verify after load.
  const devices=navigator.mediaDevices;
  Object.defineProperty(Object.getPrototypeOf(devices),'getUserMedia',{value:window.syntheticGetUserMedia,configurable:true,writable:true});
  Object.defineProperty(navigator,'mediaDevices',{value:devices,configurable:true});
  window.syntheticMediaFixtureReady=true;
  addEventListener('DOMContentLoaded',()=>{document.querySelector('#remoteAudio').volume=0;});
 },{useWebKit,turnICE});
 const login=await context.request.post('https://works.caufo.me/sms/api/calls/login',{headers:{'X-Phone-Gateway':'1','Origin':'https://works.caufo.me'},data:{username:access.Username,password:access.Password}});assert.equal(login.status(),200);
 page=await context.newPage();
 page.on('pageerror',error=>{if(record.mediaErrors.length<20)record.mediaErrors.push({stage:'pageerror',name:error.name,message:error.message.split('\n')[0].replace(/[A-Za-z0-9+/]{32,}={0,2}/g,'[withheld]').slice(0,160)});});
 page.on('websocket',socket=>{
  for(const [event,direction] of [['framesent','sent'],['framereceived','received']])socket.on(event,frame=>{
   if(typeof frame.payload!=='string')return;const text=frame.payload;
   if(text.startsWith('REGISTER ')&&direction==='sent')record.contactUser=text.match(/^Contact:\s*<sip:([a-z0-9]{1,32})@/im)?.[1];
   if(direction==='received'&&text.startsWith('INVITE ')&&!/^To:[^\r\n]*;tag=/im.test(text)){
    const from=text.match(/^From:\s*[^\r\n]*?<sip:([^@;>]+)@/im)?.[1];latest={from,id:text.match(/^Call-ID:\s*([^\r\n]+)/im)?.[1]};
    if(from!==caller)record.unrelatedOffersIgnored=(record.unrelatedOffersIgnored||0)+1;
   }
   const cseq=text.match(/^CSeq:\s*(\d+)\s+(INVITE|ACK|BYE|CANCEL)\s*$/im);
   if(cseq&&record.signaling.length<80)record.signaling.push({direction,at:new Date().toISOString(),start:text.split('\r\n',1)[0].replace(/sip:[^ @]+@/g,'sip:callee@'),method:cseq[2],sequence:Number(cseq[1]),callId:text.match(/^Call-ID:\s*([^\r\n]+)/im)?.[1]});
  });
 });
 const response=await page.goto('https://works.caufo.me/call/');assert.equal(createHash('sha256').update(await response.body()).digest('hex'),sha);
 record.browserCapabilities=await page.evaluate(()=>({peerConnection:typeof RTCPeerConnection==='function',audioContext:typeof AudioContext==='function',mediaDevices:!!navigator.mediaDevices,fixtureInstalled:window.syntheticMediaFixtureReady===true,syntheticMediaBound:navigator.mediaDevices?.getUserMedia===window.syntheticGetUserMedia}));
 assert(Object.values(record.browserCapabilities).every(Boolean),'Browser or synthetic media fixture capability missing');
 await page.evaluate(async()=>{const {Logger}=await import('/call/sip/core/log/logger.js');const original=Logger.prototype.error;Logger.prototype.error=function(content){const text=String(content);if(/description|media|peer|track|audio|stream|support|rtc/i.test(text)){const value={stage:'sip-media-error',name:'Error',message:text.split('\n')[0].replace(/[A-Za-z0-9+/]{32,}={0,2}/g,'[withheld]').slice(0,200)};window.__mediaDiagnosticError(value).catch(()=>{});}return original.call(this,content);};});
 await page.locator('#connect').click();await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接',undefined,{timeout:18000});
 assert(record.contactUser);console.log(JSON.stringify({phase:'incoming-media-ready',attempt,contactUser:record.contactUser,caller}));
 const until=performance.now()+45000;
 while(performance.now()<until&&!cancelled){
  if(await page.locator('#connectionStatus').textContent()!=='已连接')throw Error('Diagnostic connection replaced or lost');
  if(latest?.from===caller&&await page.locator('#answer').isVisible()){matched=true;record.dialog=latest.id;break;}
  await page.waitForTimeout(100);
 }
 assert(matched,cancelled?'Owned diagnostic cancelled':'No matching internal offer');
 if(declineOnly){
  const allowed=await Promise.race([declinePermission,new Promise(resolve=>setTimeout(()=>resolve(false),15000))]);assert(allowed,'Port ownership was not checked before decline');
  await page.locator('#decline').click();await page.locator('#incoming').waitFor({state:'hidden'});record.declinedWithoutAnswer=true;
 }else{
 await page.locator('#answer').click();answered=true;callTimeout=setTimeout(()=>page.locator('#hangup').click({timeout:2000}).catch(()=>{}),24000);
 await page.waitForFunction(()=>document.querySelector('#callStatus').textContent==='通话中',undefined,{timeout:12000});
 await page.waitForFunction(()=>document.querySelector('#remoteAudio').srcObject?.getAudioTracks().some(t=>t.readyState==='live'),undefined,{timeout:10000});
 record.expectedRemoteToneHz=liveCellular?0:phoneBridge?880:440;
 record.media=await page.evaluate(async expectedHz=>{
  const stream=document.querySelector('#remoteAudio').srcObject;const c=new AudioContext(),source=c.createMediaStreamSource(stream),a=c.createAnalyser();a.fftSize=8192;source.connect(a);await c.resume();
  const begin=performance.now(),values=[];
  try{
   while(performance.now()-begin<(expectedHz===0?10000:expectedHz===880?14000:7000)){
    if(document.querySelector('#callStatus').textContent!=='通话中'){if(expectedHz===880||expectedHz===0)break;throw Error('Internal media call ended');}
    const samples=new Float32Array(a.fftSize),spectrum=new Float32Array(a.frequencyBinCount);a.getFloatTimeDomainData(samples);a.getFloatFrequencyData(spectrum);
    let peak=1;for(let i=2;i<spectrum.length;i++)if(spectrum[i]>spectrum[peak])peak=i;
    values.push({rms:Math.sqrt(samples.reduce((s,x)=>s+x*x,0)/samples.length),peakHz:peak*c.sampleRate/a.fftSize});
    await new Promise(r=>setTimeout(r,100));
   }
   return {elapsedMs:performance.now()-begin,samples:values.length,nonzero:values.filter(x=>x.rms>.01).length,knownToneFrames:values.filter(x=>x.rms>.01&&Math.abs(x.peakHz-expectedHz)<15).length,peakRms:Math.max(...values.map(x=>x.rms)),values};
  }finally{source.disconnect();await c.close();}
 },record.expectedRemoteToneHz);
 record.receivePlayback=await page.evaluate(async()=>{const a=document.querySelector('#remoteAudio'),before=a.currentTime;await new Promise(r=>setTimeout(r,250));const all=await Promise.all(window.mediaDiagnosticPeers.map(p=>p.getStats()));return {directions:window.mediaDiagnosticPeers.flatMap(p=>p.getTransceivers().map(t=>t.currentDirection)),tracks:a.srcObject?.getAudioTracks().length||0,paused:a.paused,timeAdvanced:a.currentTime>before,rtp:all.flatMap(s=>[...s.values()].filter(v=>v.type==='inbound-rtp'||v.type==='outbound-rtp').map(v=>({type:v.type,packetsReceived:v.packetsReceived,packetsSent:v.packetsSent}))),physicalIPhoneOutputVerified:false};});assert(record.receivePlayback.timeAdvanced&&record.receivePlayback.directions.every(d=>d==='sendrecv'),'Incoming direction/playback incomplete');
 if(turnICE){
  record.forcedRelay=true;
  record.selectedIcePairs=await page.evaluate(async()=>{
   const result=[];
   for(const peer of window.mediaDiagnosticPeers){const stats=await peer.getStats();for(const transport of stats.values()){
    if(transport.type!=='transport'||!transport.selectedCandidatePairId)continue;
    const pair=stats.get(transport.selectedCandidatePairId),local=pair&&stats.get(pair.localCandidateId);
    if(local)result.push({state:pair.state,localType:local.candidateType,protocol:local.protocol,relayProtocol:local.relayProtocol,address:local.address,port:local.port,url:local.url,policy:peer.getConfiguration().iceTransportPolicy,configuredUrls:peer.getConfiguration().iceServers.flatMap(v=>v.urls),bytesReceived:pair.bytesReceived,bytesSent:pair.bytesSent});
   }}return result;
  });
  assert(record.selectedIcePairs.length>0&&record.selectedIcePairs.every(v=>v.state==='succeeded'&&v.policy==='relay'&&v.configuredUrls.length===1&&v.configuredUrls[0]==='turn:8.138.218.226:19998?transport=tcp'&&
    v.url==='turn:8.138.218.226:19998?transport=tcp'&&v.relayProtocol==='tcp'&&['relay','prflx'].includes(v.localType)&&(!v.address||['8.138.218.226','172.19.54.213'].includes(v.address))&&v.port>=20002&&v.port<=20065&&v.bytesReceived>0&&v.bytesSent>0),'TURN-backed TCP candidate and bidirectional data were not proven');
 }
 if(liveCellular)assert(record.media.nonzero>=15,'No sustained cellular downlink energy');
 else assert(record.media.knownToneFrames>=15,'Known remote tone did not reach incoming WebRTC');
 if(await page.locator('#hangup').isVisible()&&await page.locator('#hangup').isEnabled()){
  await page.locator('#hangup').click();
 }else{
  assert(phoneBridge&&await page.locator('#callStatus').textContent()==='通话已结束'&&
    record.signaling.some(x=>x.direction==='received'&&x.method==='BYE'&&x.callId===record.dialog),
    'Missing owned remote termination');
  record.remoteEndedBeforeLocalHangup=true;
 }
 clearTimeout(callTimeout);
 }
 await page.locator('details.account summary').click();await page.locator('#disconnect').click();record.success=true;
}catch(error){record.success=false;record.failure=error.message;process.exitCode=1;}
finally{
 clearTimeout(callTimeout);
 if(page&&!page.isClosed())try{const errors=await page.evaluate(()=>window.mediaDiagnosticErrors||[]);if(errors.length>record.mediaErrors.length)record.mediaErrors=errors;}catch(_){}
 if(answered&&page)try{if(await page.locator('#hangup').isEnabled())await page.locator('#hangup').click({timeout:2000});}catch(_){}
 if(page)try{await page.context().request.post('https://works.caufo.me/sms/api/calls/logout',{headers:{'X-Phone-Gateway':'1','Origin':'https://works.caufo.me'},data:{}});}catch(_){}
 await browser?.close();record.finishedAt=new Date().toISOString();
 fs.appendFileSync(path.join(dir,'voice-call-attempts.jsonl'),JSON.stringify({...record,phase:'internal-incoming-browser-media'})+'\n',{mode:0o600});
 fs.writeFileSync(path.join(dir,phoneBridge?'xiaomi-incoming-browser-media.json':'web-incoming-media-current.json'),JSON.stringify(record,null,2)+'\n',{mode:0o600});console.log(JSON.stringify(record));
}
