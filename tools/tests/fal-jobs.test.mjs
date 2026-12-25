// The app's worker submits a fal job, hands back its request ID and collects it
// in later calls. fal is played by a stubbed fetch, under the real client.
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { executeFalModel, falJobResult, falJobStatus } from '../dist/providers/fal-generic.js';
import { submitOnly } from '../dist/providers/shared/fal-queue.js';
import { imageTo3D } from '../dist/model3d-generation/imageTo3D.js';
import { textTo3D } from '../dist/model3d-generation/textTo3D.js';
import { generateImage } from '../dist/image-generation/generateImage.js';
import { editImage } from '../dist/image-generation/editImage.js';
import { generateWithReference } from '../dist/image-generation/generateWithReference.js';
import { generateVideo } from '../dist/video-generation/generateVideo.js';
import { imageToVideo } from '../dist/video-generation/imageToVideo.js';
import { extendVideo } from '../dist/video-generation/extendVideo.js';
import { audioToAudio } from '../dist/audio-generation/audioToAudio.js';
import { textTo3D } from '../dist/model3d-generation/textTo3D.js';
import { generateImage } from '../dist/image-generation/generateImage.js';
import { editImage } from '../dist/image-generation/editImage.js';
import { generateWithReference } from '../dist/image-generation/generateWithReference.js';
import { generateVideo } from '../dist/video-generation/generateVideo.js';
import { imageToVideo } from '../dist/video-generation/imageToVideo.js';
import { extendVideo } from '../dist/video-generation/extendVideo.js';
import { audioToAudio } from '../dist/audio-generation/audioToAudio.js';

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
    const request = { url: String(url), method: (init.method ?? 'GET').toUpperCase(), key: new Headers(init.headers).get('authorization') };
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
  submitOnly(() => executeFalModel({ endpoint_id: MODEL, input: { image_url: 'https://x/a.png' }, output_type: '3d' }), deadline, 'k');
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
  const { submitted } = await submitOnly(() => imageTo3D({ image_path: image, model: MODEL, source_field: 'image_url', input: { topology: 'quad' } }), soon(), 'k');
  assert.equal(submitted.request_id, 'req-1');
});

// The process outlives a change of the key, so what it was started with must never pay.
const PAID = {
  runFalModel: () => executeFalModel({ endpoint_id: 'x/any', input: { video_url: join(dir, 'big.mp4') }, output_type: 'video' }),
  generateImage: () => generateImage({ prompt: 'x', model: 'fal-ai/flux/schnell' }),
  editImage: () => editImage({ image_path: join(dir, 'in.png'), model: 'fal-ai/flux-pro/kontext', source_field: 'image_url' }),
  generateWithReference: () => generateWithReference({ reference_images: [join(dir, 'in.png')], model: 'fal-ai/flux-pro/kontext', source_field: 'image_url' }),
  generateVideo: () => generateVideo({ prompt: 'x', model: 'fal-ai/veo3.1' }),
  imageToVideo: () => imageToVideo({ image_path: join(dir, 'in.png'), model: 'fal-ai/example/image-to-video', source_field: 'image_url' }),
  extendVideo: () => extendVideo({ video_path: join(dir, 'in.mp4'), model: 'fal-ai/example/extend', source_field: 'video_url' }),
  textTo3D: () => textTo3D({ prompt: 'x', model: 'fal-ai/meshy/text-to-3d' }),
  imageTo3D: () => imageTo3D({ image_path: join(dir, 'in.png'), model: MODEL, source_field: 'image_url' }),
  audioToAudio: () => audioToAudio({ audio_path: join(dir, 'in.wav'), model: 'fal-ai/demucs', source_field: 'audio_url' }),
};
for (const [tool, run] of Object.entries(PAID)) {
  test(`${tool} is paid by the key its submission carries, never the one in the environment`, async () => {
    process.env.FAL_KEY = 'started-with';
    for (const [name, size] of [['in.png', 16], ['in.mp4', 16], ['in.wav', 16], ['big.mp4', 11 * 1024 * 1024]]) writeFileSync(join(dir, name), Buffer.alloc(size));
    respond = ({ url }) => json(url.includes('/storage/upload/') ? { upload_url: 'https://storage.test/up', file_url: link('up') } : { request_id: 'req-1' });
    const answers = await Promise.all(['one', 'two'].map((key) => submitOnly(run, soon(), key)));
    assert.deepEqual(answers.map((answer) => answer.submitted?.request_id), ['req-1', 'req-1'], JSON.stringify(answers));
    const jobs = requests.filter((r) => r.url.startsWith('https://queue.fal.run/'));
    assert.deepEqual(jobs.map((r) => r.key).sort(), ['Key one', 'Key two']);
    assert.ok(!requests.some((r) => r.key?.includes('started-with')), JSON.stringify(requests));

    requests = [];
    const none = await submitOnly(run, soon(), undefined);
    assert.equal(none.result.success, false, 'without a key nothing is sent');
    assert.deepEqual(requests.filter((r) => r.method === 'POST'), []);
  });
}

