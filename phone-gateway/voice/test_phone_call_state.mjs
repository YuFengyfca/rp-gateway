import {test} from 'node:test';
import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {PassThrough} from 'node:stream';
import fs from 'node:fs';
import vm from 'node:vm';
import {nativeIncomingEvidenceAllowed,nativeDialEvidenceAllowed,parseNativePcmMetadata,parsePhoneState,readPhoneState,waitForCellularActive,waitForCellularIdle,waitForTestWindow,parsePlaybackMetadata,collectMediaSamples,parseOwnedAudioOutputs,parseOwnedAudioInputs,parseHalEvent,startHalEventCapture,parseCallControlEvent,startCallControlCapture,parseCallSipMetadata,createCallPhaseTrace} from './phone_call_state.mjs';
const snapshot = (state='RINGING', verified=false) => ({status:'ok',scope:'cellular_device',
  current_call_state:state,aggregate_call_state:state==='IDLE'?0:state==='RINGING'?1:2,
  call_active_verified:verified,incoming_ringing_observed:state==='RINGING',
  subscription_verified:false,remote_voice_verified:false,answer_enabled:false,
  calls_placed:0,audio_objects_created:false,settings_written:false});

const halLine=text=>'187875.756 21090 21183 I audio_hw_primary: '+text;
const controlLine=(tag,text)=>`187875.756 4485 4537 I ${tag}: ${text}`;
function publicCheckFunction(name,next,globals={}) {
  const source=fs.readFileSync(new URL('./check_voice_connection.mjs',import.meta.url),'utf8');
  const start=source.indexOf('async function '+name+'('),end=source.indexOf(next,start);
  assert(start>=0 && end>start);
  return vm.runInNewContext('('+source.slice(start,end).trim()+')',{Error,...globals});
}
test('normal remote incoming does not gate answering on unavailable USB; strict diagnostics still do',async()=>{
  const verify=publicCheckFunction('verifyIncomingRinging','\nasync function settleRemoteMedia');
  let reads=0;const disconnected=async()=>{reads++;throw Error('USB unavailable');};
  await verify(true,disconnected);assert.equal(reads,0);
  await assert.rejects(verify(false,disconnected),/USB unavailable/);
  await assert.rejects(verify(false,async()=>({incoming_ringing_observed:false})),/not ringing/);
  await verify(false,async()=>({incoming_ringing_observed:true}));
});
test('browser media settling does not manufacture cellular ACTIVE or native isolation proof',async()=>{
  const settle=publicCheckFunction('settleRemoteMedia','\nasync function waitForSipTermination');
  let delay=0;
  const page={waitForFunction:async()=>{},waitForTimeout:async ms=>{delay=ms;},
    locator:()=>({textContent:async()=>'通话中'})};
  const result=await settle(page);
  assert.equal(delay,5000);assert.equal(result.cellularActiveVerified,false);assert.equal(result.nativeIsolationVerified,false);
  page.locator=()=>({textContent:async()=>'通话已结束'});
  await assert.rejects(settle(page),/ended during media settling/);
});
test('media measurements stop at remote hangup and use elapsed time rather than padded silent samples',async()=>{
  for(const early of [true,false]) {
    let clock=0,closed=false;class MediaStream{getAudioTracks(){return [{readyState:'live'}];}}
    const stream=new MediaStream(),globals={MediaStream,performance:{now:()=>clock},
      window:{connectionCheckPhysicalMicrophones:0,connectionCheckMicrophones:1},
      document:{querySelector:id=>id==='#remoteAudio'?{srcObject:stream}:{textContent:early&&clock>=300?'通话已结束':'通话中'}},
      setTimeout:callback=>{clock+=100;callback();},
      AudioContext:class {
        createMediaStreamSource(){return {connect(){},disconnect(){}};}
        createAnalyser(){return {fftSize:4,getFloatTimeDomainData:data=>data.fill(.1)};}
        async resume(){}async close(){closed=true;}
      }};
    const measure=publicCheckFunction('measureRemoteMedia',"\nprocess.on('SIGTERM'",globals);
    const result=await measure();assert.equal(result.samples,early?3:200);
    assert.equal(result.observedMs,early?300:20000);assert.equal(result.endedDuringObservation,early);
    assert.equal(closed,true);assert.equal(result.fullDuplexVerified,false);
  }
});
test('call-control metadata separates answer callbacks from ACTIVE without retaining identities',()=>{
  const examples=[
    ['RILJ','[1945]> ANSWER [SUB0]','radio-answer-request'],
    ['RILJ','[1945]< ANSWER  [SUB0]','radio-answer-complete'],
    ['RILJ','[1954]< LAST_CALL_FAIL_CAUSE com.android.internal.telephony.LastCallFailCause@private causeCode: 16 vendorCause: 999 [SUB0]','radio-call-fail-cause'],
    ['RIL-AT','Channel1: AT> ATA','modem-control-request'],
    ['RIL-AT','Channel1: AT> AT+CHLD=1','modem-control-request'],
    ['RIL-AT','Channel1: AT< OK','modem-control-response'],
    ['ImsCallSessionImpl','handleMessage->message:ACTION_COMPLETE_ACCEPT','ims-accept-callback'],
    ['ImsCallSessionImpl','handleMessage->ACTION_COMPLETE_ACCEPT error!','ims-accept-error'],
    ['ImsCallSessionImpl','callSessionTerminated  mDisconnCause=510','ims-call-terminated'],
    ['GsmCallManager','Answering GSM call','app-answer-request'],
    ['GsmCallManager','Hanging up GSM call; state=4; origin=private','app-hangup-request'],
    ['GsmCallService','Call state changed: ACTIVE','app-call-state'],
    ['LocalHangup','UI callback source=in-call pressed=false touchMode=true shown=true focused=false','local-hangup-button']
  ];
  for(const [tag,text,kind] of examples) {
    const event=parseCallControlEvent(controlLine(tag,text));
    assert.equal(event.kind,kind);assert.equal(event.uptimeSeconds,187875.756);
    assert.equal(JSON.stringify(event).includes('private'),false);
  }
  assert.equal(parseCallControlEvent(controlLine('GsmCallService','Call state changed: UNKNOWN(10)')).state,'UNKNOWN(10)');
  for(const [tag,text] of [
    ['RIL-AT','Channel1: AT> ATD19057485769;'],
    ['RIL-AT','Channel1: AT< +CLCCS: 1,1,0,"private-number"'],
    ['RIL-AT','Channel0: AT< +IMSREGADDR:private-address'],
    ['RILJ','[1945]< ANSWER private error with identity [SUB0]'],
    ['LocalHangup','UI callback source=private pressed=false touchMode=true shown=true focused=false'],
    ['ImsCallSessionImpl','private SIP header'],['unknown','Answering GSM call']])
    assert.equal(parseCallControlEvent(controlLine(tag,text)),null);
  assert.equal(parseCallControlEvent('x'.repeat(4097)),null);
});
test('call-control collector covers both log buffers, bounds output and kills only its owned child',async()=>{
  const child=fakeHalProcess();let args;
  const capture=startCallControlCapture('/fixed/adb','S8090S00402142011746',{
    durationMs:50,maxEvents:1,minimumUptimeSeconds:187875,
    spawnProcess:(...values)=>{args=values;queueMicrotask(()=>child.emit('spawn'));return child;}});
  assert.deepEqual(await capture.ready,{started:true});
  child.stdout.write(controlLine('RILJ','[1945]> ANSWER [SUB0]')+'\n');
  child.stdout.write(controlLine('RILJ','[1945]< ANSWER [SUB0]')+'\n');
  child.stdout.write(controlLine('RIL-AT','Channel1: AT> ATD19057485769;')+'\n');
  const report=await capture.stop();
  assert.equal(report.events.length,1);assert.equal(report.droppedEvents,1);
  assert.equal(report.eventCounts['radio-answer-complete'],1);
  assert.equal(JSON.stringify(report).includes('19057485769'),false);
  assert.equal(report.processStopped,true);assert.deepEqual(child.signals,['SIGTERM']);
  assert.ok(args[1].includes('main') && args[1].includes('radio'));
  assert.equal(args[1].includes('shell'),false);assert.equal(args[1].includes('-c'),false);
  assert.throws(()=>startCallControlCapture('/fixed/adb','different-device'),/Invalid/);
  assert.throws(()=>startCallControlCapture('/fixed/adb','S8090S00402142011746',{durationMs:260001}),/Invalid/);
});
test('modem response correlation ignores unrelated polling and intervening commands',async()=>{
  const child=fakeHalProcess();
  const capture=startCallControlCapture('/fixed/adb','S8090S00402142011746',{
    spawnProcess:()=>{queueMicrotask(()=>child.emit('spawn'));return child;}});
  await capture.ready;
  const write=text=>child.stdout.write(controlLine('RIL-AT',text)+'\n');
  for(let i=0;i<600;i++) {write('Channel1: AT> AT+CIREG?');write('Channel1: AT< OK');}
  write('Channel1: AT> ATA');write('Channel2: AT< OK');write('Channel1: AT< OK');
  write('Channel1: AT> ATA');write('Channel1: AT> AT+PRIVATE=secret');write('Channel1: AT< OK');
  const report=await capture.stop();
  assert.equal(report.events.length,3);assert.equal(report.droppedEvents,0);
  const responses=report.events.filter(e=>e.kind==='modem-control-response');
  assert.equal(responses.length,1);assert.equal(responses[0].channel,1);assert.equal(responses[0].command,'ATA');
  assert.equal(JSON.stringify(report).includes('secret'),false);
});
test('vendor CLCCS keeps only its seventh-field raw state and deduplicates polling',async()=>{
  const raw=state=>`Channel1: AT< +CLCCS: 1,1,0,0,"m=audio\\private-capability",0,${state},0,2,129,"private-number",0,0,0,0,0`;
  const incoming=parseCallControlEvent(controlLine('RIL-AT',raw(5)));
  assert.equal(incoming.vendorRawState,5);assert.equal(incoming.activeVerified,false);
  assert.equal(incoming.incoming,true);assert.equal(JSON.stringify(incoming).includes('private'),false);
  assert.equal(parseCallControlEvent(controlLine('RIL-AT',raw(6))).vendorRawState,6);
  for(const value of [0,1,7,8,9,10,15,999])
    assert.equal(parseCallControlEvent(controlLine('RIL-AT',raw(value))),null);
  assert.equal(parseCallControlEvent(controlLine('RIL-AT',raw(5).replace('1,1,0,0,','1,9,0,0,'))),null);
  const child=fakeHalProcess();
  const capture=startCallControlCapture('/fixed/adb','S8090S00402142011746',{
    spawnProcess:()=>{queueMicrotask(()=>child.emit('spawn'));return child;}});
  await capture.ready;
  for(let i=0;i<600;i++) child.stdout.write(controlLine('RIL-AT',raw(5))+'\n');
  child.stdout.write(controlLine('RIL-AT',raw(6))+'\n');
  const report=await capture.stop();
  assert.deepEqual(report.events.map(e=>e.vendorRawState),[5,6]);assert.equal(report.droppedEvents,0);
  assert.equal(JSON.stringify(report).includes('private'),false);
});
test('stale modem state and requests cannot suppress or pair with fresh observations',async()=>{
  const child=fakeHalProcess();
  const capture=startCallControlCapture('/fixed/adb','S8090S00402142011746',{
    minimumUptimeSeconds:187876,
    spawnProcess:()=>{queueMicrotask(()=>child.emit('spawn'));return child;}});
  await capture.ready;
  const state=controlLine('RIL-AT','Channel1: AT< +CLCCS: 1,1,0,0,"m=audio",0,5,0,2,129,"private",0');
  const request=controlLine('RIL-AT','Channel1: AT> ATA');
  child.stdout.write(state+'\n'+request+'\n');
  const fresh=line=>line.replace('187875.756','187876.756');
  child.stdout.write(fresh(controlLine('RIL-AT','Channel1: AT< OK'))+'\n');
  child.stdout.write(fresh(state)+'\n');
  const report=await capture.stop();
  assert.equal(report.staleEventsDiscarded,2);assert.equal(report.events.length,1);
  assert.equal(report.events[0].kind,'modem-call-state');
});
test('call SIP metadata excludes identities, credentials, reason text and body headers',()=>{
  const sensitive='Authorization: private-secret\r\nFrom: sip:private-number@example.test';
  for(const method of ['INVITE','ACK','CANCEL','BYE']) {
    const text=`${method} sip:private-destination@example.test SIP/2.0\r\nCSeq: 21 ${method}\r\n${sensitive}\r\n\r\nCSeq: 33 BYE`;
    assert.deepEqual(parseCallSipMetadata(text),{kind:'request',method,cseq:21});
  }
  assert.deepEqual(parseCallSipMetadata(`SIP/2.0 487 private reason\r\nCSeq: 21 INVITE\r\n${sensitive}\r\n\r\n`),
    {kind:'response',method:'INVITE',cseq:21,status:487});
  assert.deepEqual(parseCallSipMetadata('SIP/2.0 200 OK\r\nCSeq: 0 BYE'),{kind:'response',method:'BYE',cseq:0,status:200});
  for(const text of ['REGISTER sip:example.test SIP/2.0\r\nCSeq: 1 REGISTER',
    'BYE sip:example.test SIP/2.0\r\nCSeq: 1 INVITE',
    'SIP/2.0 200 OK\r\nCSeq: 1 BYE\r\nCSeq: 2 BYE',
    'SIP/2.0 200 OK\r\nCSeq: 1 BYE\r\nCSeq: 2 REGISTER',
    'SIP/2.0 200 OK\r\nCSeq: 2147483648 BYE',
    'SIP/2.0 200 OK\r\nCSeq: 9999999999999999999 BYE',
    'SIP/2.0 200 OK\r\n\r\nCSeq: 1 BYE','x'.repeat(65537)])
    assert.equal(parseCallSipMetadata(text),null);
});
test('call phase trace is bounded, rejects arbitrary text and survives telemetry failure',async()=>{
  let time=1000;const trace=createCallPhaseTrace({now:()=>time++,emit:()=>Promise.reject(Error('unavailable'))});
  assert.equal(trace.record('incoming-received'),true);
  assert.equal(trace.record('answer-start'),true);
  assert.equal(trace.record('private arbitrary text'),false);
  assert.deepEqual(trace.snapshot().events,[{phase:'incoming-received',timeMs:1000},{phase:'answer-start',timeMs:1001}]);
  const copy=trace.snapshot();copy.events[0].phase='changed';
  assert.equal(trace.snapshot().events[0].phase,'incoming-received');
  for(let i=0;i<70;i++) trace.record('ice-gathering');
  assert.equal(trace.snapshot().events.length,64);assert.equal(trace.snapshot().dropped,8);assert.equal(trace.snapshot().truncated,true);
  assert.equal(createCallPhaseTrace({now:()=>NaN}).record('answer-start'),false);
  assert.equal(createCallPhaseTrace({emit:()=>{throw Error('unavailable');}}).record('answer-failed'),true);
  await new Promise(resolve=>setImmediate(resolve));
});
test('HAL lifecycle parsing retains numeric metadata and rejects arbitrary parameters or foreign tags',()=>{
  const examples=[
    ['adev_open_output_stream, devices = 0x2 flags:0x8001 rate:16000','output-open-request'],
    ['adev_open_output_stream Successful audio_app_type:4 out:0xf3d83700','output-opened'],
    ['do_output_standby 0xf3d83700 audio_app_type:4','output-standby-request'],
    ['do_normal_output_standby enter:0xf3d83700 standby:0','output-cleanup-enter'],
    ['do_normal_output_standby :0xf3d83700 4 exit','output-cleanup-before-type-reset'],
    ['out_write 381 out_app_type_check 4 0','write-type-check'],
    ['out_write type:4 bypass call_status:2,out->devices:2','write-bypassed'],
    ['out_write in:0xf3d83700 call_status:2 usecase:0x8 audio_app_type:4 bytes:640','write-entry'],
    ['start_output_stream pcm_open start pcm device:6 config rate:16000 channels:1 format:0 320 4','pcm-open-request'],
    ['start_output_stream set_usecase error:ret:-1,usecase:8','output-usecase-error'],
    ['out_write failed 0xf3d83700 app type:0','write-failed'],
    ['normal_out_write ret:0xffffffe0 pcm:0x0xeaa66b60','pcm-write-result'],
    ['normal_out_write warning:-32, (private device error text)','pcm-write-warning']
  ];
  for(const [line,kind] of examples) {
    const result=parseHalEvent(halLine(line));
    assert.equal(result.kind,kind);assert.equal(result.uptimeSeconds,187875.756);
    assert.equal(result.pid,21090);assert.equal(result.tid,21183);
  }
  const request=parseHalEvent(halLine(examples[0][0]));assert.equal(request.flags,0x8001);
  const entry=parseHalEvent(halLine(examples[7][0]));assert.equal(entry.type,4);assert.equal(entry.usecase,8);
  const cleanup=parseHalEvent(halLine(examples[3][0]));assert.equal(cleanup.pcm,'0xf3d83700');assert.equal(cleanup.stream,undefined);
  const pcm=parseHalEvent(halLine(examples[8][0]));assert.equal(pcm.startThreshold,4);assert.equal(pcm.periodCount,undefined);
  const failed=parseHalEvent(halLine(examples[11][0]));assert.equal(failed.result,-32);
  assert.equal(JSON.stringify(parseHalEvent(halLine(examples[12][0]))).includes('private'),false);
  for(const line of ['out_set_parameters type:4:private-value','out_write arbitrary-private-text',
    examples[0][0]+' private-value',examples[0][0].replace('16000','999999999999999999999999')])
    assert.equal(parseHalEvent(halLine(line)),null);
  assert.equal(parseHalEvent(halLine(examples[0][0]).replace('audio_hw_primary:','other_tag:')),null);
  assert.equal(parseHalEvent('x'.repeat(4097)),null);
});

