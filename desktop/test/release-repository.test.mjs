import assert from 'node:assert/strict';
import { test } from 'node:test';
import { releaseRepository } from '../scripts/release-repository.mjs';

const pinned = { RELEASE_GITHUB_REPO_ID: '42' };

function retryFixture(t, responses) {
 const calls = [], waits = [];
 t.mock.method(globalThis, 'setTimeout', (callback, delay) => { waits.push(delay); callback(); });
 t.mock.method(globalThis, 'fetch', async (url, options) => {
  calls.push([url, options]);
  const result = responses.shift();
  if (result instanceof Error) throw result;
  return result;
 });
 return { calls, waits };
}

for (const [name, failure, message] of [
 ['wrong repository', () => Response.json({ id: 42, full_name: 'someone/else' }), /identity mismatch/],
 ['wrong numeric identity', () => Response.json({ id: 43, full_name: 'HobbyCoders/ai-shuffle' }), /must pin/],
 ['malformed JSON', () => new Response('not json'), /JSON/],
 ['authentication error', () => new Error('authentication failed'), /authentication failed/],
 ['connection refused', () => new TypeError('fetch failed', { cause: { code: 'ECONNREFUSED' } }), /fetch failed/],
 ['DNS failure', () => new TypeError('fetch failed', { cause: { code: 'ENOTFOUND' } }), /fetch failed/],
 ['certificate error', () => new TypeError('fetch failed', { cause: { code: 'CERT_HAS_EXPIRED' } }), /fetch failed/],
 ['unclassified fetch failure', () => new TypeError('fetch failed'), /fetch failed/],
 ['unclassified body termination', () => new TypeError('terminated'), /terminated/],
 ['body termination with refused connection', () => new TypeError('terminated', { cause: { code: 'ECONNREFUSED' } }), /terminated/],
 ['non-fetch socket error', () => new Error('socket bug', { cause: { code: 'UND_ERR_SOCKET' } }), /socket bug/],
]) {
 test(`repository identity does not retry ${name}`, async t => {
  const { calls, waits } = retryFixture(t, [failure()]);
  await assert.rejects(releaseRepository('fixture', pinned), message);
  assert.equal(calls.length, 1);
  assert.deepEqual(waits, []);
 });
}

test('publication repository identity is pinned, never redirected or guessed',async t=>{
 const original=globalThis.fetch;t.after(()=>globalThis.fetch=original);
 let calls=[];
 globalThis.fetch=async(url,options)=>{calls.push([url,options]);return Response.json({id:42,full_name:'HobbyCoders/ai-shuffle'});};
 const env={RELEASE_GITHUB_REPO_ID:'42'};
 assert.deepEqual(await releaseRepository('fixture',env),{repository:'HobbyCoders/ai-shuffle',id:42});
 assert.equal(calls[0][1].redirect,'manual');
 await assert.rejects(releaseRepository('fixture',{}),/must pin/);
 await assert.rejects(releaseRepository('fixture',{RELEASE_GITHUB_REPO_ID:'7'}),/must pin/);
 await assert.rejects(releaseRepository('fixture',{...env,RELEASE_GITHUB_REPO:'attacker/repo'}),/Unapproved/);
 // The archived private repository no longer publishes anything.
 await assert.rejects(releaseRepository('fixture',{...env,RELEASE_GITHUB_REPO:'HobbyCoders/ai-shuffle-private'}),/Unapproved/);
 await assert.rejects(releaseRepository('',env),/credentials/);
 globalThis.fetch=async()=>new Response(null,{status:301,headers:{Location:'https://example.com'}});
 await assert.rejects(releaseRepository('fixture',env),/metadata unavailable/);
});
