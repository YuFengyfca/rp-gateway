import fs from 'node:fs';import vm from 'node:vm';import assert from 'node:assert/strict';
const listeners={},shown=[],opened=[],messages=[],receipts=[];let existing,statusMode='active';
const context={URL,Date,Number,AbortController,setTimeout,clearTimeout,fetch:async(url,options)=>{
  receipts.push({url,options});
  if(url.endsWith('/receipt-status')) {
    if(statusMode==='offline')throw Error('offline');
    if(statusMode==='timeout')return new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>reject(Error('timeout')),{once:true}));
    return {ok:statusMode!=='denied',json:async()=>({callId:statusMode==='foreign'?'00000000-0000-4000-8000-000000000003':id,active:statusMode==='malformed'?'true':statusMode!=='ended'})};
  }
  return {ok:true};
},self:{location:{origin:'https://works.caufo.me'},addEventListener:(name,fn)=>listeners[name]=fn,skipWaiting:async()=>{},registration:{showNotification:async(...args)=>shown.push(args),getNotifications:async()=>[]},clients:{claim:async()=>{},matchAll:async()=>existing?[existing]:[],openWindow:async url=>opened.push(url)}}};
vm.runInNewContext(fs.readFileSync(new URL('./service-worker.js',import.meta.url),'utf8'),context);
const id='00000000-0000-4000-8000-000000000001';
const proof={id:'00000000-0000-4000-8000-000000000002',proof:'a'.repeat(64)};
async function event(name,data){let promise;listeners[name]({...data,waitUntil:p=>promise=p});await promise;}
await event('push',{data:{json:()=>({id,kind:'incoming',caller:'19057485769',simSlot:2,expiresAt:Date.now()+10000,receipt:proof})}});assert.equal(shown.at(-1)[0],'有来电');assert.equal(shown.at(-1)[1].body,'19057485769 · SIM 2');assert.equal(shown.at(-1)[1].actions.length,0);
await event('push',{data:{json:()=>({id,kind:'incoming',caller:'<script>',expiresAt:Date.now()-10000})}});assert.equal(shown.at(-1)[0],'来电已结束');assert.equal(shown.at(-1)[1].body,'未显示号码');
const shownBeforeInvalid=shown.length;
await event('push',{data:{json:()=>({id,kind:'sms',caller:'10010',expiresAt:Date.now()+10000})}});assert.equal(shown.length,shownBeforeInvalid);
await event('push',{data:{json:()=>({id:'not-a-call',kind:'incoming',caller:'10010',expiresAt:Date.now()+10000})}});assert.equal(shown.length,shownBeforeInvalid);
await event('notificationclick',{notification:{data:{id},close(){}}});assert.equal(opened[0],`https://works.caufo.me/call/#incoming=${id}`);
existing={url:'https://works.caufo.me/call/',focus:async()=>{},postMessage:v=>messages.push(v)};await event('notificationclick',{notification:{data:{id},close(){}}});assert.equal(opened.length,1);assert.equal(messages[0].id,id);
await event('notificationclick',{notification:{data:{id:'https://evil.test/'},close(){}}});assert.equal(messages.at(-1).id,null);
assert.equal(listeners.fetch,undefined);console.log('Notification worker: incoming/expired/safe caller/open/focus/untrusted ID/no cache pass; no real notifications sent.');

await event('push',{data:{json:()=>({id,kind:'incoming',caller:'10010',expiresAt:Date.now()+10000,receipt:proof})}});
assert.equal(JSON.parse(receipts.at(-1).options.body).phase,'presented');assert.equal(receipts.at(-1).options.credentials,'omit');
existing={url:'https://works.caufo.me/call/',focus:async()=>{throw Error('closed while focusing');}};
await event('notificationclick',{notification:{data:{id,receipt:proof},close(){}}});
assert.equal(opened.length,2);assert.equal(JSON.parse(receipts.at(-1).options.body).phase,'opened');
console.log('Per-delivery receipt and closed-window fallback pass; no owner credential used.');