function fakeHalProcess() {
  const child=new EventEmitter();child.stdout=new PassThrough();child.stderr=new PassThrough();child.signals=[];
  child.kill=signal=>{child.signals.push(signal);queueMicrotask(()=>child.emit('close',null,signal));return true;};
  return child;
}
test('HAL capture handles fragmented lines, oversized input and event overflow while stopping only its child',async()=>{
  const child=fakeHalProcess();let args;
  const capture=startHalEventCapture('/fixed/adb','S8090S00402142011746',{
    maxEvents:1,spawnProcess:(...values)=>{args=values;queueMicrotask(()=>child.emit('spawn'));return child;}});
  assert.deepEqual(await capture.ready,{started:true});
  const line=halLine('do_output_standby 0xf3d83700 audio_app_type:4');
  child.stdout.write(line.slice(0,30));child.stdout.write(line.slice(30)+'\n');
  child.stdout.write('x'.repeat(5000));child.stdout.write('x\n'+line+'\n');
  child.stderr.write('private stderr that must not be returned');
  const report=await capture.stop();
  assert.equal(report.events.length,1);assert.equal(report.oversizedLines,1);assert.equal(report.droppedEvents,1);
  assert.equal(report.eventCounts['output-standby-request'],2);
  assert.equal(report.truncated,true);assert.equal(report.processStopped,true);assert.equal(report.ownOutputAssociated,false);
  assert.equal(JSON.stringify(report).includes('private'),false);assert.deepEqual(child.signals,['SIGTERM']);
  assert.deepEqual(await capture.stop(),report);assert.equal(child.signals.length,1);
  assert.equal(args[0],'/fixed/adb');assert.equal(args[1].includes('shell'),false);
  assert.equal(args[1].includes('logcat'),true);assert.equal(args[1].includes('-c'),false);
});