// The process outlives a change of the key, so what it was started with must never pay.
const PAID = {
  runFalModel: () => executeFalModel({ endpoint_id: 'x/any', input: { video_url: join(dir, 'big.mp4') }, output_type: 'video' }),
  generateImage: () => generateImage({ prompt: 'x', model: 'fal-ai/flux/schnell' }),
  editImage: () => editImage({ image_path: join(dir, 'in.png'), prompt: 'x', model: 'fal-ai/flux-pro/kontext' }),
  generateWithReference: () => generateWithReference({ reference_images: [join(dir, 'in.png')], prompt: 'x', model: 'fal-ai/flux-pro/kontext' }),
  generateVideo: () => generateVideo({ prompt: 'x', model: 'fal-ai/veo3.1' }),
  imageToVideo: () => imageToVideo({ image_path: join(dir, 'in.png'), prompt: 'x', model: 'fal-ai/example/image-to-video' }),
  extendVideo: () => extendVideo({ video_path: join(dir, 'in.mp4'), model: 'fal-ai/example/extend' }),
  textTo3D: () => textTo3D({ prompt: 'x', model: 'fal-ai/meshy/text-to-3d' }),
  imageTo3D: () => imageTo3D({ image_path: join(dir, 'in.png'), model: MODEL }),
  audioToAudio: () => audioToAudio({ audio_path: join(dir, 'in.wav'), model: 'fal-ai/demucs' }),
};
for (const [tool, run] of Object.entries(PAID)) {
  test(`${tool} is paid by the key its submission carries, never the one in the environment`, async () => {
    process.env.FAL_KEY = 'started-with';
    for (const [name, size] of [['in.png', 16], ['in.mp4', 16], ['in.wav', 16], ['big.mp4', 11 * 1024 * 1024]]) writeFileSync(join(dir, name), Buffer.alloc(size));
    respond = ({ url }) => json(url.includes('/storage/upload/') ? { upload_url: 'https://storage.test/up', file_url: link('up') } : { request_id: 'req-1' });
    const answers = await Promise.all(['one', 'two'].map((key) => submitOnly(run, soon(), key)));
    assert.deepEqual(answers.map((answer) => answer.submitted?.request_id), ['req-1', 'req-1'], JSON.stringify(answers));
    const jobs = requests.filter((r) => r.url.startsWith('https://queue.fal.run/'));
    assert.deepEqual(jobs.map((r) => r.key).sort(), ['Key one', 'Key two']);
    assert.ok(!requests.some((r) => r.key?.includes('started-with')), JSON.stringify(requests));

    requests = [];
    const none = await submitOnly(run, soon(), undefined);
    assert.equal(none.result.success, false, 'without a key nothing is sent');
    assert.deepEqual(requests.filter((r) => r.method === 'POST'), []);
  });
}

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

  // generateImage looks an unknown model up first; here that takes longer than there is.
  const openapi = { components: { schemas: { Input: { properties: { prompt: {} } } } } };
  respond = async ({ url }) => {
    if (!url.startsWith('https://api.fal.ai/')) return json({ request_id: 'req-1' });
    await new Promise((done) => setTimeout(done, 80));
    return json({ models: [{ endpoint_id: 'x/slow-image', openapi }] });
  };
  const generate = () => generateImage({ prompt: 'red', model: 'x/slow-image' });
  const slow = await submitOnly(generate, soon(40), 'k');
  assert.match(slow.result.error, /nothing was submitted/);
  assert.deepEqual(requests.map((r) => r.method), ['GET']);
  assert.equal((await submitOnly(generate, soon(), 'k')).submitted.request_id, 'req-1');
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

