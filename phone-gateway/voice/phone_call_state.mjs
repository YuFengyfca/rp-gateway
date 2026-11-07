// Read-only, fixed-device cellular guard for the authorized test runner.
import {execFile,spawn} from 'node:child_process';
import {StringDecoder} from 'node:string_decoder';
import {promisify} from 'node:util';
import {performance} from 'node:perf_hooks';
const execute = promisify(execFile);
const keys = ['status','scope','current_call_state','aggregate_call_state','call_active_verified',
  'incoming_ringing_observed','subscription_verified','remote_voice_verified','answer_enabled',
  'calls_placed','audio_objects_created','settings_written'];

const attemptPattern=/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

// Authentication may resend INVITE frames; it must not add another dial action.
export function nativeDialEvidenceAllowed(destinations,dialActions) {
  return dialActions===1 && Array.isArray(destinations) && destinations.length>0 && destinations.length<=16 &&
    destinations.every(value=>value==='10010');
}

export function nativeIncomingEvidenceAllowed(destinations,dialActions,receivedCalls) {
  return Array.isArray(destinations) && destinations.length===0 && dialActions===0 && receivedCalls===1;
}

export function captureLoopbackInputAllowed(metadata) {
  const rows=metadata?.ownedInputs;
  if(metadata?.cellularActiveVerified!==true || metadata?.ownInputAssociated!==true ||
     !Array.isArray(rows) || rows.length!==1) return false;
  const row=rows[0];
  return ['source','threadSource','halSource','trackSource'].every(key=>row[key]===6) &&
    row.halType===18 && row.captureSilenced===false && row.threadKind==='RECORD' &&
    row.inputDevices===2147483652 && row.threadDevice===2147483652 &&
    [row.io,row.port,row.session,row.clientRate,row.inputRate,row.trackRate].every(value=>Number.isInteger(value) && value>0);
}

export function captureLoopbackOutputsAllowed(metadata) {
  return metadata?.cellularActiveVerified===true && metadata?.ownOutputAssociated===false &&
    Array.isArray(metadata?.ownedOutputs) && metadata.ownedOutputs.length===0;
}

export function assessCaptureProgress(rows) {
  const base={status:'unavailable',dmaProgressVerified:false,signalOriginVerified:false};
  if(!Array.isArray(rows) || rows.length<3 || rows.length>10) return base;
  let time=-1,hw=-1;
  for(const row of rows) {
    if(row?.state!=='RUNNING') return {...base,status:'capture-not-running'};
    if(!/^\d+\.\d+$/.test(row.uptime) ||
       ![row.owner,row.hwPtr,row.applPtr].every(Number.isSafeInteger) || row.owner<=0 ||
       row.hwPtr<0 || row.applPtr<0) return {...base,status:'invalid-counters'};
    if(row.owner!==rows[0].owner) return {...base,status:'owner-changed'};
    const now=Number(row.uptime);
    if(now<=time || row.hwPtr<hw) return {...base,status:'counter-or-clock-reset'};
    time=now;hw=row.hwPtr;
  }
  const first=rows[0],last=rows.at(-1),seconds=Number(last.uptime)-Number(first.uptime);
  if(seconds<2 || seconds>10) return {...base,status:'unbounded-observation'};
  const delta=last.hwPtr-first.hwPtr;
  return {...base,status:delta>0 ? 'running-and-advancing' : 'running-without-progress',
    dmaProgressVerified:delta>0,observedSeconds:seconds,hardwareFrameDelta:delta,
    hardwareFramesPerSecond:delta/seconds};
}

export function nativeDumpEvidenceAllowed(result,isolation='speaker',point='endpoint',source='original',bridge='original') {
  const microphoneIsolation=['microphone','analog-microphone'].includes(isolation);
  if(isolation==='analog-microphone' && (source!=='vbcif' || bridge!=='ap01' || point!=='endpoint')) return false;
  if(!['original','ap01'].includes(bridge) || (bridge==='ap01' && (!microphoneIsolation || point!=='endpoint'))) return false;
  if(!['original','vbcif'].includes(source) || (source==='vbcif' && (!microphoneIsolation || point!=='endpoint'))) return false;
  if(!['speaker','microphone','analog-microphone'].includes(isolation)) return false;
  if(!['endpoint','mixer'].includes(point) || (point==='mixer' && !microphoneIsolation)) return false;
  const disablePhase=microphoneIsolation ? 'native-dump-microphones-disabled':'native-dump-speaker-disabled';
  const restorePhase=microphoneIsolation ? 'native-dump-microphones-restored':'native-dump-speaker-restored';
  const rows=result?.rows;
  if(result?.ok!==true || !Array.isArray(rows) || rows.length>32) return false;
  const final=rows.filter(row=>row?.phase==='native-dump-finished');
  const energy=rows.filter(row=>row?.phase==='native-dump-energy');
  if(final.length!==1 || final[0].result!==0 || !Number.isSafeInteger(final[0].frames) ||
     final[0].frames<=0 || final[0].frames>576000 || final[0].bins!==6 ||
     final[0].configuredRate!==48000 || final[0].channels!==2 || final[0].periodFrames!==960 ||
     final[0].bufferPeriods!==2 || final[0].access!=='mmap-noirq' || typeof final[0].noPeriodWakeupSupported!=='boolean' || final[0].clockVerified!==false ||
     final[0].cleanupError!==0 || final[0].audioSaved!==false || final[0].voiceVerified!==false ||
     !Number.isSafeInteger(final[0].captureElapsedMs) || final[0].captureElapsedMs<6000 || final[0].captureElapsedMs>6200 || energy.length!==6)
    return false;
  for(let index=0;index<energy.length;index++) {
    const row=energy[index];
    if(row.second!==index || !Number.isSafeInteger(row.frames) || row.frames<0 || row.frames>576000 ||
       !Number.isFinite(row.rms) || row.rms<0 ||
       !Array.isArray(row.channelRms) || row.channelRms.length!==2 ||
       !Array.isArray(row.channelPeak) || row.channelPeak.length!==2 ||
       row.channelRms.some((v,i)=>!Number.isFinite(v) || v<0 || !Number.isFinite(row.channelPeak[i]) || row.channelPeak[i]<v || row.channelPeak[i]>1) ||
       Math.abs((row.channelRms[0]**2+row.channelRms[1]**2)/2-row.rms**2)>1e-8 ||
       Math.abs(Math.max(...row.channelPeak)-row.peak)>1e-8 ||
       !Number.isFinite(row.mean) || Math.abs(row.mean)>row.rms+1e-8 ||
       !Number.isSafeInteger(row.hardwareRingPositionChanges) || row.hardwareRingPositionChanges<0 || row.hardwareRingPositionChanges>1000000 ||
       !Number.isSafeInteger(row.hwAdvancesAtStableRingPosition) || row.hwAdvancesAtStableRingPosition<0 || row.hwAdvancesAtStableRingPosition>1000000 ||
       !Number.isSafeInteger(row.checkedBlocks) || row.checkedBlocks<0 || row.checkedBlocks>Math.ceil(row.frames/960) ||
       !Number.isSafeInteger(row.repeatedBlocks) || row.repeatedBlocks<0 || row.repeatedBlocks>row.checkedBlocks ||
       !Number.isFinite(row.peak) || row.peak<row.rms || row.peak>1 ||
       !Number.isSafeInteger(row.startedUptimeMs) || !Number.isSafeInteger(row.uptimeMs) ||
       row.uptimeMs-row.startedUptimeMs!==1000 ||
       (index>0 && row.startedUptimeMs!==energy[index-1].uptimeMs)) return false;
  }
  for(const name of ['native-dump-started',disablePhase,restorePhase,'native-dump-routes-restored']) {
    if(rows.filter(row=>row?.phase===name).length!==1) return false;
  }
  const started=rows.find(row=>row.phase==='native-dump-started');
  if(started.device!==16 || !Number.isSafeInteger(started.uptimeMs) || started.uptimeMs<=0) return false;
  if(energy[0].startedUptimeMs!==started.uptimeMs ||
    energy.reduce((sum,row)=>sum+row.frames,0)!==final[0].frames ||
    energy.reduce((sum,row)=>sum+row.checkedBlocks,0)!==Math.floor(final[0].frames/960)) return false;
  const phaseTime=name=>{
    const value=rows.find(row=>row.phase===name)?.uptime;
    return typeof value==='string' && /^\d+\.\d+$/.test(value) ? Number(value)*1000 : NaN;
  };
  const disabled=phaseTime(disablePhase),restored=phaseTime(restorePhase);
  const routes=phaseTime('native-dump-routes-restored');
  if(![disabled,restored,routes].every(Number.isFinite) || disabled<started.uptimeMs ||
    restored-disabled<2500 || restored-disabled>5000 || routes<restored) return false;
  if(microphoneIsolation) {
    if(disabled<started.uptimeMs+1000 || restored>started.uptimeMs+5000) return false;
    const snapshots=rows.filter(row=>row?.phase==='native-dump-microphone-state' && row.point==='isolation-disabled');
    const routing=rows.filter(row=>row?.phase==='native-dump-route' && row.point==='isolation-disabled');
    if(snapshots.length!==1 || routing.length!==1 || routing[0].speakerEnabled!==true || routing[0].mixerEnabled!==true ||
      routing[0].position!==(point==='mixer' ? 'DUMP_POS_V1':'DUMP_POS_DAC1_E') ||
      routing[0].adc0!==(point==='mixer' ? 'ADC_IN_DAC_LOOP':'ADC_IN_DAC1') ||
      routing[0].adc0Source!==(source==='vbcif' ? 'ADC_SOURCE_VBCIF':'ADC_SOURCE_IIS') ||
      routing[0].ap01RecordRoute!==(bridge==='ap01' ? 'AP01_TO_DSP_ENABLE':'AP01_TO_DSP_DISABLE') ||
      !Array.isArray(snapshots[0].enabled) || snapshots[0].enabled.length!==4 ||
      snapshots[0].enabled.some(value=>value!==false)) return false;
    if(isolation==='microphone' && snapshots[0].kind==='analog-mixer') return false;
    if(isolation==='analog-microphone' && (snapshots[0].kind!=='analog-mixer' ||
      !Array.isArray(snapshots[0].functionEnabled) || snapshots[0].functionEnabled.length!==4 ||
      snapshots[0].functionEnabled.some((v,i)=>v!==[true,true,false,false][i]))) return false;
    if(isolation==='analog-microphone') {
      const restoredSnapshot=rows.filter(row=>row?.phase==='native-dump-microphone-state' && row.point==='isolation-restored');
      if(restoredSnapshot.length!==1 || restoredSnapshot[0].kind!=='analog-mixer' ||
         !Array.isArray(restoredSnapshot[0].functionEnabled) || restoredSnapshot[0].functionEnabled.length!==4 ||
         restoredSnapshot[0].functionEnabled.some((v,i)=>v!==[true,true,false,false][i])) return false;
    }
  }
  return true; // Fixed-node energy capture and restoration, never voice proof.
}