test('HAL capture distinguishes a terminal process or spawn failure from a live collection',async()=>{
  const child=fakeHalProcess();
  const capture=startHalEventCapture('/fixed/adb','S8090S00402142011746',{
    spawnProcess:()=>{queueMicrotask(()=>{child.emit('spawn');child.emit('close',7,null);});return child;}});
  await capture.ready;const report=await capture.stop();assert.equal(report.status,'exited');
  assert.equal(report.exitCode,7);assert.equal(report.processStopped,true);assert.deepEqual(child.signals,[]);
  const failed=startHalEventCapture('/fixed/adb','S8090S00402142011746',{spawnProcess:()=>{throw Error('private error');}});
  assert.deepEqual(await failed.ready,{started:false});assert.equal((await failed.stop()).status,'unavailable');
  assert.throws(()=>startHalEventCapture('/fixed/adb','different-device'),/Invalid/);
});

test('HAL capture excludes old tail events and reports an incomplete final line',async()=>{
  const child=fakeHalProcess();
  const capture=startHalEventCapture('/fixed/adb','S8090S00402142011746',{
    minimumUptimeSeconds:187876,spawnProcess:()=>{queueMicrotask(()=>child.emit('spawn'));return child;}});
  await capture.ready;
  const line=halLine('do_output_standby 0xf3d83700 audio_app_type:4');
  child.stdout.write(line+'\n'+line.replace('187875.756','187876.001')+'\n'+line.slice(0,40));
  const report=await capture.stop();assert.equal(report.events.length,1);
  assert.equal(report.events[0].uptimeSeconds,187876.001);assert.equal(report.staleEventsDiscarded,1);
  assert.equal(report.freshnessBoundaryVerified,true);assert.equal(report.partialLineDiscarded,true);
});

test('HAL capture enforces its runtime bound without touching any other process',async()=>{
  const child=fakeHalProcess();
  const capture=startHalEventCapture('/fixed/adb','S8090S00402142011746',{
    durationMs:10,spawnProcess:()=>{queueMicrotask(()=>child.emit('spawn'));return child;}});
  await capture.ready;await new Promise(resolve=>child.once('close',resolve));
  const report=await capture.stop();assert.equal(report.status,'stopped');assert.equal(report.processStopped,true);
  assert.deepEqual(child.signals,['SIGTERM']);
});

test('measurement stops before or during termination instead of adding trailing zeroes',async()=>{
  let reads=0;
  const before=await collectMediaSamples({count:140,alive:()=>false,sample:()=>{reads++;return 0;},pause:async()=>{}});
  assert.deepEqual(before,{completed:false,values:[]});assert.equal(reads,0);
  let alive=true;
  const during=await collectMediaSamples({count:140,alive:()=>alive,sample:()=>{reads++;return .2;},pause:async()=>{alive=false;}});
  assert.deepEqual(during,{completed:false,values:[.2]});assert.equal(reads,1);
});

test('a complete measurement preserves real silence and does not hide invalid samples',async()=>{
  let elapsed=0;
  const result=await collectMediaSamples({count:140,alive:()=>true,sample:()=>0,pause:async ms=>{elapsed+=ms;}});
  assert.equal(result.completed,true);assert.equal(result.values.length,140);assert.equal(elapsed,14000);
  for(const value of [NaN,Infinity,-1]) await assert.rejects(collectMediaSamples({count:1,alive:()=>true,sample:()=>value,pause:async()=>{}}),/Invalid energy/);
  await assert.rejects(collectMediaSamples({count:141}),/Invalid sample count/);
});

test('long observation requires an explicit bounded budget and stops on hangup',async()=>{
  let elapsed=0;
  const result=await collectMediaSamples({count:300,maximumSamples:300,alive:()=>true,sample:()=>.1,pause:async ms=>{elapsed+=ms;}});
  assert.equal(result.completed,true);assert.equal(result.values.length,300);assert.equal(elapsed,30000);
  await assert.rejects(collectMediaSamples({count:301,maximumSamples:300}),/Invalid sample count/);
  await assert.rejects(collectMediaSamples({count:200,maximumSamples:9999}),/Invalid sample count/);
});

const ownedClient=(uid=10145)=>`  Client 1:
  - Port Id: 42 Session Id: 57 UID: ${uid}
  - Format: 00000001 Sampling rate: 16000 Channels: 00000001
  - Attributes: { Content type: AUDIO_CONTENT_TYPE_SPEECH Usage: AUDIO_USAGE_VOICE_COMMUNICATION Source: -1 Flags: 0x0 Tags: private-not-returned }
  - Preferred Device Id: 00000000
  - State: Active
  - Stream: 0 flags: 00008001
  - Refcount: 1
`;
const outputDump=client=>`- Output 13 dump:
 Latency: 101
 Flags 00008001
 Sampling rate: 16000
 Devices: {type:0x2,@:}
 AudioTrack Clients:
${client} AudioTrack active (stream) clients:
${client}
Inputs dump:
`;
const threadDump=`Output thread 0x123, name AudioOut_D, tid 1138, type 1 (DIRECT):
  I/O handle: 13
 flags:8001 audio_app_type:4
  1 Tracks of which 1 are active
    Type Id Active Client Session Port Id S Flags Format Chn mask SRate ST Usg CT
          9 yes 8888 57 42 A 0x001 00000001 00000001 16000 0 2 1 -34 0 0
`;

test('owned output association distinguishes policy selection from HAL stream type',()=>{
  const r=parseOwnedAudioOutputs(outputDump(ownedClient()),threadDump,10145,8888);
  assert.equal(r.ownedOutputs.length,1);assert.equal(r.ownOutputAssociated,true);
  assert.equal(r.ownedOutputs[0].outputFlags,0x8001);assert.equal(r.ownedOutputs[0].halType,4);
  assert.equal(r.ownedOutputs[0].outputDevices,2);assert.equal(r.exclusiveHardwareOwnershipVerified,false);
  assert.equal(JSON.stringify(r).includes('private-not-returned'),false);
  const changed=parseOwnedAudioOutputs(outputDump(ownedClient()),threadDump.replace('audio_app_type:4','audio_app_type:0'),10145,8888);
  assert.equal(changed.ownedOutputs[0].outputFlags,0x8001);assert.equal(changed.ownedOutputs[0].halType,0);
});

test('shared mixer association preserves the real flags and never returns other UID clients',()=>{
  const policy=outputDump(ownedClient()).replaceAll('00008001','00000002');
  const thread=threadDump.replace('type 1 (DIRECT)','type 0 (MIXER)').replace('flags:8001 audio_app_type:4','flags:2 audio_app_type:0');
  const r=parseOwnedAudioOutputs(policy,thread,10145,8888);
  assert.equal(r.ownedOutputs[0].outputFlags,2);assert.equal(r.ownedOutputs[0].halFlags,2);assert.equal(r.ownedOutputs[0].threadKind,'MIXER');
  assert.deepEqual(parseOwnedAudioOutputs(outputDump(ownedClient(10144)),threadDump,10145,8888).ownedOutputs,[]);
});

test('unmatched PID, session, port, inactive track or missing HAL fields cannot establish ownership',()=>{
  for(const text of [threadDump.replace('yes 8888','yes 8889'),threadDump.replace('8888 57','8888 58'),
    threadDump.replace('57 42','57 43'),threadDump.replace('9 yes','9 no'),threadDump.replace('audio_app_type:4','unfamiliar_type:4')])
    assert.throws(()=>parseOwnedAudioOutputs(outputDump(ownedClient()),text,10145,8888),/no unique live/);
});

