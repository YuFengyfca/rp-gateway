'use strict';
// This worker handles notifications only. Never cache credentials, pages, SIP,
// microphone data or media, and never answer from a background notification.
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
const callID = value => typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
async function receipt(value,phase) {
  if(!callID(value?.id) || !/^[0-9a-f]{64}$/.test(value?.proof || ''))return;
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),4000);
  try{await fetch('/rp/sms/api/calls/receipt',{method:'POST',credentials:'omit',redirect:'error',cache:'no-store',signal:controller.signal,
    headers:{'Content-Type':'application/json','X-Phone-Gateway':'1'},body:JSON.stringify({...value,phase})});}
  catch(_){}finally{clearTimeout(timer);}
}
async function currentCall(value) {
  const proof=value.receipt;
  if(!callID(proof?.id) || !/^[0-9a-f]{64}$/.test(proof?.proof || ''))return null;
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),800);
  try {
    const response=await fetch('/rp/sms/api/calls/receipt-status',{method:'POST',credentials:'omit',redirect:'error',cache:'no-store',signal:controller.signal,
      headers:{'Content-Type':'application/json','X-Phone-Gateway':'1'},body:JSON.stringify(proof)});
    if(!response.ok)return null;
    const status=await response.json();
    return status.callId===value.id && typeof status.active==='boolean'?status.active:null;
  }catch(_){return null;}finally{clearTimeout(timer);}
}
self.addEventListener('push', event => {
  event.waitUntil((async () => {
    let value;try { value = event.data?event.data.json():event.notification?.data; } catch (_) { value = {}; }
    if(!value || typeof value!=='object' || Array.isArray(value))value={};
    // Only an authenticated incoming-call payload may create a notification.
    // SMS and malformed/legacy events stay in history (or are discarded) so
    // they cannot be mistaken for a call with an unknown number.
    if(value.kind!=='incoming' || !callID(value.id)) return;
    const pending=Number.isFinite(value.expiresAt) && value.expiresAt>Date.now();
    const active=pending?await currentCall(value):false;
    const sim=Number.isInteger(value.simSlot)&&[1,2].includes(value.simSlot)?` · SIM ${value.simSlot}`:'';
    const device=value.device==='original'?'TYYH':value.device==='xiaomi'?'MI':undefined;
    const caller=/^\+?[0-9]{3,15}$/.test(value.caller || '')?value.caller:'未显示号码';
    await self.registration.showNotification(active===false?'来电已结束':'有来电', {
      body:caller+(typeof device==='string'?' · '+device:'')+sim,tag:`original-card-${value.id}`,
      icon:'/rp/icon.svg',data:{id:value.id,receipt:value.receipt},timestamp:Date.now(),renotify:false,
      requireInteraction:active===true,actions:[]
    });
    // Promise resolution confirms a system display request, not that a person
    // saw the alert (Focus/notification settings can still suppress it).
    await receipt(value.receipt,'presented');
  })());
});
self.addEventListener('notificationclick', event => {
  const data=event.notification.data||{},id=data.id;event.notification.close();
  event.waitUntil((async () => {
    const acknowledgement=receipt(data.receipt,'opened');
    const url=new URL('/rp/',self.location.origin);if(callID(id))url.hash=`incoming=${id}`;
    const windows=await self.clients.matchAll({type:'window',includeUncontrolled:true});
    const existing=windows.find(client=>new URL(client.url).origin===url.origin && new URL(client.url).pathname==='/rp/');
    if(existing){try{await existing.focus();existing.postMessage({type:'incoming-notification',id:callID(id)?id:null});await acknowledgement;return;}catch(_){}}
    await self.clients.openWindow(url.href);await acknowledgement;
  })());
});
self.addEventListener('message', event => {
  if(event.source?.url && new URL(event.source.url).origin===self.location.origin && event.data?.type==='notification-capabilities') {
    event.ports?.[0]?.postMessage({type:'notification-capabilities',declarative:true});return;
  }
  if(event.source?.url && new URL(event.source.url).origin===self.location.origin && event.data?.type==='clear-call-notifications') {
    event.waitUntil(self.registration.getNotifications().then(items=>{for(const item of items)item.close();}));
  }
});
