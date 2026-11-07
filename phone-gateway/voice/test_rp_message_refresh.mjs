import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

// Execute the page's real refresh and logout functions with deferred network
// responses and a controlled clock. No credentials, SMS or push are sent.
const page=fs.readFileSync(new URL('../rp/index.html',import.meta.url),'utf8');
function section(start,end){
  const from=page.indexOf(start),to=page.indexOf(end,from);
  assert(from>=0&&to>from);
  return page.slice(from,to);
}
const row=(digit,direction='incoming')=>({id:digit.repeat(64),threadKey:'f'.repeat(64),direction,
  sender:'10010',contentPreview:`message ${digit}`,contentAvailable:true,createdAt:'2026-10-29T12:00:00Z',device:'original',simNumber:1});
const response=(items,nextCursor=null)=>({items,nextCursor});
function deferred(){let resolve,reject;const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});return {promise,resolve,reject};}
function harness(){
  const elements=new Map(),timers=new Map(),requests=[],deviceRequests=[],draws=[];
  let timerID=0,renders=0,unread=false;
  const $=id=>{
    if(!elements.has(id))elements.set(id,{hidden:false,disabled:false,textContent:'',value:'',scrollTop:0,style:{},replaceChildren(){}});
    return elements.get(id);
  };
  const logout=deferred();
  const context={$,AbortController,document:{visibilityState:'visible',body:{dataset:{panel:'phone'},classList:{remove(){}}}},navigator:{onLine:true},
    setTimeout:(callback,delay)=>{const id=++timerID;timers.set(id,{callback:()=>{timers.delete(id);return callback();},delay});return id;},clearTimeout:id=>timers.delete(id),
    smsAPI:(...args)=>{const result=deferred();requests.push({...result,args});return result.promise;},
    callAPI:(...args)=>{const result=deferred();deviceRequests.push({...result,args});return result.promise;},
    renderMessages:()=>{renders++;$('messageScroll').scrollTop=0;},renderConversation:()=>{},renderDeviceStatus:value=>draws.push(value),
    setSmsUnread:value=>{unread=value;},clearBackPreview(){},stopIncomingWatch(){},setLogin(){},setStatus(){},
    resetConnection:async()=>{},notificationWrite:()=>logout.promise,notificationRegistration:undefined,
    notificationGeneration:0,connectionEpoch:0,restoreController:undefined,logoutInProgress:false,reconnectEnabled:true,cancelReconnect(){},scheduleReconnect(){},
    deviceStatusTimer:undefined,deviceStatusController:undefined,deviceStatusGeneration:0,
    user:undefined,messagePollingSuspended:false,messagePollTimer:undefined,historyGeneration:0,historyController:undefined,
    historyCursor:null,activeConversation:undefined,messageRows:[],knownMessageIDs:new Set(),messagesPrimed:false};
  vm.createContext(context);
  vm.runInContext(section('    function deviceStatusAllowed()', '    async function callAPI(')+
    section('    function stopMessagePolling()', '    function renderConversation(')+
    section('    async function loadMessages(', '    function clearBackPreview(')+
    section("    $('logout').onclick=async()=>{",'    // The native component supplies'),context);
  return {context,$,requests,deviceRequests,draws,timers,logout,get renders(){return renders;},get unread(){return unread;},
    async load(result,append=false,background=true){const work=context.loadMessages(append,background);requests.at(-1).resolve(result);await work;}};
}

