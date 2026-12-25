// runFalModel output typing (#2111). No network: fal.subscribe and fetch are stubbed.
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { fal } from '@fal-ai/client';
import { executeFalModel, extractOutputs, namesLocalFile, sniffMediaType, declaredMediaType } from '../dist/providers/fal-generic.js';

const MP3 = Buffer.concat([Buffer.from('ID3'), Buffer.from([4, 0, 0, 0, 0, 0, 0]), Buffer.alloc(32)]);
const MP3_FRAME = Buffer.concat([Buffer.from([0xff, 0xfb, 0x90, 0x64]), Buffer.alloc(32)]);
const WAV = Buffer.concat([Buffer.from('RIFF'), Buffer.from([36, 0, 0, 0]), Buffer.from('WAVEfmt '), Buffer.alloc(24)]);
const UNKNOWN = Buffer.alloc(32, 7);

let dir;
let response;
let body;
let submitted;
const realFetch = globalThis.fetch;
const realSubscribe = fal.subscribe;
const realConfig = fal.config;
const env = { ...process.env };

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), 'run-fal-model-test-'));
  process.env.FAL_KEY = 'test-key';
  for (const kind of ['AUDIO', 'IMAGES', 'VIDEOS', 'MODELS']) process.env[`GENERATED_${kind}_DIR`] = dir;
  submitted = [];
  body = UNKNOWN;
  fal.subscribe = async (_endpoint, options) => { submitted.push(options.input); return response; };
  globalThis.fetch = async () => new Response(body);
});

afterEach(() => {
  fal.subscribe = realSubscribe;
  fal.config = realConfig;
  globalThis.fetch = realFetch;
  process.env = { ...env };
});

test('an MP3 from a music model is saved as .mp3 with audio/mpeg (Lyria repro)', async () => {
  response = { data: { audio: { url: 'https://fal.test/files/output.wav' } } };
  body = MP3;
  const result = await executeFalModel({ endpoint_id: 'google/lyria-3.5', input: { prompt: 'x' } });
  assert.equal(result.success, true, result.error);
  assert.equal(result.mime_type, 'audio/mpeg');
  assert.match(result.filename, /\.mp3$/);
  assert.match(result.file_path, /\.mp3$/);
  assert.match(result.audio_url, /\.mp3$/);
  assert.deepEqual(readdirSync(dir), [result.filename], 'the .wav name is not left behind');
});

test('fal content_type decides when the bytes are not recognised', async () => {
  response = { data: { audio: { url: 'https://fal.test/files/out', content_type: 'audio/ogg; codecs=opus' } } };
  body = UNKNOWN;
  const result = await executeFalModel({ endpoint_id: 'fal-ai/some-tts', input: {} });
  assert.equal(result.mime_type, 'audio/ogg');
  assert.match(result.filename, /\.ogg$/);
});

test('the old wav fallback applies only when nothing else is known', async () => {
  response = { data: { audio_url: 'https://fal.test/files/out' } };
  body = UNKNOWN;
  const result = await executeFalModel({ endpoint_id: 'fal-ai/some-tts', input: {} });
  assert.equal(result.mime_type, 'audio/wav');
  assert.match(result.filename, /\.wav$/);
});

