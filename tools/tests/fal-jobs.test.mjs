// The app's worker submits a fal job, hands back its request ID and collects it
// in later calls. fal is played by a stubbed fetch, under the real client.
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fal } from '@fal-ai/client';
import { executeFalModel, falJobResult, falJobStatus } from '../dist/providers/fal-generic.js';
import { submitOnly } from '../dist/providers/shared/fal-queue.js';
import { falImageProvider } from '../dist/providers/image/fal-ai.js';
import { imageTo3D } from '../dist/model3d-generation/imageTo3D.js';

const GLB = Buffer.concat([Buffer.from('glTF'), Buffer.alloc(16)]);
const PNG = Buffer.from('89504e470d0a1a0a0000000000000000', 'hex');
const MODEL = 'meshy/v7.5/image-to-3d';
const link = (name) => `https://v3b.fal.media/files/x/${name}`;
const file = (name, content_type) => ({ url: link(name), content_type, file_name: name, file_size: 4096 });
// What fal really answered for this endpoint on 2026-12-24: File objects throughout.
const MESHY = {
  thumbnail: file('preview.png', 'image/png'),
  model_glb: file('model.glb', 'model/gltf-binary'),
  model_urls: {
    glb: file('model.glb', 'model/gltf-binary'), fbx: file('model.fbx', 'application/octet-stream'),
    obj: file('model.obj', 'text/plain'), usdz: file('model.usdz', 'model/vnd.usdz+zip'), stl: null,
  },
};
const URLS = { glb: link('model.glb'), fbx: link('model.fbx'), obj: link('model.obj'), usdz: link('model.usdz') };

let dir;
let requests;
let respond;
const realFetch = globalThis.fetch;
const env = { ...process.env };
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'fal-jobs-test-'));
  Object.assign(process.env, { FAL_KEY: 'test-key', GENERATED_MODELS_DIR: dir, GENERATED_IMAGES_DIR: dir });
  requests = [];
  respond = () => json({ status: 'IN_QUEUE', request_id: 'req-1' });
  globalThis.fetch = async (url, init = {}) => {
    const request = { url: String(url), method: (init.method ?? 'GET').toUpperCase() };
    requests.push(request);
    if (request.url.includes('/files/')) return new Response(request.url.endsWith('.png') ? PNG : GLB);
    return respond(request);
  };
});

afterEach(() => {
  globalThis.fetch = realFetch;
  process.env = { ...env };
});

const soon = (ms = 60_000) => Date.now() + ms + 0.5; // the app sends a fraction
const submit = (deadline = soon()) =>
  submitOnly(() => executeFalModel({ endpoint_id: MODEL, input: { image_url: 'https://x/a.png' }, output_type: '3d' }), deadline);
const job = (more) => ({
  endpoint: MODEL, request_id: 'req-1', credential: 'k', target: { type: '3d', dir, prefix: 'fal-3d', only: true }, ...more,
});

test('a submission returns the request ID without waiting for the job', async () => {
  assert.deepEqual(await submit(), {
    submitted: { endpoint: MODEL, request_id: 'req-1', target: { type: '3d', dir, prefix: 'fal-gen' } },
  });
  assert.equal(requests.length, 1);
  assert.equal(requests[0].method, 'POST');
});

test('a tool handler that turns errors into results still hands back its submission', async () => {
  const image = join(dir, 'in.png');
  writeFileSync(image, PNG);
  const { submitted } = await submitOnly(() => imageTo3D({ image_path: image, model: MODEL, topology: 'quad' }), soon());
  assert.equal(submitted.request_id, 'req-1');
});

for (const [name, answer] of [
  ['a gateway timeout', () => json({ detail: 'timeout' }, 504)],
  ['a dropped connection', () => { throw new TypeError('fetch failed', { cause: { code: 'ECONNRESET' } }); }],
  ['an answer without a request ID', () => json({})],
]) {
  test(`${name} is an unknown outcome, sent once and never again`, async () => {
    respond = answer;
    const outcome = await submit();
    assert.equal(outcome.submit_unknown, true);
    // Our own words and the status: nothing fal or the network said, which could invite a second run.
    assert.match(outcome.error, /^fal\.ai (answered HTTP 504 without confirming the job|did not answer|answered without a request ID)$/);
    assert.equal(requests.length, 1);
  });
}