/** fal's storage, which takes `ms` for the file itself. `sent` has each transfer: how many jobs came first, and how it ended. */
function storage(ms) {
  const sent = [];
  const answer = globalThis.fetch;
  globalThis.fetch = (url, init = {}) => {
    if (String(url).includes('/storage/upload/initiate')) return Promise.resolve(json({ upload_url: 'https://storage.test/up', file_url: link('up') }));
    if (!String(url).startsWith('https://storage.test/')) return answer(url, init);
    const transfer = { jobs: requests.length, ended: null };
    sent.push(transfer);
    return new Promise((done, fail) => {
      const timer = setTimeout(() => { transfer.ended = 'sent'; done(json({})); }, ms);
      init.signal?.addEventListener('abort', () => { clearTimeout(timer); transfer.ended = 'aborted'; fail(init.signal.reason); });
    });
  };
  return sent;
}

test('an upload comes before the submission and is stopped at its deadline', async () => {
  const big = join(dir, 'big.mp4');
  writeFileSync(big, Buffer.alloc(11 * 1024 * 1024));
  const second = join(dir, 'second.mp4');
  writeFileSync(second, Buffer.alloc(11 * 1024 * 1024));
  const call = (...files) => () => executeFalModel({ endpoint_id: MODEL, input: { elements: files.map((video_url) => ({ video_url })) }, output_type: 'video' });
  const answer = globalThis.fetch;

  const slow = storage(2_000);
  const before = Date.now();
  const late = await submitOnly(call(big, second), soon(300), 'k');
  assert.match(late.result.error, /big\.mp4: .*took too long and was stopped.*Nothing was submitted/);
  assert.ok(Date.now() - before < 1_500, 'the call does not wait for the upload');
  assert.deepEqual(slow, [{ jobs: 0, ended: 'aborted' }], 'the transfer itself ends, and the second file is never started');

  globalThis.fetch = answer;
  const none = storage(0);
  const expired = await submitOnly(call(big), Date.now() - 1, 'k');
  assert.match(expired.result.error, /big\.mp4: .*no time left to upload it.*Nothing was submitted/);
  assert.deepEqual(none, [], 'nothing is sent without time left');
  assert.deepEqual(requests, []);

  globalThis.fetch = answer;
  const quick = storage(5);
  assert.equal((await submitOnly(call(big, second), soon(), 'k')).submitted.request_id, 'req-1');
  assert.deepEqual(quick, [{ jobs: 0, ended: 'sent' }, { jobs: 0, ended: 'sent' }], 'both uploads came first');
  assert.deepEqual(requests.map((r) => r.method), ['POST']);
});

// Only fal's verdict on the job is told in fal's words. Anything else may leave a
// paid job behind, and these words would have the user buy it again.
const AGAIN = 'Something went wrong. Please try again.';
const broken = (code) => () => { throw new TypeError(AGAIN, { cause: { code } }); };
/** The client pauses for seconds before it asks again. */
const withoutPauses = async (run) => {
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (done, _ms, ...rest) => real(done, 0, ...rest);
  try { return await run(); } finally { globalThis.setTimeout = real; }
};
const page = (status) => () => new Response(`{"detail": "${AGAIN}`, { status, headers: { 'content-type': 'application/json' } });