test('sniffMediaType recognises common audio, video and image signatures', () => {
  assert.equal(sniffMediaType(MP3)?.extension, 'mp3');
  assert.equal(sniffMediaType(MP3_FRAME)?.extension, 'mp3');
  assert.equal(sniffMediaType(Buffer.from([0xff, 0xf1, 0x50, 0x80]))?.extension, 'aac');
  assert.equal(sniffMediaType(WAV)?.extension, 'wav');
  assert.equal(sniffMediaType(Buffer.from('OggS\0\0\0\0'))?.extension, 'ogg');
  assert.equal(sniffMediaType(Buffer.from('fLaC\0\0\0\0'))?.extension, 'flac');
  assert.equal(sniffMediaType(Buffer.from('\0\0\0\x20ftypM4A \0\0'))?.mimeType, 'audio/mp4');
  assert.equal(sniffMediaType(Buffer.from('\0\0\0\x20ftypisom\0\0'))?.mimeType, 'video/mp4');
  assert.equal(sniffMediaType(Buffer.from('89504e470d0a1a0a', 'hex'))?.extension, 'png');
  assert.equal(sniffMediaType(Buffer.from([0xff, 0xd8, 0xff, 0xe0]))?.extension, 'jpg');
  assert.equal(sniffMediaType(Buffer.from('RIFF\0\0\0\0WEBPVP8 '))?.extension, 'webp');
  assert.equal(sniffMediaType(Buffer.from('glTF\x02\0\0\0'))?.extension, 'glb');
  assert.equal(sniffMediaType(UNKNOWN), null);
  assert.equal(sniffMediaType(Buffer.from('ab')), null);
});

test('declaredMediaType reads content_type, then file_name, then the URL', () => {
  assert.deepEqual(declaredMediaType({ url: 'https://x/a', content_type: 'audio/mpeg' }), { mimeType: 'audio/mpeg', extension: 'mp3' });
  assert.deepEqual(declaredMediaType({ url: 'https://x/a', file_name: 'song.flac' }), { mimeType: 'audio/flac', extension: 'flac' });
  assert.deepEqual(declaredMediaType({ url: 'https://x/a.jpeg?sig=1' }), { mimeType: 'image/jpeg', extension: 'jpg' });
  assert.equal(declaredMediaType({ url: 'https://x/a' }), null);
});

// ---- Outputs: trimmed shapes real fal models declare ----

const file = (name, content_type) => ({ url: `https://fal.test/${name}`, content_type, file_name: null });
const names = (data, kind) => extractOutputs({ data }, kind).files.map((found) => found.url.replace('https://fal.test/', ''));

test('a 3D run returns the glb first, other formats next and pictures last', () => {
  const meshy = {
    animation_glb: file('walk.glb'), thumbnail: file('thumb.png'), rigged_character_glb: file('rigged.glb'),
    texture_urls: [{ base_color: file('color.png') }],
    model_urls: { fbx: file('m.fbx'), obj: file('m.obj'), glb: file('m.glb') }, model_glb: file('m.glb'),
  };
  assert.deepEqual(names(meshy, '3d'), ['m.glb', 'm.obj', 'm.fbx', 'rigged.glb', 'walk.glb', 'color.png', 'thumb.png']);
  assert.deepEqual(names({ thumbnail: file('t.png'), model_obj: file('o.obj'), model_urls: { glb: null } }, '3d'), ['o.obj', 't.png']);
  assert.deepEqual(names({ motion_json: file('m.json'), fbx_file: file('m.fbx') }, '3d')[0], 'm.fbx');
  // The key alone decides when fal's link says nothing.
  assert.deepEqual(names({ thumbnail: file('1'), model_glb: file('2') }, '3d'), ['2', '1']);
});

test('lists and nested files are all outputs', () => {
  assert.deepEqual(names({ speech: { audio: file('s.wav') }, audio: [file('a.wav'), file('b.wav')], model: 'x' }, 'audio'), ['a.wav', 'b.wav', 's.wav']);
  assert.deepEqual(names({ stems: [{ audio: file('1'), type: 'vocals' }, { audio: file('2') }] }, 'audio'), ['1', '2']);
  assert.deepEqual(names({ video: [file('a.mp4')] }, 'video'), ['a.mp4']);
  assert.deepEqual(names({ layers: [file('a'), file('b')], description: 'x' }, 'image'), ['a', 'b']);
  assert.equal(names({ drums: file('1'), bass: file('2'), vocals: file('3') }, 'audio').length, 3);
});

