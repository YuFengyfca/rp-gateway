// Executes the real page script with an isolated DOM and fake transport.
// No browser, real HTTP request, SIM, SMS or private credential is used.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(`${__dirname}/sms_dashboard.py`, 'utf8');
const script = source.split('<script nonce="__NONCE__">')[1].split('</script>')[0];
const id = '00000000-0000-4000-8000-000000000001';
const tick = () => new Promise(resolve => setImmediate(resolve));

function page({prior = null, response = {phase:'accepted', recipient_state:'Delivered'}, status = response,
               statusCode = 200, missing = false, delay = false} = {}) {
  const nodes = new Map();
  const element = key => {
    if (!nodes.has(key)) nodes.set(key, {value: key === 'sim' ? '1' : '', disabled:false,
      hidden:false, textContent:'', focus(){}, setAttribute(){}, append(){}, replaceChildren(){}});
    return nodes.get(key);
  };
  const storage = new Map(prior ? [['smsRequestId', prior]] : []);
  const calls = []; const timers = [];
  let release;
  const paused = new Promise(resolve => release = resolve);
  const context = vm.createContext({
    document:{getElementById:element, createElement:element},
    localStorage:{getItem:key=>storage.get(key)||null, setItem:(key,value)=>storage.set(key,value), removeItem:key=>storage.delete(key)},
    setTimeout:fn=>{timers.push(fn);return timers.length;}, clearTimeout(){},
    fetch:async (path, options={})=>{
      calls.push({path,...options});
      if(delay && path === 'api/new-id') await paused;
      let value = {};
      let code = 200;
      if(path === 'api/inbox') value=[];
      else if(path === 'api/health') value={gateway_mode:'private',platform_health:'pass'};
      else if(path === 'api/new-id') value={id};
      else if(path === 'api/send') value=response;
      else if(path.startsWith('api/status/')) {value=status; code=statusCode;
        if(code!==200) value={error:'withheld',not_submitted:missing};}
      else throw Error('Unexpected endpoint');
      return {ok:code===200,status:code,json:async()=>value};
    }
  });
  vm.runInContext(script,context);
  return {element,storage,calls,timers,release,
    fill(){element('phone').value='138 0000 0000';element('text').value='测试';},
    send(){return element('send').onsubmit({preventDefault(){}});}};
}

(async()=>{
  let p=page(); await tick();
  assert.equal(p.element('sendButton').disabled,false);
  p.fill(); await p.send();
  const sends=p.calls.filter(c=>c.path==='api/send');
  assert.equal(sends.length,1);
  assert.equal(JSON.parse(sends[0].body).phone,'+8613800000000');
  assert.equal(p.element('sendButton').disabled,false);
  assert.equal(p.element('sendResult').textContent,'已送达');
  assert.equal(p.element('text').value,'');
  console.log('PASS normal number, send, delivery, compose unlocked');

  p=page({delay:true}); await tick();p.fill();
  const first=p.send();await p.send();p.release();await first;
  assert.equal(p.calls.filter(c=>c.path==='api/send').length,1);
  console.log('PASS repeated clicks submit once');

  for(const state of ['Sent','Delivered','Failed','Cancelled']) {
    p=page({prior:id,status:{phase:'observed',recipient_state:state}});await tick();
    assert.equal(p.element('sendButton').disabled,false);
    assert.equal(p.storage.get('smsRequestId'),undefined);
    assert.equal(p.calls.filter(c=>c.path==='api/send').length,0);
  }
  console.log('PASS finished stored requests unlock without sending');

  p=page({prior:id,statusCode:404,missing:true});await tick();
  assert.equal(p.element('sendButton').disabled,false);
  p=page({prior:id,statusCode:404});await tick();
  assert.equal(p.element('sendButton').disabled,false);
  assert.equal(p.storage.get('smsRequestId'),id);
  p.fill(); await p.send();
  assert.equal(p.calls.filter(c=>c.path==='api/send').length,1);
  assert.equal(p.storage.get('smsPreviousRequestId'),id);
  console.log('PASS uncertain prior request does not block a new send');

  p=page({prior:id,statusCode:404});await tick();
  assert.equal(p.element('newRequest').hidden,false);
  assert.equal(p.element('sendButton').disabled,false);
  p.element('text').value='old uncertain message';
  p.element('newRequest').onclick();
  assert.equal(p.element('sendButton').disabled,false);
  assert.equal(p.element('text').value,'');
  assert.equal(p.calls.filter(c=>c.path==='api/send').length,0);
  console.log('PASS uncertain request offers a fresh empty composer without resending');

  p=page({response:{phase:'unknown'},status:{phase:'observed',recipient_state:'Sent'}});await tick();p.fill();await p.send();
  assert.equal(p.element('sendButton').disabled,true);
  await p.timers.at(-1)();
  assert.equal(p.element('sendButton').disabled,false);
  assert.equal(p.calls.filter(c=>c.path==='api/send').length,1);
  console.log('PASS unknown results resolve by GET only');

  p=page();await tick();p.element('phone').value='not a phone';p.element('text').value='x';await p.send();
  assert.equal(p.calls.filter(c=>c.path==='api/new-id'||c.path==='api/send').length,0);
  assert.equal(p.element('sendButton').disabled,false);
  console.log('PASS invalid input does not lock or submit');
})().catch(error=>{console.error(error);process.exitCode=1;});
