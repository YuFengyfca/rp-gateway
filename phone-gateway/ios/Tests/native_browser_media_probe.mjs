// Owned internal echo only. Private identity and explicit CALL arrive on stdin.
// The server runner observes registration and the media-check-only channel.
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
const {chromium}=createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const input=readline.createInterface({input:process.stdin,terminal:false});
const lines=input[Symbol.asyncIterator]();
const first=await lines.next();
if(first.done||!/^[A-Za-z0-9_-]{32,128}$/.test(first.value)){input.close();process.exit(22);}
const secret=first.value;
const sip=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../../voice/sip');
let browser,passed=false;
const emit=value=>process.stdout.write(JSON.stringify(value)+'\n');
const timer=setTimeout(()=>browser?.close().catch(()=>{}),55000);
try{
 browser=await chromium.launch({headless:true,executablePath:'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
  args:['--host-resolver-rules=MAP works.caufo.me 127.0.0.1','--autoplay-policy=no-user-gesture-required']});
 const page=await browser.newPage();
 // Only this owned headless context may reach its SSH loopback forward. Keep
 // normal TLS verification; do not disable browser security globally.
 await page.context().grantPermissions(['local-network-access'],{origin:'https://works.caufo.me:18443'});
 page.on('console',message=>{if(message.type()==='error')process.stderr.write(message.text().replaceAll(secret,'[withheld]').slice(0,800)+'\n');});
 await page.route('https://works.caufo.me:18443/call/**',async route=>{
  const url=new URL(route.request().url());
  if(url.pathname==='/call/native-media-check')return route.fulfill({contentType:'text/html',body:'<!doctype html><audio id="remote" autoplay muted></audio>'});
  if(url.pathname.startsWith('/call/sip/')){
   const file=path.resolve(sip,decodeURIComponent(url.pathname.slice('/call/sip/'.length)));
   if(file.startsWith(sip+path.sep)&&fs.existsSync(file))return route.fulfill({contentType:'text/javascript',body:fs.readFileSync(file)});
  }
  return route.abort();
 });
 await page.goto('https://works.caufo.me:18443/call/native-media-check');
 await page.evaluate(async password=>{
  const {SimpleUser}=await import('./sip/platform/web/index.js');
  const {UserAgent}=await import('./sip/index.js');
  const {defaultSessionDescriptionHandlerFactory}=await import('./sip/platform/web/session-description-handler/session-description-handler-factory-default.js');
  window.microphoneRequests=0;
  navigator.mediaDevices.getUserMedia=async()=>{window.microphoneRequests++;throw Error('Hardware media forbidden');};
  const context=new AudioContext({sinkId:{type:'none'}});await context.resume();
  const oscillator=context.createOscillator(),gain=context.createGain(),output=context.createMediaStreamDestination();
  oscillator.frequency.value=440;gain.gain.value=.18;oscillator.connect(gain).connect(output);oscillator.start();
  const user=new SimpleUser('wss://works.caufo.me:18443/call/ws',{
   media:{constraints:{audio:true,video:false},remote:{audio:document.querySelector('#remote')}},
   userAgentOptions:{uri:UserAgent.makeURI('sip:remote-native@works.caufo.me'),authorizationUsername:'remote-native',authorizationPassword:password,
    logBuiltinEnabled:false,sessionDescriptionHandlerFactory:defaultSessionDescriptionHandlerFactory(async()=>output.stream),
    sessionDescriptionHandlerFactoryOptions:{iceGatheringTimeout:3000,peerConnectionConfiguration:{iceServers:[{urls:'stun:stun.cloudflare.com:3478'}]}}},
   delegate:{onRegistered:()=>window.registered=true,onCallAnswered:()=>window.answered=true,onCallHangup:()=>window.ended=true}
  });
  window.echo={user,context,oscillator};
  await user.connect();await user.register();
 },secret);
 await page.waitForFunction(()=>window.registered===true,undefined,{timeout:20000});emit({phase:'registered',identity:'remote-native'});
 const command=await lines.next();if(command.done||command.value!=='CALL')throw Error('Explicit echo command required');
 await page.evaluate(()=>window.echo.user.call('sip:media-check@works.caufo.me'));
 await page.waitForFunction(()=>window.answered===true,undefined,{timeout:15000});emit({phase:'established',target:'media-check'});
 const result=await page.evaluate(async()=>{
  const {user,context}=window.echo,pc=user.session.sessionDescriptionHandler.peerConnection;
  const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
  const deadline=performance.now()+12000;
  while(pc.connectionState!=='connected'&&performance.now()<deadline)await sleep(50);
  if(pc.connectionState!=='connected')throw Error('Browser ICE did not connect');
  const stream=document.querySelector('#remote').srcObject;
  if(!(stream instanceof MediaStream))throw Error('Browser remote media missing');
  const source=context.createMediaStreamSource(stream),analyser=context.createAnalyser();analyser.fftSize=2048;source.connect(analyser);
  const data=new Float32Array(analyser.fftSize);let minimumRatio=Infinity;
  function measure(){
   analyser.getFloatTimeDomainData(data);let sum=0,re440=0,im440=0,re660=0,im660=0;
   for(let i=0;i<data.length;i++){const v=data[i],t=2*Math.PI*i/context.sampleRate;sum+=v*v;re440+=v*Math.cos(440*t);im440+=v*Math.sin(440*t);re660+=v*Math.cos(660*t);im660+=v*Math.sin(660*t);}
   return {rms:Math.sqrt(sum/data.length),ratio:(re440*re440+im440*im440)/(1e-12+re660*re660+im660*im660)};
  }
  async function markers(){let frames=0;const until=performance.now()+3500;
   while(frames<8&&performance.now()<until){await sleep(50);const value=measure();if(value.rms>.015&&value.ratio>8){frames++;minimumRatio=Math.min(minimumRatio,value.ratio);}}
   if(frames!==8)throw Error('Known browser echo marker missing');return frames;
  }
  const markerFrames=await markers();user.mute();await sleep(700);let silentFrames=0;
  for(let i=0;i<8;i++){await sleep(50);if(measure().rms<.001) silentFrames++;}
  if(silentFrames!==8)throw Error('Browser echo mute failed');user.unmute();await sleep(300);const resumedFrames=await markers();
  const stats=[...(await pc.getStats()).values()];const transport=stats.find(s=>s.type==='transport');
  const rx=stats.find(s=>s.type==='inbound-rtp'&&s.kind==='audio'),tx=stats.find(s=>s.type==='outbound-rtp'&&s.kind==='audio');
  source.disconnect();return {iceConnected:['connected','completed'].includes(pc.iceConnectionState),dtlsSecure:transport?.dtlsState==='connected',markerFrames,silentFrames,resumedFrames,minimumMarkerRatio:minimumRatio,rxPackets:rx?.packetsReceived||0,txPackets:tx?.packetsSent||0,physicalMicrophoneRequests:window.microphoneRequests};
 });
 if(!result.iceConnected||!result.dtlsSecure||result.rxPackets<20||result.txPackets<20||result.physicalMicrophoneRequests)throw Error('Browser media verification incomplete');
 await page.evaluate(async()=>{await window.echo.user.hangup();await window.echo.user.unregister();await window.echo.user.disconnect();window.echo.oscillator.stop();await window.echo.context.close();});
 passed=true;emit({phase:'finished',passed:true,...result,cellularCalls:0,audioHardware:false});
}catch(error){process.stderr.write(('Owned browser echo failed: '+String(error?.message||error)).replaceAll(secret,'[withheld]').slice(0,1200)+'\n');process.exitCode=1;}
finally{clearTimeout(timer);input.close();await browser?.close();}
