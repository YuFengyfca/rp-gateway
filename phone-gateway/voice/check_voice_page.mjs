// Offline UI regression: SIP transport/lifecycle is simulated; WebRTC audio,
// SIP.js mute/unmute and DTMF sender are real. No phone, real microphone or external network.
import {createHash} from 'node:crypto';import fs from 'node:fs';import path from 'node:path';import assert from 'node:assert/strict';import {createRequire} from 'node:module';import {fileURLToPath} from 'node:url';
const {chromium,webkit}=createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const fixtureModule=`
import {SimpleUser as ActualSimpleUser} from '/sip/platform/web/simple-user/simple-user.js';
import {SessionDescriptionHandler} from '/sip/platform/web/session-description-handler/session-description-handler.js';
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
export class SimpleUser extends ActualSimpleUser {
 constructor(server,options){super(server,options);window.fixtureUser=this;this.answerCount=0;}
 async connect(){this.fixtureConnected=true;this.delegate.onServerConnect?.();}
 isConnected(){return this.fixtureConnected===true;}
 async register(){window.fixtureRegistrationCount=(window.fixtureRegistrationCount||0)+1;if(!window.fixtureHoldRegistration)this.delegate.onRegistered?.();}
 async disconnect(){this.fixtureConnected=false;if(window.fixturePauseDisconnect)await new Promise(resolve=>(window.fixtureDisconnectWaiters ||= []).push(resolve));if(this.session)await this.hangup();this.delegate.onUnregistered?.();}
 incoming(number,headers={}){this.session={id:'incoming',state:'Initial',remoteIdentity:{uri:{user:number}},request:{getHeaders:name=>headers[name]||[]}};this.delegate.onCallCreated?.();this.delegate.onCallReceived?.();}
 async answer(){this.answerCount++;if(window.fixtureAnswerFailure){window.fixtureAnswerFailure=false;throw Error('fixture failure');}await this.call();}
 async decline(){await this.hangup();}
 async call(target,options){
  if(target)window.fixtureLastDial={target,options};
  if(window.outputFixture.coldDevices){window.outputFixture.devices=window.outputFixture.coldDevices;window.outputFixture.coldDevices=null;}
  const ctx=new AudioContext({sinkId:{type:'none'}});await ctx.resume();
  const oscillator=ctx.createOscillator(),gain=ctx.createGain(),destination=ctx.createMediaStreamDestination();
  gain.gain.value=.2;oscillator.connect(gain).connect(destination);const directAnalyser=ctx.createAnalyser();gain.connect(directAnalyser);oscillator.start();
  const handler=new SessionDescriptionHandler(this.logger,async()=>destination.stream,{peerConnectionConfiguration:{iceServers:[]}});
  handler._localMediaStream=destination.stream;
  const pc=handler.peerConnection,peer=new RTCPeerConnection({iceServers:[]});
  pc.addTrack(destination.stream.getAudioTracks()[0],destination.stream);
  const silent=ctx.createMediaStreamDestination(),zero=ctx.createOscillator();zero.frequency.value=660;zero.connect(silent);zero.start();peer.addTrack(silent.stream.getAudioTracks()[0],silent.stream);
  const receiveCtx=new AudioContext({sinkId:{type:'none'}});await receiveCtx.resume();
  let analyser;
  peer.ontrack=event=>{const source=receiveCtx.createMediaStreamSource(event.streams[0]);analyser=receiveCtx.createAnalyser();source.connect(analyser);analyser.connect(receiveCtx.destination);receiveCtx.resume().catch(()=>{});};
  pc.onicecandidate=event=>{if(event.candidate)peer.addIceCandidate(event.candidate).catch(()=>{});};
  peer.onicecandidate=event=>{if(event.candidate)pc.addIceCandidate(event.candidate).catch(()=>{});};
  this.session={id:'fixture',state:'Establishing',sessionDescriptionHandler:handler};
  this.sessionManager.managedSessions=[{session:this.session,muted:false,held:false}];
  this.delegate.onCallCreated?.();
  await pc.setLocalDescription(await pc.createOffer());await peer.setRemoteDescription(pc.localDescription);
  await peer.setLocalDescription(await peer.createAnswer());await pc.setRemoteDescription(peer.localDescription);
  for(let i=0;i<100&&pc.connectionState!=='connected';i++)await sleep(50);
  if(pc.connectionState!=='connected')throw Error('Fixture WebRTC did not connect');
  const tones=[];pc.getSenders()[0].dtmf.ontonechange=event=>{if(event.tone)tones.push(event.tone);};
  window.controlFixture={pc,peer,ctx,receiveCtx,tones,directRms:()=>{const data=new Float32Array(directAnalyser.fftSize);directAnalyser.getFloatTimeDomainData(data);return Math.sqrt(data.reduce((sum,x)=>sum+x*x,0)/data.length);},track:destination.stream.getAudioTracks()[0],
   rms:()=>{const data=new Float32Array(analyser.fftSize);analyser.getFloatTimeDomainData(data);return Math.sqrt(data.reduce((sum,x)=>sum+x*x,0)/data.length);}};
  // Chromium's remote Web Audio source needs an attached decoder element.
  // This muted fixture-only element is NOT in the production iPhone page.
  if(${!process.env.VOICE_CHECK_WEBKIT}){const decoder=new Audio();decoder.muted=true;decoder.srcObject=handler.remoteMediaStream;await decoder.play();window.controlFixture.decoder=decoder;}
  window.outputFixture.remoteStreams.add(handler.remoteMediaStream);
  window.outputFixture.effectiveSink='opaque-speaker'; // Simulated capture/remote attachment route reset.
  this.sessionManager.setupRemoteMedia(this.session);
  await sleep(300);
  await Promise.all((window.fixtureAudioContexts||[]).map(context=>context.resume().catch(()=>{})));
  const output=document.querySelector('#remoteAudio'),monitorCtx=new AudioContext({sinkId:{type:'none'}});await monitorCtx.resume();const earlySource=monitorCtx.createMediaStreamSource(output.srcObject),earlyAnalyser=monitorCtx.createAnalyser();earlySource.connect(earlyAnalyser);await sleep(100);
  const earlySamples=new Float32Array(earlyAnalyser.fftSize);earlyAnalyser.getFloatTimeDomainData(earlySamples);earlySource.disconnect();
  const earlyRms=Math.sqrt(earlySamples.reduce((sum,x)=>sum+x*x,0)/earlySamples.length);
  const selected=window.outputFixture.selectionEvents.findLast(event=>event.id==='opaque-receiver'&&event.gesture);
  window.outputFixture.earlySnapshots.push({effectiveSink:window.outputFixture.effectiveSink,earlyRms,syntheticEnergyMeasured:false,stableGestureStream:selected?.stream===output.srcObject,receiverGestureSelection:selected?.gesture===true,rawPlays:window.outputFixture.rawPlays,sink:document.querySelector('#remoteAudio').sinkId,streamIsRaw:document.querySelector('#remoteAudio').srcObject===handler.remoteMediaStream,proxyOutput:output.srcObject instanceof MediaStream&&output.srcObject!==handler.remoteMediaStream&&output.srcObject.getAudioTracks().length>0,gesturePreparedOutput:window.fixtureOutputStreams?.includes(output.srcObject)&&window.fixtureAudioContexts.some(c=>c.outputCompatibility&&c.createdInGesture&&c.state==='running'),durationHidden:document.querySelector('#callDuration').hidden});await monitorCtx.close();
  this.session.state='Established';this.delegate.onCallAnswered?.();
 }
 async hangup(){
  const f=window.controlFixture;if(f){f.decoder?.pause();if(f.decoder)f.decoder.srcObject=null;f.pc.close();f.peer.close();await f.ctx.close();await f.receiveCtx.close();window.controlFixture=undefined;}
  document.querySelector('#remoteAudio').srcObject=null;this.session=undefined;this.sessionManager.managedSessions=[];this.delegate.onCallHangup?.();
 }
}
`;
async function phoneFits(page, mode, sizes){
 for(const [width,height] of sizes){
  await page.setViewportSize({width,height});await page.waitForTimeout(480);
  const layout=await page.evaluate(()=>{
   const tabs=document.querySelector('.bottom-tabs').getBoundingClientRect();
   const selectors=['#pageTitle','[data-call-device]','[data-call-sim]','#number','#callDuration','#call','#hangup','#answer','#decline','#mute','#speaker','#keypadToggle','[data-dial]','[data-tone]'];
   const boxes=selectors.flatMap(selector=>[...document.querySelectorAll(selector)]).filter(el=>el.checkVisibility()&&getComputedStyle(el).visibility==='visible').map(el=>{const r=el.getBoundingClientRect();return {id:el.id||el.dataset.dial||el.dataset.tone,x:r.x,y:r.y,width:r.width,height:r.height,bottom:r.bottom,right:r.right};});
   return {height:innerHeight,width:innerWidth,scrollHeight:document.scrollingElement.scrollHeight,scrollWidth:document.scrollingElement.scrollWidth,scrollY,tabTop:tabs.height?tabs.top:innerHeight,boxes};
  });
  assert(layout.scrollHeight<=height+1&&layout.scrollWidth<=width+1,`${mode} document scrolls at ${width}x${height}: ${JSON.stringify(layout)}`);
  for(const b of layout.boxes)assert(b.x>=-1&&b.y>=-1&&b.right<=width+1&&b.bottom<=layout.tabTop-2,`${mode} control clipped at ${width}x${height}: ${JSON.stringify(b)}; tabs=${layout.tabTop}`);
  for(const b of layout.boxes.filter(b=>!['pageTitle','number','callDuration'].includes(b.id)))assert(b.height>=37&&b.width>=37,`${mode} control too small at ${width}x${height}: ${JSON.stringify(b)}`);
  await page.mouse.wheel(0,600);assert.equal(await page.evaluate(()=>scrollY),0,`${mode} wheel scrolled phone`);
  if(mode==='idle'){
   await page.locator('.account').evaluate(el=>el.open=true);await page.waitForTimeout(280);
   const menu=await page.locator('.account-menu').boundingBox();assert(menu.y>=0&&menu.y+menu.height<=height,`Account menu clipped at ${width}x${height}`);
   await page.locator('.account').evaluate(el=>el.open=false);
  }

 }
 await page.setViewportSize({width:390,height:844});await page.waitForTimeout(480);
}
async function chooseDevice(page,device){
 const button=page.locator(`[data-call-device="${device}"]`);
 const inMenu=await button.evaluate(e=>!!e.closest('details.account'));
 const account=page.locator('details.account');if(inMenu&&!await account.evaluate(e=>e.open))await account.locator('summary').click();
 await button.click();
 if(inMenu)assert.equal(await account.evaluate(e=>e.open),false,'Choosing a device should close the account menu');
}
async function checkWebKitTabs(){
 const html=fs.readFileSync(process.env.VOICE_CHECK_HTML||path.join(path.dirname(fileURLToPath(import.meta.url)),'index.html'),'utf8');
 const engine=await webkit.launch({headless:true});
 try{
  const page=await engine.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true}),errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  // Only signaling/authentication are substituted. The production DOM, CSS,
  // pointer listeners and WebKit's touchscreen input all run unchanged.
  await page.route('**/*',async route=>{
   const url=new URL(route.request().url());
   if(url.pathname==='/call/')return route.fulfill({contentType:'text/html',body:html});
   if(url.pathname.includes('/sip/'))return route.fulfill({contentType:'text/javascript',body:'export class SimpleUser{};export const UserAgent={};'});
   return route.fulfill({status:401,contentType:'application/json',body:'{}'});
  });
  await page.goto('https://tab-check.invalid/call/');
  await page.waitForFunction(()=>typeof document.querySelector('.bottom-tabs').onpointerdown==='function');
  await page.evaluate(()=>{document.querySelector('#login').hidden=true;document.querySelector('#dial').hidden=false;});
  await page.waitForTimeout(750);
  const box=await page.locator('.bottom-tabs').boundingBox(),travel=(box.width-10)/2,x=box.x+5+travel/2,y=box.y+box.height/2;
  const lens=()=>page.locator('.bottom-tabs').evaluate(el=>({x:new DOMMatrixReadOnly(getComputedStyle(el,'::before').transform).e,panel:document.body.dataset.panel}));
  await page.touchscreen.tap(x+travel,y);await page.waitForTimeout(750);
  assert.equal((await lens()).panel,'sms');assert(Math.abs((await lens()).x-travel)<2,'WebKit touch tap leaves lens at SMS');
  await page.touchscreen.tap(x,y);await page.waitForTimeout(750);assert.equal((await lens()).panel,'phone');assert((await lens()).x<1);
  await page.mouse.move(x+travel*.76,y);await page.mouse.down();await page.waitForTimeout(750);
  assert.equal((await lens()).panel,'phone');assert(Math.abs((await lens()).x-travel*.76)<2,'WebKit held press follows absolute position');
  await page.mouse.move(x+travel*.32,y,{steps:4});assert(Math.abs((await lens()).x-travel*.32)<2);await page.mouse.up();await page.waitForTimeout(750);assert((await lens()).x<1);
  await page.emulateMedia({reducedMotion:'reduce'});await page.touchscreen.tap(x+travel,y);assert(Math.abs((await lens()).x-travel)<2);assert.equal((await lens()).panel,'sms');
  assert.deepEqual(errors,[]);
  return {playwrightWebKit:true,touchscreenTapBothDirections:true,heldPressAbsolutePosition:true,directDrag:true,restingSelection:true,reducedMotion:true,iphonePhysicalTouchVerified:false};
 }finally{await engine.close();}
}
if(process.env.VOICE_CHECK_TAB_WEBKIT_ONLY){console.log(JSON.stringify({pageSha256:createHash('sha256').update(fs.readFileSync(process.env.VOICE_CHECK_HTML||path.join(path.dirname(fileURLToPath(import.meta.url)),'index.html'))).digest('hex'),...await checkWebKitTabs()}));process.exit(0);}
const root=path.dirname(fileURLToPath(import.meta.url)),htmlPath=process.env.VOICE_CHECK_HTML||path.join(root,'index.html'),browser=process.env.VOICE_CHECK_WEBKIT?await webkit.launch({headless:true}):await chromium.launch({headless:true,executablePath:'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',args:['--autoplay-policy=no-user-gesture-required','--mute-audio']});
try{
 const page=await browser.newPage({viewport:{width:390,height:844}}),errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{const ActualAudioContext=AudioContext;window.AudioContext=class extends ActualAudioContext{constructor(options={}){const {sinkId,...renderOptions}=options;super(renderOptions);this.outputCompatibility=options.latencyHint==='interactive';this.createdInGesture=!!window.outputFixture?.inGesture;(window.fixtureAudioContexts||=[]).push(this);}resume(){if(this.outputCompatibility&&window.outputFixture?.holdContext)return new Promise(resolve=>window.outputFixture.releaseContext=()=>super.resume().then(resolve,resolve));return super.resume();}close(){const closing=super.close();if(this.outputCompatibility&&window.outputFixture?.holdClose){closing.catch(()=>{});return new Promise(()=>{});}return closing;}createMediaStreamDestination(){const destination=super.createMediaStreamDestination();if(this.outputCompatibility)(window.fixtureOutputStreams||=[]).push(destination.stream);return destination;}createMediaStreamSource(stream){(window.fixtureAudioUses||=[]).push(this);return super.createMediaStreamSource(stream);}};});
 await page.addInitScript(()=>{
   const f=window.notificationFixture={permissionRequests:0,listeners:{},subscription:null,posted:[],active:false};
   const registration={pushManager:{getSubscription:async()=>f.subscription,subscribe:async()=>{
     f.subscription={endpoint:'https://web.push.apple.com/offline-fixture',toJSON(){return {endpoint:this.endpoint,keys:{auth:'offline',p256dh:'offline'}};},async unsubscribe(){f.subscription=null;return true;}};return f.subscription;
   }}};
   Object.defineProperty(window,'Notification',{value:{permission:'default',requestPermission:async()=>{f.permissionRequests++;Notification.permission='granted';return 'granted';}}});
   Object.defineProperty(window,'PushManager',{value:function(){}});
   Object.defineProperty(navigator,'serviceWorker',{value:{register:async()=>registration,addEventListener:(type,fn)=>f.listeners[type]=fn,controller:{postMessage:value=>f.posted.push(value)}}});
 });
 await page.addInitScript(()=>{
   const f=window.outputFixture={devices:[{kind:'audiooutput',deviceId:'opaque-receiver',label:'接收器'},{kind:'audiooutput',deviceId:'opaque-speaker',label:'扬声器'},{kind:'audiooutput',deviceId:'opaque-headset',label:'AirPods'}],requests:[],remoteSinkBug:true,fail:false,transientFailures:0,transientAttempts:0,hold:false,gestureOnly:false,grantAfterGesture:true,granted:false,inGesture:false,selectionEvents:[],remoteStreams:new WeakSet(),rawPlays:0,earlySnapshots:[]};
   // Scope activation to the actual synchronous handler. A capture-listener
   // microtask can run before the target handler and is not a valid gesture fixture.
   const realPlay=HTMLMediaElement.prototype.play;
   HTMLMediaElement.prototype.play=function(){if(this.id!=='remoteAudio')this.volume=0;if(this.id==='remoteAudio'&&f.holdOutputPlay&&!f.remoteStreams.has(this.srcObject))return new Promise(resolve=>f.releasePlay=resolve);if(this.id==='remoteAudio'&&f.remoteStreams.has(this.srcObject))f.rawPlays++;return realPlay.call(this);};
   let prototype=HTMLElement.prototype,click;while(prototype&&!click){click=Object.getOwnPropertyDescriptor(prototype,'onclick');prototype=Object.getPrototypeOf(prototype);}
   Object.defineProperty(HTMLElement.prototype,'onclick',{configurable:true,get:click.get,set(handler){
     click.set.call(this,typeof handler==='function'&&['call','answer','speaker'].includes(this.id)?function(event){f.inGesture=true;try{return handler.call(this,event);}finally{f.inGesture=false;}}:handler);
   }});
   Object.defineProperty(navigator.mediaDevices,'enumerateDevices',{value:async()=>{f.enumerations=(f.enumerations||0)+1;const devices=f.devices;if(f.rejectEnumeration)throw Error('Unexpected re-enumeration');if(f.holdInitialEnumeration){f.holdInitialEnumeration=false;return new Promise(resolve=>f.releaseInitialEnumeration=()=>resolve(devices));}return devices;},configurable:true});
Object.defineProperty(HTMLMediaElement.prototype,'setSinkId',{value:async function(id){f.requests.push(id);f.selectionEvents.push({id,gesture:f.inGesture,hasStream:this.srcObject instanceof MediaStream,stream:this.srcObject});if(f.gestureOnly&&id&&!f.inGesture&&!(f.grantAfterGesture&&f.granted))throw new DOMException('User gesture required','NotAllowedError');if(id&&f.inGesture)f.granted=true;if(f.hold&&(!f.holdDefaultOnly||!id))await new Promise(resolve=>f.release=resolve);if(f.transientFailures>0&&id){f.transientFailures--;f.transientAttempts++;throw new DOMException('cold fixture','InvalidStateError');}if(f.fail)throw new DOMException('fixture','NotAllowedError');if(this.srcObject instanceof MediaStream&&((this.fixtureSinkId!==id)||f.effectiveSink==='opaque-speaker'&&id==='opaque-receiver')&&!(f.remoteSinkBug&&f.remoteStreams.has(this.srcObject)))f.effectiveSink=id||'opaque-speaker';this.fixtureSinkId=id;},configurable:true});
   Object.defineProperty(HTMLMediaElement.prototype,'sinkId',{get(){return this.fixtureSinkId||'';},configurable:true});
 });
 if(process.env.VOICE_CHECK_STALE_ENUM)await page.addInitScript(()=>window.outputFixture.holdInitialEnumeration=true);
 if(process.env.VOICE_CHECK_COLD_OUTPUT)await page.addInitScript(()=>{window.outputFixture.coldDevices=window.outputFixture.devices;window.outputFixture.devices=[{kind:'audiooutput',deviceId:'default',label:''}];});
 await page.addInitScript(()=>{const actual=window.setTimeout;window.fixtureIceTimers=[];window.setTimeout=(callback,delay,...args)=>{if(delay===1800000){const handle=actual(()=>{},2147483647);window.fixtureIceTimers.push({handle,run:()=>callback(...args)});return handle;}return actual(callback,delay,...args);};});
 let iceGeneration=0,holdIce=false,releaseIce,iceFetches=0;const iceBaseExpiry=Math.floor(Date.now()/1000)+86400;
 const fixtureIce=()=>{const expires=(iceBaseExpiry-(++iceGeneration))*1000;return {iceExpiresAtMs:expires,iceServers:[{urls:'stun:8.138.218.226:19999'},{urls:'turn:8.138.218.226:19998?transport=tcp',username:`${expires/1000}:original-card`,credential:'A'.repeat(27)+'='}]};};
 let requireLogin=false,pendingCall=null,holdSubscription=false,releaseSubscription,holdSession=false,releaseSession,holdHistory=false,releaseHistory;
 const readyRequests=[],smsSent=[],notificationWrites=[];let includeXiaomiSms=false;
 await page.route('https://voice-check.invalid/**',async route=>{
  const pathname=new URL(route.request().url()).pathname;
  if(pathname==='/sms/api/calls/logout')return route.fulfill({headers:{'Set-Cookie':'__Host-original-card=; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'},json:{loggedOut:true}});
  if(pathname==='/sms/api/calls/ice'){iceFetches++;const data=fixtureIce();if(holdIce){holdIce=false;await new Promise(resolve=>releaseIce=resolve);}try{return await route.fulfill({json:data});}catch(_){return;}}
  if(pathname==='/sms/api/messages'){
    if(holdHistory){holdHistory=false;await new Promise(resolve=>releaseHistory=resolve);}
    const inbox=[{sender:'10010',contentPreview:'您的本月账单已出。',createdAt:'2026-10-17T01:30:00+08:00',simNumber:1},{sender:'10690000',contentPreview:'验证码 123456，请勿向他人透露。',createdAt:'2026-10-16T18:20:00+08:00',simNumber:1},{sender:'10010',contentPreview:'较早的余额通知',createdAt:'2026-10-16T01:30:00+08:00',simNumber:1},{sender:'10010',contentPreview:'另一张卡的通知',createdAt:'2026-10-15T01:30:00+08:00',simNumber:2},{sender:'<script>unsafe</script>',contentPreview:'<img src=x onerror=alert(1)>',createdAt:'2026-10-14T01:30:00+08:00',simNumber:1}].map((row,index)=>({...row,id:(index+1).toString(16).padStart(64,'0'),threadKey:({0:'a',1:'b',2:'a',3:'c',4:'d'}[index]).repeat(64),direction:'incoming',contentAvailable:true}));
    const outgoing={id:'6'.padStart(64,'0'),threadKey:'a'.repeat(64),sender:'10010',simNumber:1,direction:'outgoing',contentAvailable:true,contentPreview:'此前发出的短信',state:'Sent',createdAt:'2026-10-16T02:30:00+08:00'};
    const cursor=new URL(route.request().url()).searchParams.get('cursor');
    if(cursor)return route.fulfill({json:{items:[{...inbox[0],id:'7'.padStart(64,'0'),contentPreview:'很早的完整正文，载入后不能丢掉草稿。',createdAt:'2026-10-12T01:00:00+08:00'},inbox[0]],nextCursor:null}});
    const sent=smsSent.map((row,index)=>({...outgoing,id:(index+8).toString(16).padStart(64,'0'),contentPreview:row.text,createdAt:'2026-10-17T02:30:00+08:00'}));
    return route.fulfill({json:{items:[...inbox,outgoing,...sent,...(includeXiaomiSms?[{...inbox[0],id:'f'.repeat(64),threadKey:'f'.repeat(64),device:'xiaomi',simNumber:2,contentPreview:'小米来源隔离检查'}]:[]),{id:'e'.repeat(64),threadKey:'e'.repeat(64),sender:'未知号码',contentPreview:'',contentAvailable:false,direction:'outgoing',createdAt:'2026-10-17T03:00:00Z'}],nextCursor:'older-fixture'}});
  }
  if(pathname==='/sms/api/new-id')return route.fulfill({json:{id:'00000000-0000-4000-8000-'+String(smsSent.length+3).padStart(12,'0')}});
  if(pathname==='/sms/api/send'){const value=route.request().postDataJSON();smsSent.push(value);return route.fulfill({json:{id:value.id,device:value.device,recipient_state:'Sent'}});}
  if(pathname==='/sms/api/calls/listen')return route.fulfill({json:{calls:pendingCall?[pendingCall]:[]}});
  if(pathname==='/sms/api/calls/ready'){readyRequests.push(route.request().postDataJSON());pendingCall=null;return route.fulfill({json:{accepted:true}});}
  if(pathname==='/sms/api/calls/key')return route.fulfill({json:{publicKey:'BA'+'A'.repeat(85)}});
  if(pathname.startsWith('/sms/api/calls/call/'))return route.fulfill({json:{active:await page.evaluate(()=>window.notificationFixture.active)}});
  if(pathname==='/sms/api/calls/subscribe' || pathname==='/sms/api/calls/unsubscribe'){
    notificationWrites.push(pathname);
    if(pathname.endsWith('/subscribe') && holdSubscription){holdSubscription=false;await new Promise(resolve=>releaseSubscription=resolve);}
    return route.fulfill({json:{enabled:pathname.endsWith('/subscribe')}});
  }
  if(pathname==='/sms/api/calls/session'){
    if(holdSession){holdSession=false;await new Promise(resolve=>releaseSession=resolve);}
    if(requireLogin && !route.request().headers().cookie?.includes('__Host-original-card=fixture-session'))return route.fulfill({status:401,json:{error:'请登录电话'}});
    return route.fulfill({json:{username:'remote',password:'a'.repeat(32),sip_domain:'voice-check.invalid',...fixtureIce()}});
  }
  if(pathname==='/sms/api/calls/login')return route.fulfill({headers:{'Set-Cookie':'__Host-original-card=fixture-session; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000'},json:{loggedIn:true}});
  if(pathname==='/sip/platform/web/index.js')return route.fulfill({contentType:'text/javascript',body:fixtureModule});
  const file=pathname==='/'?htmlPath:path.resolve(root,'.'+pathname);
  assert((pathname==='/'&&file===htmlPath)||file.startsWith(root+'/'));return route.fulfill({contentType:file.endsWith('.js')?'text/javascript':'text/html',body:fs.readFileSync(file)});
 });
 await page.goto('https://voice-check.invalid/');await page.locator('#connect').click();
 await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接');
 if(process.env.VOICE_CHECK_OUTPUT_ONLY){
  await page.evaluate(()=>Object.defineProperty(navigator,'userAgent',{configurable:true,value:'Mozilla/5.0 (iPhone) AppleWebKit/605.1.15'}));
  await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
  await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established');
  const output=await page.evaluate(()=>({...window.outputFixture.earlySnapshots.at(-1),status:document.querySelector('#audioRouteStatus').textContent,requests:window.outputFixture.requests,contexts:window.fixtureAudioContexts.map(c=>({output:c.outputCompatibility,state:c.state,time:c.currentTime})),userAgent:navigator.userAgent,sinkApi:typeof document.querySelector('#remoteAudio').setSinkId,enumeration:navigator.mediaDevices.enumerateDevices.toString(),errors:window.fixtureInitErrors}));
  if(process.env.VOICE_CHECK_STALE_ENUM){
   await page.evaluate(()=>{window.outputFixture.releaseInitialEnumeration();});await page.waitForTimeout(50);
   const enumerations=await page.evaluate(()=>{window.outputFixture.rejectEnumeration=true;return window.outputFixture.enumerations;});
   await page.locator('#speaker').click();await page.waitForFunction(()=>document.querySelector('#remoteAudio').sinkId==='opaque-speaker'&&!document.querySelector('#speaker').disabled);
   assert.equal(await page.evaluate(()=>window.outputFixture.enumerations),enumerations,'Late empty initial result must not overwrite the newer named devices');
   await page.locator('#speaker').click();await page.waitForFunction(()=>document.querySelector('#remoteAudio').sinkId==='opaque-receiver'&&!document.querySelector('#speaker').disabled);
   output.lateInitialEnumerationIgnored=true;
  }
  console.log(JSON.stringify({focusedOutput:output,physicalIPhoneOutputVerified:false}));
  await page.locator('#hangup').click();await browser.close();
  assert.equal(output.effectiveSink,'opaque-receiver');assert.equal(output.streamIsRaw,false);assert.equal(output.rawPlays,0);assert.equal(output.gesturePreparedOutput||output.proxyOutput,true);if(!process.env.VOICE_CHECK_COLD_OUTPUT)assert.equal(output.receiverGestureSelection,true);process.exit(0);
 }
 // Credential rotation preserves SIP.js's array identity; a retired client
 // cannot install its delayed result into a later connection.
 const firstIce=await page.evaluate(()=>{window.firstIceServers=window.fixtureUser.sessionManager.userAgent.configuration.sessionDescriptionHandlerFactoryOptions.peerConnectionConfiguration.iceServers;return window.firstIceServers[1].username;});
 await page.evaluate(()=>window.fixtureIceTimers.at(-1).run());
 assert.equal(iceFetches,1);
 assert(await page.evaluate(old=>{const current=window.fixtureUser.sessionManager.userAgent.configuration.sessionDescriptionHandlerFactoryOptions.peerConnectionConfiguration.iceServers;return current===window.firstIceServers&&current[1].username!==old;},firstIce));
 holdIce=true;await page.evaluate(()=>{void window.fixtureIceTimers.at(-1).run();});
 for(let i=0;i<30&&!releaseIce;i++)await page.waitForTimeout(20);assert(releaseIce);
 await page.locator('details.account').evaluate(node=>node.open=true);await page.locator('#disconnect').click();await page.locator('#connect').click();
 await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接');
 const newerIce=await page.evaluate(()=>window.fixtureUser.sessionManager.userAgent.configuration.sessionDescriptionHandlerFactoryOptions.peerConnectionConfiguration.iceServers[1].username);
 releaseIce();await page.waitForTimeout(80);
 assert.equal(await page.evaluate(()=>window.fixtureUser.sessionManager.userAgent.configuration.sessionDescriptionHandlerFactoryOptions.peerConnectionConfiguration.iceServers[1].username),newerIce);
 await page.locator('details.account').evaluate(node=>node.open=false);
 assert.equal(await page.locator('#phonePanel').isVisible(),true);assert.equal(await page.locator('[data-dial]').count(),12);
 await page.locator('[data-dial="1"]').click();await page.locator('[data-dial="0"]').click();assert.equal(await page.locator('#number').inputValue(),'10');await page.locator('#deleteDigit').click();assert.equal(await page.locator('#number').inputValue(),'1');
 await phoneFits(page,'idle',[[390,844],[375,667],[320,568],[390,600],[844,390],[568,320]]);
 assert.equal(await page.locator('#number').getAttribute('readonly'),'');assert.equal(await page.locator('#number').getAttribute('inputmode'),'none');
 await page.evaluate(()=>{window.clipboardFixture={reads:0,writes:[]};Object.defineProperty(navigator,'clipboard',{configurable:true,value:{readText:async()=>{window.clipboardFixture.reads++;window.clipboardFixture.menuHiddenAtRead=document.querySelector('#numberMenu').hidden;return '+86 (138) 0000-0000';},writeText:async value=>window.clipboardFixture.writes.push(value)}});});
 await page.locator('#number').click();assert.equal(await page.evaluate(()=>document.activeElement.id==='number'),false);assert.equal(await page.evaluate(()=>window.clipboardFixture.reads),0);
 await page.locator('#pasteNumber').click();assert.equal(await page.locator('#number').inputValue(),'+8613800000000');assert.equal(await page.evaluate(()=>window.clipboardFixture.menuHiddenAtRead),true,'Custom popover must close before system clipboard authorization');
 const hold=async(selector,ms=600)=>{const key=page.locator(selector);await key.hover();await page.mouse.down();await page.waitForTimeout(ms);await page.mouse.up();};
 await hold('#number');assert.deepEqual(await page.evaluate(()=>window.clipboardFixture.writes),['+8613800000000']);
 await hold('#deleteDigit');assert.equal(await page.locator('#number').inputValue(),'');
 await hold('[data-dial="0"]');assert.equal(await page.locator('#number').inputValue(),'+');await page.locator('[data-dial="0"]').click();assert.equal(await page.locator('#number').inputValue(),'+0');
 await hold('#deleteDigit');await page.locator('[data-dial="1"]').click();
 await page.waitForTimeout(300);const dialGeometry=await page.locator('[data-dial]').evaluateAll(keys=>keys.map(key=>{const r=key.getBoundingClientRect();return {w:r.width,h:r.height};}));assert(dialGeometry.every(r=>Math.abs(r.w-r.h)<1),'Dial keys must remain circular');
 assert((await page.locator('#deleteDigit').boundingBox()).width>=72,'Backspace touch target must match the full dial-key column');

 assert.equal(await page.locator('header .eyebrow').count(),0);
 assert(await page.evaluate(()=>['#pageTitle','body>header','#number','#messageHeading'].every(selector=>{const style=getComputedStyle(document.querySelector(selector));return style.filter==='none'&&['none',''].includes(style.backdropFilter)&&['none',''].includes(style.getPropertyValue('-webkit-backdrop-filter'));})), 'Titles and number text must stay unfiltered');
 assert(await page.evaluate(()=>['.dial-grid button','.account>summary','.bottom-tabs','.sim-card-button'].every(selector=>getComputedStyle(document.querySelector(selector)).backdropFilter.includes('blur'))),'Controls must share Liquid Glass background material');
 const glassContours=await page.evaluate(()=>['.dial-grid button','.account>summary','.bottom-tabs','.sim-card-button'].map(selector=>{const el=document.querySelector(selector),face=getComputedStyle(el),rim=getComputedStyle(el,'::after');return {selector,face:face.backgroundImage,mask:rim.maskComposite,width:parseFloat(rim.paddingTop),rim:rim.backgroundImage};}));assert(glassContours.every(s=>s.face==='none'&&s.mask.split(',').every(x=>x.trim()==='exclude')&&s.width>.4&&s.width<.8&&s.rim.includes('conic-gradient')),'Glass contour mismatch: '+JSON.stringify(glassContours));
 assert.equal(await page.locator('body>header').evaluate(el=>getComputedStyle(el).position),'fixed');assert.equal((await page.locator('body>header').boundingBox()).y,0);
 assert.equal(await page.locator('#number').getAttribute('placeholder'),'');const keySize=await page.locator('[data-dial="1"]').boundingBox();assert(keySize.width<=75);assert.equal(await page.locator('#deleteDigit svg').evaluate(el=>getComputedStyle(el).stroke),'none');assert.equal(await page.locator('#pageTitle').evaluate(el=>getComputedStyle(el).filter),'none');
 const firstKey=page.locator('[data-dial="1"]'),sibling=page.locator('[data-dial="2"]');
 const widthBefore=await sibling.evaluate(el=>el.offsetWidth);
 await firstKey.hover();await page.mouse.down();await page.waitForTimeout(100);
 await page.evaluate(()=>window.dispatchEvent(new Event('resize')));await page.waitForTimeout(100);
 assert.equal(await sibling.evaluate(el=>el.offsetWidth),widthBefore,'Holding 1 during viewport fitting must not shrink the whole dial pad');
 await page.mouse.up();await page.waitForTimeout(300);
 const press=page.locator('[data-dial="2"]');await press.hover();await page.mouse.down();await page.waitForTimeout(70);
 assert(await press.evaluate(el=>new DOMMatrixReadOnly(getComputedStyle(el).transform).a)<.99,'Dial key has no press motion');await page.mouse.up();await page.locator('#deleteDigit').click();
 await page.emulateMedia({reducedMotion:'reduce'});assert.equal(await page.locator('.bottom-tabs').evaluate(el=>getComputedStyle(el,'::before').transitionDuration),'0s');await page.emulateMedia({reducedMotion:'no-preference'});
 await page.waitForTimeout(300);

 // Measure the rendered lens: changing a page or a CSS variable alone is
 // insufficient. A tap, a held press and a drag must all own its position.
 const tabBox=await page.locator('.bottom-tabs').boundingBox(),tabTravel=(tabBox.width-10)/2;
 const tabStart={x:tabBox.x+5+tabTravel/2,y:tabBox.y+tabBox.height/2};
 const readTabLens=()=>page.locator('.bottom-tabs').evaluate(el=>{const m=new DOMMatrixReadOnly(getComputedStyle(el,'::before').transform);return {x:m.e,scale:m.a,panel:document.body.dataset.panel};});
 await page.waitForTimeout(750);
 await page.evaluate(()=>{
  document.querySelector('.bottom-tabs').addEventListener('pointerdown',()=>{
   const started=performance.now();window.tabMotionFrames=[];
   const frame=now=>{const m=new DOMMatrixReadOnly(getComputedStyle(document.querySelector('.bottom-tabs'),'::before').transform);window.tabMotionFrames.push({ms:now-started,x:m.e,scale:m.a});if(now-started<800)requestAnimationFrame(frame);};requestAnimationFrame(frame);
  },{once:true});
 });
 await page.mouse.click(tabStart.x+tabTravel,tabStart.y);await page.waitForTimeout(850);
 const tappedLens=await readTabLens();assert.equal(tappedLens.panel,'sms');assert(Math.abs(tappedLens.x-tabTravel)<2,'Tap must leave the rendered lens over the selected SMS tab');
 const tabMotionFrames=await page.evaluate(()=>window.tabMotionFrames);
 const earlyTabMotion=tabMotionFrames.find(f=>f.ms>=65),middleTabMotion=tabMotionFrames.find(f=>f.ms>=170);
 assert(earlyTabMotion&&middleTabMotion&&earlyTabMotion.x>2&&earlyTabMotion.x<tabTravel*.75&&middleTabMotion.x>earlyTabMotion.x&&middleTabMotion.x<tabTravel*.96,'Tap must move visibly through intermediate positions, without an abrupt launch: '+JSON.stringify([earlyTabMotion,middleTabMotion]));
 assert(Math.max(...tabMotionFrames.map(f=>f.x))<tabTravel*1.04,'Settling must not fling the lens past the selected tab');
 await page.locator('#phoneTab').click();await page.waitForTimeout(750);assert((await readTabLens()).x<1,'Tap must also return the resting lens to Phone');
 // Press another position without dragging: preview follows the press, while
 // page/data loading stay unchanged until release. Cancellation returns home.
 await page.mouse.move(tabStart.x+tabTravel*.72,tabStart.y);await page.mouse.down();await page.waitForTimeout(750);
 const heldTabLens=await readTabLens();assert.equal(heldTabLens.panel,'phone');assert(Math.abs(heldTabLens.x-tabTravel*.72)<2,'A held press away from the selection must bring the lens to the finger');
 await page.mouse.move(tabStart.x+tabTravel*.31,tabStart.y,{steps:4});assert(Math.abs((await readTabLens()).x-tabTravel*.31)<2,'Dragging from another starting point must use absolute rail coordinates');
 await page.evaluate(()=>window.dispatchEvent(new Event('blur')));await page.mouse.up();await page.waitForTimeout(750);assert((await readTabLens()).x<1);assert.equal((await readTabLens()).panel,'phone');
 // A new press during settling must redirect from the current presentation,
 // not reset to the old endpoint or allow the old transition to win later.
 await page.mouse.click(tabStart.x+tabTravel,tabStart.y);await page.waitForTimeout(110);const reversingFrom=(await readTabLens()).x;
 assert(reversingFrom>5&&reversingFrom<tabTravel);
 await page.mouse.click(tabStart.x,tabStart.y);const reversingAt=(await readTabLens()).x;assert(reversingAt>2,'Interrupted settling must not teleport to the origin');
 await page.waitForTimeout(750);assert((await readTabLens()).x<1);assert.equal((await readTabLens()).panel,'phone');
 // Direct dragging, release, cancellation, reduced motion and keyboard paths.
 await page.mouse.move(tabStart.x,tabStart.y);await page.mouse.down();
 await page.mouse.move(tabStart.x+tabTravel*.35,tabStart.y,{steps:5});
 const tabMid=await page.locator('.bottom-tabs').evaluate(el=>{const s=getComputedStyle(el,'::before'),m=new DOMMatrixReadOnly(s.transform);return {x:m.e,scale:m.a,duration:s.transitionDuration,panel:document.body.dataset.panel};});
 assert(Math.abs(tabMid.x-tabTravel*.35)<2&&tabMid.scale>1&&tabMid.duration==='0s','Lens must directly track the finger, without transition lag');
 assert.equal(tabMid.panel,'phone','Dragging preview must not switch pages');
 await page.emulateMedia({colorScheme:'dark'});await page.waitForTimeout(300);await page.screenshot({path:path.join(root,'ui-tabs-drag.png'),fullPage:true});await page.emulateMedia({colorScheme:'light'});
 await page.mouse.move(tabStart.x+tabTravel*.8,tabStart.y,{steps:4});await page.mouse.up();
 assert.equal(await page.locator('body').getAttribute('data-panel'),'sms');
 await page.waitForTimeout(750);assert(Math.abs((await readTabLens()).x-tabTravel)<2,'Released drag must settle on the selected page');
 const returnStart=tabStart.x+tabTravel;
 await page.mouse.move(returnStart,tabStart.y);await page.mouse.down();await page.mouse.move(returnStart-tabTravel*.7,tabStart.y,{steps:4});
 await page.evaluate(()=>window.dispatchEvent(new Event('blur')));await page.mouse.up();
 assert.equal(await page.locator('body').getAttribute('data-panel'),'sms','Cancelled drag must preserve selected page');
 assert.equal(await page.locator('.bottom-tabs').getAttribute('data-dragging'),null);
 await page.emulateMedia({reducedMotion:'reduce'});
 await page.mouse.move(returnStart,tabStart.y);await page.mouse.down();await page.mouse.move(returnStart-tabTravel*.7,tabStart.y,{steps:4});
 const reducedLens=await page.locator('.bottom-tabs').evaluate(el=>{const s=getComputedStyle(el,'::before'),m=new DOMMatrixReadOnly(s.transform);return {x:m.e,scale:m.a,duration:s.transitionDuration};});
 assert(Math.abs(reducedLens.x-tabTravel*.3)<2&&reducedLens.scale===1&&reducedLens.duration==='0s');
 await page.mouse.up();assert.equal(await page.locator('body').getAttribute('data-panel'),'phone');await page.emulateMedia({reducedMotion:'no-preference'});
 await page.locator('#phoneTab').focus();await page.keyboard.press('ArrowRight');assert.equal(await page.locator('body').getAttribute('data-panel'),'sms');await page.waitForTimeout(750);assert(Math.abs((await readTabLens()).x-tabTravel)<2);
 await page.keyboard.press('ArrowLeft');assert.equal(await page.locator('body').getAttribute('data-panel'),'phone');
 await page.evaluate(()=>document.activeElement.blur());await page.waitForTimeout(550);
 await page.screenshot({path:path.join(root,'ui-phone.png'),fullPage:true});
 if(!process.env.VOICE_CHECK_HTML){
  assert.equal(await page.locator('.account-menu [data-call-device]').count(),2);
  assert.equal(await page.locator('.phone-heading [data-call-device]').count(),0);
  await page.locator('#number').click();await page.emulateMedia({colorScheme:'dark'});await page.waitForTimeout(300);
  const popup=await page.locator('#numberMenu').boundingBox(),header=await page.locator('body>header').boundingBox();
  assert(popup.y>=header.y+header.height,'Clipboard menu must not cover the header');
  assert(popup.x>=0&&popup.x+popup.width<=390,'Clipboard menu must fit phone width');const firstKeyBox=await page.locator('[data-dial=\"2\"]').boundingBox();assert(popup.y+popup.height<=firstKeyBox.y+1,'Clipboard menu must not overlap dial keys');
  await page.screenshot({path:path.join(root,'ui-phone-controls.png'),fullPage:true});
  await page.locator('details.account summary').click();await page.waitForTimeout(300);
  await page.screenshot({path:path.join(root,'ui-device-menu.png'),fullPage:true});
  await page.locator('details.account').evaluate(e=>e.open=false);await page.emulateMedia({colorScheme:'light'});
 }

 await page.locator('#smsTab').click();await page.waitForFunction(()=>document.querySelectorAll('.message').length===4);
 assert.match(await page.locator('.message time').first().textContent(),/^\d{1,2}月\d{1,2}日 \d{2}:\d{2}$/);
 assert.equal(await page.locator('.message .sim-badge').count(),4);
 assert.deepEqual((await page.locator('.message .sim-badge').allTextContents()).sort(),['SIM 1','SIM 1','SIM 1','SIM 2']);
 await page.waitForTimeout(350);await page.screenshot({path:path.join(root,'ui-sms.png'),fullPage:true});
 await page.locator('#messageSearch').fill('较早的余额');assert.equal(await page.locator('.message').count(),1);
 await page.locator('#messageSearch').fill('不存在');assert.equal(await page.locator('.message').count(),0);assert.equal(await page.locator('#messageList .empty').textContent(),'尚未找到，可载入更早信息');
 await page.locator('#messageSearch').fill('');assert.equal(await page.locator('#messageList img,#messageList script').count(),0);
 await page.locator('.message').first().click();assert.equal(await page.locator('#messageBubble .bubble').count(),3);assert.equal(await page.locator('#messageBubble .outgoing .bubble').count(),1);assert.equal(await page.locator('#messageBubble .message-delivery').textContent(),'已发送');assert.match(await page.locator('#messageBubble .bubble').first().textContent(),/较早/);assert.equal(await page.locator('#smsSim').inputValue(),'1');const slotBounds=await page.locator('#smsSimToggle').boundingBox();assert.equal(slotBounds.width,slotBounds.height);assert.equal(await page.locator('#smsSimToggle').evaluate(el=>getComputedStyle(el).borderRadius),'50%');await page.locator('#smsSimToggle').click();assert.equal(await page.locator('#smsSim').inputValue(),'2');assert.equal(await page.locator('#smsSimToggle').textContent(),'2');await page.locator('#smsSimToggle').click();assert.equal(await page.locator('#smsSim').inputValue(),'1');assert.equal(await page.locator('.bottom-tabs').isVisible(),false);await page.locator('#backMessages').click();await page.locator('#smsCompose').waitFor({state:'hidden'});assert.equal(await page.locator('.bottom-tabs').isVisible(),true);await page.locator('.message').first().click();
 await page.locator('#smsText').fill('待发送的草稿');
 const center=await page.locator('#messageHeading').evaluate(el=>{const r=el.getBoundingClientRect();return r.x+r.width/2;});assert(Math.abs(center-195)<1,'Conversation title must be centered to the page, not remaining flex space');
 assert.equal(await page.locator('#backMessages svg').count(),1);
 const touch=async(type,x,y)=>page.evaluate(({type,x,y})=>{const target=document.getElementById('messageDetail');const touch=new Touch({identifier:1,target,clientX:x,clientY:y,pageX:x,pageY:y});target.dispatchEvent(new TouchEvent(type,{bubbles:true,cancelable:true,touches:type==='touchend'||type==='touchcancel'?[]:[touch],changedTouches:[touch]}));},{type,x,y});
 // A vertical pan remains scrolling; a short cancelled back pan preserves the draft.
 await touch('touchstart',24,240);await touch('touchmove',28,320);await touch('touchend',28,320);assert.equal(await page.locator('#smsCompose').isVisible(),true);assert.equal(await page.locator('body').evaluate(el=>el.classList.contains('swiping-back')),false);
 await touch('touchstart',24,240);await touch('touchmove',65,242);assert.equal(await page.locator('body').evaluate(el=>el.classList.contains('swiping-back')),true);await touch('touchcancel',65,242);await page.waitForTimeout(300);assert.equal(await page.locator('#smsText').inputValue(),'待发送的草稿');assert.equal(await page.locator('#smsCompose').isVisible(),true);
 // The view follows the finger and commits a rightward edge gesture.
 await touch('touchstart',24,240);await touch('touchmove',210,242);const dragged=await page.locator('#smsCompose').evaluate(el=>new DOMMatrixReadOnly(getComputedStyle(el).transform).m41);assert(Math.abs(dragged-186)<2);await touch('touchend',210,242);await page.locator('#smsCompose').waitFor({state:'hidden'});assert.equal(await page.locator('#smsText').inputValue(),'待发送的草稿');
 await page.locator('.message').first().click();await page.goBack();await page.locator('#smsCompose').waitFor({state:'hidden'});await page.locator('.message').first().click();assert.equal(await page.locator('#smsText').inputValue(),'待发送的草稿');
 await page.locator('#conversationEarlier').click();
 await page.waitForFunction(()=>document.querySelector('#conversationEarlier').hidden);
 assert.equal(await page.locator('#messageBubble .bubble').count(),4,'Overlapping page must deduplicate by actual record ID');
 assert.equal(await page.locator('#smsText').inputValue(),'待发送的草稿');
 assert.match(await page.locator('#messageBubble .bubble').first().textContent(),/很早的完整正文/);
 await page.waitForTimeout(300);await page.screenshot({path:path.join(root,'ui-conversation.png'),fullPage:true});
 const fixedChrome=await page.evaluate(()=>{const rect=id=>{const r=document.getElementById(id).getBoundingClientRect();return [r.top,r.bottom];};window.smsBefore={heading:rect('messageHeading'),send:rect('sendButton')};const log=document.getElementById('messageBubble');for(let i=0;i<30;i++){const e=document.createElement('div');e.className='bubble synthetic-scroll-fixture';e.textContent='仅用于验证会话内部滚动的示例内容';log.append(e);}document.getElementById('messageDetail').scrollTop=10000;return {heading:rect('messageHeading'),send:rect('sendButton'),before:window.smsBefore,scroll:document.getElementById('messageDetail').scrollTop,root:scrollY};});
 assert.deepEqual(fixedChrome.heading,fixedChrome.before.heading);assert.deepEqual(fixedChrome.send,fixedChrome.before.send);assert(fixedChrome.scroll>0);assert.equal(fixedChrome.root,0);
 await page.setViewportSize({width:390,height:430});await page.waitForTimeout(100);const keyboard=await page.locator('#sendButton').boundingBox();assert(keyboard.y>=0&&keyboard.y+keyboard.height<=430,'Composer hidden by keyboard-size viewport');await page.setViewportSize({width:390,height:844});await page.locator('.synthetic-scroll-fixture').evaluateAll(rows=>rows.forEach(row=>row.remove()));