test('ambiguous or malformed owned descriptors are rejected rather than guessed',()=>{
  assert.throws(()=>parseOwnedAudioOutputs(outputDump(ownedClient()),threadDump+threadDump,10145,8888),/Ambiguous Flinger/);
  assert.throws(()=>parseOwnedAudioOutputs(outputDump(ownedClient())+outputDump(ownedClient()),threadDump,10145,8888),/Ambiguous policy output/);
  assert.throws(()=>parseOwnedAudioOutputs(outputDump(ownedClient()).replace('Sampling rate: 16000 Channels','Sampling rate: unknown Channels'),threadDump,10145,8888),/Incomplete/);
  assert.throws(()=>parseOwnedAudioOutputs('x'.repeat(1048577),threadDump,10145,8888),/Invalid audio/);
});

const inputPolicy=(uid=10145)=>`Inputs dump:
- Input 33 dump:
 ID: 34
 Sampling rate: 16000
 Format: 1
 Channels: 00000010
 Devices type:0x80000004,@:bottom
 AudioRecord Clients:
  Client 1:
  - Port Id: 46 Session Id: 59 UID: ${uid}
  - Format: 00000001 Sampling rate: 16000 Channels: 00000010
  - Attributes: { Content type: AUDIO_CONTENT_TYPE_UNKNOWN Usage: AUDIO_USAGE_UNKNOWN Source: AUDIO_SOURCE_MIC Flags: 0x0 Tags: private }
  - Preferred Device Id: 00000000
  - State: Active
  - Source: 1 flags: 00000000

Total Effects CPU: 0.000000 MIPS
`;
const inputThread=`Input thread 0x123, name AudioIn_21, tid 1140, type 3 (RECORD):
  I/O handle: 33
  Channel count: 2
  Channel mask: 0x0000000c (AUDIO_CHANNEL_IN_STEREO)
  Input device: 0x80000004 (AUDIO_DEVICE_IN_BUILTIN_MIC)
  Audio source: 1 (AUDIO_SOURCE_MIC)
  Hal stream dump:
config:2 16000 640 4 0x0 0x0 0x0
read_status:1 frames_read:1280 source:1 active_rec_proc:0x0 audio_app_type:12 proc_buf_size:0
  Fast capture thread: no
  1 Tracks of which 1 are active
    Active Id Client Session Port Id S Flags Format Chn mask SRate Source Server FrmCnt FrmRdy Sil
       yes  11 8888 59 46 A 0x002 00000001 00000010 16000 1 00001234 960 20 n
`;

test('owned capture attribution keeps framework, track and HAL sources distinct without certifying sample origin',()=>{
  const r=parseOwnedAudioInputs(inputPolicy(),inputThread,10145,8888);
  assert.equal(r.ownInputAssociated,true);assert.equal(r.ownedInputs.length,1);
  assert.equal(r.ownedInputs[0].source,1);assert.equal(r.ownedInputs[0].halType,12);
  assert.equal(r.ownedInputs[0].inputDevices,0x80000004);assert.equal(r.ownedInputs[0].captureSilenced,false);
  assert.equal(r.ownedInputs[0].clientChannelMask,0x10);assert.equal(r.ownedInputs[0].trackChannelMask,0x10);
  assert.equal(r.ownedInputs[0].threadChannels,2);assert.equal(r.ownedInputs[0].halChannels,2);
  assert.equal(r.sampleOriginVerified,false);assert.equal(JSON.stringify(r).includes('private'),false);
  const changed=parseOwnedAudioInputs(inputPolicy(),inputThread.replace('source:1 active_rec_proc','source:3 active_rec_proc'),10145,8888);
  assert.equal(changed.ownedInputs[0].source,1);assert.equal(changed.ownedInputs[0].halSource,3);
});

test('capture silencing and source numbers survive parsing, and other UID captures stay excluded',()=>{
  const r=parseOwnedAudioInputs(inputPolicy(),inputThread.replace('960 20 n','960 20 s').replace('16000 1 00001234','16000 A 00001234'),10145,8888);
  assert.equal(r.ownedInputs[0].captureSilenced,true);assert.equal(r.ownedInputs[0].trackSource,10);
  assert.deepEqual(parseOwnedAudioInputs(inputPolicy(10144),inputThread,10145,8888).ownedInputs,[]);
});

test('capture association rejects stale PID, session, port or inactive tracks',()=>{
  for(const text of [inputThread.replace('11 8888','11 8889'),inputThread.replace('8888 59','8888 60'),
    inputThread.replace('59 46','59 47'),inputThread.replace('yes  11','no  11')])
    assert.throws(()=>parseOwnedAudioInputs(inputPolicy(),text,10145,8888),/no unique live/);
});

test('unrelated global HAL dumps cannot become the owned input HAL, and malformed or duplicate inputs are refused',()=>{
  const text=inputThread.replace('read_status:1 frames_read:1280 source:1 active_rec_proc:0x0 audio_app_type:12 proc_buf_size:0','unrecognized stream layout')+
    '\nAudio HAL interface:\nread_status:1 frames_read:512 source:3 active_rec_proc:0x0 audio_app_type:99\n';
  const r=parseOwnedAudioInputs(inputPolicy(),text,10145,8888);
  assert.equal(r.ownedInputs[0].halSource,null);assert.equal(r.ownedInputs[0].halType,null);
  assert.throws(()=>parseOwnedAudioInputs(inputPolicy()+inputPolicy(),inputThread,10145,8888),/Ambiguous policy input/);
  assert.throws(()=>parseOwnedAudioInputs(inputPolicy(),inputThread+inputThread,10145,8888),/Ambiguous Flinger input/);
  assert.throws(()=>parseOwnedAudioInputs(inputPolicy().replace('- Source: 1 flags:','- Source: unknown flags:'),inputThread,10145,8888),/Incomplete/);
});

test('playback diagnostics reject stale or lost markers and never return raw unrelated logs',()=>{
  const id='12345678-1234-4123-8123-123456789abc';
  const old='[ 10.0] W audio_hw_primary: out_write type:4 bypass call_status:2,out->devices:2';
  const start='[ 20.0] I OriginalSimVoiceProbe: media-check '+id;
  const config='dump config: log_level:3 fm_type:0\nmixer:0x123 mode:2 call_status:3 low_power:0 mic_mute:0 master_mute:0';
  const row=parsePlaybackMetadata([config,old,start,old,'UNRELATED PRIVATE DATA'].join('\n'),id);
  assert.equal(row.bypassCount,1);assert.equal(row.logLevel,3);assert.equal(row.mode,2);
  assert.equal(row.ownOutputHandleVerified,false);assert.ok(!JSON.stringify(row).includes('PRIVATE'));
  assert.equal(parsePlaybackMetadata(old,id).bypassCount,null);
  assert.equal(parsePlaybackMetadata(start+'\n'+start,id).bypassCount,null);
  assert.equal(parsePlaybackMetadata(start+'\n[ 21.0] I OriginalSimVoiceProbe: media-check 22345678-1234-4123-8123-123456789abc',id).bypassCount,null);
  assert.equal(parsePlaybackMetadata(start+'\nunknown bypass call_status:2',id).bypassCount,null);
  assert.throws(()=>parsePlaybackMetadata('x'.repeat(32769),id));
  assert.throws(()=>parsePlaybackMetadata(start,'bad'));
});

test('only consistent bounded read-only snapshots are accepted', () => {
  assert.equal(parsePhoneState(JSON.stringify(snapshot('ACTIVE',true))).call_active_verified,true);
  for (const override of [{status:'unknown'},{current_call_state:'MULTIPLE'},
    {call_active_verified:true},{calls_placed:1},{audio_objects_created:true},
    {incoming_ringing_observed:false},{caller:'PRIVATE'}, {aggregate_call_state:2}]) {
    assert.throws(() => parsePhoneState(JSON.stringify({...snapshot(),...override})));
  }
  assert.throws(() => parsePhoneState('x'.repeat(2049)));
});

test('SIP acknowledgement must also wait for real cellular IDLE, and vice versa',async()=>{
  for(const idleFirst of [false,true]) {
    let time=0;
    const result=await waitForCellularIdle({now:()=>time,pause:async ms=>{time+=ms;},
      read:async()=>snapshot(idleFirst||time>=1000?'IDLE':'ACTIVE',!idleFirst&&time<1000),
      sipConfirmed:async()=>!idleFirst||time>=1000});
    assert.equal(time,1000);assert.equal(result.cellularIdleVerified,true);
  }
});

