#!/usr/bin/env node
'use strict';

/**
 * Downloads the Stockfish worker build into ./engine.
 *
 *   node tools/fetch-engine.mjs
 *
 * Two builds are installed: the WebAssembly pair (fast) and the standalone
 * asm.js build (always works). The extension tries wasm first and falls back
 * to asm.js, so a browser that refuses wasm still gets a local engine.
 *
 * Every payload is verified before it is written; a failed download leaves the
 * folder untouched. Re-running is safe.
 */

import { mkdir, writeFile, readFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const ENGINE_DIR = join(ROOT, 'engine');

const MIRRORS = [
  'https://cdn.jsdelivr.net/npm/stockfish.js@10.0.2',
  'https://unpkg.com/stockfish.js@10.0.2',
];

const isScript = (buf) => buf.length > 50_000 && !buf.subarray(0, 8).toString('utf8').startsWith('<!');
const isWasm = (buf) => buf.length > 100_000 && buf[0] === 0x00 && buf[1] === 0x61 && buf[2] === 0x73 && buf[3] === 0x6d;

const TARGETS = [
  { remote: 'stockfish.wasm.js', local: 'stockfish-wasm.js', optional: false, check: isScript },
  { remote: 'stockfish.wasm', local: 'stockfish.wasm', optional: false, check: isWasm },
  { remote: 'stockfish.js', local: 'stockfish.js', optional: true, check: isScript },
];

async function grab(url) {
  const res = await fetch(url, { redirect: 'follow' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return Buffer.from(await res.arrayBuffer());
}

async function download(target) {
  const path = join(ENGINE_DIR, target.local);

  if (existsSync(path)) {
    const existing = await readFile(path);
    if (target.check(existing)) {
      console.log(`  ok       ${target.local} (already present, ${mb(existing)})`);
      return true;
    }
    console.log(`  stale    ${target.local} — refetching`);
  }

  for (const base of MIRRORS) {
    const url = `${base}/${target.remote}`;
    try {
      process.stdout.write(`  fetch    ${target.local} <- ${new URL(url).host} … `);
      const buf = await grab(url);
      if (!target.check(buf)) throw new Error('payload did not look like the expected file');
      await writeFile(path, buf);
      console.log(mb(buf));
      return true;
    } catch (err) {
      console.log(`failed (${err.message})`);
    }
  }

  if (target.optional) {
    console.log(`  skip     ${target.local} (optional)`);
    return true;
  }
  return false;
}

function mb(buf) {
  return `${(buf.length / 1024 / 1024).toFixed(2)} MB`;
}

async function main() {
  console.log('Board Coach — engine fetch');
  await mkdir(ENGINE_DIR, { recursive: true });

  let required = true;
  for (const target of TARGETS) {
    const good = await download(target);
    if (!good && !target.optional) required = false;
  }

  if (!required) {
    console.error('\nCould not fetch the WebAssembly build. The extension still runs on');
    console.error('lichess cloud evaluation. Grab stockfish.wasm.js + stockfish.wasm manually');
    console.error(`and drop them into ${ENGINE_DIR} as stockfish-wasm.js + stockfish.wasm.`);
    process.exitCode = 1;
    return;
  }

  console.log(`\nEngine ready in ${ENGINE_DIR}`);
  console.log('Reload the extension at chrome://extensions, then reload the chess.com tab.');
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