for (const [name, answer, status] of [
  ...[408, 425, 429, 500, 502, 503, 504].map((code) => [`HTTP ${code}`, () => json({ detail: AGAIN, message: AGAIN }, code), code]),
  ...[401, 403, 404].map((code) => [`HTTP ${code}`, () => json({ detail: AGAIN }, code), code]),
  ['a dropped connection', broken('ECONNRESET'), 0],
  ['no connection', broken('ENOTFOUND'), 0],
  ['a timeout', () => { throw new DOMException(AGAIN, 'TimeoutError'); }, 0],
  ['an unreadable reply', page(200), 0],
]) {
  test(`a read ended by ${name} says so in our own words`, async () => {
    respond = answer;
    for (const read of [falJobStatus, falJobResult]) {
      assert.deepEqual(await withoutPauses(() => read(job())), {
        ok: false, http_status: status, error: `fal.ai did not answer about this job (${status ? `HTTP ${status}, ` : ''}request req-1)`,
      });
    }
  });
}

for (const [name, answer, known, words] of [
  ...[500, 502, 503, 504, 408].map((code) => [`HTTP ${code}`, () => json({ detail: AGAIN }, code), false, `fal.ai answered HTTP ${code} without confirming the job`]),
  ['a dropped connection', broken('ECONNRESET'), false, 'fal.ai did not answer'],
  ['an unreadable reply', page(200), false, 'fal.ai answered HTTP 200 without confirming the job'],
  ['HTTP 425', () => json({ detail: AGAIN }, 425), true, /refused the request for now \(HTTP 425\); nothing was submitted/],
  ['HTTP 429', () => json({ detail: AGAIN }, 429), true, /refused the request for now \(HTTP 429\); nothing was submitted/],
  ['no connection', broken('ENOTFOUND'), true, /could not be reached; nothing was submitted/],
]) {
  test(`a submission ended by ${name} says so in our own words`, async () => {
    respond = answer;
    const outcome = await withoutPauses(() => submit());
    if (known) assert.match(outcome.result.error, words);
    else assert.deepEqual(outcome, { submit_unknown: true, error: words });
    assert.doesNotMatch(JSON.stringify(outcome), /try again/i);
  });
}

test("fal's verdict keeps fal's words", async () => {
  respond = () => json({ detail: `The image is not readable. ${AGAIN}` }, 422);
  assert.match((await submit()).result.error, /not readable.*try again/);
  assert.match((await falJobResult(job())).error, /not readable.*try again/);
  respond = () => json({ status: 'COMPLETED', error: AGAIN }, 200);
  assert.deepEqual(await falJobStatus(job()), { ok: true, status: 'COMPLETED', error: AGAIN });
});

test('a download that breaks off is told in our own words', async () => {
  respond = () => json(MESHY);
  const through = globalThis.fetch;
  globalThis.fetch = async (url, init) => (String(url).includes('/files/') ? broken('ECONNRESET')() : through(url, init));
  const { output } = await falJobResult(job());
  assert.equal(output.download_failed, true);
  assert.doesNotMatch(JSON.stringify(output), /try again/i);
});

// ---- Which copy of a model is the product ----

const glb = (name) => file(name, 'model/gltf-binary');
const inOrders = (entries) => [entries, [...entries].reverse()].map(Object.fromEntries);

for (const model_urls of inOrders([['pre_remeshed_glb', glb('before.glb')], ['glb', glb('done.glb')], ['fbx', file('done.fbx')]])) {
  test(`the finished mesh is the model, not the one before its remesh (${Object.keys(model_urls)[0]} first)`, async () => {
    respond = () => json({ model_urls });
    const fetched = [];
    const through = globalThis.fetch;
    globalThis.fetch = (url, init) => { if (String(url).includes('/files/')) fetched.push(String(url).split('/').pop()); return through(url, init); };
    const promised = (await falJobResult(job())).output;
    assert.equal(promised.model_url, link('done.glb'));
    assert.deepEqual(promised.model_urls, { glb: link('done.glb'), fbx: link('done.fbx'), pre_remeshed_glb: link('before.glb') });
    assert.deepEqual(fetched, ['done.glb'], 'the saved file is the finished one');
    // runFalModel keeps every file, the finished ones first.
    const all = (await falJobResult(job({ target: { type: '3d', dir, prefix: 'fal-gen' } }))).output;
    assert.equal(all.model_url, link('done.glb'));
    assert.deepEqual(all.outputs.map((item) => item.key), ['model_urls.glb', 'model_urls.fbx', 'model_urls.pre_remeshed_glb']);
  });
}

