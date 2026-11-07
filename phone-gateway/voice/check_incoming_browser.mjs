// Real page/SIP.js over verified WSS to the owned isolated Asterisk lab.
// Lab tokens arrive only on stdin. No production registration, SIM, microphone,
// notification or audio file. This is Chromium evidence, not iPhone acceptance.
import fs from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
const {chromium}=createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
let input='';for await(const chunk of process.stdin)input+=chunk;
const config=JSON.parse(input),origin='https://works.caufo.me:18443';
assert(/^[0-9a-f]{64}$/.test(config.sessionToken));assert(/^[0-9a-f]{48}$/.test(config.controlToken));
const root=path.dirname(fileURLToPath(import.meta.url)),html=config.pageBase64?Buffer.from(config.pageBase64,'base64'):fs.readFileSync(path.join(root,'index.html'));
let browser,passed=false,closing=false;
const errors=[],requests=[],signalling=[];
const started=performance.now(),timing=[];
async function control(action,data={}){
 const response=await fetch('http://127.0.0.1:18444/lab/'+action,{method:'POST',headers:{'X-Lab-Token':config.controlToken,'Content-Type':'application/json'},body:JSON.stringify(data)});
 assert.equal(response.status,200);return response.json();
}
const timer=setTimeout(()=>browser?.close().catch(()=>{}),55000);
try{
 browser=await chromium.launch({headless:true,executablePath:'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
  args:['--host-resolver-rules=MAP works.caufo.me 127.0.0.1','--no-proxy-server','--autoplay-policy=no-user-gesture-required']});
 const context=await browser.newContext({viewport:{width:390,height:844}});
 await context.grantPermissions(['local-network-access'],{origin});
 await context.addCookies([{name:'__Host-original-card',value:config.sessionToken,url:origin,secure:true,httpOnly:true,sameSite:'Strict'}]);
 await context.addInitScript(()=>{
  window.hardwareMediaRequests=0;
  navigator.mediaDevices.getUserMedia=async()=>{window.hardwareMediaRequests++;throw Error('Hardware media forbidden');};
  const Original=AudioContext;window.AudioContext=class extends Original{constructor(options={}){super({...options,sinkId:{type:'none'}});}};
  delete window.PushManager;
  Object.defineProperty(navigator,'serviceWorker',{value:undefined,configurable:true});
 });
 await context.route(origin+'/**',async route=>{
  const request=route.request(),url=new URL(request.url());
  if(url.pathname.startsWith('/sms/api/calls/')){
   try{
   const requestHeaders=await request.allHeaders();
   const headers={'X-Forwarded-Proto':'https','X-Phone-Gateway':'1','Origin':origin,'Cookie':requestHeaders.cookie||''};
   if(request.method()==='POST')headers['Content-Type']='application/json';
   const response=await fetch('http://127.0.0.1:18444/'+url.pathname.slice('/sms/api/calls/'.length),
      {method:request.method(),headers,body:request.postData()||undefined});
   requests.push({path:url.pathname,method:request.method(),status:response.status});
   return route.fulfill({status:response.status,contentType:'application/json',body:await response.text()});
   }catch(error){
    if(!closing&&!request.frame().page().isClosed())errors.push('API bridge: '+String(error.name));
    return route.abort().catch(()=>{});
   }
  }
  if(url.pathname==='/call/'||url.pathname==='/call/index.html')return route.fulfill({contentType:'text/html',body:html});
  const file=path.resolve(root,decodeURIComponent(url.pathname.replace(/^\/call\//,'')));
  if(url.pathname.startsWith('/call/')&&file.startsWith(root+path.sep)&&fs.existsSync(file)&&fs.statSync(file).isFile()){
   return route.fulfill({contentType:file.endsWith('.js')?'text/javascript':file.endsWith('.json')?'application/json':'image/svg+xml',body:fs.readFileSync(file)});
  }
  return route.abort();
 });
 const open=async()=>{
  timing.push({step:'open',ms:Math.round(performance.now()-started)});
  const page=await context.newPage();page.on('pageerror',error=>errors.push(error.message.replaceAll(config.sessionToken,'[withheld]').replaceAll(config.controlToken,'[withheld]')));
  const diagnostic=await context.newCDPSession(page);
  await diagnostic.send('Network.enable');
  diagnostic.on('Network.webSocketFrameError',event=>signalling.push({webSocketError:event.errorMessage,ms:Math.round(performance.now()-started)}));
  page.on('websocket',ws=>{
   ws.on('framesent',event=>{const text=String(event.payload);signalling.push({sent:text.split('\r\n')[0],contact:text.match(/^Contact: (.*)$/mi)?.[1]});});
   ws.on('framereceived',event=>{const text=String(event.payload);signalling.push({received:text.split('\r\n')[0],contact:text.match(/^Contact: (.*)$/mi)?.[1],source:text.startsWith('INVITE ')?{device:text.match(/^X-GSM-Device:\s*([^\r\n]+)/mi)?.[1],sim:text.match(/^X-GSM-SIM:\s*([^\r\n]+)/mi)?.[1]}:undefined});});
   ws.on('socketerror',error=>signalling.push({socketError:String(error).slice(0,180)}));
  });
  await page.goto(origin+'/call/');await page.locator('#connect').click();
  try{await page.waitForFunction(()=>document.querySelector('#connectionStatus').textContent==='已连接',undefined,{timeout:12000});}
  catch(error){throw Error('Registration incomplete: '+JSON.stringify({ui:await page.locator('#loginStatus').textContent(),connection:await page.locator('#connectionStatus').textContent(),errors,timing,elapsedMs:Math.round(performance.now()-started),requests,signalling:signalling.slice(-12)}));}
  await page.locator('[data-call-device="'+(config.expectedDevice==='original'?'xiaomi':'original')+'"]').click();
  return page;
 };
 const old=await open();
 await control('start');
 try{await old.locator('#incoming').waitFor({state:'visible',timeout:10000});}
 catch(error){throw Error('First incoming missing: '+JSON.stringify({errors,ui:await old.evaluate(()=>({status:document.querySelector('#callStatus').textContent,view:document.body.dataset.callView,hidden:document.querySelector('#incoming').hidden})),requests,signalling:signalling.slice(-8)}));}
 assert.equal(await old.locator('#caller').textContent(),'10010');
 const expectedSource=(config.expectedDevice==='original'?'TYYH':'MI')+' · SIM '+config.expectedSim+' · 来电';
 assert.equal(await old.locator('#incomingSource').textContent(),expectedSource,JSON.stringify(signalling.slice(-6)));
 assert.equal(await old.locator('#answer').isEnabled(),true);
 assert.equal(await old.evaluate(()=>window.hardwareMediaRequests),0);
 const closedAt=Date.now();await old.close();assert(old.isClosed());
 timing.push({step:'old-closed',ms:Math.round(performance.now()-started)});
 const reopened=await open();
 try{await reopened.locator('#incoming').waitFor({state:'visible',timeout:10000});}
 catch(error){throw Error('Reopened incoming missing: '+JSON.stringify({requests,signalling:signalling.slice(-12)}));}
 assert.equal(await reopened.locator('#caller').textContent(),'10010');
 assert.equal(await reopened.locator('#incomingSource').textContent(),expectedSource);
 assert.equal(await reopened.locator('#answer').isEnabled(),true);
 assert.equal(await reopened.locator('#decline').isEnabled(),true);
 assert.equal(await reopened.evaluate(()=>document.body.dataset.callView),'ringing');
 assert.equal(await reopened.evaluate(()=>window.hardwareMediaRequests),0);
 const restoredAfterCloseMs=Date.now()-closedAt;
 await reopened.screenshot({path:path.join(root,'ui-recovered-incoming.png')});
 await reopened.locator('#decline').click();await reopened.locator('#incoming').waitFor({state:'hidden'});
 assert.equal(await reopened.locator('#connectionStatus').textContent(),'已连接');
 assert.deepEqual(errors,[]);assert(requests.filter(r=>r.path.endsWith('/session')&&r.status===200).length===2);
 assert(requests.filter(r=>r.path.endsWith('/ready')&&r.status===200).length>=2);
 passed=true;
 console.log(JSON.stringify({passed:true,pageSha256:createHash('sha256').update(html).digest('hex'),realSipJs:true,verifiedWss:true,
   oldPageDestroyed:true,newDocumentIncomingControlsRestored:true,callerPreserved:true,manualDeclineWorks:true,
   restoredAfterCloseMs,sourceDevice:config.expectedDevice,sourceSim:config.expectedSim,sourcePreservedAcrossReopen:true,
   sessionRestores:2,hardwareMediaRequests:0,cellularCalls:0,notifications:0,iphoneRuntimeVerified:false}));
}catch(error){
 console.error('Owned browser reopening check failed: '+String(error?.name)+': '+String(error?.message).replaceAll(config.sessionToken,'[withheld]').replaceAll(config.controlToken,'[withheld]').slice(0,1800));
 process.exitCode=1;
}finally{
 clearTimeout(timer);closing=true;await browser?.close();
 await control('finish',{passed}).catch(()=>{});
}