export function nativeVoiceEvidenceAllowed(result) {
  const rows=result?.rows;
  if(result?.ok!==true || !Array.isArray(rows) || rows.length>40 || rows.some(r=>!r || typeof r!=='object')) return false;
  const one=phase=>{const found=rows.filter(r=>r.phase===phase);return found.length===1 ? found[0]:null;};
  const start=one('native-dump-started'),end=one('native-dump-finished');
  const dump=start?.device===16,rate=dump ? 48000:8000,channels=dump ? 2:1;
  if(!start || ![9,16].includes(start.device) || !Number.isSafeInteger(start.uptimeMs) || start.uptimeMs<=0 || !end ||
    end.result!==0 || end.cleanupError!==0 || end.configuredRate!==rate || end.channels!==channels ||
    end.periodFrames!==960 || end.bufferPeriods!==2 || end.access!=='mmap-irq' ||
    typeof end.noPeriodWakeupSupported!=='boolean' || end.clockVerified!==false || typeof end.audioSaved!=='boolean' || end.voiceVerified!==false ||
    !Number.isSafeInteger(end.frames) || end.frames<=0 || end.frames>rate*20 || end.bins!==10 ||
    !Number.isSafeInteger(end.captureElapsedMs) || end.captureElapsedMs<10000 || end.captureElapsedMs>10200) return false;
  if(end.audioSaved && (!dump || end.sampleBytes!==end.frames*channels*2)) return false;
  const bins=rows.filter(r=>r.phase==='native-dump-energy');
  if(bins.length!==10 || bins.reduce((sum,r)=>sum+r.frames,0)!==end.frames) return false;
  for(let i=0;i<10;i++) {
    const r=bins[i];
    if(r.second!==i || !Number.isSafeInteger(r.frames) || r.frames<0 || r.frames>rate*20 ||
      r.startedUptimeMs!==start.uptimeMs+i*1000 || r.uptimeMs!==start.uptimeMs+(i+1)*1000 ||
      !Number.isFinite(r.rms) || r.rms<0 || !Number.isFinite(r.peak) || r.peak<r.rms || r.peak>1 ||
      !Number.isFinite(r.mean) || Math.abs(r.mean)>r.rms+1e-8 ||
      !Array.isArray(r.channelRms) || r.channelRms.length!==channels || r.channelRms.some(v=>!Number.isFinite(v) || v<0 || v>1) ||
      Math.abs(Math.sqrt(r.channelRms.reduce((sum,v)=>sum+v*v,0)/channels)-r.rms)>1e-8 ||
      !Array.isArray(r.channelPeak) || r.channelPeak.length!==channels || r.channelPeak.some((v,i)=>!Number.isFinite(v) || v<r.channelRms[i] || v>1) || Math.max(...r.channelPeak)!==r.peak ||
      !Number.isSafeInteger(r.checkedBlocks) || r.checkedBlocks<0 || r.checkedBlocks>Math.ceil(r.frames/960) ||
      !Number.isSafeInteger(r.repeatedBlocks) || r.repeatedBlocks<0 || r.repeatedBlocks>r.checkedBlocks ||
      !Number.isSafeInteger(r.hardwareRingPositionChanges) || r.hardwareRingPositionChanges<0 ||
      !Number.isSafeInteger(r.hwAdvancesAtStableRingPosition) || r.hwAdvancesAtStableRingPosition<0) return false;
  }
  if(bins.reduce((sum,r)=>sum+r.checkedBlocks,0)!==Math.floor(end.frames/960)) return false;
  const ms=phase=>{const v=one(phase)?.uptime;return typeof v==='string' && /^\d+\.\d+$/.test(v) ? Number(v)*1000:NaN;};
  const kind=rows.find(r=>r.phase==='native-voice-controls' && r.point==='baseline')?.kind;
  const register=kind==='analog-register';
  const analog=kind==='analog-mixer' || register;
  const gain=kind==='analog-gain';
  if(!['analog-mixer','analog-gain','analog-register','digital-output-mute'].includes(kind)) return false;
  const disabled=ms(gain ? 'native-voice-gain-reduced':analog ? 'native-voice-inputs-disabled':'native-voice-output-muted'),restored=ms(gain ? 'native-voice-gain-restored':analog ? 'native-voice-inputs-restored':'native-voice-output-restored'),closed=ms('native-voice-restored');
  if(![disabled,restored,closed].every(Number.isFinite) || disabled<start.uptimeMs+2000 ||
    restored-disabled<2500 || restored-disabled>6000 || restored>start.uptimeMs+9000 || closed<start.uptimeMs+10000) return false;
  const controls=rows.filter(r=>r.phase==='native-voice-controls');
  if(controls.length!==3) return false;
  for(const point of ['baseline','isolated','restored']) {
    const matched=controls.filter(r=>r.point===point);
    if(matched.length!==1) return false;
    const r=matched[0];
    if(r.kind!==kind || !Array.isArray(r.digitalMutes) || r.digitalMutes.length!==3 || r.digitalMutes.some(v=>typeof v!=='boolean') || !Array.isArray(r.inputs) || r.inputs.length!==4 || r.inputs.some(v=>typeof v!=='boolean') ||
      !Array.isArray(r.functions) || r.functions.length!==4 || r.functions.some((v,i)=>v!==[true,true,false,false][i])) return false;
  }
  const input=point=>controls.find(r=>r.point===point).inputs;
  if(!input('baseline').some(Boolean) || input('restored').some((v,i)=>v!==input('baseline')[i]) ||
    (analog ? input('isolated').some(Boolean):input('isolated').some((v,i)=>v!==input('baseline')[i]))) return false;
  const mutes=point=>controls.find(r=>r.point===point).digitalMutes;
  if(mutes('baseline').every(Boolean) || mutes('restored').some((v,i)=>v!==mutes('baseline')[i]) ||
    (analog || gain ? mutes('isolated').some((v,i)=>v!==mutes('baseline')[i]):mutes('isolated').some(v=>v!==true))) return false;
  if(gain) {
    const gains=point=>controls.find(r=>r.point===point).gains;
    if(controls.some(r=>!Array.isArray(r.gains) || r.gains.length!==2 || r.gains.some(v=>!Number.isInteger(v) || v<0 || v>7)) ||
      !gains('baseline').some(v=>v>0) || gains('isolated').some(v=>v!==0) || gains('restored').some((v,i)=>v!==gains('baseline')[i])) return false;
  }
  if(register) {
    const values=controls.map(r=>r.analogRegister);
    if(!dump || values.some(v=>!Number.isInteger(v) || v<0 || v>65535) ||
      (values[0]&15)!==3 || (values[1]&15)!==0 || values[2]!==values[0] || (values[0]&65520)!==(values[1]&65520)) return false;
  }
  const dumpTap=controls[0]?.dumpPoint==='DUMP_POS_DAC0_E' ? 'DAC0':'DAC1';
  const ap01=controls[0]?.ap01;
  if(dump && (!(gain || register) || !one('native-voice-dump-irq-route') || controls.some(r=>r.dumpPoint!==`DUMP_POS_${dumpTap}_E` || r.adc0!==`ADC_IN_${dumpTap}` ||
    r.adc0Source!=='ADC_SOURCE_VBCIF' || !['AP01_TO_DSP_ENABLE','AP01_TO_DSP_DISABLE'].includes(ap01) || r.ap01!==ap01 || r.dumpEnabled!==true))) return false;
  const direction=rows.filter(r=>r.phase==='native-voice-direction');
  if(direction.length>1 || direction.some(r=>r.bytes!==620 || r.transportResult!==0 || r.restored!==true || r.firmwareSupportVerified!==false ||
    ![1,2].includes(r.recordType) || !Number.isSafeInteger(r.initialTail) || r.initialTail<0 || r.initialTail>0xffffffff || r.tailRestored!==true)) return false;
  if(analog && !register && direction.length!==1) return false;
  if(dump && direction.length) return false;
  return true; // Valid native PCM9 statistics, never a claim of cellular speech.
}

