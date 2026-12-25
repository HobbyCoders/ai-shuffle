// The request each tool that works on a file sends to fal, pinned against
// tests/fixtures/generation-tool-requests.json. Python decides that request and
// is held to the same file (tests/core/test_generation_tool_requests.py), so
// the two cannot drift. No network: fal.subscribe and fetch are stubbed.
import { test, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fal } from '@fal-ai/client';
import { editImage } from '../dist/image-generation/editImage.js';
import { generateWithReference } from '../dist/image-generation/generateWithReference.js';
import { imageToVideo } from '../dist/video-generation/imageToVideo.js';
import { extendVideo } from '../dist/video-generation/extendVideo.js';
import { audioToAudio } from '../dist/audio-generation/audioToAudio.js';
import { imageTo3D } from '../dist/model3d-generation/imageTo3D.js';

const { cases } = JSON.parse(readFileSync(new URL('./fixtures/generation-tool-requests.json', import.meta.url), 'utf8'));

const dir = mkdtempSync(join(tmpdir(), 'tool-requests-test-'));
const bytes = { 'in.png': '89504e470d0a1a0a', 'two.png': '89504e470d0a1a0b', 'in.mp4': '000000186674797069736f6d', 'in.wav': '52494646' };
for (const [name, hex] of Object.entries(bytes)) writeFileSync(join(dir, name), Buffer.from(hex, 'hex'));
const uri = (name, mime) => `data:${mime};base64,${Buffer.from(bytes[name], 'hex').toString('base64')}`;
const PNG = [uri('in.png', 'image/png'), uri('two.png', 'image/png')];

const image = { image_path: join(dir, 'in.png') };
/** tool: how it is called with that request, and the files as fal must get them. */
const TOOLS = {
  editImage: [(request) => editImage({ ...image, ...request }), PNG],
  generateWithReference: [(request, count = 1) => generateWithReference({
    reference_images: [join(dir, 'in.png'), { path: join(dir, 'two.png'), label: 'hero' }].slice(0, count), ...request }), PNG],
  imageToVideo: [(request) => imageToVideo({ ...image, ...request }), PNG],
  extendVideo: [(request) => extendVideo({ video_path: join(dir, 'in.mp4'), ...request }), [uri('in.mp4', 'video/mp4')]],
  audioToAudio: [(request) => audioToAudio({ audio_path: join(dir, 'in.wav'), ...request }), [uri('in.wav', 'audio/wav')]],
  imageTo3D: [(request) => imageTo3D({ ...image, ...request }), PNG],
};
const SETTINGS = ['IMAGE_EDIT_MODEL', 'IMAGE_MODEL', 'I2V_MODEL', 'VIDEO_MODEL', 'AUDIO_TO_AUDIO_MODEL', 'IMAGE_TO_3D_MODEL', 'MODEL3D_MODEL'];

let calls;
const realFetch = globalThis.fetch;
const realSubscribe = fal.subscribe;
const env = { ...process.env };

beforeEach(() => {
  calls = [];
  Object.assign(process.env, { FAL_KEY: 'test-key', GENERATED_IMAGES_DIR: dir, GENERATED_VIDEOS_DIR: dir, GENERATED_AUDIO_DIR: dir, GENERATED_MODELS_DIR: dir });
  // The app decided already: neither the saved settings nor fal's catalog has a say here.
  for (const name of SETTINGS) process.env[name] = 'fal-ai/not-this-one';
  for (const name of ['IMAGE_EDIT', 'I2V', 'AUDIO_TO_AUDIO', 'IMAGE_TO_3D']) process.env[`${name}_MODEL_PARAMS`] = '{"seed":1,"num_images":4}';
  Object.assign(process.env, { VIDEO_DURATION: '10', VIDEO_ASPECT_RATIO: '1:1', VIDEO_RESOLUTION: '4k' });
  fal.subscribe = async (endpoint, options) => {
    calls.push({ endpoint, input: options.input });
    throw new Error('stubbed: nothing is submitted');
  };
  globalThis.fetch = async (url) => { throw new Error(`asked ${url}`); };
});

afterEach(() => {
  fal.subscribe = realSubscribe;
  globalThis.fetch = realFetch;
  process.env = { ...env };
});

for (const { rule, tool, request, sources } of cases.filter((c) => c.request)) {
  test(`${tool} sends the request as it was priced: ${rule}`, async () => {
    const [run, files] = TOOLS[tool];
    const result = await run(request, sources);
    assert.match(result.error, /stubbed/);
    assert.deepEqual(calls, [{
      endpoint: request.model,
      input: { ...request.input, [request.source_field]: request.source_list ? files.slice(0, sources ?? 1) : files[0] },
    }]);
  });
}