test('local termination alone, absent acknowledgement, late replies or unreadable phones cannot verify hangup',async()=>{
  for(const [state,ack] of [[snapshot('ACTIVE',true),true],[snapshot('IDLE'),false]]) {
    let time=0;
    await assert.rejects(waitForCellularIdle({read:async()=>state,sipConfirmed:async()=>ack,
      timeoutMs:1000,now:()=>time,pause:async ms=>{time+=ms;}}),/not both confirmed/);
  }
  await assert.rejects(waitForCellularIdle({read:async()=>{throw Error('ADB lost');},sipConfirmed:async()=>true}),/ADB lost/);
  let time=0;
  await assert.rejects(waitForCellularIdle({now:()=>time,timeoutMs:1000,
    read:async()=>{time=1000;return snapshot('IDLE');},sipConfirmed:async()=>true}),/not both confirmed/);
});

test('answer timeout starts from the matching server window, not client registration',async()=>{
  let time=0,reads=0;
  const ttl=await waitForTestWindow({attempt:'approved',now:()=>time,pause:async ms=>{time+=ms;},
    read:async()=>++reads<4?{available:true,registered:true,live_gate:false}:
      {available:true,registered:true,live_gate:true,test_window:{attempt:'approved',remaining_ms:179500}}});
  assert.equal(time,1500);assert.equal(ttl,179500);
});

test('unavailable, mismatched, expired and missing authorization windows are refused',async()=>{
  for(const status of [{available:false,registered:true,live_gate:false},
    {available:true,registered:false,live_gate:false},
    {available:true,registered:true,live_gate:true},
    ...[{attempt:'other',remaining_ms:1000},{attempt:'approved',remaining_ms:0},
      {attempt:'approved',remaining_ms:180001}].map(test_window=>({available:true,registered:true,live_gate:true,test_window}))]) {
    await assert.rejects(waitForTestWindow({attempt:'approved',read:async()=>status}));
  }
  let time=0;
  await assert.rejects(waitForTestWindow({attempt:'approved',timeoutMs:1000,now:()=>time,
    pause:async ms=>{time+=ms;},read:async()=>({available:true,registered:true,live_gate:false})}),/did not arm/);
});

test('a server response arriving after the preparation deadline cannot arm the client',async()=>{
  let time=0;
  await assert.rejects(waitForTestWindow({attempt:'approved',timeoutMs:1000,now:()=>time,
    read:async()=>{time=1000;return {available:true,registered:true,live_gate:true,
      test_window:{attempt:'approved',remaining_ms:179000}};}}),/did not arm/);
});

test('ringing transitions must reach verified ACTIVE before continuation', async () => {
  let time=0,reads=0;
  const value=await waitForCellularActive({read:async()=>++reads<3?snapshot():snapshot('ACTIVE',true),
    ended:async()=>false,now:()=>time,pause:async ms=>{time+=ms;},timeoutMs:2000});
  assert.equal(value.call_active_verified,true);assert.equal(reads,3);assert.equal(time,1000);
});

test('Telecom ANSWERED is a pending answer, never proof of an ACTIVE cellular call',async()=>{
  for(const aggregate of [1,2]) {
    const pending={...snapshot('ANSWERED'),aggregate_call_state:aggregate};
    assert.equal(parsePhoneState(JSON.stringify(pending)).call_active_verified,false);
    assert.throws(()=>parsePhoneState(JSON.stringify({...pending,call_active_verified:true})),/inconsistent/);
  }
  let time=0,reads=0;
  const value=await waitForCellularActive({read:async()=>++reads<3?snapshot('ANSWERED'):snapshot('ACTIVE',true),
    ended:async()=>false,now:()=>time,pause:async ms=>{time+=ms;},timeoutMs:2000});
  assert.equal(value.call_active_verified,true);assert.equal(reads,3);assert.equal(time,1000);
  time=0;
  await assert.rejects(waitForCellularActive({read:async()=>snapshot('ANSWERED'),ended:async()=>false,
    now:()=>time,pause:async ms=>{time+=ms;},timeoutMs:1000}),/deadline/);
});

test('ringing or an ACTIVE label without audio-mode verification times out', async () => {
  for (const value of [snapshot(),snapshot('ACTIVE',false)]) {
    let time=0;
    await assert.rejects(waitForCellularActive({read:async()=>value,ended:async()=>false,
      now:()=>time,pause:async ms=>{time+=ms;},timeoutMs:1000}),/deadline/);
    assert.equal(time,1000);
  }
});

test('remote termination on either side of a state read cannot pass the gate', async () => {
  let checks=0,reads=0;
  await assert.rejects(waitForCellularActive({read:async()=>{reads++;return snapshot('ACTIVE',true);},
    ended:async()=>++checks===2}),/ended/);
  assert.equal(reads,1);
  await assert.rejects(waitForCellularActive({read:async()=>{throw Error('Must not read');},
    ended:async()=>true}),/ended/);
});

test('expired, disconnected and unreadable states never continue or redial', async () => {
  let time=0,reads=0;
  await assert.rejects(waitForCellularActive({read:async()=>{reads++;time=1000;return snapshot('ACTIVE',true);},
    ended:async()=>false,now:()=>time,timeoutMs:1000}),/deadline/);
  assert.equal(reads,1);
  for(const state of ['IDLE','DISCONNECTED','DISCONNECTING','HOLDING']) {
    await assert.rejects(waitForCellularActive({read:async()=>snapshot(state),ended:async()=>false}),/eligible/);
  }
  reads=0;
  await assert.rejects(waitForCellularActive({read:async()=>{reads++;throw Error('Disconnected ADB');},
    ended:async()=>false}),/Disconnected ADB/);
  assert.equal(reads,1);
});

const nativeAttempt='a1b2c3d4-1111-4222-8333-0123456789ab';
const nativeResult=()=>`attempt=${nativeAttempt.replaceAll('-','')}
local_passed=true
voice_proven=false
pipe_accepted_frames=80000
helper_terminal=true
pipe_failure=none
helper_exit=0
native_error=0
native_accepted_frames=80000
native_drained=true
cleanup_error=0
rtp_decoded_packets=200
rtp_underrun_periods=50
`;
test('native PCM result proves finite local execution separately from RTP input and remote voice',()=>{
  const result=parseNativePcmMetadata(nativeResult(),nativeAttempt);
  assert.equal(result.localExecutionPassed,true);assert.equal(result.rtpInputVerified,true);
  assert.equal(result.voiceProven,false);
  const noInput=parseNativePcmMetadata(nativeResult().replace('rtp_decoded_packets=200','rtp_decoded_packets=0'),nativeAttempt);
  assert.equal(noInput.localExecutionPassed,true);assert.equal(noInput.rtpInputVerified,false);
  const bounded=parseNativePcmMetadata(nativeResult()+'pipe_socket_buffer_bytes=5120\n',nativeAttempt);
  assert.equal(bounded.localExecutionPassed,true);assert.equal(bounded.fields.pipe_socket_buffer_bytes,'5120');
  for(const value of ['0','-1','2559','16385','65536','NaN'])
    assert.throws(()=>parseNativePcmMetadata(nativeResult()+'pipe_socket_buffer_bytes='+value+'\n',nativeAttempt));
});
test('every native execution failure remains failed despite a positive App summary',()=>{
  for(const [old,value] of [['helper_terminal=true','helper_terminal=false'],['pipe_accepted_frames=80000','pipe_accepted_frames=79999'],
    ['helper_exit=0','helper_exit=1'],['native_error=0','native_error=-5'],['native_accepted_frames=80000','native_accepted_frames=0'],
    ['native_drained=true','native_drained=false'],['cleanup_error=0','cleanup_error=-5'],['pipe_failure=none','pipe_failure=INTERRUPTED'],
    ['local_passed=true','local_passed=false']])
    assert.equal(parseNativePcmMetadata(nativeResult().replace(old,value),nativeAttempt).localExecutionPassed,false);
});
test('native PCM metadata refuses stale duplicate malformed oversized or false voice proofs',()=>{
  for(const bad of [nativeResult()+'helper_exit=0\n',nativeResult().replace('helper_exit=0\n',''),
    nativeResult().replace('helper_exit=0','helper_exit=NaN'),nativeResult().replace('local_passed=true','local_passed=yes'),
    nativeResult().replace('voice_proven=false','voice_proven=true'),nativeResult().replace('pipe_failure=none','pipe_failure=unknown'),
    nativeResult().replace('attempt='+nativeAttempt.replaceAll('-',''),'attempt='+'0'.repeat(32)),
    nativeResult()+'extra=private\n','x'.repeat(2049),nativeResult()+'\u0000'])
    assert.throws(()=>parseNativePcmMetadata(bad,nativeAttempt));
  assert.throws(()=>parseNativePcmMetadata(nativeResult(),'not-an-attempt'));
});

test('native single dial evidence allows Digest retransmission but rejects another action or destination',()=>{
 assert.equal(nativeDialEvidenceAllowed(['10010'],1),true);
 assert.equal(nativeDialEvidenceAllowed(['10010','10010'],1),true);
 for(const [frames,count] of [[[],1],[['10010'],2],[['10010'],0],[['10010'],true],[['10010','19057485769'],1],[Array(17).fill('10010'),1],[null,1]])
  assert.equal(nativeDialEvidenceAllowed(frames,count),false);
});