assert.equal(await page.locator('#smsPhone').getAttribute('placeholder'),'');assert.equal(await page.locator('#smsText').getAttribute('placeholder'),'');assert.equal(await page.locator('#smsPhone').inputValue(),'10010');assert.match(await page.locator('#messageBubble').textContent(),/账单/);
 await page.locator('#smsSimToggle').click();assert.equal(await page.locator('#smsSim').inputValue(),'2');await page.locator('#smsText').fill('离线测试');await page.locator('#smsForm').evaluate(node=>{node.requestSubmit();node.requestSubmit();});await page.waitForFunction(()=>document.querySelector('#smsSendStatus').textContent==='已发送');assert.equal(smsSent.length,1);assert.equal(smsSent[0].phone,'10010');assert.equal(smsSent[0].sim,2);assert.equal(await page.locator('#smsText').inputValue(),'');
 if(!process.env.VOICE_CHECK_SKIP_XIAOMI_SMS){includeXiaomiSms=true;
 await page.locator('#backMessages').click();await page.locator('#refreshMessages').click();
 await page.waitForFunction(()=>document.querySelector('#messageList').textContent.includes('小米来源隔离检查'));
 const xiaomiRow=page.locator('.message').filter({hasText:'小米来源隔离检查'});
 assert.match(await xiaomiRow.locator('.sim-badge').textContent(),/MI · SIM 2/);await xiaomiRow.click();
 assert.equal(await page.locator('#sendButton').isEnabled(),true);assert.equal(await page.locator('#smsText').isEnabled(),true);
 const sentBeforeXiaomi=smsSent.length;await page.locator('#smsText').fill('device-bound fixture');
 await page.locator('#smsForm').evaluate(node=>node.requestSubmit());
 await page.waitForFunction(()=>document.querySelector('#smsSendStatus').textContent==='已发送');
 assert.equal(smsSent.length,sentBeforeXiaomi+1);assert.equal(smsSent.at(-1).device,'xiaomi');assert.equal(smsSent.at(-1).sim,2);
 assert.match(await page.locator('#messageTime').textContent()+await page.locator('#messageBubble').textContent(),/MI/);
 await page.locator('#backMessages').click();await page.locator('#composeMessage').click();
 assert.equal(await page.locator('#sendButton').isEnabled(),true);assert.equal(await page.locator('#smsText').isEnabled(),true);
 includeXiaomiSms=false;}
 await page.evaluate(()=>window.fixtureUser.incoming('19057485769',{'X-GSM-Device':['xiaomi'],'X-GSM-SIM':['2']}));
 assert.equal(await page.locator('#incomingSource').textContent(),'MI · SIM 2 · 来电');
 await phoneFits(page,'incoming',[[320,568],[568,320]]);
 await page.screenshot({path:path.join(root,'ui-incoming.png'),fullPage:true});
 assert.equal(await page.locator('#phonePanel').isVisible(),true);
 assert.equal(await page.locator('#caller').textContent(),'19057485769');assert.equal(await page.title(),'原卡来电');
 assert.equal(await page.locator('body').getAttribute('data-call-view'),'ringing');
 const configuredIce=await page.evaluate(()=>window.fixtureUser.options.userAgentOptions.sessionDescriptionHandlerFactoryOptions.peerConnectionConfiguration.iceServers);
 assert.equal(configuredIce.length,2);assert.deepEqual(configuredIce[0],{urls:'stun:8.138.218.226:19999'});
 assert.equal(configuredIce[1].urls,'turn:8.138.218.226:19998?transport=tcp');
 assert.match(configuredIce[1].username,/^\d{10}:original-card$/);assert.equal(configuredIce[1].credential,'A'.repeat(27)+'=');
 const incomingAnswers=await page.evaluate(()=>window.fixtureUser.answerCount);
 await page.evaluate(()=>{document.querySelector('#incoming').hidden=true;document.querySelector('#dial').hidden=true;delete document.body.dataset.callView;window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));});
 await page.waitForFunction(()=>document.body.dataset.callView==='ringing'&&!document.querySelector('#incoming').hidden);
 assert.equal(await page.locator('#caller').textContent(),'19057485769');assert.equal(await page.evaluate(()=>window.fixtureUser.answerCount),incomingAnswers,'Restoring call UI must not answer');
 assert.equal(await page.locator('#incomingSource').textContent(),'MI · SIM 2 · 来电');
 await page.locator('#decline').click();assert.equal(await page.locator('#incoming').isVisible(),false);assert.equal(await page.title(),'原卡电话');
 await page.evaluate(()=>{Object.defineProperty(navigator,'userAgent',{configurable:true,value:'Mozilla/5.0 (iPhone) AppleWebKit/605.1.15'});window.outputFixture.gestureOnly=true;window.fixtureUser.incoming('<untrusted>');window.fixtureAnswerFailure=true;});
 assert.equal(await page.locator('#caller').textContent(),'未显示号码');await page.locator('#answer').click();
 assert.equal(await page.locator('#incomingSource').textContent(),'来电','A new call without source must not inherit Xiaomi/SIM2');
 await page.waitForFunction(()=>document.querySelector('#callStatus').textContent==='接听失败，请重试');
 assert.equal(await page.locator('#answer').isEnabled(),true);assert.equal(await page.locator('#incoming').isVisible(),true);
 assert.equal(await page.locator('#speaker').getAttribute('aria-pressed'),'false');assert.equal(await page.locator('#remoteAudio').evaluate(a=>a.sinkId),'opaque-receiver');
 await page.locator('#answer').click();
 await page.waitForFunction(()=>document.querySelector('#callStatus').textContent==='通话中');
 assert.equal(await page.evaluate(()=>window.fixtureUser.answerCount),2);
 assert.equal(await page.locator('#incoming').isVisible(),false);
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.srcObject!==window.fixtureUser.remoteMediaStream&&audio.srcObject.getAudioTracks().length===1),true,'iPhone needs one local compatibility stream, not duplicated remote tracks');
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.muted),false);
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.volume),1);
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.sinkId),'opaque-receiver','New calls must select the known receiver without replacing the stream');
 assert((await page.evaluate(()=>window.outputFixture.selectionEvents)).some(e=>e.id==='opaque-receiver'&&e.gesture),'Receiver must be requested in the original answer gesture');
 const firstOutput=await page.evaluate(async()=>{const snapshot=window.outputFixture.earlySnapshots.at(-1);if(snapshot.earlyRms===0){snapshot.contexts=window.fixtureAudioContexts.map(c=>({output:c.outputCompatibility,state:c.state,time:c.currentTime}));snapshot.uses=window.fixtureAudioUses.map(c=>c.outputCompatibility);snapshot.tracks=window.fixtureUser.remoteMediaStream.getAudioTracks().map(t=>({live:t.readyState,muted:t.muted}));snapshot.stats=[...await window.controlFixture.pc.getStats()].map(([k,v])=>v).filter(v=>v.type==='inbound-rtp').map(v=>({packets:v.packetsReceived,energy:v.totalAudioEnergy}));}return snapshot;});assert.equal(firstOutput.effectiveSink,'opaque-receiver','Remote attachment route reset must be corrected, even when sinkId still matches');assert(!firstOutput.streamIsRaw&&firstOutput.rawPlays===0&&firstOutput.sink==='opaque-receiver'&&(firstOutput.gesturePreparedOutput||firstOutput.proxyOutput)&&firstOutput.durationHidden,`Early media must use the single preselected local stream without raw remote autoplay: ${JSON.stringify(firstOutput)}`);
 await page.waitForFunction(()=>{const a=document.querySelector('#remoteAudio');return !a.paused&&a.readyState>=2&&a.currentTime>0;});
 const playbackTime=await page.locator('#remoteAudio').evaluate(a=>a.currentTime);await page.waitForTimeout(250);assert(await page.locator('#remoteAudio').evaluate((a,t)=>a.currentTime>t,playbackTime),'Original receive audio must actually advance in the media element');
 assert.equal(await page.locator('.bottom-tabs').isVisible(),false,'Full-screen call keeps the floating tab bar hidden');
 const mediaFixtureReady=await page.evaluate(async()=>{const stats=[...(await window.controlFixture.pc.getStats()).values()].filter(s=>s.type==='outbound-rtp'&&s.kind==='audio');return stats.some(s=>s.packetsSent>0)||window.controlFixture.rms()>.05;});
 if(mediaFixtureReady)await page.waitForFunction(()=>window.controlFixture.rms()>.05,undefined,{timeout:8000});
 assert.equal(await page.locator('#callDuration').isVisible(),true);await page.waitForTimeout(2100);assert.match(await page.locator('#callDuration').textContent(),/^00:0[2-9]$/);
 await page.evaluate(()=>{window.savedPeer=window.controlFixture.pc;window.notificationFixture.active=true;window.notificationFixture.listeners.message({data:{type:'incoming-notification',id:'00000000-0000-4000-8000-000000000001'}});document.dispatchEvent(new Event('visibilitychange'));});
 await page.waitForTimeout(100);assert.equal(await page.evaluate(()=>window.controlFixture.pc===window.savedPeer),true);
 await page.locator('#minimizeCall').click();
 const liveTabs=await page.locator('.bottom-tabs').boundingBox(),liveTravel=(liveTabs.width-10)/2;
 await page.mouse.move(liveTabs.x+5+liveTravel*1.5,liveTabs.y+liveTabs.height/2);await page.mouse.down();
 await page.mouse.move(liveTabs.x+5+liveTravel*.6,liveTabs.y+liveTabs.height/2,{steps:5});await page.mouse.up();
 assert.equal(await page.evaluate(()=>window.controlFixture.pc===window.savedPeer),true);
 await page.waitForTimeout(400);await page.screenshot({path:path.join(root,'ui-call.png'),fullPage:true});
 if(mediaFixtureReady){
   await page.waitForFunction(()=>window.controlFixture.rms()>.05,undefined,{timeout:8000});
 }
 await page.locator('#mute').click();await page.waitForFunction(()=>!window.controlFixture.track.enabled);await page.waitForTimeout(700);
 if(mediaFixtureReady){const muted=await page.evaluate(()=>window.controlFixture.rms());assert(muted<.0001);}assert.equal(await page.locator('#mute').getAttribute('aria-pressed'),'true');
 await page.locator('#mute').click();if(mediaFixtureReady)await page.waitForFunction(()=>window.controlFixture.rms()>.05);assert.equal(await page.locator('#mute').getAttribute('aria-pressed'),'false');
 await page.locator('#speaker').click();await page.waitForFunction(()=>document.querySelector('#remoteAudio').sinkId==='opaque-speaker'&&!document.querySelector('#speaker').disabled);
 assert.equal(await page.locator('#speaker').getAttribute('aria-pressed'),'true');
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.srcObject!==window.fixtureUser.remoteMediaStream&&audio.srcObject.getAudioTracks().length===1),true,'Manual routing must retain one compatibility stream');
 await page.locator('#speaker').click();await page.waitForFunction(()=>document.querySelector('#remoteAudio').sinkId==='opaque-receiver'&&!document.querySelector('#speaker').disabled);
 await page.evaluate(()=>window.outputFixture.fail=true);await page.locator('#speaker').click();await page.waitForFunction(()=>document.querySelector('#audioRouteStatus').textContent==='声音切换失败，请重试');
 assert.equal(await page.locator('#speaker').getAttribute('aria-pressed'),'false');await page.evaluate(()=>window.outputFixture.fail=false);
 // A native output promise that never resolves must release its controls and
 // restore the same original receive stream on a new default audio element.
 await page.evaluate(()=>{window.outputFixture.hold=true;window.outputFixture.release=undefined;window.retiredOutput=document.querySelector('#remoteAudio');});
 await page.locator('#speaker').click();await page.waitForFunction(()=>typeof window.outputFixture.release==='function');
 await page.waitForFunction(()=>document.querySelector('#remoteAudio')!==window.retiredOutput&&!document.querySelector('#speaker').disabled,undefined,{timeout:5000});
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.srcObject===window.fixtureUser.remoteMediaStream),true);
 assert(await page.evaluate(()=>window.retiredOutput.paused&&window.retiredOutput.srcObject===null));
 await page.evaluate(()=>{window.outputFixture.hold=false;window.outputFixture.release();});await page.waitForTimeout(100);
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.sinkId),'','Late native output result may only touch the retired element');
 await page.locator('#keypadToggle').click();assert.equal(await page.locator('[data-tone]').count(),12);assert.equal(await page.locator('#keypad button').first().evaluate(el=>getComputedStyle(el).backgroundImage),'none','In-call keys must not use convex highlight fills');assert(await page.locator('#keypad button').first().evaluate(el=>getComputedStyle(el,'::after').maskComposite.split(',').every(x=>x.trim()==='exclude')),'In-call keys keep the reflective rim');assert(await page.locator('#callControls .control-icon').first().evaluate(el=>getComputedStyle(el).backdropFilter.includes('blur')),'In-call controls must use the same glass material');
 for(const tone of ['1','2','*','#'])await page.locator(`[data-tone="${tone}"]`).click();
 await phoneFits(page,'active keypad',[[390,844],[375,667],[320,568],[390,600],[844,390],[568,320]]);
 await page.screenshot({path:path.join(root,'ui-call-keypad.png'),fullPage:true});
 await page.waitForFunction(()=>window.controlFixture.tones.length===4);assert.deepEqual(await page.evaluate(()=>window.controlFixture.tones),['1','2','*','#']);
 const activeDuration=await page.locator('#callDuration').textContent();await page.waitForTimeout(1100);const laterDuration=await page.locator('#callDuration').textContent();assert.match(activeDuration,/^\d{2}:\d{2}$/);assert.match(laterDuration,/^\d{2}:\d{2}$/);assert(Number(laterDuration.slice(-2))>=Number(activeDuration.slice(-2)),'Active call duration must not move backwards');
 await page.evaluate(()=>window.fixtureUser.incoming('10010'));await page.evaluate(()=>window.fixtureUser.hangup());assert.equal(await page.locator('#incoming').isVisible(),false);
 await page.locator('[data-call-sim="2"]').click();await chooseDevice(page,'xiaomi');
 await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
 await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established');
 assert.deepEqual(await page.evaluate(()=>window.fixtureLastDial.options.extraHeaders),['X-GSM-SIM: 2']);
 assert.equal(await page.evaluate(()=>window.fixtureLastDial.target),'sip:990210010@voice-check.invalid');
 assert.equal(await page.locator('#callDevice').isDisabled(),true);
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.srcObject!==window.fixtureUser.remoteMediaStream&&audio.sinkId==='opaque-receiver'&&!audio.muted),true);
 await page.locator('#hangup').click();
 await page.evaluate(()=>{window.fallbackSink=HTMLMediaElement.prototype.setSinkId;delete HTMLMediaElement.prototype.setSinkId;});
 await chooseDevice(page,'original');await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
 await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established');
 assert.equal(await page.evaluate(()=>window.fixtureLastDial.target),'sip:990110010@voice-check.invalid');
 assert.equal(await page.locator('#remoteAudio').evaluate(audio=>audio.srcObject===window.fixtureUser.remoteMediaStream&&!audio.muted),true);
 await page.locator('#speaker').click();await page.waitForFunction(()=>!document.querySelector('#speaker').disabled);assert.equal(await page.locator('#speaker').getAttribute('aria-pressed'),'mixed');
 await page.locator('#hangup').click();await page.evaluate(()=>Object.defineProperty(HTMLMediaElement.prototype,'setSinkId',{value:window.fallbackSink,configurable:true}));
 // Strict gesture-only runtimes may refuse the live-source refresh. Keep
 // direct playback and manual controls; do not claim the receiver was applied.
 await page.evaluate(()=>{window.outputFixture.grantAfterGesture=false;});
 await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
 await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established'&&!document.querySelector('#speaker').disabled);
 assert.equal(await page.locator('#speaker').getAttribute('aria-pressed'),'mixed');
 assert.equal(await page.locator('#remoteAudio').evaluate(a=>a.sinkId==='opaque-receiver'&&a.srcObject!==window.fixtureUser.remoteMediaStream&&!a.muted&&!a.paused),true,'Denied refresh must retain the original selection and audible stream');
 assert.match(await page.locator('#audioRouteStatus').textContent(),/切换失败/);
 await page.locator('#speaker').click();await page.waitForFunction(()=>window.outputFixture.effectiveSink==='opaque-speaker'&&!document.querySelector('#speaker').disabled);
 await page.locator('#speaker').click();await page.waitForFunction(()=>window.outputFixture.effectiveSink==='opaque-receiver'&&!document.querySelector('#speaker').disabled);
 await page.locator('#hangup').click();await page.evaluate(()=>{window.outputFixture.grantAfterGesture=true;});
 // A cold automatic selection may keep the remote track pending while the
 // receiver route is pending, but it must not replace the live output graph
 // or survive its call and overwrite the next call's output element.
 await page.evaluate(()=>{window.outputFixture.hold=true;window.outputFixture.release=undefined;window.oldPreparedElement=document.querySelector('#remoteAudio');});
 await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
 await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established'&&typeof window.outputFixture.release==='function');
 assert.equal(await page.locator('#remoteAudio').evaluate(a=>a.srcObject instanceof MediaStream&&!a.muted),true);
 await page.evaluate(()=>{window.oldPreparedRelease=window.outputFixture.release;window.outputFixture.hold=false;});
 await page.locator('#hangup').click();await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
 await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established'&&document.querySelector('#remoteAudio').sinkId==='opaque-receiver');
 await page.evaluate(()=>window.oldPreparedRelease());await page.waitForTimeout(100);
 assert.equal(await page.locator('#remoteAudio').evaluate(a=>a!==window.oldPreparedElement&&a.sinkId==='opaque-receiver'&&a.srcObject!==window.fixtureUser.remoteMediaStream),true);
 assert(await page.evaluate(()=>window.oldPreparedElement.paused&&window.oldPreparedElement.srcObject===null));
 await page.locator('#hangup').click();
 // Unknown/default/headset labels are not guessed to be the receiver.
 await page.evaluate(()=>{window.savedOutputDevices=window.outputFixture.devices;window.outputFixture.devices=[{kind:'audiooutput',deviceId:'default',label:'iPhone'}];navigator.mediaDevices.dispatchEvent(new Event('devicechange'));});
 await page.waitForTimeout(30);await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
 await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established'&&!document.querySelector('#speaker').disabled);
 assert.equal(await page.locator('#speaker').getAttribute('aria-pressed'),'mixed');
 assert.equal(await page.locator('#remoteAudio').evaluate(a=>a.srcObject instanceof MediaStream&&!a.muted&&a.sinkId===''),true);
 await page.locator('#hangup').click();await page.evaluate(()=>{window.outputFixture.devices=window.savedOutputDevices;navigator.mediaDevices.dispatchEvent(new Event('devicechange'));});
 // Startup must fail open to the original stream even if platform promises
 // never settle. Later callbacks may not resurrect a closed graph or old call.
 for(const fault of ['holdContext','holdOutputPlay']){
  await page.evaluate(fault=>{window.outputFixture[fault]=true;window.outputFixture.holdClose=true;},fault);
  await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
  await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established'&&document.querySelector('#remoteAudio').srcObject===window.fixtureUser.remoteMediaStream&&!document.querySelector('#speaker').disabled,undefined,{timeout:6000});
  assert(await page.locator('#remoteAudio').evaluate(a=>!a.muted&&!a.paused&&a.currentTime>0),'Failed graph must leave direct audio playing');
  assert(await page.evaluate(()=>window.fixtureAudioContexts.filter(c=>c.outputCompatibility).every(c=>c.state==='closed')),'All abandoned contexts must be closed');
  assert(await page.evaluate(()=>window.fixtureOutputStreams.every(s=>s.getTracks().every(t=>t.readyState==='ended'))),'Only owned output tracks must be stopped');
  assert(await page.evaluate(()=>window.fixtureUser.remoteMediaStream.getAudioTracks().every(t=>t.readyState==='live')),'Remote receiver must remain live');
  await page.evaluate(fault=>{window.outputFixture[fault]=false;window.outputFixture.holdClose=false;},fault);
  // Explicit control can recover without redialing or a page reload.
  await page.locator('#speaker').click();
  await page.waitForFunction(()=>document.querySelector('#remoteAudio').srcObject!==window.fixtureUser.remoteMediaStream&&window.outputFixture.effectiveSink==='opaque-speaker'&&!document.querySelector('#speaker').disabled);
  await page.locator('#hangup').click();await page.locator('#number').evaluate(el=>el.value='10010');await page.locator('#call').click();
  await page.waitForFunction(()=>window.fixtureUser.session?.state==='Established'&&window.outputFixture.effectiveSink==='opaque-receiver');
  await page.evaluate(()=>{window.outputFixture.releaseContext?.();window.outputFixture.releasePlay?.();});await page.waitForTimeout(100);
  assert(await page.locator('#remoteAudio').evaluate(a=>a.srcObject!==window.fixtureUser.remoteMediaStream&&a.sinkId==='opaque-receiver'&&!a.paused),'Late old startup must not overwrite the next call');
  await page.locator('#hangup').click();
 }
 assert(await page.evaluate(()=>window.fixtureAudioContexts.filter(c=>c.outputCompatibility).every(c=>c.state==='closed')));
 assert.equal(await page.evaluate(()=>window.notificationFixture.permissionRequests),0);
 await page.locator('.account').evaluate(node=>node.open=true);await page.locator('#enableNotifications').click();await page.waitForFunction(()=>document.querySelector('#notificationStatus').textContent==='已开启');
 assert.equal(await page.evaluate(()=>window.notificationFixture.permissionRequests),1);
 // Let a background resync remain in flight while the user turns reminders off.
 holdSubscription=true;const priorWrites=notificationWrites.length;
 await page.evaluate(()=>{window.notificationFixture.listeners.controllerchange();});
 for(let i=0;i<30 && !releaseSubscription;i++)await page.waitForTimeout(50);
 assert(releaseSubscription,'Background subscription request did not start');
 const disabling=page.locator('#enableNotifications').click();await disabling;
 await page.waitForTimeout(100);
 assert(!notificationWrites.slice(priorWrites).some(path=>path.endsWith('/unsubscribe')),'Unsubscribe overtook in-flight subscribe');
 releaseSubscription();releaseSubscription=undefined;
 await page.waitForFunction(()=>document.querySelector('#notificationStatus').textContent==='已关闭');
 assert.equal(notificationWrites.at(-1),'/sms/api/calls/unsubscribe');
 assert.equal(await page.evaluate(()=>window.notificationFixture.subscription),null);
 await page.waitForTimeout(200);assert.equal(notificationWrites.at(-1),'/sms/api/calls/unsubscribe');
 // Restore the original positive on/off check after the adversarial ordering case.
 await page.locator('#enableNotifications').click();await page.waitForFunction(()=>document.querySelector('#notificationStatus').textContent==='已开启');
 await page.locator('#enableNotifications').click();await page.waitForFunction(()=>document.querySelector('#notificationStatus').textContent==='已关闭');
 const id='00000000-0000-4000-8000-000000000001';
 await page.evaluate(()=>window.notificationFixture.active=false);
 const priorRegistrations=await page.evaluate(()=>window.fixtureRegistrationCount);
 await page.evaluate(id=>window.notificationFixture.listeners.message({data:{type:'incoming-notification',id}}),id);
 await page.waitForFunction(()=>document.querySelector('#callStatus').textContent==='该来电已结束');
 assert.equal(await page.evaluate(()=>window.fixtureRegistrationCount),priorRegistrations);
 await page.evaluate(()=>{window.fixtureUser.delegate.onServerDisconnect();window.notificationFixture.active=true;window.fixtureHoldRegistration=true;});
 pendingCall={id,expiresAt:Date.now()+10000};const readinessBefore=readyRequests.length;
 await page.evaluate(id=>window.notificationFixture.listeners.message({data:{type:'incoming-notification',id}}),id);
 await page.waitForFunction(count=>window.fixtureRegistrationCount>count,priorRegistrations);
 assert.equal(await page.evaluate(()=>window.fixtureUser.answerCount),0);
 await page.waitForTimeout(400);assert.equal(readyRequests.length,readinessBefore);
 await page.evaluate(()=>{window.fixtureHoldRegistration=false;window.fixtureUser.delegate.onRegistered();});
 await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接');
 for(let i=0;i<30 && readyRequests.length===readinessBefore;i++)await page.waitForTimeout(100);
 assert.equal(readyRequests.length,readinessBefore+1);assert.equal(readyRequests.at(-1).id,id);
 assert.equal(readyRequests.at(-1).contact,await page.evaluate(()=>window.fixtureUser.sessionManager.userAgent.contact.uri.user));
 assert.match(readyRequests.at(-1).contact,/^[0-9a-f]{32}$/);
 await page.evaluate(()=>{window.fixtureVisibility='hidden';Object.defineProperty(document,'visibilityState',{get:()=>window.fixtureVisibility,configurable:true});document.dispatchEvent(new Event('visibilitychange'));});
 pendingCall={id:'00000000-0000-4000-8000-000000000002',expiresAt:Date.now()+10000};await page.waitForTimeout(500);assert.equal(readyRequests.length,readinessBefore+1);
 await page.evaluate(()=>{window.fixtureVisibility='visible';document.dispatchEvent(new Event('visibilitychange'));});
 for(let i=0;i<30 && readyRequests.length===readinessBefore+1;i++)await page.waitForTimeout(100);
 assert.equal(readyRequests.length,readinessBefore+2);
 assert.notEqual(readyRequests.at(-1).contact,readyRequests.at(-2).contact);


 // Focusing a notification makes the page visible and posts its call ID.
 // Delay the old transport close to expose overlapping reconnect callbacks.
 const recoveryRegistrations=await page.evaluate(()=>window.fixtureRegistrationCount);
 await page.evaluate(()=>{window.fixtureRetiredUser=window.fixtureUser;window.fixturePauseDisconnect=true;window.fixtureVisibility='hidden';document.dispatchEvent(new Event('visibilitychange'));window.fixtureVisibility='visible';document.dispatchEvent(new Event('visibilitychange'));});
 await page.waitForFunction(()=>window.fixtureDisconnectWaiters?.length===1);
 await page.evaluate(id=>window.notificationFixture.listeners.message({data:{type:'incoming-notification',id}}),id);
 await page.waitForTimeout(150);
 await page.evaluate(()=>{window.fixturePauseDisconnect=false;for(const release of window.fixtureDisconnectWaiters.splice(0))release();});
 await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接',undefined,{timeout:4000});
 assert.equal(await page.evaluate(()=>window.fixtureRegistrationCount),recoveryRegistrations+1,'Notification focus and visibility must share one reconnect');
 assert.equal(await page.locator('#dial').isVisible(),true);
 await page.evaluate(()=>{for(const event of ['onServerDisconnect','onUnregistered','onCallHangup','onRegistered'])window.fixtureRetiredUser.delegate[event]?.();});
 assert.equal(await page.locator('#connectionStatus').textContent(),'已连接');
 assert.equal(await page.locator('#dial').isVisible(),true);
 // A real invitation can arrive while credentials are loading. Keep that
 // offer and its transport rather than replacing it after the HTTP response.
 holdSession=true;releaseSession=undefined;
 await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
 for(let i=0;i<30&&!releaseSession;i++)await page.waitForTimeout(20);assert(releaseSession);
 const beforeOffer=await page.evaluate(()=>{window.fixtureUser.incoming('10010');return window.fixtureRegistrationCount;});
 releaseSession();await page.waitForTimeout(200);
 assert.equal(await page.evaluate(()=>window.fixtureRegistrationCount),beforeOffer);
 assert.equal(await page.locator('#incoming').isVisible(),true);
 await page.locator('#decline').click();
 // Disconnect during the bootstrap fetch cancels the stale restore.
 holdSession=true;releaseSession=undefined;
 await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
 for(let i=0;i<30&&!releaseSession;i++)await page.waitForTimeout(20);assert(releaseSession);
 const beforeDisconnect=await page.evaluate(()=>window.fixtureRegistrationCount);
 await page.locator('#disconnect').click();releaseSession();await page.waitForTimeout(200);
 assert.equal(await page.evaluate(()=>window.fixtureRegistrationCount),beforeDisconnect);
 assert.equal(await page.locator('#connectionStatus').textContent(),'已断开');
 await page.addInitScript(()=>Object.defineProperty(navigator,'userAgent',{value:'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1'}));
 await page.reload();await page.locator('.account').evaluate(node=>node.open=true);assert.equal(await page.locator('#notifications').isVisible(),true);assert.equal(await page.locator('#enableNotifications').isVisible(),false);
 assert.match(await page.locator('#notificationStatus').textContent(),/添加到主屏幕/);
 await page.addInitScript(()=>{const actual=window.matchMedia.bind(window);window.matchMedia=query=>query==='(display-mode: standalone)'?{matches:true}:actual(query);});
 await page.reload();await page.locator('.account').evaluate(node=>node.open=true);assert.equal(await page.locator('#enableNotifications').isVisible(),true);
 requireLogin=true;await page.context().clearCookies();await page.reload();
 await page.locator('#loginForm').waitFor({state:'visible'});await page.locator('#password').fill('offline-test-password');await page.locator('#signIn').click();
 await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接');
 assert.equal(await page.locator('#password').inputValue(),'');
 const cookie=(await page.context().cookies()).find(value=>value.name==='__Host-original-card');
 assert(cookie?.httpOnly && cookie?.secure && cookie.expires>Date.now()/1000+86400);
 assert.equal(await page.evaluate(()=>document.cookie.includes('__Host-original-card')),false);
 await page.reload();await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接');
 assert.equal(await page.locator('#loginForm').isVisible(),false);
 await page.setViewportSize({width:320,height:568});await page.emulateMedia({colorScheme:'dark'});
 await page.locator('#phoneTab').click();assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Phone overflows a 320px viewport');
 await page.locator('#smsTab').click();await page.locator('.message').first().click();assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Conversation overflows a 320px viewport');
 await page.screenshot({path:path.join(root,'ui-conversation-dark.png'),fullPage:true});
 await page.waitForFunction(()=>!document.querySelector('#refreshMessages').disabled);
 holdHistory=true;await page.locator('#refreshMessages').evaluate(node=>node.click());
 for(let i=0;i<30&&!releaseHistory;i++)await page.waitForTimeout(20);assert(releaseHistory);
 await page.locator('#backMessages').click();await page.locator('#smsCompose').waitFor({state:'hidden'});await page.locator('.account').evaluate(node=>node.open=true);await page.locator('#logout').click();
 await page.waitForFunction(()=>document.querySelector('#logout').hidden);
 releaseHistory();await page.waitForTimeout(200);
 assert.equal(await page.locator('#messageList .message').count(),0);
 assert.equal(await page.locator('#messageBubble .bubble').count(),0);
 assert.equal(await page.locator('#smsPhone').inputValue(),'');assert.equal(await page.locator('#smsText').inputValue(),'');
 assert.equal(await page.locator('#messageHeading').textContent(),'新信息');
 assert.deepEqual(errors,[]);console.log(JSON.stringify({pageSha256:createHash('sha256').update(fs.readFileSync(htmlPath)).digest('hex'),unifiedPhoneFirst:true,fullScreenCallUI:true,dialSizeStableWhileFirstKeyHeld:true,directPlaybackFallback:true,singleLocalOutputOnIPhone:true,remoteTrackSinkBugModeled:true,receiverPreselectedInGesture:true,liveSourceRouteResetRecovered:true,strictGestureRefreshDenialKeepsPlayback:true,liveSourceRebindTimeoutIsolated:true,earlyMediaUsesPreselectedReceiver:true,coldOutputDoesNotGatePlayback:true,lateAutomaticOutputIsolated:true,unknownOutputNotGuessed:true,singleAudibleOutputGraph:true,contextPendingFallback:true,playPendingFallback:true,unboundedCloseCannotBlockRecovery:true,lateStartupIsolated:true,outputGraphsReleased:true,mediaElementPlaybackAdvancing:true,manualOutputSwitchTimeoutRecovery:true,defaultReceiverPhysicalVerified:false,pageshowRestoresRingingControls:true,liquidGlassControls:true,thinReflectiveContour:true,clearGlassCenter:true,tabLensFollowsPointer:true,tabTapRestingPosition:true,tabPressFollowsAbsolutePosition:true,tabTapMotionMeasured:true,tabRapidReversalContinuous:true,tabMotionSamples:[earlyTabMotion,middleTabMotion,tabMotionFrames.at(-1)],tabDragCommitsOnRelease:true,tabDragCancelPreservesPage:true,tabDragReducedMotion:true,tabKeyboardNavigation:true,tabDragPreservesLivePeer:true,unfilteredTitles:true,opaqueViewportPinnedHeader:true,conversationTitlePageCentered:true,iconNavigationControls:true,rightSwipeFollowsFinger:true,cancelledSwipePreservesDraft:true,verticalScrollNotBackGesture:true,browserBackReturnsToInbox:true,smallerDialKeys:true,backspaceOutlineRemoved:true,noNumberPlaceholder:true,titleFilterDisabled:true,readOnlyDialNeverFocuses:true,explicitClipboardGestures:true,longZeroPlus:true,longDeleteClear:true,circularDialKeys:true,fullSizeBackspaceTarget:true,unavailableRowsNotFakeConversations:true,smsHeaderComposerFixedDuringScroll:true,smsComposerFitsKeyboardViewport:true,phoneViewportFits:true,keyPressMotionVerified:true,reducedMotionVerified:true,phoneWheelCannotScroll:true,accountMenuFits:true,devicePickerInAccountMenu:!process.env.VOICE_CHECK_HTML,clipboardPopoverAvoidsHeader:!process.env.VOICE_CHECK_HTML,clipboardPopoverAvoidsKeypad:!process.env.VOICE_CHECK_HTML,clipboardPromptHandoff:true,glassCallKeypad:true,testRunnerAudioSilenced:true,callKeypadFits:true,incomingFits:true,headerIdentityRemoved:true,groupedConversations:true,xiaomiSmsDeviceSeparated:!process.env.VOICE_CHECK_SKIP_XIAOMI_SMS,xiaomiCannotMisrouteReply:!process.env.VOICE_CHECK_SKIP_XIAOMI_SMS,actualOutgoingHistory:true,paginatedHistoryDeduplicated:true,paginationPreservesDraft:true,logoutClearsHistoryAndRejectsLateLoad:true,narrowDarkLayoutVerified:true,simThreadsSeparated:true,oldMessageSearchVerified:true,messageTextEscaped:true,tabSwitchPreservesLivePeer:true,callDurationVerified:true,offlineSmsSingleSubmission:true,readinessWaitsForRegistration:true,hiddenPageNeverClaimsCall:true,resumedPageUsesFreshContact:true,persistentCookieReloadVerified:true,loginFormPasswordCleared:true,iphoneHomeScreenGateVerified:true,notificationSubscribeUnsubscribeVerified:true,lateNotificationNoConnectVerified:true,disconnectedNotificationReconnectVerified:true,notificationFocusSingleReconnect:true,retiredTransportCallbacksIgnored:true,activeCallSurvivesNotification:true,incomingDuringBootstrapPreserved:true,disconnectCancelsBootstrap:true,noAutomaticAnswer:true,incomingCallerVerified:true,declineVerified:true,answerFailureRetryVerified:true,doubleAnswerRejected:true,callerCancelVerified:true,realPeerConnection:true,realSipJsMute:true,audibleRms:audible,mutedRms:muted,unmuteVerified:true,keypadKeys:12,rtpDtmf:['1','2','*','#'],cellularDtmfVerified:false,physicalMicrophoneRequests:0}));
}finally{await browser.close();}
