// Owned10010 experiment only. Uses AudioService's actual mute state, never
// guesses that volume index0 proves physical mute. No PCM is saved.
import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
const run=promisify(execFile);

export async function readXiaomiVoiceState(adb,serial) {
  const shell=async script=>(await run(adb,['-s',serial,'shell',script],{timeout:8000,maxBuffer:1048576})).stdout;
  const audio=await shell('dumpsys audio');
  const block=audio.split('- STREAM_VOICE_CALL:')[1]?.split('\n- STREAM_')[0];
  assert(block,'Voice stream metadata missing');
  const muted=block.match(/^\s*Muted: (true|false)\s*$/m);
  const volume=(await shell('cmd audio get-stream-volume 0')).match(/->\s*(\d+)\s*$/);
  assert(muted&&volume,'Unknown volume/mute reply');
  return {muted:muted[1]==='true',volume:Number(volume[1]),metadata:block.trim()};
 }

export async function compareXiaomiQuietOutput({page,adb,serial,attempt,folder,record,muteRequested=true}) {
 assert.equal(serial,'d6bb9d80');assert(/^[0-9a-f-]{36}$/.test(attempt));
 const shell=async script=>(await run(adb,['-s',serial,'shell',script],{timeout:8000,maxBuffer:1048576})).stdout;
 const state=()=>readXiaomiVoiceState(adb,serial);
 const sample=async duration=>page.evaluate(async duration=>{
  const stream=document.querySelector('#remoteAudio').srcObject;
  if(!(stream instanceof MediaStream))throw Error('Missing remote media');
  const ctx=new AudioContext(),source=ctx.createMediaStreamSource(stream),analyser=ctx.createAnalyser();
  source.connect(analyser);await ctx.resume();const values=[],begin=performance.now();
  try{
   while(performance.now()-begin<duration){
    if(document.querySelector('#callStatus').textContent!=='通话中')throw Error('Call ended during phase');
    const data=new Float32Array(analyser.fftSize);analyser.getFloatTimeDomainData(data);
    values.push(Math.sqrt(data.reduce((sum,v)=>sum+v*v,0)/data.length));
    await new Promise(r=>setTimeout(r,100));
   }
   return {observedMs:performance.now()-begin,peakRms:Math.max(...values),samples:values.length,energy:values};
  }finally{source.disconnect();await ctx.close();}
 },duration);
 const snapshot=async label=>{
  const text=await shell('dumpsys media.audio_flinger');
  const target=path.join(folder,`xiaomi-quiet-${muteRequested?'mute':'control'}-audio-${label}.txt`);
  fs.writeFileSync(target,text,{mode:0o600});return path.basename(target);
 };
 record.quiet={kind:muteRequested?'voice-call-stream-mute':'unmuted-duration-control',previous:await state(),phases:{},recordingSaved:false};
 assert.equal(record.quiet.previous.muted,false,'Already muted: preserve owner state and stop experiment');
 record.quiet.phases.baseline=await sample(2500);
 record.quiet.beforeAudio=await snapshot('before');
 const dir=`/data/local/tmp/xiaomi-quiet-${attempt}`;
 // A distinct device process restores only this claim. It survives a host
 // disconnect; removing the claim after verified restore makes it a no-op.
 const guard=`sleep 30; if [ -f ${dir}/owner ] && [ "$(cat ${dir}/owner)" = ${attempt} ]; then cmd audio adj-unmute 0; rm -f ${dir}/owner ${dir}/guard.log; rmdir ${dir}; fi`;
 let claimed=false,changed=false;
 try{
  if(muteRequested){
   await shell(`umask 077; mkdir ${dir} && printf %s ${attempt} > ${dir}/owner`);claimed=true;
   const pid=(await shell(`nohup sh -c '${guard}' </dev/null >${dir}/guard.log 2>&1 & echo $!`)).trim();
   assert(/^[1-9][0-9]*$/.test(pid),'Missing restore guard PID');
  // A second read proves that the device actually owns the claim before mute.
   assert.equal((await shell(`cat ${dir}/owner`)).trim(),attempt);
   const ps=await shell(`ps -p ${pid} -o ARGS`);
   assert(ps.split('\n').some(line=>line.includes(dir)&&line.includes('sleep 30')),'Restore guard not live');
   record.quiet.guardArmed=true;record.quiet.guardPid=Number(pid);
   changed=true;await shell('cmd audio adj-mute 0');
  }
  record.quiet.applied=await state();assert.equal(record.quiet.applied.muted,muteRequested);
  record.quiet.mutedAudio=await snapshot('muted');
  // Entire sample follows the device's mute readback and precedes unmute.
  // No cross-device clock alignment or endpoint-energy guess is required.
  record.quiet.phases.muted=await sample(6000);
 }finally{
  if(changed){
   await shell('cmd audio adj-unmute 0');const restored=await state();record.quiet.restored=restored;
   assert.equal(restored.muted,false);assert.equal(restored.volume,record.quiet.previous.volume);
  }
  if(claimed){await shell(`rm -f ${dir}/owner ${dir}/guard.log; rmdir ${dir}`);record.quiet.claimReleased=true;}
 }
 if(!muteRequested)record.quiet.restored=await state();
 record.quiet.restoredAudio=await snapshot('restored');
 record.quiet.phases.restored=await sample(3000);
 return {observedMs:Object.values(record.quiet.phases).reduce((s,p)=>s+p.observedMs,0),
  peakRms:Math.max(...Object.values(record.quiet.phases).map(p=>p.peakRms)),
  samples:Object.values(record.quiet.phases).reduce((s,p)=>s+p.samples,0)};
}
