import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {randomUUID} from 'node:crypto';

// Real page connection handlers, with transport callbacks controlled explicitly.
// REGISTER submission deliberately does not manufacture onRegistered.
const page=fs.readFileSync(new URL('../rp/index.html',import.meta.url),'utf8');
function section(start,end){const a=page.indexOf(start),b=page.indexOf(end,a);assert(a>=0&&b>a);return page.slice(a,b);}
const flush=async()=>{for(let i=0;i<20;i++)await Promise.resolve();};
function harness(){
  const elements=new Map(),timers=new Map(),clients=[],events={};let timerID=0,fetches=0,ready=0;
  const $=id=>{if(!elements.has(id))elements.set(id,{hidden:false,disabled:false,textContent:'',value:''});return elements.get(id);};
  const state={user:undefined,registrationTimer:undefined,reconnectTimer:undefined,reconnectAttempt:0,reconnectEnabled:true,
    restorePromise:undefined,restoreController:undefined,connectionEpoch:0,logoutInProgress:false,ringContext:undefined,
    messagePollingSuspended:false,clientContact:undefined,clientIceStates:new WeakMap(),domain:'fixture.invalid',ws:'wss://fixture.invalid/ws',
    AbortController,crypto:{randomUUID},$,
    document:{visibilityState:'visible',body:{dataset:{}}},navigator:{onLine:true},window:{addEventListener:(name,listener)=>{events[name]=listener;}},
    localStorage:{removeItem(){}},checkedIceConfiguration:()=>({servers:[],expires:0}),UserAgent:{makeURI:value=>value},
    setTimeout:(callback,delay)=>{const id=++timerID;timers.set(id,{delay,callback:()=>{timers.delete(id);callback();}});return id;},clearTimeout:id=>timers.delete(id),
    setConnection:value=>{$('connectionStatus').textContent=value;},setLogin:value=>{$('loginStatus').textContent=value;},
    setStatus(){},showCall(){},stopIncomingWatch(){},stopMessagePolling(){},stopDeviceStatusRefresh(){},closeClientIce(){},
    resetCallControls(){},scheduleMessagePolling(){},scheduleDeviceStatusRefresh(){},maintainClientIce(){},stopRinging(){},
    routeCallOutput(){},refreshDeviceStatus(){},loadMessages(){},prepareRinger(){},syncNotificationSubscription:async()=>{},
    restoreCallView:()=>!!state.user?.session&&state.user.session.state!=='Terminated',watchIncoming:()=>{ready++;},
    fetch:async()=>{fetches++;return {ok:state.httpStatus===200,status:state.httpStatus,json:async()=>({username:'remote',password:'a'.repeat(32)})};},httpStatus:200};
  state.SimpleUser=class{
    constructor(ws,options){this.delegate=options.delegate;this.connected=false;this.session=undefined;this.sessionManager={setupRemoteMedia(){}};clients.push(this);}
    async connect(){this.connected=true;this.delegate.onServerConnect();}
    isConnected(){return this.connected;}
    async register(options){this.registerOptions=options;}
    async disconnect(){this.connected=false;this.disconnects=(this.disconnects||0)+1;this.delegate.onServerDisconnect();this.delegate.onUnregistered();}
    confirm(){this.delegate.onRegistered();}
    drop(){this.connected=false;this.delegate.onServerDisconnect();}
  };
  vm.createContext(state);
  vm.runInContext(section('    function cancelReconnect()', "    $('connect').onclick")+
    section("    $('connect').onclick", "    $('loginForm').onsubmit")+
    section("    $('disconnect').onclick", '    async function incomingCommand(')+
    section('    async function resumeIncoming()', '    function notificationKey('),state);
  return {state,$,clients,timers,events,get fetches(){return fetches;},get ready(){return ready;},
    async fire(delay){const timer=[...timers.values()].find(value=>value.delay===delay);assert(timer,`missing ${delay}ms timer`);timer.callback();await flush();},
    delays:()=>[...timers.values()].map(timer=>timer.delay)};
}

test('only the actual registration callback marks the phone ready; timeout retries with a new owned client',async()=>{
  const h=harness(),s=h.state;
  const first=s.restorePhone();assert.equal(s.restorePhone(),first,'overlapping restore events share one request');await first;
  const retired=h.clients[0];assert.notEqual(h.$('connectionStatus').textContent,'已连接');assert.equal(h.ready,0);
  await h.fire(15000);assert.equal(retired.disconnects,1);assert(h.delays().includes(1000));
  await h.fire(1000);assert.equal(h.clients.length,2);
  h.clients[1].confirm();assert.equal(h.$('connectionStatus').textContent,'已连接');assert.equal(h.ready,1);
  assert.equal(h.delays().filter(delay=>delay===15000||delay<=30000).length,0);
  retired.delegate.onServerDisconnect();retired.delegate.onUnregistered();retired.confirm();
  assert.equal(h.$('connectionStatus').textContent,'已连接');assert.equal(h.ready,1);
});

test('transient HTTP failures continue with capped backoff and stop once registration succeeds',async()=>{
  const h=harness(),s=h.state;s.httpStatus=503;h.$('logout').hidden=true;
  await s.restorePhone();
  for(const delay of [1000,2000,4000,8000,16000,30000,30000])await h.fire(delay);
  assert.equal(h.fetches,8);assert(h.delays().includes(30000));
  s.httpStatus=200;await h.fire(30000);h.clients[0].confirm();
  assert.equal(s.reconnectAttempt,0);assert.equal(h.delays().length,0);
});

test('manual disconnect is respected by visibility, online and direct restore; explicit connect resumes it',async()=>{
  const h=harness(),s=h.state;await s.restorePhone();h.clients[0].confirm();
  h.$('disconnect').onclick();await flush();
  await s.resumeIncoming();h.events.online();await s.restorePhone();await flush();
  assert.equal(h.fetches,1);assert.equal(h.clients.length,1);assert.equal(h.delays().length,0);
  await h.$('connect').onclick();assert.equal(h.fetches,2);h.clients[1].confirm();
  assert.equal(h.$('connectionStatus').textContent,'已连接');
});

test('a retry scheduled in the foreground cannot connect after the page becomes hidden',async()=>{
  const h=harness(),s=h.state;s.httpStatus=503;
  await s.restorePhone();s.document.visibilityState='hidden';await h.fire(1000);
  assert.equal(h.fetches,1);assert.equal(h.clients.length,0);
  s.httpStatus=200;s.document.visibilityState='visible';s.standalone=false;
  await s.resumeIncoming();assert.equal(h.fetches,2);h.clients[0].confirm();
  assert.equal(h.$('connectionStatus').textContent,'已连接');
});

test('authentication rejection stops retries while a temporary SIP rejection schedules recovery',async()=>{
  for(const code of [403,503]){
    const h=harness(),s=h.state;await s.restorePhone();
    h.clients[0].registerOptions.requestDelegate.onReject({message:{statusCode:code}});await flush();
    assert.equal(s.reconnectEnabled,code===503);
    assert.equal(h.delays().includes(1000),code===503);
  }
});

test('automatic recovery does not replace a live call and resumes after that call ends',async()=>{
  const h=harness(),s=h.state;await s.restorePhone();const client=h.clients[0];client.confirm();
  client.session={state:'Established'};client.drop();h.events.online();await s.restorePhone();
  assert.equal(h.fetches,1);assert.equal(s.user,client);assert.equal(client.disconnects,undefined);assert.equal(h.delays().length,0);
  client.session=undefined;client.delegate.onCallHangup();assert(h.delays().includes(1000));
  await h.fire(1000);assert.equal(h.clients.length,2);
});
