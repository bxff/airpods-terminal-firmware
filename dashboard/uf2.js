export function validateUF2(buffer){
 if(buffer.byteLength<512||buffer.byteLength%512||buffer.byteLength>8*1024*1024)throw Error('Invalid UF2 size');
 const v=new DataView(buffer), count=buffer.byteLength/512, seen=new Set(),ranges=[];
 let metadataBlocks=0;
 for(let o=0;o<buffer.byteLength;o+=512){
  if(v.getUint32(o,true)!==0x0a324655||v.getUint32(o+4,true)!==0x9e5d5157||v.getUint32(o+508,true)!==0x0ab16f30)throw Error('Invalid UF2 block');
  const flags=v.getUint32(o+8,true),address=v.getUint32(o+12,true),size=v.getUint32(o+16,true),index=v.getUint32(o+20,true),family=v.getUint32(o+28,true);
  // picotool 2.1.1 gen_abs_block(): the SDK's RP2350-E10 prefix has its
  // own numbering and RP2_IGNORE_BLOCK extension, outside the firmware.
  // Recognize only its exact default form; never permit arbitrary absolute
  // writes, ignored blocks, extension tags or settings-range exceptions.
  // https://github.com/raspberrypi/picotool/blob/2.1.1/elf2uf2/elf2uf2.cpp
  if(flags===0xa000&&family===0xe48bff57){
   if(o!==0||metadataBlocks||address!==0x10ffff00||size!==256||index!==0||v.getUint32(o+24,true)!==2||v.getUint32(o+288,true)!==0x9957e304)throw Error('Invalid RP2350-E10 metadata block');
   for(let p=32;p<288;p++)if(v.getUint8(o+p)!==0xef)throw Error('Invalid RP2350-E10 metadata payload');
   for(let p=292;p<508;p++)if(v.getUint8(o+p)!==0)throw Error('Invalid RP2350-E10 metadata extension');
   metadataBlocks=1;continue;
  }
  if(flags!==0x2000||family!==0xe48bff59)throw Error('Choose an RP2350 ARM Secure UF2');
  if(size!==256||address%256||address<0x10000000||address+size>0x103fc000)throw Error('Image overlaps reserved settings or is outside Pico 2 W flash');
  const firmwareBlocks=count-metadataBlocks;
  if(v.getUint32(o+24,true)!==firmwareBlocks||index>=firmwareBlocks||seen.has(index))throw Error('Missing or duplicate UF2 blocks');
  seen.add(index);ranges.push(address);
 }
 const firmwareBlocks=count-metadataBlocks;
 if(!firmwareBlocks||seen.size!==firmwareBlocks)throw Error('Missing UF2 firmware blocks');
 if(new Set(ranges).size!==firmwareBlocks)throw Error('Overlapping flash blocks');
 return {blocks:firmwareBlocks,bytes:firmwareBlocks*256};
}

export function prepareUF2(buffer){
 const firmware=validateUF2(buffer);
 // A2 bootrom does not honor the IGNORE_BLOCK extension and can write the
 // workaround page into the physical flash's last sector. Like picotool's
 // loader, exclude only the exact validated SDK prefix before any drive
 // write. Firmware blocks retain their bytes and original numbering.
 return buffer.slice(buffer.byteLength-firmware.blocks*512);
}