// Energy and route metadata can qualify an experiment, never certify speech.
// Keep switch-edge samples out of the stable interval. The margin is an
// analysis convention; RTP/browser delay is not bounded by the ADB clock RTT.
export function assessCaptureLoopback({clock,isolation,windows,inputs,outputs,halEvents,tap}={}) {
  const result={status:'unavailable',reason:'incomplete-metadata',tap,
    independentCellularDownlinkVerified:false,intelligibleVoiceVerified:false,fullDuplexVerified:false,
    mediaDelayBoundVerified:false};
  const refuse=reason=>({...result,reason});
  if(!['DAC0','DAC1'].includes(tap)) return refuse('invalid-tap');
  if(!captureLoopbackInputAllowed(inputs)) return refuse('unverified-capture-input');
  if(!captureLoopbackOutputsAllowed(outputs)) return refuse('owned-playback-not-excluded');
  if(!clock || ![clock.sentAtMs,clock.receivedAtMs,clock.deviceUptimeMs].every(Number.isSafeInteger) ||
     clock.deviceUptimeMs<0 || clock.sentAtMs<=0 || clock.receivedAtMs<clock.sentAtMs ||
     clock.receivedAtMs-clock.sentAtMs>1000) return refuse('unbounded-device-clock');
  const order=['speaker-baseline','capture-loopback-enabled','speaker-disabled',
    'capture-loopback-restored','speaker-restored'];
  if(isolation?.ok!==true || !Array.isArray(isolation.phases) || isolation.phases.length>32)
    return refuse('unconfirmed-restoration');
  const phases={};let last=-1;
  for(const name of order) {
    const matching=isolation.phases.filter(row=>row?.phase===name);
    if(matching.length!==1 || !/^\d+\.\d+$/.test(matching[0].uptime)) return refuse('invalid-phase-times');
    const time=Number(matching[0].uptime)*1000;
    if(!Number.isFinite(time) || time<last) return refuse('invalid-phase-times');
    phases[name]=time;last=time;
  }
  const duration=phases['capture-loopback-restored']-phases['speaker-disabled'];
  if(duration<5000 || duration>10000) return refuse('unexpected-isolation-duration');
  if(!Array.isArray(windows) || windows.length<3 || windows.length>60) return refuse('invalid-energy-windows');
  let priorEnd=-1;
  for(let index=0;index<windows.length;index++) {
    const row=windows[index];
    if(row?.second!==index || !Number.isSafeInteger(row.startedAtMs) || !Number.isSafeInteger(row.endedAtMs) ||
       row.startedAtMs<=priorEnd || row.endedAtMs<row.startedAtMs || row.endedAtMs-row.startedAtMs>2000 ||
       !Number.isFinite(row.meanRms) || row.meanRms<0 || !Number.isFinite(row.peakRms) ||
       row.peakRms<row.meanRms) return refuse('invalid-energy-windows');
    priorEnd=row.endedAtMs;
  }
  const uncertainty=(clock.receivedAtMs-clock.sentAtMs)/2;
  const offset=(clock.receivedAtMs+clock.sentAtMs)/2-clock.deviceUptimeMs;
  const margin=600+uncertainty;
  const disabledAt=offset+phases['speaker-disabled'];
  const restoredAt=offset+phases['capture-loopback-restored'];
  const stable=windows.filter(row=>row.startedAtMs>=disabledAt+margin && row.endedAtMs<=restoredAt-margin);
  const baseline=windows.filter(row=>row.startedAtMs>=offset+phases['speaker-baseline']+margin &&
    row.endedAtMs<=offset+phases['capture-loopback-enabled']-margin);
  if(stable.length<3) return refuse('insufficient-stable-energy-windows');
  const average=rows=>rows.reduce((sum,row)=>sum+row.meanRms,0)/rows.length;
  const failures=Array.isArray(halEvents?.events) ? halEvents.events.filter(row=>
    row?.kind==='write-failed' && Number.isFinite(row.uptimeSeconds) &&
    row.uptimeSeconds*1000>=phases['speaker-disabled']-1000 &&
    row.uptimeSeconds*1000<=phases['speaker-restored']+1000).length : null;
  return {...result,status:'energy-measured',reason:'signal-origin-and-intelligibility-unverified',
    clockUncertaintyMs:uncertainty,analysisEdgeMarginMs:margin,isolationDurationMs:duration,
    stableSeconds:stable.map(row=>row.second),stableMeanRms:average(stable),
    stablePeakRms:Math.max(...stable.map(row=>row.peakRms)),
    baselineSeconds:baseline.map(row=>row.second),baselineMeanRms:baseline.length ? average(baseline) : null,
    switchIntervalSharedOutputFailures:failures,
    captureHardwareProgress:assessCaptureProgress(isolation.phases.filter(row=>row.phase==='capture-pcm-progress')),
    analogOnlySpeakerIsolationVerified:false};
}

// The gate admits a new call. A call already admitted before expiry gets its
// own bounded SIP answer time; closing the gate must not cancel that handshake.
export async function waitForIncomingAnswer(page,admissionDeadlineMs,{now=Date.now,maximumAdmissionMs=30000}={}) {
  const remaining=admissionDeadlineMs-now();
  if(![30000,180000].includes(maximumAdmissionMs) || !Number.isSafeInteger(admissionDeadlineMs) || remaining<=0 || remaining>maximumAdmissionMs)
    throw Error('Incoming admission deadline is invalid or expired');
  await page.waitForFunction(() => (window.mediaCheckReceived || 0)>0 || window.mediaCheckEnded===true,
    undefined,{timeout:remaining});
  const received=await page.evaluate(() => ({count:window.mediaCheckReceived,
    at:window.mediaCheckReceivedAtMs,ended:window.mediaCheckEnded===true}));
  if(received.count!==1 || !Number.isSafeInteger(received.at) || received.at<=0 ||
     received.at>admissionDeadlineMs || received.ended)
    throw Error('No single incoming call admitted before expiry');
  const answerRemaining=received.at+10000-now();
  if(answerRemaining<=0) throw Error('Incoming answer deadline expired');
  await page.waitForFunction(() => window.mediaCheckAnswered===true || window.mediaCheckEnded===true,
    undefined,{timeout:Math.min(answerRemaining,10000)});
  const answered=await page.evaluate(() => ({ok:window.mediaCheckAnswered===true,
    at:window.mediaCheckAnsweredAtMs}));
  if(!answered.ok || !Number.isSafeInteger(answered.at) || answered.at<received.at || answered.at>received.at+10000)
    throw Error('Incoming call did not complete its bounded answer');
  return {receivedAtMs:received.at,answeredAtMs:answered.at};
}