test('masks and previews come after the product, and stand alone when they are the product', () => {
  assert.deepEqual(names({ matte_video: file('m.mp4'), cutout_video: file('c.mp4') }, 'video'), ['c.mp4', 'm.mp4']);
  assert.deepEqual(names({ preview_video: file('p.mp4'), exr_frames_url: file('frames') }, 'video'), ['frames', 'p.mp4']);
  assert.deepEqual(names({ thumbnail: file('t.png'), depth_map: file('d.png') }, 'image'), ['d.png', 't.png']);
  assert.deepEqual(names({ speaker_embedding: file('e.safetensors') }, 'audio'), ['e.safetensors']);
});

test('a usual output key keeps its result; other files are listed by link', async () => {
  response = { data: { video: file('v.mp4'), last_frame: file('l.png'), prompt: 'https://fal.test/echo',
    grounding_metadata: [{ url: 'https://cited.test/page' }] } };
  const result = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'video' });
  assert.equal(readdirSync(dir).length, 1);
  assert.equal(result.outputs, undefined);
  assert.equal(result.data, undefined);
  assert.match(result.video_url, /^\/api\/generated-videos\/by-path\?path=.*\.mp4$/);
  assert.deepEqual(result.files, [{ key: 'last_frame', url: 'https://fal.test/l.png' }]);
});

test('a reply without files is the result, unless the media itself is missing', async () => {
  response = { data: { voice_id: 'v-1' } };
  assert.deepEqual(await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'audio' }),
    { success: true, data: { voice_id: 'v-1' }, model_used: 'x' });
  response = { data: { images: [], description: 'refused', trace: 'y'.repeat(9000) } };
  const failed = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'image' });
  assert.equal(failed.success, false);
  assert.match(failed.error, /"description":"refused"/);
  assert.ok(failed.error.length < 2500);
  const link = `https://fal.test/${'s'.repeat(900)}`;
  response = { data: { images: [], text: Array(9).fill('t'.repeat(400)), source: link } };
  assert.ok((await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'image' })).error.endsWith(link));
  response = { data: {} };
  assert.equal((await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'image' })).success, false);
});

test("output_type 'text' returns the reply and links, and downloads nothing", async () => {
  response = { data: { output: 'two cats', masks: [file('m.png')] } };
  assert.deepEqual(await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'text' }), {
    success: true, data: response.data, model_used: 'x', files: [{ key: 'masks.0', url: 'https://fal.test/m.png' }],
  });
  assert.deepEqual(readdirSync(dir), []);
});

test('a failed download never loses the product or fal\'s link', async () => {
  const failing = (name) => { globalThis.fetch = async (url) => new Response(body, { status: String(url).endsWith(name) ? 500 : 200 }); };
  response = { data: { thumbnail: file('t.png'), model_glb: file('m.glb') } };
  failing('t.png');
  const kept = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: '3d' });
  assert.equal(kept.success, true);
  assert.match(kept.filename, /\.glb$/);
  assert.deepEqual(kept.files, [{ key: 'thumbnail', url: 'https://fal.test/t.png' }]);
  failing('m.glb');
  const linked = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: '3d' });
  assert.equal(linked.success, true, 'the run is paid for and its model is at fal');
  assert.equal(linked.output_url, 'https://fal.test/m.glb', 'a thumbnail is not the model');
  assert.equal(linked.file_path, undefined);
  assert.match(linked.note, /could not be saved here/);
  response = { data: { images: [file('1.png'), file('2.png')] } };
  failing('1.png');
  const second = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'image' });
  assert.equal(second.success, true);
  assert.equal(second.provider_url, 'https://fal.test/2.png');
  assert.deepEqual(second.outputs.map((output) => [output.provider_url, Boolean(output.file_path)]),
    [['https://fal.test/2.png', true], ['https://fal.test/1.png', false]]);
});