test('native incoming proof admits exactly one received call and no dial action',()=>{
 assert.equal(nativeIncomingEvidenceAllowed([],0,1),true);
 for(const [destinations,actions,received] of [[['10010'],0,1],[[],1,1],[[],0,0],[[],0,2],[[],false,1],[[],0,true],[null,0,1]])
  assert.equal(nativeIncomingEvidenceAllowed(destinations,actions,received),false);
});


test('window delivery latency is deducted and cannot revive an expired gate',async()=>{
 for(const [latency,expected] of [[250,750],[1000,null]]) {
  let time=0;
  const check=waitForTestWindow({attempt:'approved',timeoutMs:2000,now:()=>time,
    read:async()=>{time+=latency;return {available:true,registered:true,live_gate:true,
      test_window:{attempt:'approved',remaining_ms:1000}};}});
  if(expected===null) await assert.rejects(check,/expired during delivery/);
  else assert.equal(await check,expected);
 }
});

test('an admitted incoming call may finish answering after the admission gate closes',async()=>{
  const {waitForIncomingAnswer}=await import('./phone_call_state.mjs');
  let time=1000,state={};const waits=[];
  const page={
    async waitForFunction(fn,arg,options) {
      waits.push(options.timeout);
      if(waits.length===1) {time=1029;state={count:1,at:1028,ended:false};}
      else {time=1500;state={ok:true,at:1500};}
    },
    async evaluate(){return state;}
  };
  const result=await waitForIncomingAnswer(page,1030,{now:()=>time});
  assert.deepEqual(result,{receivedAtMs:1028,answeredAtMs:1500});
  assert.equal(waits[0],30);assert.equal(waits[1],9999);
});

test('a live call can wait three minutes without extending its answer deadline',async()=>{
  const {waitForIncomingAnswer}=await import('./phone_call_state.mjs');
  let time=1000,reads=0;const waits=[];
  const page={async waitForFunction(fn,arg,options){waits.push(options.timeout);},
    async evaluate(){if(++reads===1){time=170000;return {count:1,at:169999,ended:false};}
      return {ok:true,at:170100};}};
  const result=await waitForIncomingAnswer(page,181000,{now:()=>time,maximumAdmissionMs:180000});
  assert.equal(waits[0],180000);assert.equal(waits[1],9999);
  assert.equal(result.answeredAtMs,170100);
  await assert.rejects(waitForIncomingAnswer(page,181000,{now:()=>1000}),/deadline/);
  await assert.rejects(waitForIncomingAnswer(page,181001,{now:()=>1000,maximumAdmissionMs:180000}),/deadline/);
});

test('incoming answer cannot admit a late, repeated, ended, or expired call',async()=>{
  const {waitForIncomingAnswer}=await import('./phone_call_state.mjs');
  for(const state of [{count:1,at:1031},{count:2,at:1020},{count:1,at:1020,ended:true},
                     {count:1,at:NaN},{count:0}]) {
    let waits=0;
    await assert.rejects(waitForIncomingAnswer({async waitForFunction(){waits++;},
      async evaluate(){return state;}},1030,{now:()=>1000}),/single incoming/);
    assert.equal(waits,1);
  }
  let calls=0;
  await assert.rejects(waitForIncomingAnswer({async waitForFunction(){calls++;}},999,
    {now:()=>1000}),/expired/);
  assert.equal(calls,0);
  let time=1000,reads=0;
  await assert.rejects(waitForIncomingAnswer({async waitForFunction(){},async evaluate(){
    if(++reads===1) {time=12000;return {count:1,at:1001};}
    throw Error('Must not wait for an expired answer');
  }},1030,{now:()=>time}),/answer deadline expired/);
});

test('capture loopback requires one owned active source6/type18 built-in input',async()=>{
 const {captureLoopbackInputAllowed}=await import('./phone_call_state.mjs');
 const row={source:6,threadSource:6,halSource:6,trackSource:6,halType:18,
  captureSilenced:false,threadKind:'RECORD',inputDevices:2147483652,threadDevice:2147483652,
  io:1,port:2,session:3,clientRate:8000,inputRate:48000,trackRate:8000};
 const metadata={cellularActiveVerified:true,ownInputAssociated:true,ownedInputs:[row]};
 assert.equal(captureLoopbackInputAllowed(metadata),true);
 for(const field of ['source','threadSource','halSource','trackSource'])
  assert.equal(captureLoopbackInputAllowed({...metadata,ownedInputs:[{...row,[field]:1}]}),false);
 for(const change of [{halType:12},{captureSilenced:true},{threadDevice:2147483712},{session:NaN}])
  assert.equal(captureLoopbackInputAllowed({...metadata,ownedInputs:[{...row,...change}]}),false);
 for(const change of [{cellularActiveVerified:false},{ownInputAssociated:false},{ownedInputs:[]},{ownedInputs:[row,row]}])
  assert.equal(captureLoopbackInputAllowed({...metadata,...change}),false);
 assert.equal(captureLoopbackInputAllowed(null),false);
});

test('passive capture refuses playback ownership and unavailable output metadata',async()=>{
 const {captureLoopbackOutputsAllowed}=await import('./phone_call_state.mjs');
 const empty={cellularActiveVerified:true,ownOutputAssociated:false,ownedOutputs:[]};
 assert.equal(captureLoopbackOutputsAllowed(empty),true);
 for(const bad of [null,{}, {...empty,cellularActiveVerified:false},
   {...empty,ownOutputAssociated:true},{...empty,ownedOutputs:[{io:13}]},
   {...empty,ownedOutputs:null}]) assert.equal(captureLoopbackOutputsAllowed(bad),false);
});

function captureAssessmentFixture() {
 const input={source:6,threadSource:6,halSource:6,trackSource:6,halType:18,
  captureSilenced:false,threadKind:'RECORD',inputDevices:2147483652,threadDevice:2147483652,
  io:1,port:2,session:3,clientRate:8000,inputRate:8000,trackRate:8000};
 return {tap:'DAC1',clock:{sentAtMs:1000000,receivedAtMs:1000100,deviceUptimeMs:200000},
  inputs:{cellularActiveVerified:true,ownInputAssociated:true,ownedInputs:[input]},
  outputs:{cellularActiveVerified:true,ownOutputAssociated:false,ownedOutputs:[]},
  isolation:{ok:true,phases:[['speaker-baseline','200.00'],['capture-loopback-enabled','204.00'],
   ['speaker-disabled','204.05'],['capture-loopback-restored','211.25'],['speaker-restored','211.30']]
   .map(([phase,uptime])=>({phase,uptime}))},
  windows:Array.from({length:14},(_,second)=>({second,startedAtMs:1000100+second*1000,
   endedAtMs:1001000+second*1000,meanRms:second===0 ? .1 : .0005,peakRms:second===0 ? .2 : .0007})),
  halEvents:{events:[{kind:'write-failed',uptimeSeconds:205},{kind:'write-failed',uptimeSeconds:100}]}};
}

test('capture assessment excludes strong switch-edge energy and never certifies voice',async()=>{
 const {assessCaptureLoopback}=await import('./phone_call_state.mjs');
 const f=captureAssessmentFixture(),r=assessCaptureLoopback(f);
 assert.equal(r.status,'energy-measured');assert.deepEqual(r.stableSeconds,[5,6,7,8,9]);
 assert.equal(r.stableMeanRms,.0005);assert.equal(r.stablePeakRms,.0007);
 assert.equal(r.switchIntervalSharedOutputFailures,1);
 assert.equal(r.clockUncertaintyMs,50);assert.equal(r.mediaDelayBoundVerified,false);
 for(const key of ['independentCellularDownlinkVerified','intelligibleVoiceVerified','fullDuplexVerified',
   'analogOnlySpeakerIsolationVerified']) assert.equal(r[key],false);
 for(const row of f.windows) {row.meanRms=.5;row.peakRms=.8;}
 const loud=assessCaptureLoopback(f);
 assert.equal(loud.stableMeanRms,.5);assert.equal(loud.independentCellularDownlinkVerified,false);
 assert.equal(loud.intelligibleVoiceVerified,false);
});

test('capture assessment refuses absent identity, phase, clock and energy evidence',async()=>{
 const {assessCaptureLoopback}=await import('./phone_call_state.mjs');
 const mutations=[f=>{f.tap='other';},f=>{f.inputs.ownedInputs[0].source=1;},
  f=>{f.outputs.ownedOutputs=[{io:13}];},f=>{f.clock.receivedAtMs+=2000;},
  f=>{f.clock.receivedAtMs=f.clock.sentAtMs-1;},f=>{f.isolation.ok=false;},
  f=>{f.isolation.phases.pop();},f=>{f.isolation.phases.push(f.isolation.phases[1]);},
  f=>{f.isolation.phases[3].uptime='203.00';},f=>{f.isolation.phases[3].uptime='240.00';},
  f=>{f.windows[5].meanRms=NaN;},f=>{f.windows[5].startedAtMs=f.windows[4].startedAtMs;},
  f=>{f.windows=f.windows.slice(0,5);},f=>{f.windows[5].peakRms=0;}];
 for(const mutate of mutations) {
  const f=captureAssessmentFixture();mutate(f);const r=assessCaptureLoopback(f);
  assert.equal(r.status,'unavailable',JSON.stringify(f));assert.equal(r.fullDuplexVerified,false);
 }
});