test('without a finished mesh the earlier one is still the model', async () => {
  respond = () => json({ model_urls: { pre_remeshed_glb: glb('before.glb'), glb: null } });
  assert.equal((await falJobResult(job())).output.model_url, link('before.glb'));
});

for (const [name, entries, model] of [
  ['a GLB wins over another format under a usual key', [['model_url', file('m.obj')], ['model_urls', { glb: glb('m.glb') }]], 'm.glb'],
  ['a GLB wins over a mesh in another format', [['model_mesh', file('m.obj')], ['glb', glb('m.glb')]], 'm.glb'],
  ['the plain model wins over its PBR copy', [['model_glb_pbr', glb('pbr.glb')], ['model_glb', glb('plain.glb')]], 'plain.glb'],
  ['a poster or a render is not the model', [['poster', file('p')], ['render_url', file('r')], ['model', file('m')]], 'm'],
  ['a field that says nothing of its type is better than no model', [['result', file('r')], ['thumbnailUrl', file('t')]], 'r'],
]) {
  test(`${name}, in either order`, async () => {
    for (const reply of inOrders(entries)) {
      respond = () => json(reply);
      assert.equal((await falJobResult(job())).output.model_url, link(model));
    }
  });
}

test('a failed read carries its HTTP status', async () => {
  respond = () => json({ detail: [{ loc: ['body'], msg: 'Failed to load the image' }] }, 422);
  const failed = await falJobResult(job());
  assert.deepEqual([failed.ok, failed.http_status], [false, 422]);
  assert.match(failed.error, /Failed to load the image/);
  respond = () => json({ status: 'IN_PROGRESS' }, 202);
  assert.deepEqual(await falJobStatus(job()), { ok: true, status: 'IN_PROGRESS' });
});

// One rule picks the model, whatever key it is under and wherever that key stands.
for (const [name, other] of [['another format', 'm.obj'], ['a picture', 'view.png'], ['a file of unknown format', 'blob']]) {
  test(`the finished GLB is the model, not ${name} under a usual key`, async () => {
    const reply = { output_url: link(other), model_urls: { glb: link('m.glb') } };
    for (const data of [reply, Object.fromEntries(Object.entries(reply).reverse())]) {
      for (const only of [true, undefined]) {
        respond = () => json(data);
        const { output } = await falJobResult(job({ target: { type: '3d', dir, prefix: 'fal-3d', only } }));
        assert.equal(output.model_url, link('m.glb'), JSON.stringify(output));
        assert.match(output.filename, /\.glb$/);
        assert.equal(output.outputs?.length ?? 1, only ? 1 : 2, 'a 3D tool hands back one model');
        assert.deepEqual(output.model_urls, { glb: link('m.glb'), ...(other.endsWith('.obj') && { obj: link(other) }) });
      }
    }
  });
}

test('a model that is also listed as a low-poly copy is still the model, in either order', async () => {
  const reply = { low_poly: { model_glb: link('m.glb') }, model_urls: { '3mf': link('m.3mf'), glb: link('m.glb') } };
  for (const data of [reply, Object.fromEntries(Object.entries(reply).reverse())]) {
    respond = () => json(data);
    assert.equal((await falJobResult(job())).output.model_url, link('m.glb'));
  }
});

test('a lone file of unknown format under a usual key is still the model, and a lone picture is not', async () => {
  respond = () => json({ model_mesh: { url: link('blob') } });
  assert.match((await falJobResult(job())).output.filename, /\.glb$/);
  respond = () => json({ output_url: link('view.png') });
  const { output } = await falJobResult(job());
  assert.equal(output.success, false);
  assert.deepEqual(output.source_urls, [link('view.png')]);
});

