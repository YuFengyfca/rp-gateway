// Bounded local10010 diagnostic. Raw samples only cross an owned stdin pipe.
import fs from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {performance} from 'node:perf_hooks';
const execute=promisify(execFile);

export async function waitForNativeIsolation(adb,serial) {
  const command=`set -eu
lock=/data/local/tmp/original-sim-call.lock
[ -d "$lock" ] && [ ! -L "$lock" ] || exit 3
attempt=$(cat "$lock/owner") || exit 3
[ "\${#attempt}" = 32 ] || exit 3
case "$attempt" in *[!0-9a-f]*)exit 3;;esac
stage=/data/local/tmp/original-sim-native-voice/$attempt
[ -d "$stage" ] && [ ! -L "$stage" ] && [ "$(stat -c '%u:%a' "$stage")" = 0:700 ] || exit 3
[ "$(cat "$stage/owner")" = "$attempt" ] && [ "$(cat "$stage/boot-id")" = "$(cat /proc/sys/kernel/random/boot_id)" ] || exit 3
[ "$(cat /sys/module/original_sim_call/parameters/attempt_id)" = "$attempt" ] || exit 3
[ "$(cat "$stage/forwarding-ready")" = "$attempt" ] || exit 3
[ -f "$stage/isolation-start" ] && [ ! -L "$stage/isolation-start" ] && [ "$(stat -c '%u:%a' "$stage/isolation-start")" = 0:600 ] || exit 3
start=$(cat "$stage/isolation-start") || exit 3
printf '{"attempt":"%s","startedUptimeSeconds":%s}\\n' "$attempt" "$start"
`;
  const quoted="'"+command.replaceAll("'","'\\''")+"'",deadline=performance.now()+6000;
  do {
    try {
      const {stdout}=await execute(adb,['-P','5037','-s',serial,'shell','su','--mount-master','-c',quoted],
        {timeout:3000,maxBuffer:2048});
      const value=JSON.parse(stdout);
      if(!/^[a-f0-9]{32}$/.test(value.attempt) || !Number.isFinite(value.startedUptimeSeconds) || value.startedUptimeSeconds<=0)
        throw Error('Invalid phone isolation acknowledgement');
      return value;
    } catch(error) {if(error.code!==3) throw error;}
    await new Promise(resolve=>setTimeout(resolve,100));
  } while(performance.now()<deadline);
  throw Error('Phone did not acknowledge the current isolation interval');
}

export function memoryWavMetadata(raw) {
  if(!Buffer.isBuffer(raw) || raw.length<32044 || raw.length>320044 ||
     raw.toString('ascii',0,4)!=='RIFF' || raw.readUInt32LE(4)!==raw.length-8 ||
     raw.toString('ascii',8,16)!=='WAVEfmt ' || raw.readUInt32LE(16)!==16 ||
     raw.readUInt16LE(20)!==1 || raw.readUInt16LE(22)!==1 || raw.readUInt32LE(24)!==16000 ||
     raw.readUInt32LE(28)!==32000 || raw.readUInt16LE(32)!==2 || raw.readUInt16LE(34)!==16 ||
     raw.toString('ascii',36,40)!=='data' || raw.readUInt32LE(40)!==raw.length-44 || (raw.length-44)%2)
    throw Error('Memory sample must be a bounded1–10-second16k mono PCM WAV');
  const levels=[];
  for(let begin=44;begin<raw.length;begin+=32000) {
    const end=Math.min(begin+32000,raw.length);let squared=0,peak=0;
    for(let i=begin;i<end;i+=2) {const value=raw.readInt16LE(i)/32768;squared+=value*value;peak=Math.max(peak,Math.abs(value));}
    levels.push({frames:(end-begin)/2,rms:Math.sqrt(squared/((end-begin)/2)),peak});
  }
  return {frames:(raw.length-44)/2,rate:16000,channels:1,levels,
    durationMs:(raw.length-44)/32,sha256:createHash('sha256').update(raw).digest('hex')};
}

async function fileIdentity(file) {
  if(typeof file!=='string' || !path.isAbsolute(file)) throw Error('Explicit local ASR path required');
  const stat=fs.lstatSync(file);
  if(!stat.isFile() || stat.isSymbolicLink()) throw Error('ASR asset must be a regular local file');
  const hash=createHash('sha256');
  for await(const bytes of fs.createReadStream(file)) hash.update(bytes);
  return hash.digest('hex');
}

export async function transcribeMemorySample(raw,{executable,model}={}) {
  let execution,stop;
  try {
    const sample=memoryWavMetadata(raw);
    const executableSha256=await fileIdentity(executable),modelSha256=await fileIdentity(model);
    // stdin "-" also selects stdout mode in whisper.cpp. Request text output
    // explicitly; otherwise its segment callback is disabled and every input
    // appears to produce empty text, including known speech.
    execution=execute(executable,['-m',model,'-f','-','-otxt','-of','-','-l','zh','-np','-nt','-ng','-t','4'],
      {timeout:20000,maxBuffer:65536,killSignal:'SIGKILL',encoding:'utf8'});
    execution.catch(()=>{}); // Also observe spawn failure before stdin exists.
    if(!execution.child.stdin) { await execution;throw Error('ASR stdin unavailable'); }
    stop=()=>execution.child.kill('SIGKILL');
    process.on('SIGTERM',stop);
    execution.child.stdin.on('error',()=>{}); // EPIPE is reported by the child result.
    execution.child.stdin.end(raw);
    const {stdout}=await execution;
    const text=stdout.trim();
    if(text.length>1024 || text.includes('\u0000')) throw Error('Unexpected local ASR output');
    return {sample,text,executableSha256,modelSha256,localOnly:true,inputViaStdin:true,
      recordingSaved:false,expectedTextPrompt:false,textIsEvidenceOfSpeech:false,
      intelligibleVoiceVerified:false,fullDuplexVerified:false};
  } finally {
    if(stop) process.off('SIGTERM',stop);
    if(Buffer.isBuffer(raw)) raw.fill(0);
  }
}