test('DMA counter progress distinguishes stopped capture from silence without certifying origin',async()=>{
 const {assessCaptureProgress}=await import('./phone_call_state.mjs');
 const rows=Array.from({length:7},(_,i)=>({phase:'capture-pcm-progress',uptime:(200+i).toFixed(2),
  state:'RUNNING',owner:20,hwPtr:100+i*8000,applPtr:80+i*8000}));
 let r=assessCaptureProgress(rows);
 assert.equal(r.status,'running-and-advancing');assert.equal(r.hardwareFramesPerSecond,8000);
 assert.equal(r.dmaProgressVerified,true);assert.equal(r.signalOriginVerified,false);
 const still=rows.map(row=>({...row,hwPtr:100,applPtr:80}));
 assert.equal(assessCaptureProgress(still).status,'running-without-progress');
 assert.equal(assessCaptureProgress(still).dmaProgressVerified,false);
 for(const change of [{state:'closed'},{hwPtr:null},{owner:21},{uptime:'199.00'},{hwPtr:1}]) {
  const bad=rows.map(row=>({...row}));Object.assign(bad[3],change);
  assert.equal(assessCaptureProgress(bad).dmaProgressVerified,false);
 }
 assert.equal(assessCaptureProgress([]).status,'unavailable');
});

test('existing PCM16 native statistics require all capture and recovery evidence, never voice proof',async()=>{
 const {nativeDumpEvidenceAllowed}=await import('./phone_call_state.mjs');
 const rows=[{phase:'native-dump-started',uptimeMs:100000,device:16},
  {phase:'native-dump-speaker-disabled',uptime:'101.20'},
  {phase:'native-dump-speaker-restored',uptime:'104.50'},
  ...Array.from({length:6},(_,second)=>({phase:'native-dump-energy',second,frames:8000,mean:0,hardwareRingPositionChanges:200,hwAdvancesAtStableRingPosition:0,checkedBlocks:second%3===2 ? 9:8,repeatedBlocks:0,
   rms:.1,peak:.2,channelRms:[.1,.1],channelPeak:[.2,.2],startedUptimeMs:100000+second*1000,uptimeMs:101000+second*1000})),
  {phase:'native-dump-finished',result:0,frames:48000,bins:6,captureElapsedMs:6000,
   configuredRate:48000,channels:2,periodFrames:960,bufferPeriods:2,access:'mmap-noirq',noPeriodWakeupSupported:true,clockVerified:false,cleanupError:0,audioSaved:false,voiceVerified:false},
  {phase:'native-dump-routes-restored',uptime:'107.00'}];
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows}),true);
 const fast=rows.map(row=>({...row}));
 for(const row of fast) if(row.phase==='native-dump-energy') {row.frames=24000;row.checkedBlocks=25;}
 fast[9].frames=144000;
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:fast}),true);
 fast[9].clockVerified=true;
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:fast}),false);
 const changes=[r=>r.pop(),r=>r.push({...r[0]}),r=>{r[0].device=0;},
  r=>{r[1].uptime='103.00';},r=>{r[3].rms=NaN;},r=>{r[4].frames=7999;},
  r=>{r[5].second=1;},r=>{r[6].startedUptimeMs--;},
  r=>{r[9].voiceVerified=true;},r=>{r[9].cleanupError=-5;},r=>{r[9].audioSaved=true;},
  r=>{r[9].frames=47999;},r=>{r[9].captureElapsedMs=100;},r=>{r[9].result=-32;},r=>{r[9].channels=1;},r=>{r[3].hardwareRingPositionChanges=-1;},r=>{r[3].hwAdvancesAtStableRingPosition=NaN;},r=>{r[9].periodFrames=640;},
  r=>{r[9].access='readi';},r=>{r[3].channelRms=[0,0];},r=>{r[3].channelPeak=[.1,.1];}];
 for(const change of changes) {const copy=rows.map(r=>({...r}));change(copy);assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:copy}),false);}
 assert.equal(nativeDumpEvidenceAllowed({ok:false,rows}),false);
 assert.equal(nativeDumpEvidenceAllowed(null),false);
});

test('microphone isolation requires four disabled inputs and both speaker controls preserved',async()=>{
 const {nativeDumpEvidenceAllowed}=await import('./phone_call_state.mjs');
 const rows=[{phase:'native-dump-started',uptimeMs:100000,device:16},
  {phase:'native-dump-microphones-disabled',uptime:'101.20'},
  {phase:'native-dump-microphones-restored',uptime:'104.80'},
  ...Array.from({length:6},(_,second)=>({phase:'native-dump-energy',second,frames:48000,mean:0,hardwareRingPositionChanges:200,hwAdvancesAtStableRingPosition:0,checkedBlocks:50,repeatedBlocks:0,
   rms:.1,peak:.2,channelRms:[.1,.1],channelPeak:[.2,.2],startedUptimeMs:100000+second*1000,uptimeMs:101000+second*1000})),
  {phase:'native-dump-finished',result:0,frames:288000,bins:6,captureElapsedMs:6000,
   configuredRate:48000,channels:2,periodFrames:960,bufferPeriods:2,access:'mmap-noirq',noPeriodWakeupSupported:true,clockVerified:false,cleanupError:0,audioSaved:false,voiceVerified:false},
  {phase:'native-dump-routes-restored',uptime:'107.00'},
  {phase:'native-dump-microphone-state',point:'isolation-disabled',enabled:[false,false,false,false]},
  {phase:'native-dump-route',point:'isolation-disabled',speakerEnabled:true,mixerEnabled:true,position:'DUMP_POS_DAC1_E',adc0:'ADC_IN_DAC1',adc0Source:'ADC_SOURCE_IIS',ap01RecordRoute:'AP01_TO_DSP_DISABLE'}];
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows},'microphone'),true);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows},'speaker'),false);
 const ap01=structuredClone(rows);ap01.at(-1).ap01RecordRoute='AP01_TO_DSP_ENABLE';
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:ap01},'microphone','endpoint','original','ap01'),true);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:ap01},'microphone'),false);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows},'microphone','endpoint','original','ap01'),false);
 ap01.at(-1).adc0Source='ADC_SOURCE_VBCIF';
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:ap01},'microphone','endpoint','vbcif','ap01'),true);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:ap01},'microphone','mixer','vbcif','ap01'),false);
 const analog=structuredClone(ap01);
 analog.at(-2).kind='analog-mixer';analog.at(-2).functionEnabled=[true,true,false,false];
 analog.unshift({phase:'native-dump-microphone-state',point:'isolation-restored',kind:'analog-mixer',enabled:[true,true,false,false],functionEnabled:[true,true,false,false]});
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:analog},'analog-microphone','endpoint','vbcif','ap01'),true);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:analog},'microphone','endpoint','vbcif','ap01'),false);
 for(const change of [r=>delete r.at(-2).kind,r=>delete r.at(-2).functionEnabled,r=>r.at(-2).functionEnabled[0]=false,r=>r.at(-2).functionEnabled[3]=true,r=>r.at(-2).enabled[1]=true,r=>r[0].functionEnabled[1]=false,r=>r.shift()]) {
  const altered=structuredClone(analog);change(altered);
  assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:altered},'analog-microphone','endpoint','vbcif','ap01'),false);
 }
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:analog},'analog-microphone','endpoint','original','ap01'),false);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:analog},'analog-microphone','endpoint','vbcif','original'),false);
 const vbcif=structuredClone(rows);vbcif.at(-1).adc0Source='ADC_SOURCE_VBCIF';
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:vbcif},'microphone','endpoint','vbcif'),true);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:vbcif},'microphone'),false);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows},'microphone','endpoint','vbcif'),false);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:vbcif},'microphone','mixer','vbcif'),false);
 const v1=structuredClone(rows);v1.at(-1).position='DUMP_POS_V1';v1.at(-1).adc0='ADC_IN_DAC_LOOP';
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:v1},'microphone','mixer'),true);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:v1},'microphone','endpoint'),false);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows},'microphone','mixer'),false);
 for(const field of ['speakerEnabled','mixerEnabled']) {
  const altered=structuredClone(rows);altered.at(-1)[field]=false;
  assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:altered},'microphone'),false);
 }
 for(let index=0;index<4;index++) {
  const altered=structuredClone(rows);altered.at(-2).enabled[index]=true;
  assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:altered},'microphone'),false);
 }
 for(const restoreAt of ['105.01','107.00']) {
  const late=structuredClone(rows);late[2].uptime=restoreAt;
  assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:late},'microphone'),false);
 }
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows:rows.slice(0,-2)},'microphone'),false);
 assert.equal(nativeDumpEvidenceAllowed({ok:true,rows},'arbitrary'),false);
});