test('nothing is submitted once the deadline has passed, however the time was spent', async () => {
  const late = await submit(Date.now() - 1);
  assert.equal(late.result.success, false);
  assert.match(late.result.error, /nothing was submitted/);
  assert.deepEqual(requests, []);

  // editImage looks the model's schema up first; here that takes longer than there is.
  const image = join(dir, 'in.png');
  writeFileSync(image, PNG);
  const openapi = { components: { schemas: { Input: { properties: { image_url: {} } } } } };
  respond = async ({ url }) => {
    if (!url.startsWith('https://api.fal.ai/')) return json({ request_id: 'req-1' });
    await new Promise((done) => setTimeout(done, 80));
    return json({ models: [{ endpoint_id: 'x/slow-edit', openapi }] });
  };
  const edit = () => falImageProvider.edit({ prompt: 'red', source_image: image }, { apiKey: 'k' }, 'x/slow-edit');
  const slow = await submitOnly(edit, soon(40));
  assert.match(slow.result.error, /nothing was submitted/);
  assert.deepEqual(requests.map((r) => r.method), ['GET']);
  assert.equal((await submitOnly(edit, soon())).submitted.request_id, 'req-1');
});

test('the submit request itself ends at the deadline, as an unknown outcome', async () => {
  globalThis.fetch = (_url, { signal }) => new Promise((_, fail) => signal.addEventListener('abort', () => fail(signal.reason)));
  const socket = setTimeout(() => {}, 5_000); // an open connection keeps Node running
  assert.equal((await submit(soon(50))).submit_unknown, true);
  clearTimeout(socket);
});

test('a refused submission is the tool\'s own error', async () => {
  respond = () => json({ detail: [{ loc: ['body', 'image_url'], msg: 'field required' }] }, 422);
  const refused = await submit();
  assert.equal(refused.result.success, false);
  assert.match(refused.result.error, /field required/);
  respond = () => { throw new TypeError('fetch failed', { cause: { code: 'ECONNREFUSED' } }); };
  assert.equal((await submit()).result.success, false);
});

test('Meshy File objects are saved as the GLB, with plain links', async () => {
  respond = () => json(MESHY);
  const { ok, output } = await falJobResult(job());
  assert.equal(ok, true);
  assert.equal(output.success, true);
  assert.equal(output.filename, 'fal-3d-req-1.glb');
  assert.deepEqual(readFileSync(output.file_path), GLB);
  assert.equal(output.model_url, URLS.glb);
  assert.deepEqual(output.model_urls, URLS);
  assert.equal(output.thumbnail_url, link('preview.png'));
});

test('plain string links read the same', async () => {
  respond = () => json({ thumbnail_url: link('preview.png'), model_urls: URLS });
  const { output } = await falJobResult(job());
  assert.equal(output.filename, 'fal-3d-req-1.glb');
  assert.deepEqual(output.model_urls, URLS);
  assert.equal(output.thumbnail_url, link('preview.png'));
});

test('a thumbnail is never returned as the model', async () => {
  respond = () => json({ thumbnail: file('preview.png', 'image/png'), model_urls: { glb: null } });
  for (const target of [job().target, { type: '3d', dir, prefix: 'fal-gen' }]) {
    const { output } = await falJobResult(job({ target }));
    assert.equal(output.success, false);
    assert.deepEqual(readdirSync(dir), []);
  }
});

test('a result without a known file names its fields and hands over its links', async () => {
  respond = () => json({ mystery: { parts: [link('a.bin'), 'text'] }, seed: 3 });
  const { ok, output } = await falJobResult(job({ target: { type: 'video', dir, prefix: 'fal-video', only: true } }));
  assert.equal(ok, true);
  assert.equal(output.success, false);
  assert.deepEqual(output.raw_keys, ['mystery', 'seed']);
  assert.deepEqual(output.source_urls, [link('a.bin')]);
});

test('collecting again replaces the file instead of adding one', async () => {
  respond = () => json(MESHY);
  await falJobResult(job());
  await falJobResult(job());
  assert.deepEqual(readdirSync(dir), ['fal-3d-req-1.glb']);
});

