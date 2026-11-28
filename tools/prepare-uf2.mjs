// Produce the same settings-safe bytes used by the dashboard updater.
import fs from 'node:fs';
import path from 'node:path';
import {prepareUF2, validateUF2} from '../dashboard/uf2.js';

const [source, destination, ...extra] = process.argv.slice(2);
if (!source || !destination || extra.length) throw Error('Usage: node tools/prepare-uf2.mjs input.uf2 new-output.uf2');
if (path.resolve(source) === path.resolve(destination)) throw Error('Use a separate output path');
const input = fs.readFileSync(source);
const prepared = prepareUF2(input.buffer.slice(input.byteOffset, input.byteOffset + input.byteLength));
const result = validateUF2(prepared);
fs.writeFileSync(destination, new Uint8Array(prepared), {flag: 'wx'});
console.log(JSON.stringify({file: path.resolve(destination), ...result, removed_bytes: input.byteLength - prepared.byteLength}));