test('results have the shape Sources._artifact_result is tested with', async () => {
  const cases = JSON.parse(readFileSync(new URL('./fixtures/run-fal-model-results.json', import.meta.url), 'utf8'));
  for (const [name, { output_type, reply, failing, result }] of Object.entries(cases)) {
    response = { data: reply };
    globalThis.fetch = async (url) => new Response(body, { status: failing.some((file) => String(url).endsWith(file)) ? 500 : 200 });
    let text = JSON.stringify(await executeFalModel({ endpoint_id: 'm', input: {}, output_type }));
    for (const [index, { file_path }] of [JSON.parse(text)].entries()) {
      if (!file_path) continue;
      const made = `/made/${index}.${file_path.split('.').pop()}`;
      const inJson = (value) => JSON.stringify(value).slice(1, -1);
      text = text.replaceAll(inJson(file_path), made).replaceAll(encodeURIComponent(file_path), encodeURIComponent(made))
        .replaceAll(file_path.split(/[/\\]/).pop(), made.split('/').pop());
    }
    assert.deepEqual(JSON.parse(text), result, name);
  }
});

test('a disk error does not name the local path', async () => {
  response = { data: { image: { url: `data:image/png;base64,${UNKNOWN.toString('base64')}` } } };
  globalThis.fetch = realFetch;
  process.env.GENERATED_IMAGES_DIR = join(dir, 'a-file');
  writeFileSync(join(dir, 'a-file'), 'x');
  const result = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'image' });
  assert.equal(result.success, false, 'inline data has no link to fall back on');
  assert.match(result.error, /could not be written to disk/);
  assert.doesNotMatch(result.error, /a-file/);
});

test('a run fal took has an unknown outcome when the answer is lost, and no error invites another', async () => {
  const run = async (error, enqueued) => {
    fal.subscribe = async (_endpoint, options) => {
      if (enqueued) options.onEnqueue('req-1');
      throw Object.assign(new Error(error.message), error);
    };
    return (await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'image' })).error;
  };
  const retry = { detail: 'Too many requests. Please try again in 60 seconds.' };
  for (const [error, enqueued] of [[{ status: 429, message: 'Retry in a minute', body: retry }, true], [{ status: 504, message: 'Gateway timeout' }, true],
    [{ message: 'fetch failed: timeout' }, true], [{ message: 'fetch failed: timeout' }, false], [{ status: 504, message: 'Gateway timeout' }, false]]) {
    const text = await run(error, enqueued);
    assert.match(text, /outcome of this run is unknown.*may still finish and be billed/);
    // Our own words, the status and the request ID; nothing fal or the network said.
    assert.equal(text, `The outcome of this run is unknown: fal.ai did not confirm it${error.status ? ` (HTTP ${error.status})` : ''}. `
      + `It may still finish and be billed; its result is then in the request history at fal.ai${enqueued ? ' (request req-1)' : ''}.`);
    assert.equal(text.includes('req-1'), enqueued);
  }
  assert.match(await run({ status: 429, message: 'Too many requests' }, false), /nothing was run.*asked again in a moment/);
  assert.match(await run({ status: 422, message: 'Unprocessable', body: { detail: 'bad size' } }, true), /rejected the input.*bad size/);
});

test('files found by search carry their key and the reply; odd formats use the files route', async () => {
  response = { data: { stems: [{ audio: file('1.mp3'), type: 'vocals' }], zip_url: 'https://fal.test/all.zip' } };
  const result = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: 'audio' });
  assert.deepEqual(result.outputs.map((output) => output.key), ['stems.0.audio', 'zip_url']);
  assert.match(result.audio_url, /^\/api\/generated-audio\/by-path/);
  assert.match(result.outputs[1].url, /^\/api\/files\/by-path.*\.zip$/);
  assert.equal(result.data, response.data);
});