test('a file that cannot be downloaded leaves the job collectable, with working links', async () => {
  respond = () => json(MESHY);
  const through = globalThis.fetch;
  globalThis.fetch = async (url, init) => (String(url).includes('/files/') ? new Response('', { status: 503 }) : through(url, init));
  const { ok, output } = await falJobResult(job());
  assert.equal(ok, true);
  assert.equal(output.success, false);
  assert.equal(output.download_failed, true);
  assert.deepEqual(output.source_urls, [URLS.glb]);
  assert.deepEqual(readdirSync(dir), []);
  // What the app shows when saving never works: fal's own link, and why.
  assert.equal(output.output_url, URLS.glb);
  assert.match(output.note, /could not be saved here/);
});

test('runFalModel keeps every file of a job, named by its request ID, and what the reply says', async () => {
  respond = () => json({ stems: [{ audio: file('files/1.mp3', 'audio/mpeg'), type: 'vocals' }, { audio: file('files/2.mp3', 'audio/mpeg') }], bpm: 120 });
  const target = { type: 'audio', dir, prefix: 'fal-gen' };
  for (let collected = 0; collected < 2; collected++) {
    const { output } = await falJobResult(job({ target }));
    assert.deepEqual(output.outputs.map((item) => item.key), ['stems.0.audio', 'stems.1.audio']);
    assert.equal(output.data.bpm, 120);
    assert.equal(readdirSync(dir).length, 2);
  }
});

test('a text or data-only reply is a finished job', async () => {
  respond = () => json({ output: 'two cats', usage: { tokens: 9 } });
  const target = { type: 'text', dir, prefix: 'fal-gen' };
  assert.deepEqual((await falJobResult(job({ target }))).output, { success: true, data: { output: 'two cats', usage: { tokens: 9 } }, model_used: MODEL });
  respond = () => json({ voice_id: 'v-1' });
  assert.deepEqual((await falJobResult(job({ target: { ...target, type: 'audio' } }))).output, { success: true, data: { voice_id: 'v-1' }, model_used: MODEL });
  // Media that was asked for and is missing is not a finished job, and what fal said instead is kept.
  respond = () => json({ images: [], description: 'refused' });
  const { output } = await falJobResult(job({ target: { ...target, type: 'image' } }));
  assert.equal(output.success, false);
  assert.match(output.reply, /refused/);
  assert.deepEqual(readdirSync(dir), []);
});

test('an upload comes before the submission and ends with its deadline', async () => {
  const big = join(dir, 'big.mp4');
  writeFileSync(big, Buffer.alloc(11 * 1024 * 1024));
  const { config } = fal;
  fal.config = () => {}; // it would make a new storage client
  const started = [];
  const uploadIn = (ms) => {
    fal.storage.upload = () => { started.push(requests.length); return new Promise((done) => { setTimeout(() => done(link('up')), ms); }); };
  };
  const call = () => executeFalModel({ endpoint_id: MODEL, input: { elements: [{ video_url: big }] }, output_type: 'video' });
  try {
    uploadIn(200);
    const before = Date.now();
    const late = await submitOnly(call, soon(50));
    assert.match(late.result.error, /big\.mp4: .*took too long.*Nothing was submitted/);
    assert.ok(Date.now() - before < 190, 'the call does not wait for the upload');
    await new Promise((done) => setTimeout(done, 200));
    assert.deepEqual(requests, [], 'nor does the finished upload submit anything');
    uploadIn(20);
    assert.equal((await submitOnly(call, soon())).submitted.request_id, 'req-1');
    assert.deepEqual(started, [0, 0], 'both uploads came first');
    assert.deepEqual(requests.map((r) => r.method), ['POST']);
  } finally {
    fal.config = config;
    rmSync(big);
  }
});

test('a failed read carries its HTTP status', async () => {
  respond = () => json({ detail: [{ loc: ['body'], msg: 'Failed to load the image' }] }, 422);
  const failed = await falJobResult(job());
  assert.deepEqual([failed.ok, failed.http_status], [false, 422]);
  assert.match(failed.error, /Failed to load the image/);
  // Not about the job: it may still run, so nothing here says to try again.
  respond = () => json({ detail: 'Too many requests. Please try again in 60 seconds.' }, 429);
  for (const read of [falJobResult, falJobStatus]) {
    assert.deepEqual(await read(job()), { ok: false, http_status: 429, error: 'fal.ai did not answer about this job (HTTP 429)' });
  }
  respond = () => json({ status: 'IN_PROGRESS' }, 202);
  assert.deepEqual(await falJobStatus(job()), { ok: true, status: 'IN_PROGRESS' });
});