// A dedicated tool promises its own kind as the output; what else fal made is kept beside it, as runFalModel keeps it.
for (const [type, reply, main, extra] of [
  ['video', { video: file('clip.mp4', 'video/mp4'), last_frame: file('last.png', 'image/png') }, 'video_url', 'last_frame'],
  ['image', { images: [file('a.png', 'image/png')], mask: file('mask.png', 'image/png') }, 'image_url', 'mask'],
]) {
  test(`a tool that promises ${type} also saves the ${extra}, or hands back its link`, async () => {
    const target = { type, dir, prefix: 'fal-x', only: true };
    respond = () => json(reply);
    const { output } = await falJobResult(job({ target }));
    assert.equal(output[main], output.outputs[0].url);
    assert.deepEqual(output.outputs.map((item) => item.key), [undefined, extra]);
    assert.ok(output.outputs.every((item) => item.file_path) && !output.files && !output.data);

    const answer = globalThis.fetch;
    globalThis.fetch = async (url, init) => (String(url) === reply[extra].url ? new Response('', { status: 503 }) : answer(url, init));
    const lost = (await falJobResult(job({ target }))).output;
    assert.equal(lost.success, true);
    assert.deepEqual([lost.outputs, lost.files], [undefined, [{ key: extra, url: reply[extra].url }]]);
  });
}

// One rule picks the model, whatever key it is under and wherever that key stands.
for (const [name, other] of [['another format', 'm.obj'], ['a picture', 'view.png'], ['a file of unknown format', 'blob']]) {
  test(`the finished GLB is the model, not ${name} under a usual key`, async () => {
    const reply = { output_url: link(other), model_urls: { glb: link('m.glb') } };
    for (const data of [reply, Object.fromEntries(Object.entries(reply).reverse())]) {
      for (const only of [true, undefined]) {
        respond = () => json(data);
        const { output } = await falJobResult(job({ target: { type: '3d', dir, prefix: 'fal-3d', only } }));
        assert.equal(output.model_url, link('m.glb'), JSON.stringify(output));
        assert.match(output.filename, /\.glb$/);
        assert.equal(output.outputs?.length ?? 1, only ? 1 : 2, 'a 3D tool hands back one model');
      }
    }
  });
}

test('a lone file of unknown format under a usual key is still the model, and a lone picture is not', async () => {
  respond = () => json({ model_mesh: { url: link('blob') } });
  assert.match((await falJobResult(job())).output.filename, /\.glb$/);
  respond = () => json({ output_url: link('view.png') });
  const { output } = await falJobResult(job());
  assert.equal(output.success, false);
  assert.deepEqual(output.source_urls, [link('view.png')]);
});

// A dedicated tool promises its own kind as the output; what else fal made is kept beside it, as runFalModel keeps it.
for (const [type, reply, main, extra] of [
  ['video', { video: file('clip.mp4', 'video/mp4'), last_frame: file('last.png', 'image/png') }, 'video_url', 'last_frame'],
  ['image', { images: [file('a.png', 'image/png')], mask: file('mask.png', 'image/png') }, 'image_url', 'mask'],
]) {
  test(`a tool that promises ${type} also saves the ${extra}, or hands back its link`, async () => {
    const target = { type, dir, prefix: 'fal-x', only: true };
    respond = () => json(reply);
    const { output } = await falJobResult(job({ target }));
    assert.equal(output[main], output.outputs[0].url);
    assert.deepEqual(output.outputs.map((item) => item.key), [undefined, extra]);
    assert.ok(output.outputs.every((item) => item.file_path) && !output.files && !output.data);

    const answer = globalThis.fetch;
    globalThis.fetch = async (url, init) => (String(url) === reply[extra].url ? new Response('', { status: 503 }) : answer(url, init));
    const lost = (await falJobResult(job({ target }))).output;
    assert.equal(lost.success, true);
    assert.deepEqual([lost.outputs, lost.files], [undefined, [{ key: extra, url: reply[extra].url }]]);
  });
}