const payload={id,kind:'incoming',caller:'10010',expiresAt:Date.now()+10000,receipt:proof};
for(const [device,label] of [['original','TYYH'],['xiaomi','MI'],['constructor',null],['unknown',null]]) {
 await event('push',{data:{json:()=>({...payload,device,simSlot:2})}});
 assert.equal(shown.at(-1)[1].body,'10010'+(label?' · '+label:'')+' · SIM 2');
}
statusMode='ended';await event('push',{data:{json:()=>payload}});
assert.equal(shown.at(-1)[0],'来电已结束');assert.equal(shown.at(-1)[1].actions.length,0);
for(const mode of ['foreign','malformed','denied','offline','timeout']) {
 statusMode=mode;await event('push',{data:{json:()=>payload}});
 assert.equal(shown.at(-1)[0],'有来电',mode);assert.equal(shown.at(-1)[1].body,'10010');
 assert.equal(shown.at(-1)[1].actions.length,0);
}
const statusRequest=receipts.find(x=>x.url.endsWith('/receipt-status'));
assert.equal(statusRequest.options.credentials,'omit');assert.equal(statusRequest.options.redirect,'error');
assert.equal(statusRequest.options.cache,'no-store');assert.deepEqual(JSON.parse(statusRequest.options.body),proof);
console.log('Delivery-time live/ended/mismatched/malformed/denied/offline/800ms-timeout checks passed; no real notifications sent.');

statusMode='active';
await event('push',{data:null,notification:{data:payload}});
assert.equal(shown.at(-1)[0],'有来电');
assert.equal(shown.at(-1)[1].data.id,id);
await event('push',{data:{json:()=>({...payload,web_push:8030,mutable:true,notification:{title:'来电提醒'}})}});
assert.equal(shown.at(-1)[0],'有来电');
const capabilities=[];
await event('message',{source:{url:'https://works.caufo.me/call/'},data:{type:'notification-capabilities'},ports:[{postMessage:value=>capabilities.push(value)}]});
assert.equal(capabilities.length,1);assert.equal(capabilities[0].declarative,true);
await event('message',{source:{url:'https://evil.test/'},data:{type:'notification-capabilities'},ports:[{postMessage:value=>capabilities.push(value)}]});
assert.equal(capabilities.length,1);
console.log('Legacy JSON, declarative null-data event and same-origin capability acknowledgement pass.');

const html=fs.readFileSync(new URL('./index.html',import.meta.url),'utf8');
const begin=html.indexOf('async function notificationSubscription('),end=html.indexOf('    if(notificationsSupported',begin);
assert(begin>0 && end>begin);
const helperContext={MessageChannel,setTimeout,clearTimeout};vm.createContext(helperContext);
vm.runInContext(html.slice(begin,end),helperContext);
const subscription={toJSON:()=>({endpoint:'https://web.push.apple.com/fixture',keys:{auth:'fixture'}})};
let port;
const registration={active:{postMessage(message,ports){assert.equal(message.type,'notification-capabilities');port=ports[0];port.postMessage({type:'notification-capabilities',declarative:true});}}};
const negotiated=await helperContext.notificationSubscription(registration,subscription);
assert.equal(negotiated.declarative,true);
assert.equal((await helperContext.notificationSubscription({active:null},subscription)).declarative,undefined);
assert.equal((await helperContext.notificationSubscription({active:{postMessage(){throw Error('stopped');}}},subscription)).declarative,undefined);
assert.equal((await helperContext.notificationSubscription({active:{postMessage(){}}},subscription)).declarative,undefined);
assert.equal((await helperContext.notificationSubscription({active:{postMessage(message,ports){ports[0].postMessage({type:'wrong',declarative:true});}}},subscription)).declarative,undefined);
console.log('Real MessageChannel handshake, missing/old/stopped worker and timeout preserve legacy subscription.');

const writeBegin=html.indexOf('function notificationWrite('),writeEnd=html.indexOf('    async function notificationSubscription(',writeBegin);
assert(writeBegin>0 && writeEnd>writeBegin);
let releaseWrite;const writes=[];
const writeContext={notificationGeneration:1,notificationMutation:Promise.resolve(),callAPI:async(path,body)=>{
 writes.push({path,body});if(body?.hold)await new Promise(resolve=>releaseWrite=resolve);return {ok:true};
}};vm.createContext(writeContext);vm.runInContext(html.slice(writeBegin,writeEnd),writeContext);
const held=writeContext.notificationWrite('subscribe',{hold:true},1);
while(!releaseWrite)await new Promise(resolve=>setTimeout(resolve,0));
const stale=writeContext.notificationWrite('subscribe',{stale:true},1);
writeContext.notificationGeneration=2;
const off=writeContext.notificationWrite('unsubscribe',{});
releaseWrite();await Promise.all([held,stale,off]);
assert.deepEqual(writes.map(x=>x.path),['subscribe','unsubscribe']);
console.log('Queued obsolete automatic subscription skipped; explicit unsubscribe remains ordered.');

for(const [title,options] of shown){assert(!/点击|点此|接听|打开/.test(title+options.body));assert(!(options.actions||[]).length);}
console.log("Notification copy contains only call status, caller and observed SIM; no action prompts.");
