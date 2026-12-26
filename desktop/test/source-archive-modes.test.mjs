import assert from 'node:assert/strict';
import { test } from 'node:test';
import { execFileSync } from 'node:child_process';
import { promises as fs } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { extractSource } = require('../dist/main/source-archive.js');

// Same table as tests/test_application_updates.py: launchers such as the jq shim stay runnable (#2249).
test('extraction takes only the executable bit from archive modes', { skip: process.platform === 'win32' }, async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'shuffle-modes-test-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const modes = { setuid: 0o6755, 'sticky-open': 0o1777, 'owner-only': 0o700, 'open-data': 0o666, 'setuid-data': 0o6644, unset: 0 };
  const archive = path.join(root, 'source.zip');
  execFileSync(process.env.PYTHON || 'python', ['-c', `import json, sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w") as z:
    for name, mode in json.loads(sys.argv[2]).items():
        info = zipfile.ZipInfo("root/" + name)
        info.external_attr = (0o100000 | mode) << 16 if mode else 0
        z.writestr(info, name)`, archive, JSON.stringify(modes)]);
  const before = process.umask(0o022);
  try { await extractSource(archive, path.join(root, 'out')); } finally { process.umask(before); }
  const extracted = {};
  for (const name of Object.keys(modes)) extracted[name] = (await fs.stat(path.join(root, 'out/root', name))).mode & 0o7777;
  assert.deepEqual(extracted, { setuid: 0o755, 'sticky-open': 0o755, 'owner-only': 0o755, 'open-data': 0o644, 'setuid-data': 0o644, unset: 0o644 });
});