// Local native execution metadata only. This never proves a human heard audio.
export function parseNativePcmMetadata(text,attempt) {
  if(!attemptPattern.test(attempt) || typeof text!=='string' || text.length>2048 || !/^[\x09\x0a\x0d\x20-\x7e]*$/.test(text))
    throw Error('Invalid native PCM metadata');
  const keys=['attempt','local_passed','voice_proven','pipe_accepted_frames','helper_terminal','pipe_failure',
    'helper_exit','native_error','native_accepted_frames','native_drained','cleanup_error','rtp_decoded_packets','rtp_underrun_periods'];
  const optional=['pipe_socket_buffer_bytes'];
  const values=Object.create(null);
  for(const line of text.split(/\r?\n/).filter(Boolean)) {
    const fields=line.split('=');
    if(fields.length!==2 || ![...keys,...optional].includes(fields[0]) || Object.hasOwn(values,fields[0])) throw Error('Ambiguous native PCM metadata');
    values[fields[0]]=fields[1];
  }
  if(keys.some(key=>!Object.hasOwn(values,key)) || values.attempt!==attempt.replaceAll('-','')) throw Error('Native PCM attempt mismatch');
  if(Object.hasOwn(values,'pipe_socket_buffer_bytes') && (!/^[1-9]\d{3,4}$/.test(values.pipe_socket_buffer_bytes) ||
      Number(values.pipe_socket_buffer_bytes)<2560 || Number(values.pipe_socket_buffer_bytes)>16384)) throw Error('Invalid native PCM send queue');
  for(const key of ['local_passed','voice_proven','helper_terminal','native_drained'])
    if(!['true','false'].includes(values[key])) throw Error('Invalid native PCM boolean');
  for(const key of ['pipe_accepted_frames','helper_exit','native_error','native_accepted_frames','cleanup_error','rtp_decoded_packets','rtp_underrun_periods'])
    if(!/^-?(0|[1-9]\d{0,8})$/.test(values[key])) throw Error('Invalid native PCM counter');
  if(!['none','CANCELLED','TIMED_OUT','WRITE_ERROR','INVALID_RESULT','COMPLETE','INTERRUPTED'].includes(values.pipe_failure) || values.voice_proven!=='false')
    throw Error('Invalid native PCM proof boundary');
  return {attempt,voiceProven:false,localExecutionPassed:values.local_passed==='true' && values.helper_terminal==='true' &&
    values.pipe_accepted_frames==='80000' && values.pipe_failure==='none' && values.helper_exit==='0' &&
    values.native_error==='0' && values.native_accepted_frames==='80000' && values.native_drained==='true' && values.cleanup_error==='0',
    rtpInputVerified:Number(values.rtp_decoded_packets)>=50 && Number(values.rtp_underrun_periods)>=0,
    fields:{...values}};
}

export async function readNativePcmMetadata(adb,serial,attempt) {
  if(serial!=='S8090S00402142011746' || !attemptPattern.test(attempt)) throw Error('Invalid native PCM device/attempt');
  const {stdout}=await execute(adb,['-P','5037','-s',serial,'shell','su','--mount-master','-c',
    "'cat /data/user/0/com.callagent.gateway/files/native-pcm-result.properties'"],{timeout:5000,maxBuffer:2048});
  return parseNativePcmMetadata(stdout,attempt);
}

// Signaling metadata only: never return a URI, header body, reason text or SDP.
export function parseCallSipMetadata(payload) {
  if(typeof payload!=='string' || payload.length>65536) return null;
  const header=payload.split(/\r?\n\r?\n/,1)[0];
  const sequences=[...header.matchAll(/^CSeq:([^\r\n]*)\r?$/gmi)];
  if(sequences.length!==1) return null;
  const sequence=sequences[0][1].match(/^[ \t]*(\d+)[ \t]+(INVITE|ACK|CANCEL|BYE)[ \t]*$/i);
  if(!sequence) return null;
  const cseq=Number(sequence[1]),method=sequence[2].toUpperCase();
  if(!Number.isSafeInteger(cseq) || cseq<0 || cseq>0x7fffffff) return null;
  const first=header.split(/\r?\n/,1)[0];
  const response=first.match(/^SIP\/2\.0 ([1-6]\d\d)(?: [^\r\n]*)?$/);
  if(response) return {kind:'response',method,cseq,status:Number(response[1])};
  const request=first.match(/^(INVITE|ACK|CANCEL|BYE) [^\s]+ SIP\/2\.0$/);
  return request && request[1]===method ? {kind:'request',method,cseq} : null;
}

// This factory also runs in the test browser. Trace failures cannot break calls.
export function createCallPhaseTrace({emit,now=()=>Date.now()}={}) {
  const phases=new Set(['incoming-received','answer-start','answer-completed','answer-failed',
    'session-answered','session-ended','ice-new','ice-gathering','ice-complete']);
  const events=[];let dropped=0;
  return {
    record(phase) {
      if(!phases.has(phase)) return false;
      const timeMs=now();
      if(!Number.isSafeInteger(timeMs) || timeMs<0) return false;
      if(events.length>=64) {dropped++;return false;}
      const event={phase,timeMs};events.push(event);
      try {Promise.resolve(emit?.({...event})).catch(()=>{});} catch (_) { }
      return true;
    },
    snapshot() {return {events:events.map(event=>({...event})),dropped,truncated:dropped>0};}
  };
}

// Metadata only. Do not retain arbitrary parameters, other tags, or samples.
// HAL events can describe other clients: they do not establish App ownership.
export function parseHalEvent(line) {
  if(typeof line!=='string' || line.length>4096) return null;
  const header=line.match(/^\s*(\d{1,9}\.\d{3,6})\s+(\d{1,7})\s+(\d{1,7})\s+[VDIWEF]\s+audio_hw_primary\s*:\s*(.*)$/);
  if(!header || Number(header[2])<1 || Number(header[3])<1) return null;
  const text=header[4],pointer='(0x[\\da-fA-F]{1,8}|\\(nil\\))';
  let match,event;
  if((match=text.match(/^adev_open_output_stream, devices = 0x([\da-fA-F]+) flags:0x([\da-fA-F]+) rate:(\d+)$/)))
    event={kind:'output-open-request',devices:parseInt(match[1],16),flags:parseInt(match[2],16),rate:Number(match[3])};
  else if((match=text.match(new RegExp('^adev_open_output_stream Successful audio_app_type:(\\d+) out:'+pointer+'$'))))
    event={kind:'output-opened',type:Number(match[1]),stream:match[2].toLowerCase()};
  else if((match=text.match(new RegExp('^do_output_standby '+pointer+' audio_app_type:(\\d+)$'))))
    event={kind:'output-standby-request',stream:match[1].toLowerCase(),type:Number(match[2])};
  else if((match=text.match(new RegExp('^do_normal_output_standby enter:'+pointer+' standby:([01])$'))))
    event={kind:'output-cleanup-enter',pcm:match[1].toLowerCase(),standby:Number(match[2])};
  else if((match=text.match(new RegExp('^do_normal_output_standby :'+pointer+' (\\d+) exit$'))))
    event={kind:'output-cleanup-before-type-reset',stream:match[1].toLowerCase(),type:Number(match[2])};
  else if((match=text.match(/^out_write \d+ out_app_type_check (\d+) (\d+)$/)))
    event={kind:'write-type-check',types:[Number(match[1]),Number(match[2])]};
  else if((match=text.match(/^out_write type:([\da-fA-F]+) bypass call_status:(\d+),out->devices:([\da-fA-F]+)$/)))
    event={kind:'write-bypassed',type:parseInt(match[1],16),callStatus:Number(match[2]),devices:parseInt(match[3],16)};
  else if((match=text.match(new RegExp('^out_write in:'+pointer+' call_status:(\\d+) usecase:0x([\\da-fA-F]+) audio_app_type:([\\da-fA-F]+) bytes:(\\d+)$'))))
    event={kind:'write-entry',stream:match[1].toLowerCase(),callStatus:Number(match[2]),usecase:parseInt(match[3],16),type:parseInt(match[4],16),bytes:Number(match[5])};
  else if((match=text.match(/^start_output_stream pcm_open start pcm device:(\d+) config rate:(\d+) channels:(\d+) format:(\d+) (\d+) (\d+)$/)))
    event={kind:'pcm-open-request',pcmDevice:Number(match[1]),rate:Number(match[2]),channels:Number(match[3]),format:Number(match[4]),periodSize:Number(match[5]),startThreshold:Number(match[6])};
  else if((match=text.match(/^normal_out_write ret:0x([\da-fA-F]{1,8}) pcm:0x(?:0x)?([\da-fA-F]{1,8})$/))) {
    const result=parseInt(match[1],16);
    event={kind:'pcm-write-result',result:result>0x7fffffff?result-0x100000000:result,pcm:'0x'+match[2].toLowerCase()};
  } else if((match=text.match(/^normal_out_write warning:(-?\d+), \([^\r\n]{0,256}\)$/)))
    event={kind:'pcm-write-warning',result:Number(match[1])};
  else if((match=text.match(/^start_output_stream set_usecase error:ret:(-?\d+),usecase:([\da-fA-F]+)$/)))
    event={kind:'output-usecase-error',result:Number(match[1]),usecase:parseInt(match[2],16)};
  else if((match=text.match(new RegExp('^out_write failed '+pointer+' app type:(\\d+)$'))))
    event={kind:'write-failed',stream:match[1].toLowerCase(),type:Number(match[2])};
  if(!event) return null;
  const numbers=Object.values(event).flat().filter(value=>typeof value==='number');
  if(numbers.some(value=>!Number.isSafeInteger(value) || Math.abs(value)>0xffffffff)) return null;
  return {uptimeSeconds:Number(header[1]),pid:Number(header[2]),tid:Number(header[3]),...event};
}

