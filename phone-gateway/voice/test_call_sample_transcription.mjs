import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {memoryWavMetadata,transcribeMemorySample} from './call_sample_transcription.mjs';

function wav(frames=128000) {
  const raw=Buffer.alloc(44+frames*2);
  raw.write('RIFF');raw.writeUInt32LE(raw.length-8,4);raw.write('WAVEfmt ',8);
  raw.writeUInt32LE(16,16);raw.writeUInt16LE(1,20);raw.writeUInt16LE(1,22);
  raw.writeUInt32LE(16000,24);raw.writeUInt32LE(32000,28);raw.writeUInt16LE(2,32);
  raw.writeUInt16LE(16,34);raw.write('data',36);raw.writeUInt32LE(frames*2,40);return raw;
}
test('oversized, truncated and wrong-format samples are refused',()=>{
  assert.throws(()=>memoryWavMetadata(wav(160001)));
  const raw=wav();assert.throws(()=>memoryWavMetadata(raw.subarray(0,-2)));
  raw.writeUInt16LE(2,22);assert.throws(()=>memoryWavMetadata(raw));
});
test('owned stdin pipeline writes no audio file and clears its input',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'call-asr-test-'));
  try {
    const model=path.join(folder,'model'),executable=path.join(folder,'reader');
    fs.writeFileSync(model,'test');
    fs.writeFileSync(executable,'#!/bin/sh\ncat >/dev/null\nprintf "运营商提示\\n"\n',{mode:0o700});
    const raw=wav(),before=memoryWavMetadata(raw);
    const result=await transcribeMemorySample(raw,{model,executable});
    assert.equal(result.text,'运营商提示');assert.deepEqual(result.sample,before);
    assert.equal(result.recordingSaved,false);assert.equal(result.intelligibleVoiceVerified,false);
    assert.ok(raw.every(value=>value===0));assert.deepEqual(fs.readdirSync(folder).sort(),['model','reader']);
  } finally {fs.rmSync(folder,{recursive:true});}
});
test('child failure is awaited and raw input is cleared',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'call-asr-error-'));
  try {
    const model=path.join(folder,'model'),executable=path.join(folder,'reader');
    fs.writeFileSync(model,'test');fs.writeFileSync(executable,'#!/bin/sh\nexit 7\n',{mode:0o700});
    const raw=wav();await assert.rejects(transcribeMemorySample(raw,{model,executable}));
    assert.ok(raw.every(value=>value===0));
  } finally {fs.rmSync(folder,{recursive:true});}
});
test('spawn failure and symlink assets cannot bypass input cleanup',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'call-asr-spawn-'));
  try {
    const model=path.join(folder,'model'),executable=path.join(folder,'reader');
    fs.writeFileSync(model,'test');fs.writeFileSync(executable,'not executable',{mode:0o600});
    let raw=wav();await assert.rejects(transcribeMemorySample(raw,{model,executable}));assert.ok(raw.every(v=>v===0));
    fs.symlinkSync(model,path.join(folder,'link'));raw=wav();
    await assert.rejects(transcribeMemorySample(raw,{model:path.join(folder,'link'),executable}));
    assert.ok(raw.every(v=>v===0));
  } finally {fs.rmSync(folder,{recursive:true});}
});