test('terminal ART abort discards its JSON and repeats only the same readonly state query once',async()=>{
 const calls=[],events=[];
 const value=await readPhoneState('/fixed/adb','S8090S00402142011746',{
  run:async(...args)=>{calls.push(args);if(calls.length===1)throw Object.assign(Error('abort'),{code:134,killed:false,signal:null,stdout:JSON.stringify(snapshot('ACTIVE',true))});return {stdout:JSON.stringify(snapshot('IDLE'))};},
  observed:event=>events.push(event)});
 assert.equal(value.current_call_state,'IDLE');assert.equal(value.call_active_verified,false);
 assert.equal(calls.length,2);assert.deepEqual(calls[0],calls[1]);
 assert.ok(calls[0][1].at(-1).endsWith("--call-state'"));
 assert.deepEqual(events,[{phase:'cellular-probe-retry',reason:'process-aborted',discardedOutput:true}]);
});
test('second abort, timeout, signal, disconnect and malformed successful output never bypass state checks',async()=>{
 for(const error of [{code:134,killed:false,signal:null},{code:134,killed:true,signal:null},{code:134,killed:false,signal:'SIGTERM'},{code:1,killed:false,signal:null}]) {
  let calls=0;
  await assert.rejects(readPhoneState('/fixed/adb','S8090S00402142011746',{
   run:async()=>{calls++;throw Object.assign(Error('failed'),error);},observed:()=>{}}));
  assert.equal(calls,error.code===134 && error.killed===false && error.signal==null ? 2:1);
 }
 let calls=0;
 await assert.rejects(readPhoneState('/fixed/adb','S8090S00402142011746',{
  run:async()=>{calls++;return {stdout:'not state'};},observed:()=>{}}));
 assert.equal(calls,1);
});
test('fresh ACTIVE after terminal readonly abort still requires the full strict status schema',async()=>{
 let calls=0;
 const run=async()=>{if(++calls===1)throw Object.assign(Error('abort'),{code:134,killed:false,signal:null});return {stdout:JSON.stringify(snapshot('ACTIVE',true))};};
 const value=await readPhoneState('/fixed/adb','S8090S00402142011746',{run,observed:()=>{}});
 assert.equal(value.call_active_verified,true);assert.equal(calls,2);
});


test('native voice PCM9 requires ten real seconds, IRQ mono profile and complete isolated/restored controls',async()=>{
 const {nativeVoiceEvidenceAllowed}=await import('./phone_call_state.mjs');
 const rows=[{phase:'native-dump-started',device:9,uptimeMs:100000},
  ...Array.from({length:10},(_,second)=>({phase:'native-dump-energy',second,frames:8000,rms:.1,peak:.2,mean:0,
   channelRms:[.1],channelPeak:[.2],checkedBlocks:Math.floor((second+1)*8000/960)-Math.floor(second*8000/960),repeatedBlocks:0,
   hardwareRingPositionChanges:190,hwAdvancesAtStableRingPosition:0,startedUptimeMs:100000+second*1000,uptimeMs:101000+second*1000})),
  {phase:'native-dump-finished',result:0,cleanupError:0,configuredRate:8000,channels:1,periodFrames:960,bufferPeriods:2,
   access:'mmap-irq',noPeriodWakeupSupported:false,clockVerified:false,audioSaved:false,voiceVerified:false,bins:10,frames:80000,captureElapsedMs:10000},
  {phase:'native-voice-output-muted',uptime:'103.20'}, {phase:'native-voice-output-restored',uptime:'106.20'},
  {phase:'native-voice-restored',uptime:'111.20'},
  ...['baseline','isolated','restored'].map(point=>({phase:'native-voice-controls',point,kind:'digital-output-mute',digitalMutes:point==='isolated' ? [true,true,true]:[false,false,true],inputs:[true,true,false,false],functions:[true,true,false,false]}))];
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows}),true);
 const oneRestoredSecond=structuredClone(rows);oneRestoredSecond[12].uptime='104.40';oneRestoredSecond[13].uptime='108.90';
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:oneRestoredSecond}),true);
 const directed=[...rows,{phase:'native-voice-direction',bytes:620,transportResult:0,recordType:1,initialTail:0,tailRestored:true,restored:true,firmwareSupportVerified:false}];
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:directed}),true);
 for(const bad of [{bytes:616},{transportResult:-5},{restored:false},{firmwareSupportVerified:true},{tailRestored:false},{recordType:0}])
  assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:[...rows,{...directed.at(-1),...bad}]}),false);
 const analog=structuredClone(directed);analog[12].phase='native-voice-inputs-disabled';analog[13].phase='native-voice-inputs-restored';
 for(const r of analog.filter(r=>r.phase==='native-voice-controls')) {
  r.kind='analog-mixer';r.digitalMutes=[false,false,true];if(r.point==='isolated')r.inputs=[false,false,false,false];
 }
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:analog}),true);
 const audibleMic=structuredClone(analog);audibleMic.find(r=>r.point==='isolated').inputs[0]=true;
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:audibleMic}),false);
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:analog.slice(0,-1)}),false);
 const gain=structuredClone(rows);gain[12].phase='native-voice-gain-reduced';gain[13].phase='native-voice-gain-restored';
 for(const r of gain.filter(r=>r.phase==='native-voice-controls')) {r.kind='analog-gain';r.digitalMutes=[false,false,true];r.gains=r.point==='isolated' ? [0,0]:[7,7];}
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:gain}),true);
 const unrestoredGain=structuredClone(gain);unrestoredGain.find(r=>r.point==='restored').gains[1]=0;
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:unrestoredGain}),false);
 const dump=structuredClone(gain);dump[0].device=16;dump[11].configuredRate=48000;dump[11].channels=2;dump[11].frames=480000;
 for(const r of dump.filter(r=>r.phase==='native-dump-energy')) {r.frames=48000;r.channelRms=[.1,.1];r.channelPeak=[.2,.2];r.checkedBlocks=50;}
 for(const r of dump.filter(r=>r.phase==='native-voice-controls'))Object.assign(r,{dumpPoint:'DUMP_POS_DAC1_E',adc0:'ADC_IN_DAC1',adc0Source:'ADC_SOURCE_VBCIF',ap01:'AP01_TO_DSP_ENABLE',dumpEnabled:true});
 dump.push({phase:'native-voice-dump-irq-route',uptime:'100.10'});
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:dump}),true);
 const reg=structuredClone(dump);reg[12].phase='native-voice-inputs-disabled';reg[13].phase='native-voice-inputs-restored';
 for(const r of reg.filter(r=>r.phase==='native-voice-controls')) {r.kind='analog-register';delete r.gains;r.analogRegister=r.point==='isolated' ? 0xa000:0xa003;if(r.point==='isolated')r.inputs=[false,false,false,false];}
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:reg}),true);
 const dac0=structuredClone(reg);
 for(const r of dac0.filter(r=>r.phase==='native-voice-controls'))Object.assign(r,{dumpPoint:'DUMP_POS_DAC0_E',adc0:'ADC_IN_DAC0'});
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:dac0}),true);
 const direct=structuredClone(reg);
 for(const r of direct.filter(r=>r.phase==='native-voice-controls'))r.ap01='AP01_TO_DSP_DISABLE';
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:direct}),true);
 const mixedAp01=structuredClone(direct);mixedAp01.find(r=>r.point==='isolated').ap01='AP01_TO_DSP_ENABLE';
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:mixedAp01}),false);
 const mixedTap=structuredClone(dac0);mixedTap.find(r=>r.point==='isolated').adc0='ADC_IN_DAC1';
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:mixedTap}),false);
 for(const value of [0xa001,0xb000,-1,65536]) {const bad=structuredClone(reg);bad.find(r=>r.point==='isolated').analogRegister=value;assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:bad}),false);}
 const wrongDump=structuredClone(dump);wrongDump.find(r=>r.point==='isolated').adc0Source='ADC_SOURCE_IIS';
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:wrongDump}),false);
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:dump.slice(0,-1)}),false);
 const saved=structuredClone(dump);saved[11].audioSaved=true;saved[11].sampleBytes=480000*4;
 assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:saved}),true);
 saved[11].sampleBytes-=4;assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:saved}),false);
 const changes=[r=>r[0].device=16,r=>r[1].frames=8001,r=>r[1].channelRms=[.1,.1],r=>r[1].repeatedBlocks=99,
  r=>r[11].access='mmap-noirq',r=>r[11].result=-32,r=>r[11].cleanupError=1,r=>r[11].captureElapsedMs=6000,
  r=>r[12].uptime='101.20',r=>r[13].uptime='109.20',r=>r[14].uptime='109.90',
  r=>r.at(-2).digitalMutes[0]=false,r=>r.at(-1).inputs[1]=false,r=>r.at(-1).digitalMutes[0]=true,r=>r.at(-1).functions[0]=false,
  r=>r.pop(),r=>r.push({...r[0]})];
 for(const change of changes){const altered=structuredClone(rows);change(altered);assert.equal(nativeVoiceEvidenceAllowed({ok:true,rows:altered}),false);}
 assert.equal(nativeVoiceEvidenceAllowed({ok:false,rows}),false);
});