test('audio on the web or inline goes to the named input as it is', async () => {
  for (const audio_path of ['https://x.test/a.wav', 'data:audio/wav;base64,AAAA']) {
    await audioToAudio({ model: 'vendor/cover', source_field: 'song', input: {}, audio_path });
    assert.deepEqual(calls.pop(), { endpoint: 'vendor/cover', input: { song: audio_path } });
  }
});

test('a request without a model, an input for the file or the file itself sends nothing', async () => {
  const request = { model: 'x/y', source_field: 'image_url', input: {} };
  for (const [tool, [run]] of Object.entries(TOOLS)) {
    for (const broken of [{ ...request, model: undefined }, { ...request, source_field: undefined }]) {
      assert.match((await run(broken)).error, /Nothing was submitted/, tool);
    }
  }
  assert.match((await imageTo3D({ ...request, image_path: join(dir, 'gone.png') })).error, /not found/);
  assert.match((await generateWithReference({ ...request, reference_images: [] })).error, /source file is required/);
  assert.deepEqual(calls, []);
});

const REQUEST = {
  editImage: { model: 'fal-ai/flux-pro/kontext', source_field: 'image_url' }, generateWithReference: { model: 'fal-ai/flux-pro/kontext', source_field: 'image_url' },
  imageToVideo: { model: 'fal-ai/example/image-to-video', source_field: 'image_url' }, extendVideo: { model: 'fal-ai/example/extend', source_field: 'video_url' },
  audioToAudio: { model: 'fal-ai/demucs', source_field: 'audio_url' }, imageTo3D: { model: 'fal-ai/meshy/image-to-3d', source_field: 'image_url' },
};

test('a 3D result hands back the model it was paid for, whatever its format, and never mislabels one', async () => {
  const link = (name) => `https://fal.test/${name}`;
  const cases = [
    // The model comes from one key, the other formats from another.
    [{ model_glb: { url: link('m.glb') }, model_urls: { fbx: { url: link('m.fbx') }, obj: link('m.obj') }, thumbnail: { url: link('t.png') } },
      'm.glb', { glb: 'm.glb', fbx: 'm.fbx', obj: 'm.obj' }],
    [{ model_obj: { url: link('m.obj') } }, 'm.obj', { obj: 'm.obj' }],
    [{ model_mesh: { url: link('out'), file_name: 'white.obj', content_type: 'application/octet-stream' } }, 'out', { obj: 'out' }],
    [{ model_url: link('m.usdz') }, 'm.usdz', { usdz: 'm.usdz' }],
    [{ model_stl: { url: link('m.stl') }, rigged_character_glb: { url: link('r.glb') } }, 'm.stl',
      { stl: 'm.stl', rigged_character_glb: 'r.glb' }],
    // fal says nothing about the format: the link is still the result.
    [{ model_mesh: { url: link('blob') } }, 'blob', null],
  ];
  const schemaFetch = globalThis.fetch;
  for (const status of [500, 200]) {
    globalThis.fetch = async (url) => (String(url).startsWith('https://fal.test/') ? new Response('mesh bytes', { status }) : schemaFetch(url));
    for (const [data, primary, urls] of cases) {
      fal.subscribe = async () => ({ data });
      const result = await TOOLS.imageTo3D[0](REQUEST.imageTo3D);
      assert.equal(result.success, true, result.error);
      assert.equal(result.model_url, link(primary));
      if (urls) assert.deepEqual(result.model_urls, Object.fromEntries(Object.entries(urls).map(([format, name]) => [format, link(name)])));
      assert.equal(Boolean(result.file_path), status === 200);
    }
  }
});

test("a finished run whose file cannot be saved is a success with fal's link, for every handler", async () => {
  const link = 'https://fal.test/out';
  const replies = {
    editImage: ['image_url', { images: [{ url: link }] }], generateWithReference: ['image_url', { image: { url: link } }],
    imageToVideo: ['video_url', { video: { url: link } }], extendVideo: ['video_url', { video: { url: link } }],
    audioToAudio: ['audio_url', { audio: { url: link } }], imageTo3D: ['model_url', { model_glb: { url: link } }],
  };
  const schemaFetch = globalThis.fetch;
  globalThis.fetch = async (url) => (String(url) === link ? new Response('', { status: 500 }) : schemaFetch(url));
  for (const [tool, [field, data]] of Object.entries(replies)) {
    fal.subscribe = async () => ({ data });
    const result = await TOOLS[tool][0](REQUEST[tool]);
    assert.equal(result.success, true, `${tool}: ${result.error}`);
    assert.equal(result[field], link, tool);
    assert.match(result.note, /could not be saved here/, tool);
    assert.equal(result.file_path, undefined, tool);
  }
});