test('idle authenticated pages and open conversations refresh without a SIP call; hidden/offline/logged-out pages do not',async()=>{
  const h=harness(),s=h.context;
  h.$('smsCompose').hidden=false;
  s.scheduleMessagePolling();
  const poll=[...h.timers.values()].find(timer=>timer.delay===20000);
  assert(poll,'idle page must schedule a refresh');
  poll.callback();
  assert.equal(h.requests.length,1);
  await s.loadMessages(false,true);
  assert.equal(h.requests.length,1,'an in-flight request is shared rather than duplicated');
  h.requests[0].resolve(response([]));await Promise.resolve();await Promise.resolve();
  for(const change of [()=>{s.document.visibilityState='hidden';},()=>{s.document.visibilityState='visible';s.navigator.onLine=false;},
    ()=>{s.navigator.onLine=true;s.messagePollingSuspended=true;},()=>{s.messagePollingSuspended=false;h.$('logout').hidden=true;},
    ()=>{h.$('logout').hidden=false;s.user={session:{state:'Established'}};}]){
    change();s.scheduleMessagePolling();assert.equal([...h.timers.values()].filter(t=>t.delay===20000).length,0);
  }
});

test('newest-page refresh preserves older pages, pagination, draft and scroll; unchanged data does not redraw',async()=>{
  const h=harness(),s=h.context;
  await h.load(response([row('a')],'older-1'));
  await h.load(response([row('b')],'older-2'),true,false);
  h.$('smsText').value='unsent draft';h.$('smsPhone').value='10010';h.$('messageScroll').scrollTop=187;
  await h.load(response([row('c'),row('a')],'new-page-cursor'));
  assert.deepEqual(Array.from(s.messageRows,r=>r.id),['a'.repeat(64),'b'.repeat(64),'c'.repeat(64)]);
  assert.equal(s.historyCursor,'older-2');assert.equal(h.$('smsText').value,'unsent draft');
  assert.equal(h.$('smsPhone').value,'10010');assert.equal(h.$('messageScroll').scrollTop,187);
  assert.equal(h.unread,true);
  const rendered=h.renders;
  await h.load(response([row('c'),row('a')],'ignored-new-cursor'));
  assert.equal(h.renders,rendered,'an identical poll must not replay message animations');
});

test('loading old SMS does not create a new-message indicator',async()=>{
  const h=harness();
  await h.load(response([row('a')],'older'));
  await h.load(response([row('b')]),true,false);
  assert.equal(h.unread,false);
});

test('logout invalidates a pending history response before waiting for the server',async()=>{
  const h=harness(),s=h.context;
  await h.load(response([row('a')]));
  const stale=s.loadMessages(false,true),request=h.requests.at(-1);
  const closing=h.$('logout').onclick();
  assert.equal(s.messagePollingSuspended,true);assert.equal(s.logoutInProgress,true);
  assert.equal(request.args[2].aborted,true);
  request.resolve(response([row('c')]));await stale;
  assert.deepEqual(Array.from(s.messageRows,r=>r.id),['a'.repeat(64)]);
  h.logout.resolve({ok:true});await closing;
  assert.equal(s.messageRows.length,0);assert.equal(h.$('logout').hidden,true);assert.equal(s.logoutInProgress,false);
  assert.equal([...h.timers.values()].filter(t=>t.delay===20000).length,0);
});

test('an expired web session clears history and stops refresh; device responses cannot cross cancellation',async()=>{
  const h=harness(),s=h.context;
  await h.load(response([row('a')]));
  const work=s.loadMessages(false,true),error=Error('expired');error.status=401;
  h.requests.at(-1).reject(error);await work;
  assert.equal(s.messageRows.length,0);assert.equal(s.messagePollingSuspended,true);
  assert.equal([...h.timers.values()].filter(t=>t.delay===20000).length,0);
  s.messagePollingSuspended=false;h.$('logout').hidden=false;
  const old=s.refreshDeviceStatus();
  assert.equal(h.deviceRequests.length,1,'device checks also work without a call');
  s.stopDeviceStatusRefresh();
  const current=s.refreshDeviceStatus();
  h.deviceRequests[0].resolve({original:'offline'});await old;
  assert.equal(h.draws.length,0);
  h.deviceRequests[1].resolve({original:'online'});await current;
  assert.deepEqual(h.draws,[{original:'online'}]);
  assert.equal([...h.timers.values()].filter(t=>t.delay===30000).length,1);
});
