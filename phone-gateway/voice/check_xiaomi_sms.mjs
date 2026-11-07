// Exactly one standing-authorized 10010 SMS, Xiaomi SIM1. Only1q or the official read-only CXLL query. Never auto-repeat.
import fs from 'node:fs';import path from 'node:path';import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';import {createRequire} from 'node:module';
import {randomUUID,createHash} from 'node:crypto';
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../../..');
const privateDir=path.join(root,'work/phone-gateway/private-dashboard-state');
const recordPath=path.join(privateDir,'xiaomi-sms-check-current.json'),lock=path.join(privateDir,'sms-check.lock');
assert(process.argv[2]===undefined||process.argv[2]==='--query-incoming');const text=process.argv[2]==='--query-incoming'?'CXLL':'1q';
const attempt=randomUUID(),record={attempt,startedAt:new Date().toISOString(),target:'10010',device:'xiaomi',sim:1,purpose:text==='CXLL'?'official-read-only-query-for-incoming':'plain-send-check',submissions:0,states:[],automaticRetry:false};
fs.writeFileSync(lock,attempt,{flag:'wx',mode:0o600});
const save=()=>fs.writeFileSync(recordPath,JSON.stringify(record,null,2),{mode:0o600});save();
const access=Object.fromEntries(fs.readFileSync(path.join(privateDir,'access.txt'),'utf8').split('\n').filter(x=>x.includes(': ')).map(line=>{const i=line.indexOf(': ');return [line.slice(0,i),line.slice(i+2)];}));
const {chromium}=createRequire(import.meta.url)('/Users/yufeng/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
let browser,page;
try {
 browser=await chromium.launch({headless:true,executablePath:'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',args:['--mute-audio']});
 const context=await browser.newContext({viewport:{width:390,height:844}});
 await context.addInitScript(()=>{navigator.mediaDevices.getUserMedia=async()=>{throw Error('This SMS check must not request a physical microphone');};});
 const login=await context.request.post('https://works.caufo.me/sms/api/calls/login',{headers:{'X-Phone-Gateway':'1','Origin':'https://works.caufo.me'},data:{username:access.Username,password:access.Password}});assert.equal(login.status(),200);
 page=await context.newPage();
 await page.route('**/sms/api/send',async route=>{
  const value=route.request().postDataJSON();
  if(record.submissions!==0||value.phone!=='10010'||value.text!==text||value.device!=='xiaomi'||value.sim!==1){await route.abort();throw Error('Unexpected SMS submission blocked');}
  record.id=value.id;record.submissions=1;record.submittedAt=new Date().toISOString();save();await route.continue();
 });
 const response=await page.goto('https://works.caufo.me/call/');
 record.pageSha256=createHash('sha256').update(await response.body()).digest('hex');
 assert.equal(record.pageSha256,JSON.parse(fs.readFileSync(path.join(privateDir,'voice-service-deployment.json'))).pageSha256);
 await page.locator('details.account > summary').click();await page.locator('[data-call-device="xiaomi"]').click();
 await page.locator('#smsTab').click();await page.locator('#composeMessage').click();
 await page.locator('#smsPhone').fill('10010');await page.locator('#smsText').fill(text);
 if(await page.locator('#smsSim').inputValue()!=='1')await page.locator('#smsSimToggle').click();
 const submission=page.waitForResponse(r=>new URL(r.url()).pathname==='/sms/api/send'&&r.request().method()==='POST',{timeout:20000});
 await page.locator('#sendButton').click();const reply=await submission;record.httpStatus=reply.status();
 const initial=await reply.json();assert.equal(initial.id,record.id);record.states.push(initial);save();
 for(let i=0;i<90;i++){
  const result=await context.request.get('https://works.caufo.me/sms/api/status/'+record.id,{headers:{'X-Phone-Gateway':'1'}});
  assert.equal(result.status(),200);const current=await result.json();record.states.push(current);save();
  if(['Sent','Delivered','Failed','Cancelled'].includes(current.recipient_state)||current.phase==='rejected'){record.terminal=current;break;}
  await page.waitForTimeout(2000);
 }
 record.success=['Sent','Delivered'].includes(record.terminal?.recipient_state);
 record.uiStatus=await page.locator('#smsSendStatus').textContent();
 assert(record.success,'No confirmed successful modem result; do not submit a second request');
} catch(error){record.error=error.message.slice(0,250);throw error;}
finally {
 await browser?.close();record.finishedAt=new Date().toISOString();save();
 if((record.submissions===0||record.terminal)&&fs.readFileSync(lock,'utf8')===attempt)fs.unlinkSync(lock);
 console.log(JSON.stringify({attempt,id:record.id,submissions:record.submissions,success:record.success,terminal:record.terminal?.recipient_state,error:record.error}));
}