// Call-control whitelist: no phone numbers, modem addresses, SIP headers,
// arbitrary vendor messages or sound samples can leave this parser.
export function parseCallControlEvent(line) {
  if(typeof line!=='string' || line.length>4096) return null;
  const header=line.match(/^\s*(\d{1,9}\.\d{3,6})\s+(\d{1,7})\s+(\d{1,7})\s+[VDIWEF]\s+(RILJ|RIL-AT|ImsCallSessionImpl|GsmCallManager|GsmCallService|LocalHangup)\s*:\s*(.*)$/);
  if(!header || Number(header[2])<1 || Number(header[3])<1) return null;
  const tag=header[4],text=header[5];let match,event;
  if(tag==='RILJ' && (match=text.match(/^\[(\d{1,6})\]([<>]) ANSWER\s*(?:\[SUB([01])\])?$/)))
    event={kind:match[2]==='>'?'radio-answer-request':'radio-answer-complete',requestId:Number(match[1]),slot:match[3]===undefined?null:Number(match[3])};
  else if(tag==='RILJ' && (match=text.match(/^\[\d{1,6}\]< LAST_CALL_FAIL_CAUSE [^\r\n]{1,160}? causeCode: (\d{1,5}) vendorCause: (\d{1,5}) \[SUB([01])\]$/)))
    event={kind:'radio-call-fail-cause',cause:Number(match[1]),vendorCause:Number(match[2]),slot:Number(match[3])};
  else if(tag==='RIL-AT' && (match=text.match(/^Channel([0-9]): AT> (ATA|AT\+CHLD=[012])$/)))
    event={kind:'modem-control-request',channel:Number(match[1]),command:match[2]};
  else if(tag==='RIL-AT' && (match=text.match(/^Channel([0-9]): AT< (OK|ERROR|\+CME ERROR: [0-9]{1,5})$/)))
    event={kind:'modem-control-response',channel:Number(match[1]),result:match[2]};
  // This vendor's CLCCS state is field seven, not the standard CLCC field
  // three. Keep the raw value: interpreting it requires a matching RIL build.
  else if(tag==='RIL-AT' && (match=text.match(/^Channel([0-9]): AT< \+CLCCS: ([1-9]),([01]),[0-9]{1,2},[0-9]{1,2},"[^"\r\n]{0,256}",[0-9]{1,2},(2|3|4|5|6|11|12|13|14)(?:,|$)/)))
    event={kind:'modem-call-state',channel:Number(match[1]),index:Number(match[2]),incoming:match[3]==='1',vendorRawState:Number(match[4]),activeVerified:false};
  else if(tag==='ImsCallSessionImpl' && text==='handleMessage->message:ACTION_COMPLETE_ACCEPT')
    event={kind:'ims-accept-callback'};
  else if(tag==='ImsCallSessionImpl' && text==='handleMessage->ACTION_COMPLETE_ACCEPT error!')
    event={kind:'ims-accept-error'};
  else if(tag==='ImsCallSessionImpl' && (match=text.match(/^callSessionTerminated\s+mDisconnCause=(\d{1,5})$/)))
    event={kind:'ims-call-terminated',cause:Number(match[1])};
  else if(tag==='GsmCallManager' && text==='Answering GSM call')
    event={kind:'app-answer-request'};
  else if(tag==='GsmCallManager' && /^Hanging up GSM call(?:;|$)/.test(text))
    event={kind:'app-hangup-request'};
  else if(tag==='GsmCallService' && (match=text.match(/^Call state changed: (DIALING|RINGING|ACTIVE|HOLDING|DISCONNECTED|CONNECTING|DISCONNECTING|SELECT_ACCOUNT|UNKNOWN\(\d{1,2}\))$/)))
    event={kind:'app-call-state',state:match[1]};
  else if(tag==='LocalHangup' && (match=text.match(/^UI callback source=(home|in-call) pressed=(true|false) touchMode=(true|false) shown=(true|false) focused=(true|false)$/)))
    event={kind:'local-hangup-button',source:match[1],pressed:match[2]==='true',touchMode:match[3]==='true',shown:match[4]==='true',focused:match[5]==='true'};
  return event ? {uptimeSeconds:Number(header[1]),pid:Number(header[2]),tid:Number(header[3]),...event} : null;
}

export function startHalEventCapture(adb,serial,options={}) {
  return startReadOnlyLogCapture(adb,serial,options,parseHalEvent,[],['audio_hw_primary:I'],70000);
}
export function startCallControlCapture(adb,serial,options={}) {
  const pendingCommands=new Map();
  const lastCallStates=new Map();
  const parse=line=>{
    const event=parseCallControlEvent(line);
    const uptime=line.match(/^\s*(\d{1,9}\.\d{3,6})\s/);
    if(uptime && options.minimumUptimeSeconds!==undefined && Number(uptime[1])<options.minimumUptimeSeconds)
      return event; // Let the common collector count stale events, without caching them.
    // Do not fill the bound with unrelated polling OKs or pair an unrelated
    // modem response with a previous command on the same serialized channel.
    const request=line.match(/^\s*\d{1,9}\.\d{3,6}\s+\d{1,7}\s+\d{1,7}\s+[VDIWEF]\s+RIL-AT\s*:\s*Channel([0-9]): AT> /);
    if(request) pendingCommands.delete(Number(request[1]));
    if(event?.kind==='modem-control-request') pendingCommands.set(event.channel,event.command);
    if(event?.kind==='modem-control-response') {
      const command=pendingCommands.get(event.channel);pendingCommands.delete(event.channel);
      return command ? {...event,command} : null;
    }
    if(event?.kind==='modem-call-state') {
      const key=event.channel+':'+event.index;
      const state=event.incoming+':'+event.vendorRawState;
      if(lastCallStates.get(key)===state) return null;
      lastCallStates.set(key,state);
    }
    return event;
  };
  return startReadOnlyLogCapture(adb,serial,{durationMs:260000,...options},parse,
    ['-b','main','-b','radio'],['RILJ:D','RIL-AT:D','ImsCallSessionImpl:I',
      'GsmCallManager:I','GsmCallService:I','LocalHangup:I'],260000);
}

// Continuously drain a single owned ADB child so log-ring rollover cannot erase
// already received events. Memory, lines, event count and runtime are bounded.
function startReadOnlyLogCapture(adb,serial,{spawnProcess=spawn,maxEvents=512,durationMs=70000,minimumUptimeSeconds=null},parseEvent,buffers,filters,maxDurationMs) {
  if(typeof adb!=='string' || !adb || serial!=='S8090S00402142011746' ||
     !Number.isInteger(maxEvents) || maxEvents<1 || maxEvents>1024 ||
     !Number.isInteger(durationMs) || durationMs<1 || durationMs>maxDurationMs ||
     (minimumUptimeSeconds!==null && (!Number.isFinite(minimumUptimeSeconds) || minimumUptimeSeconds<0)))
    throw Error('Invalid HAL metadata capture');
  const events=[],eventCounts={},decoder=new StringDecoder('utf8');
  let child,pending='',discarding=false,oversizedLines=0,droppedEvents=0,staleEventsDiscarded=0,status='starting';
  let requestedStop=false,closeSeen=false,stopPromise,exitCode=null,exitSignal=null,timer,startTimer;
  let resolveReady,resolveClosed;
  const ready=new Promise(resolve=>{resolveReady=resolve;});
  const closed=new Promise(resolve=>{resolveClosed=resolve;});
  function readyWith(value) {clearTimeout(startTimer);resolveReady(value);}
  function receive(chunk) {
    const parts=decoder.write(chunk).split('\n');
    for(let i=0;i<parts.length;i++) {
      const part=parts[i],complete=i<parts.length-1;
      if(!discarding) {
        if(pending.length+part.length>4096) {pending='';discarding=true;oversizedLines++;}
        else pending+=part;
      }
      if(complete) {
        if(!discarding) {
          const event=parseEvent(pending.replace(/\r$/,''));
          if(event) {
            if(minimumUptimeSeconds!==null && event.uptimeSeconds<minimumUptimeSeconds) staleEventsDiscarded++;
            else {
              eventCounts[event.kind]=(eventCounts[event.kind]||0)+1;
              if(events.length<maxEvents) events.push(event);
              else droppedEvents++;
            }
          }
        }
        pending='';discarding=false;
      }
    }
  }
  function snapshot() {return {status,events:[...events],eventCounts:{...eventCounts},oversizedLines,droppedEvents,staleEventsDiscarded,
    minimumUptimeSeconds,freshnessBoundaryVerified:minimumUptimeSeconds!==null,
    partialLineDiscarded:pending.length>0 || discarding,
    truncated:oversizedLines>0 || droppedEvents>0,exitCode,exitSignal,
    processStopped:closeSeen,ownOutputAssociated:false,settingsWritten:false,audioObjectsCreated:false};}
  function stop() {
    if(stopPromise) return stopPromise;
    requestedStop=true;clearTimeout(timer);clearTimeout(startTimer);readyWith({started:false});
    stopPromise=(async()=>{
      if(child && !closeSeen) {
        child.kill('SIGTERM');
        let deadline;
        await Promise.race([closed,new Promise(resolve=>{deadline=setTimeout(resolve,500);})]);
        clearTimeout(deadline);
        if(!closeSeen) {
          child.kill('SIGKILL');
          await Promise.race([closed,new Promise(resolve=>{deadline=setTimeout(resolve,500);})]);
          clearTimeout(deadline);
        }
        if(!closeSeen) status='stop-unconfirmed';
      }
      return snapshot();
    })();
    return stopPromise;
  }
  try {
    child=spawnProcess(adb,['-P','5037','-s',serial,'logcat',...buffers,'-v','threadtime','-v','monotonic',
      '-T','1','-s',...filters,'*:S'],{stdio:['ignore','pipe','pipe']});
    child.stdout.on('data',receive);
    child.stderr.resume(); // Never persist arbitrary stderr or command output.
    child.once('spawn',()=>{status='collecting';readyWith({started:true});});
    child.once('error',()=>{status='unavailable';readyWith({started:false});});
    child.once('close',(code,signal)=>{
      closeSeen=true;exitCode=code;exitSignal=signal;clearTimeout(timer);clearTimeout(startTimer);
      if(status!=='unavailable') status=requestedStop?'stopped':'exited';
      readyWith({started:false});resolveClosed();
    });
    startTimer=setTimeout(()=>{readyWith({started:false});void stop();},5000);
    timer=setTimeout(()=>{void stop();},durationMs);
  } catch (_) {status='unavailable';closeSeen=true;readyWith({started:false});resolveClosed();}
  return {ready,stop};
}

// Shared with the browser. Once the call/media ends, do not collect trailing
// silence or count a partial measurement as a completed live-call check.
export async function collectMediaSamples({count,alive,sample,pause,maximumSamples=140}) {
  if (![140,300].includes(maximumSamples) || !Number.isInteger(count) || count<1 || count>maximumSamples) throw Error('Invalid sample count');
  const values=[];
  for(let step=0;step<count;step++) {
    if(alive()!==true) return {completed:false,values};
    const value=sample(step);
    if(!Number.isFinite(value) || value<0) throw Error('Invalid energy sample');
    values.push(value);
    await pause(100);
    if(alive()!==true) return {completed:false,values};
  }
  return {completed:true,values};
}

// Correlate the owned policy client with its Flinger output and track. Do not
// return other clients, raw tags, effect metadata, logs, or sound samples.
export function parseOwnedAudioOutputs(policy,flinger,uid,pid) {
  if(!Number.isInteger(uid) || uid<10000 || !Number.isInteger(pid) || pid<1 ||
     typeof policy!=='string' || typeof flinger!=='string' || policy.length>1048576 || flinger.length>1048576)
    throw Error('Invalid audio output snapshot');
  const threads=new Map();
  for(const match of flinger.matchAll(/^Output thread [^\n]*type (\d+) \(([A-Z_]+)\):\r?\n([\s\S]*?)(?=^Output thread |^Record thread |$(?![\s\S]))/gm)) {
    const body=match[3],handle=body.match(/^  I\/O handle: (\d+)\s*$/m);
    if(!handle) continue;
    const id=Number(handle[1]);
    if(threads.has(id)) throw Error('Ambiguous Flinger output');
    const hal=body.match(/^\s*flags:([0-9a-fA-Fx]+)[^\n]*audio_app_type:(\d+)\b/m);
    const tracks=[...body.matchAll(/^\s*(?:[A-Z]+\s+)?(\d+)\s+(yes|no)\s+(\d+)\s+(\d+)\s+(\d+)\s+[A-Za-z]\s+0x[\da-fA-F]+\s+[\da-fA-F]+\s+[\da-fA-F]+\s+(\d+)\s+(\d+)\s+(\d+)\s+/gm)]
      .filter(row=>Number(row[3])===pid && row[2]==='yes')
      .map(row=>({id:Number(row[1]),session:Number(row[4]),port:Number(row[5]),rate:Number(row[6]),stream:Number(row[7]),usage:Number(row[8])}));
    threads.set(id,{threadType:Number(match[1]),threadKind:match[2],
      halFlags:hal?parseInt(hal[1],16):null,halType:hal?Number(hal[2]):null,tracks});
  }
  const outputs=new Map(),seenOutputs=new Set();
  for(const output of policy.matchAll(/^- Output (\d+) dump:\r?\n([\s\S]*?)(?=^- Output \d+ dump:|^Inputs dump:|$(?![\s\S]))/gm)) {
    const io=Number(output[1]),body=output[2];
    if(seenOutputs.has(io)) throw Error('Ambiguous policy output');
    seenOutputs.add(io);
    const flags=body.match(/^ Flags ([\da-fA-F]+)\s*$/m),rate=body.match(/^ Sampling rate: (\d+)\s*$/m);
    const device=body.match(/^ Devices: \{type:0x([\da-fA-F]+),@:[^\n]*\}\s*$/m);
    for(const client of body.matchAll(/^  Client \d+:\r?\n([\s\S]*?)(?=^  Client \d+:|^ AudioTrack |$(?![\s\S]))/gm)) {
      const text=client[1],owner=text.match(/^  - Port Id: (\d+) Session Id: (\d+) UID: (\d+)\s*$/m);
      if(!owner || Number(owner[3])!==uid || !/^  - State: Active\s*$/m.test(text)) continue;
      const stream=text.match(/^  - Stream: (\d+) flags: ([\da-fA-F]+)\s*$/m);
      const attr=text.match(/^  - Attributes: \{[^\n]* Usage: (AUDIO_USAGE_[A-Z_]+)\b/m);
      const clientRate=text.match(/^  - Format: [\da-fA-F]+ Sampling rate: (\d+) Channels: [\da-fA-F]+\s*$/m);
      if(!flags || !rate || !device || !stream || !attr || !clientRate) throw Error('Incomplete owned policy client');
      const port=Number(owner[1]),session=Number(owner[2]),thread=threads.get(io);
      const track=thread?.tracks.filter(row=>row.port===port && row.session===session);
      if(!thread || track.length!==1 || thread.halType===null || thread.halFlags===null)
        throw Error('Owned policy client has no unique live Flinger association');
      const row={io,port,session,stream:Number(stream[1]),usage:attr[1],
        clientFlags:parseInt(stream[2],16),clientRate:Number(clientRate[1]),
        outputFlags:parseInt(flags[1],16),outputRate:Number(rate[1]),outputDevices:parseInt(device[1],16),
        threadKind:thread.threadKind,threadType:thread.threadType,halFlags:thread.halFlags,halType:thread.halType,
        trackRate:track[0].rate,trackStream:track[0].stream,trackUsage:track[0].usage};
      const key=io+':'+port+':'+session;
      if(outputs.has(key) && JSON.stringify(outputs.get(key))!==JSON.stringify(row)) throw Error('Ambiguous owned policy client');
      outputs.set(key,row);
    }
  }
  return {ownedOutputs:[...outputs.values()],ownOutputAssociated:outputs.size>0,
    exclusiveHardwareOwnershipVerified:false,settingsWritten:false,audioObjectsCreated:false};
}

export function parseOwnedAudioInputs(policy,flinger,uid,pid) {
  if(!Number.isInteger(uid) || uid<10000 || !Number.isInteger(pid) || pid<1 ||
     typeof policy!=='string' || typeof flinger!=='string' || policy.length>1048576 || flinger.length>1048576)
    throw Error('Invalid audio input snapshot');
  const threads=new Map();
  for(const match of flinger.matchAll(/^Input thread [^\n]*type (\d+) \(([A-Z_]+)\):\r?\n([\s\S]*?)(?=^Input thread |^Output thread |$(?![\s\S]))/gm)) {
    const body=match[3],handle=body.match(/^  I\/O handle: (\d+)\s*$/m);
    if(!handle) continue;
    const io=Number(handle[1]);
    if(threads.has(io)) throw Error('Ambiguous Flinger input');
    const source=body.match(/^  Audio source: (-?\d+)\b/m),device=body.match(/^  Input device: (0x[\da-fA-F]+)\b/m);
    const halDump=body.match(/^  Hal stream dump:\r?\n([\s\S]*?)(?=^  Fast capture thread:|$(?![\s\S]))/m);
    const hal=halDump?.[1].match(/^\s*read_status:[^\n]* source:(-?\d+)[^\n]* audio_app_type:(\d+)\b/m);
    const channels=body.match(/^  Channel count: (\d+)\s*$/m),channelMask=body.match(/^  Channel mask: (0x[\da-fA-F]+)\b/m);
    const config=halDump?.[1].match(/^config:(\d+) (\d+) /m);
    const tracks=[...body.matchAll(/^\s*F?\s*(yes|no)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+[A-Za-z_]{1,3}\s+0x[\da-fA-F]+\s+[\da-fA-F]+\s+([\da-fA-F]+)\s+(\d+)\s+([\da-fA-F]+)\s+[\da-fA-F]+\s+\d+\s+\d+\s+([sn])\b/gm)]
      .filter(row=>row[1]==='yes' && Number(row[3])===pid)
      .map(row=>({id:Number(row[2]),session:Number(row[4]),port:Number(row[5]),rate:Number(row[7]),channelMask:parseInt(row[6],16),
        source:parseInt(row[8],16),silenced:row[9]==='s'}));
    threads.set(io,{kind:match[2],source:source?Number(source[1]):null,device:device?parseInt(device[1],16):null,
      halSource:hal?Number(hal[1]):null,halType:hal?Number(hal[2]):null,
      channels:channels?Number(channels[1]):null,channelMask:channelMask?parseInt(channelMask[1],16):null,
      halChannels:config?Number(config[1]):null,halRate:config?Number(config[2]):null,tracks});
  }
  const inputs=new Map(),seenInputs=new Set();
  for(const input of policy.matchAll(/^- Input (\d+) dump:\r?\n([\s\S]*?)(?=^- Input \d+ dump:|^Total Effects CPU:|^Audio sources:|^Policy Engine dump:|$(?![\s\S]))/gm)) {
    const io=Number(input[1]),body=input[2];
    if(seenInputs.has(io)) throw Error('Ambiguous policy input');
    seenInputs.add(io);
    const rate=body.match(/^ Sampling rate: (\d+)\s*$/m),device=body.match(/^ Devices type:0x([\da-fA-F]+),@:/m);
    const channels=body.match(/^ Channels: ([\da-fA-F]+)\s*$/m);
    for(const client of body.matchAll(/^  Client \d+:\r?\n([\s\S]*?)(?=^  Client \d+:|$(?![\s\S]))/gm)) {
      const text=client[1],owner=text.match(/^  - Port Id: (\d+) Session Id: (\d+) UID: (\d+)\s*$/m);
      if(!owner || Number(owner[3])!==uid || !/^  - State: Active\s*$/m.test(text)) continue;
      const source=text.match(/^  - Source: (-?\d+) flags: ([\da-fA-F]+)\s*$/m);
      const clientRate=text.match(/^  - Format: [\da-fA-F]+ Sampling rate: (\d+) Channels: ([\da-fA-F]+)\s*$/m);
      if(!rate || !device || !source || !clientRate) throw Error('Incomplete owned policy input');
      const port=Number(owner[1]),session=Number(owner[2]),thread=threads.get(io);
      const tracks=thread?.tracks.filter(row=>row.port===port && row.session===session);
      if(!thread || tracks.length!==1 || thread.source===null || thread.device===null)
        throw Error('Owned policy input has no unique live Flinger association');
      const row={io,port,session,source:Number(source[1]),clientFlags:parseInt(source[2],16),
        clientRate:Number(clientRate[1]),inputRate:Number(rate[1]),inputDevices:parseInt(device[1],16),
        clientChannelMask:parseInt(clientRate[2],16),inputChannelMask:channels?parseInt(channels[1],16):null,
        threadKind:thread.kind,threadSource:thread.source,threadDevice:thread.device,
        halSource:thread.halSource,halType:thread.halType,trackSource:tracks[0].source,
        threadChannels:thread.channels,threadChannelMask:thread.channelMask,halChannels:thread.halChannels,halRate:thread.halRate,
        trackRate:tracks[0].rate,trackChannelMask:tracks[0].channelMask,captureSilenced:tracks[0].silenced};
      const key=io+':'+port+':'+session;
      if(inputs.has(key) && JSON.stringify(inputs.get(key))!==JSON.stringify(row)) throw Error('Ambiguous owned policy input');
      inputs.set(key,row);
    }
  }
  return {ownedInputs:[...inputs.values()],ownInputAssociated:inputs.size>0,
    sampleOriginVerified:false,exclusiveHardwareOwnershipVerified:false,settingsWritten:false,audioObjectsCreated:false};
}

async function readOwnedAudioSnapshot(adb,serial,parser,kind) {
  const before=await readPhoneState(adb,serial);
  if(!before.call_active_verified) throw Error('Cellular call not ACTIVE for '+kind+' snapshot');
  const root=async command=>(await execute(adb,['-P','5037','-s',serial,'shell','su','-c',"'"+command+"'"],
    {timeout:8000,maxBuffer:1048576})).stdout;
  const owner=await root('cmd package list packages -U com.callagent.gateway; pidof com.callagent.gateway');
  const match=owner.trim().match(/^package:com\.callagent\.gateway uid:(\d+)\r?\n(\d+)$/);
  if(!match) throw Error('Unique gateway process and package identity unavailable');
  const policy=await root('dumpsys media.audio_policy');
  const flinger=await root('dumpsys media.audio_flinger');
  const after=await readPhoneState(adb,serial);
  if(!after.call_active_verified) throw Error('Cellular call ended during '+kind+' snapshot');
  return {cellularActiveVerified:true,...parser(policy,flinger,Number(match[1]),Number(match[2]))};
}

export const readOwnedAudioOutputs=(adb,serial)=>readOwnedAudioSnapshot(adb,serial,parseOwnedAudioOutputs,'output');
export const readOwnedAudioInputs=(adb,serial)=>readOwnedAudioSnapshot(adb,serial,parseOwnedAudioInputs,'input');

// Return only fixed diagnostic fields, never raw logs or other callers' data.
export function parsePlaybackMetadata(text,attempt) {
  if (typeof text!=='string' || text.length>32768 || !attemptPattern.test(attempt))
    throw Error('Invalid playback metadata');
  const lines=text.split('\n');
  const markers=lines.map((line,index)=>({index,match:line.match(/OriginalSimVoiceProbe\s*:\s*media-check ([a-f0-9-]+)\s*$/)}))
    .filter(row=>row.match);
  const matching=markers.filter(row=>row.match[1]===attempt);
  const marker=matching.length===1 ? matching[0].index : -1;
  const retained=marker>=0 && !markers.some(row=>row.index>marker);
  const bypass=[];
  let malformed=false;
  if(retained) for(const line of lines.slice(marker+1)) {
    if(!line.includes('bypass call_status:')) continue;
    const match=line.match(/audio_hw_primary\s*:\s*out_write type:([a-f0-9x]+) bypass call_status:(\d+),out->devices:([a-f0-9x]+)\s*$/i);
    if(!match){malformed=true;continue;}
    bypass.push({outputType:Number.parseInt(match[1],16),callStatus:Number(match[2]),devices:Number.parseInt(match[3],16)});
  }
  const config=text.match(/^dump config: log_level:(\d+) /m);
  const state=text.match(/^mixer:0x[a-f0-9]+ mode:(\d+) call_status:(\d+) .*mic_mute:(\d+) master_mute:(\d+)/mi);
  return {markerRetained:retained,logLevel:config?Number(config[1]):null,
    mode:state?Number(state[1]):null,callStatus:state?Number(state[2]):null,
    micMuted:state?Number(state[3])!==0:null,masterMuted:state?Number(state[4])!==0:null,
    bypassCount:retained&&!malformed?bypass.length:null,bypass,
    malformedDiagnostic:malformed,settingsWritten:false,audioIoStarted:false,
    ownOutputHandleVerified:false,remoteVoiceVerified:false};
}

export async function markPlaybackCheck(adb,serial,attempt) {
  if(!/^[A-Za-z0-9_-]{1,80}$/.test(serial) || !attemptPattern.test(attempt))
    throw Error('Invalid playback check identity');
  await execute(adb,['-P','5037','-s',serial,'shell','su','-c',
    "'/system/bin/log -p i -t OriginalSimVoiceProbe \"media-check "+attempt+"\"'"],
    {timeout:5000,maxBuffer:512});
}

export async function readPlaybackMetadata(adb,serial,attempt) {
  if(!/^[A-Za-z0-9_-]{1,80}$/.test(serial) || !attemptPattern.test(attempt))
    throw Error('Invalid playback check identity');
  const command='/system/bin/dumpsys media.audio_flinger | /system/bin/grep -E "^(mixer:|dump config:)"; /system/bin/logcat -d -v monotonic -s audio_hw_primary:* OriginalSimVoiceProbe:I | /system/bin/grep -E "OriginalSimVoiceProbe *: *media-check |audio_hw_primary *: *out_write type:.*bypass call_status:" | /system/bin/tail -n 100';
  const {stdout}=await execute(adb,['-P','5037','-s',serial,'shell','su','-c',"'"+command+"'"],
    {timeout:8000,maxBuffer:32768});
  return parsePlaybackMetadata(stdout,attempt);
}

export function parsePhoneState(text) {
  if (typeof text !== 'string' || text.length > 2048) throw Error('Invalid cellular status');
  const value = JSON.parse(text);
  if (!value || Array.isArray(value) || Object.keys(value).length !== keys.length ||
      keys.some(key => !Object.hasOwn(value,key)) || value.status !== 'ok' ||
      value.scope !== 'cellular_device' || !['IDLE','RINGING','ANSWERED','ACTIVE','CONNECTING','DIALING','HOLDING','DISCONNECTED','DISCONNECTING','NEW'].includes(value.current_call_state) ||
      ![0,1,2].includes(value.aggregate_call_state) || typeof value.call_active_verified !== 'boolean' ||
      typeof value.incoming_ringing_observed !== 'boolean' || value.subscription_verified !== false ||
      value.remote_voice_verified !== false || value.answer_enabled !== false || value.calls_placed !== 0 ||
      value.audio_objects_created !== false || value.settings_written !== false ||
      (value.call_active_verified && (value.current_call_state !== 'ACTIVE' || value.aggregate_call_state !== 2)) ||
      (value.current_call_state === 'IDLE' && value.aggregate_call_state !== 0) ||
      value.incoming_ringing_observed !== (value.current_call_state === 'RINGING' && value.aggregate_call_state === 1))
    throw Error('Untrusted or inconsistent cellular status');
  return value;
}

export async function readPhoneState(adb,serial,{run=execute,observed=value=>console.log(JSON.stringify(value))}={}) {
  if (!/^[A-Za-z0-9_-]{1,80}$/.test(serial)) throw Error('Invalid selected device');
  const command = "'CLASSPATH=/data/local/tmp/phone-vendor-voip-probe.jar app_process /system/bin VendorVoipProbe --call-state'";
  const args=['-P','5037','-s',serial,'shell','su','-c',command];
  for(let attempt=0;attempt<2;attempt++) {
    let result;
    try {result=await run(adb,args,{timeout:8000,maxBuffer:4096});}
    catch(error) {
      // This phone's ART can abort at shutdown after printing valid JSON.
      // Never accept that output. Repeat only this read once after a terminal
      // exit134, not after transport timeout/disconnect or a live process.
      if(attempt!==0 || error.code!==134 || error.killed!==false || error.signal!=null) throw error;
      observed({phase:'cellular-probe-retry',reason:'process-aborted',discardedOutput:true});
      continue;
    }
    return parsePhoneState(result.stdout);
  }
  throw Error('Cellular probe unavailable');
}

export async function verifyPhoneProbe(adb,serial,expected) {
  if (!/^[A-Za-z0-9_-]{1,80}$/.test(serial) || !/^[a-f0-9]{64}$/.test(expected))
    throw Error('Invalid probe identity');
  const {stdout} = await execute(adb,['-P','5037','-s',serial,'shell','sha256sum',
    '/data/local/tmp/phone-vendor-voip-probe.jar'],{timeout:5000,maxBuffer:512});
  if (stdout.trim() !== expected+'  /data/local/tmp/phone-vendor-voip-probe.jar')
    throw Error('Installed cellular probe differs from the reviewed binary');
}

export async function waitForCellularActive({read, ended, observed=() => {}, timeoutMs=20000,
    now=() => performance.now(), pause=ms => new Promise(resolve => setTimeout(resolve,ms))}) {
  const deadline = now()+timeoutMs;
  while (now() < deadline) {
    if (await ended()) throw Error('Remote call ended before cellular ACTIVE');
    const value = await read();
    observed(value);
    if (now() >= deadline) break;
    if (await ended()) throw Error('Remote call ended before cellular ACTIVE');
    if (value.call_active_verified) return value;
    if (['IDLE','DISCONNECTED','DISCONNECTING','HOLDING'].includes(value.current_call_state))
      throw Error('Cellular call ended or is not eligible');
    await pause(Math.min(500,Math.max(0,deadline-now())));
  }
  throw Error('Cellular answer did not reach ACTIVE within the test deadline');
}

// A local UI termination callback is not a peer acknowledgement or a GSM hangup.
export async function waitForCellularIdle({read,sipConfirmed,timeoutMs=15000,
    now=()=>performance.now(),pause=ms=>new Promise(resolve=>setTimeout(resolve,ms))}) {
  const deadline=now()+timeoutMs;
  while(now()<deadline) {
    const state=await read();
    const acknowledged=await sipConfirmed();
    if(now()>=deadline) break;
    if(state.current_call_state==='IDLE' && state.aggregate_call_state===0 && acknowledged===true)
      return {cellularIdleVerified:true,sipTerminationConfirmed:true};
    await pause(Math.min(500,Math.max(0,deadline-now())));
  }
  throw Error('SIP acknowledgement and cellular hangup were not both confirmed');
}

export async function waitForTestWindow({read,attempt,timeoutMs=90000,
    now=() => performance.now(),pause=ms => new Promise(resolve=>setTimeout(resolve,ms))}) {
  const deadline=now()+timeoutMs;
  while(now()<deadline) {
    const requestedAt=now();
    const status=await read();
    if(now()>=deadline) break;
    if(status.available!==true || status.registered!==true) throw Error('Original-card gateway is unavailable');
    if(status.live_gate===true) {
      const window=status.test_window;
      if(!window || window.attempt!==attempt || !Number.isInteger(window.remaining_ms) ||
          window.remaining_ms<=0 || window.remaining_ms>180000)
        throw Error('No matching unexpired authorized call window');
      // The server calculated this TTL before network/IPC delivery. Charging
      // the complete round trip is conservative and cannot extend its gate.
      const remaining=Math.floor(window.remaining_ms-Math.max(0,now()-requestedAt));
      if(remaining<=0) throw Error('Authorized call window expired during delivery');
      return remaining;
    }
    if(status.live_gate!==false) throw Error('Unknown call-window state');
    await pause(Math.min(500,Math.max(0,deadline-now())));
  }
  throw Error('Server did not arm this authorized call window');
}

// Use the page's established TLS route; Playwright's request client does not
// inherit Chromium host-resolver rules used by this diagnostic connection.
export async function readBrowserTestWindow(page,auth) {
  try {
    return await page.evaluate(async authorization=>{
      const controller=new AbortController();
      const timer=setTimeout(()=>controller.abort(),5000);
      try {
        const response=await fetch('/sms/api/voice',{headers:{Authorization:authorization},
          cache:'no-store',redirect:'error',signal:controller.signal});
        if(response.status!==200) throw Error('Window query failed');
        const text=await response.text();
        if(text.length>2048) throw Error('Invalid window response');
        return JSON.parse(text);
      } finally {clearTimeout(timer);}
    },auth);
  } catch (_) {throw Error('Unable to read authorized server window');}
}
