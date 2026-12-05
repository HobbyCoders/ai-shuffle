import assert from 'node:assert/strict';
import { test } from 'node:test';
import { publishSourcePointer } from '../scripts/source-pointer.mjs';

const row = { revision: 'b'.repeat(40), channel: 'stable', version: '1.2.3', assetId: 8,
 size: 100, signed: '{"original":"signed bytes"}', sequence: 1000, repository: 'example/app', repositoryId: 42 };

for (const channel of ['edge', 'stable'])

test('promotion refuses a changed baseline without writing', () => {
 const wrangler = (...args) => {
  assert(args[args.indexOf('--command') + 1].startsWith('SELECT revision,sequence'));
  return JSON.stringify([{ results: [{ revision: 'c'.repeat(40), sequence: 901 }] }]);
 };
 assert.throws(() => publishSourcePointer(wrangler, { ...row, expectedRevision: 'a'.repeat(40) }), /pointer changed/);
});

test('activation refuses a lost CAS even when the write command succeeded', () => {
 const wrangler = (...args) => {
  const sql = args[args.indexOf('--command') + 1];
  if (sql.startsWith('INSERT')) return '';
  return JSON.stringify([{ results: sql.startsWith('SELECT manifest') ? [] : [{ revision: 'a'.repeat(40), sequence: 900 }] }]);
 };
 assert.throws(() => publishSourcePointer(wrangler, { ...row, expectedRevision: 'a'.repeat(40) }), /read-back/);
});
