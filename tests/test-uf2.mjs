import fs from 'node:fs';
import assert from 'node:assert/strict';
import {validateUF2,prepareUF2} from '../dashboard/uf2.js';
function block({flags=0x2000,address=0x10000000,index=0,count=2,family=0xe48bff59}={}){
 const b=new ArrayBuffer(512),v=new DataView(b);
 for(const [offset,value] of [[0,0x0a324655],[4,0x9e5d5157],[8,flags],[12,address],[16,256],[20,index],[24,count],[28,family],[508,0x0ab16f30]])v.setUint32(offset,value,true);
 return b;
}
function join(...blocks){
 const result=new Uint8Array(blocks.reduce((sum,b)=>sum+b.byteLength,0));let offset=0;
 for(const b of blocks){result.set(new Uint8Array(b),offset);offset+=b.byteLength}
 return result.buffer;
}
function reject(name,original,mutate){
 const copy=original.slice(0);mutate(new DataView(copy));assert.throws(()=>validateUF2(copy),undefined,name);
 assert.throws(()=>prepareUF2(copy),undefined,name+' cannot be prepared');
}
const first=block(),second=block({index:1,address:0x10000100}),plain=join(first,second);
const metadata=block({flags:0xa000,address:0x10ffff00,family:0xe48bff57});
new Uint8Array(metadata,32,256).fill(0xef);new DataView(metadata).setUint32(288,0x9957e304,true);
const sdk=join(metadata,first,second);
assert.deepEqual(validateUF2(plain),{blocks:2,bytes:512});
assert.deepEqual(validateUF2(sdk),{blocks:2,bytes:512});
const originalSDK=sdk.slice(0),prepared=prepareUF2(sdk);
assert(prepared instanceof ArrayBuffer);
assert.deepEqual(new Uint8Array(prepared),new Uint8Array(plain));
assert.deepEqual(new Uint8Array(sdk),new Uint8Array(originalSDK),'preparation does not mutate input');
const plainPrepared=prepareUF2(plain);
assert.notEqual(plainPrepared,plain,'preparation returns independent storage');
assert.deepEqual(new Uint8Array(plainPrepared),new Uint8Array(plain));
assert.deepEqual(validateUF2(prepared),{blocks:2,bytes:512});
for(let offset=0;offset<prepared.byteLength;offset+=512){
 const v=new DataView(prepared);assert.equal(v.getUint32(offset+28,true),0xe48bff59);
 assert(v.getUint32(offset+12,true)+256<=0x103fc000);
}
// Numbering belongs to the ARM Secure image, independent of the SDK prefix.
assert.deepEqual(validateUF2(join(metadata,second,first)),{blocks:2,bytes:512});
assert.deepEqual(validateUF2(block({address:0x103fbf00,count:1})),{blocks:1,bytes:256});
for(const family of [0xe48bff56,0xe48bff57,0xe48bff58,0xe48bff5a,0xe48bff5b])
 assert.throws(()=>validateUF2(block({family,count:1})),'foreign family cannot write firmware');
for(const original of [plain,sdk]){
 const offset=original===sdk?512:0;
 for(const [name,mutate] of [
  ['family',v=>v.setUint32(offset+28,0,true)],
  ['settings overlap',v=>v.setUint32(offset+12,0x103fc000,true)],
  ['out of flash',v=>v.setUint32(offset+12,0x10ffff00,true)],
  ['unaligned address',v=>v.setUint32(offset+12,0x10000001,true)],
  ['wrong payload size',v=>v.setUint32(offset+16,252,true)],
  ['unrecognized extension flags',v=>v.setUint32(offset+8,0xa000,true)],
  ['duplicate index',v=>v.setUint32(offset+512+20,0,true)],
  ['overlap',v=>v.setUint32(offset+512+12,v.getUint32(offset+12,true),true)],
  ['magic',v=>v.setUint32(offset,0,true)],
  ['end magic',v=>v.setUint32(offset+508,0,true)],
  ['count',v=>v.setUint32(offset+24,3,true)],
  ['missing index',v=>v.setUint32(offset+20,2,true)]
 ])reject(name,original,mutate);
 assert.throws(()=>validateUF2(original.slice(0,-1)));
 assert.throws(()=>validateUF2(original.slice(0,-512)));
}
for(const [name,mutate] of [
 ['metadata flags without ignore extension',v=>v.setUint32(8,0x2000,true)],
 ['metadata unexpected flags',v=>v.setUint32(8,0xa001,true)],
 ['metadata other family',v=>v.setUint32(28,0xe48bff58,true)],
 ['metadata points to settings',v=>v.setUint32(12,0x103fc000,true)],
 ['metadata alternate address',v=>v.setUint32(12,0x10fffe00,true)],
 ['metadata size',v=>v.setUint32(16,128,true)],
 ['metadata index',v=>v.setUint32(20,1,true)],
 ['metadata count',v=>v.setUint32(24,3,true)],
 ['metadata payload',v=>v.setUint8(32,0)],
 ['metadata final payload byte',v=>v.setUint8(287,0)],
 ['metadata ignore tag',v=>v.setUint32(288,0,true)],
 ['metadata extra extension',v=>v.setUint32(292,1,true)],
 ['metadata padding',v=>v.setUint8(507,1)],
 ['metadata magic',v=>v.setUint32(0,0,true)]
])reject(name,sdk,mutate);
assert.throws(()=>validateUF2(metadata),'metadata-only file');
assert.throws(()=>validateUF2(join(metadata,metadata,first,second)),'duplicate prefix');
assert.throws(()=>validateUF2(join(first,metadata,second)),'prefix after firmware');
assert.throws(()=>validateUF2(new ArrayBuffer(0)));
assert.throws(()=>validateUF2(new ArrayBuffer(8*1024*1024+512)));
// Actual-build verification is optional so clean checkouts can run the
// deterministic safety cases without compiling firmware.
const path=new URL('../build/USBPods_Pico2W_Lite.uf2',import.meta.url);
if(fs.existsSync(path)){
 const b=fs.readFileSync(path),actual=b.buffer.slice(b.byteOffset,b.byteOffset+b.byteLength);
 console.log('Actual SDK firmware:',validateUF2(actual));
 const normalized=prepareUF2(actual),offset=actual.byteLength-normalized.byteLength;
 assert(offset===0||offset===512);
 assert.deepEqual(new Uint8Array(normalized),new Uint8Array(actual,offset));
 assert.deepEqual(validateUF2(normalized),validateUF2(actual));
}
console.log('UF2 validation passed');