test('a run saves a bounded number of companions and links the rest', async () => {
  response = { data: { model_glb: file('m.glb'), textures: Array.from({ length: 20 }, (_, i) => file(`${i}.png`)) } };
  const result = await executeFalModel({ endpoint_id: 'x', input: {}, output_type: '3d' });
  assert.equal(result.outputs.length, 13);
  assert.equal(result.outputs[0].key, 'model_glb');
  assert.equal(result.files.length, 8);
});

// ---- Inputs ----

/** fal.config() makes a new storage client, so it is held still too. */
function stubUpload(upload) {
  fal.config = () => {};
  fal.storage.upload = upload;
}

test('the local file rule matches the one chat calls are held to', () => {
  const cases = JSON.parse(readFileSync(new URL('./fixtures/local-file-rule.json', import.meta.url), 'utf8'));
  for (const [key, value, local] of cases) assert.equal(namesLocalFile(key, value), local, `${key}: ${value}`);
});

test('local files are sent as data URIs at any depth, and ordinary text is left alone', async () => {
  response = { data: { voice_id: 'x' } };
  const write = (name) => { const path = join(dir, name); writeFileSync(path, 'abc'); return path; };
  const uri = (type) => `data:${type};base64,YWJj`;
  const png = write('a b.png');
  const input = {
    prompt: png, image_size: 'square', image_urls: [png, 'https://x.test/a.png'],
    elements: [{ frontal_image_url: pathToFileURL(png).href, voice_id: png }],
    mask_url: write('m.avif'), mesh_url: write('m.glb'), audio_url: write('s.m4a'), video_urls: [write('v.mov')],
    loras: [{ path: 'owner/repo', scale: 1 }, { path: write('w.safetensors') }], image: '/9j/'.repeat(100), end_image_url: null,
  };
  const before = structuredClone(input);
  await executeFalModel({ endpoint_id: 'x', input });
  assert.deepEqual(input, before, "the caller's input is not changed");
  assert.deepEqual(submitted, [{
    ...input, image_urls: [uri('image/png'), 'https://x.test/a.png'],
    elements: [{ frontal_image_url: uri('image/png'), voice_id: png }],
    mask_url: uri('image/avif'), mesh_url: uri('model/gltf-binary'), audio_url: uri('audio/mp4'), video_urls: [uri('video/quicktime')],
    loras: [{ path: 'owner/repo', scale: 1 }, { path: uri('application/octet-stream') }],
  }]);
});

test('a missing local file is refused before anything is uploaded or submitted', async () => {
  stubUpload(async () => assert.fail('uploaded'));
  const big = join(dir, 'big.mp4');
  writeFileSync(big, Buffer.alloc(11 * 1024 * 1024));
  for (const extra of [{ reference: [{ image_urls: [join(dir, 'gone.png')] }] }, { mask_url: dir }, { path: './gone.safetensors' }]) {
    const result = await executeFalModel({ endpoint_id: 'x', input: { video_url: big, ...extra } });
    assert.equal(result.success, false);
    assert.match(result.error, /Local file not found.*Nothing was submitted/);
  }
  assert.deepEqual(submitted, []);
});

test('a large local file is uploaded to fal', async () => {
  const uploads = [];
  stubUpload(async (blob) => { uploads.push([blob.name, blob.type, blob.size]); return 'https://fal.test/up'; });
  response = { data: { voice_id: 'x' } };
  const big = join(dir, 'big.mp4');
  writeFileSync(big, Buffer.alloc(11 * 1024 * 1024));
  await executeFalModel({ endpoint_id: 'x', input: { video_urls: [big, big] } });
  assert.deepEqual(uploads, [['big.mp4', 'video/mp4', 11 * 1024 * 1024]]);
  assert.deepEqual(submitted, [{ video_urls: ['https://fal.test/up', 'https://fal.test/up'] }]);
  stubUpload(async () => { throw new Error('offline'); });
  const failed = await executeFalModel({ endpoint_id: 'x', input: { video_url: big } });
  assert.match(failed.error, /offline.*Nothing was submitted/);
  assert.equal(submitted.length, 1);
});
