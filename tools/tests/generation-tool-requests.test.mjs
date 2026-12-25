// The request each media tool really sends to fal for a picked endpoint,
// pinned against tests/fixtures/generation-tool-requests.json. The Python
// compatibility check (app/core/generation_operations.tool_request) is pinned
// to the same file, so the two cannot drift. No network: fal.subscribe and
// fetch are stubbed.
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

const { cases, arguments: used } = JSON.parse(readFileSync(new URL('./fixtures/generation-tool-requests.json', import.meta.url), 'utf8'));

const dir = mkdtempSync(join(tmpdir(), 'tool-requests-test-'));
const image = join(dir, 'in.png');
const video = join(dir, 'in.mp4');
const audio = join(dir, 'in.wav');
writeFileSync(image, Buffer.from('89504e470d0a1a0a', 'hex'));
writeFileSync(video, Buffer.from('000000186674797069736f6d', 'hex'));
writeFileSync(audio, Buffer.from('52494646', 'hex'));

const RUN = {
  editImage: (model) => editImage({ image_path: image, prompt: 'make it blue', model }),
  generateWithReference: (model, count = 1) => generateWithReference({ prompt: 'the same cat', reference_images: Array(count).fill(image), model }),
  imageToVideo: (model) => imageToVideo({ image_path: image, prompt: 'it moves', model }),
  extendVideo: (model) => extendVideo({ video_path: video, model }),
  audioToAudio: (model) => audioToAudio({ audio_path: audio, model }),
  imageTo3D: (model) => imageTo3D({ image_path: image, model }),
};

let calls;
let current;
const realFetch = globalThis.fetch;
const realSubscribe = fal.subscribe;
const env = { ...process.env };

beforeEach(() => {
  calls = [];
  process.env.FAL_KEY = 'test-key';
  process.env.GENERATED_IMAGES_DIR = dir;
  process.env.GENERATED_MODELS_DIR = dir;
  for (const name of ['IMAGE_EDIT_MODEL', 'IMAGE_MODEL', 'IMAGE_EDIT_MODEL_PARAMS', 'I2V_MODEL_PARAMS',
    'AUDIO_TO_AUDIO_MODEL_PARAMS', 'IMAGE_TO_3D_MODEL_PARAMS', 'VIDEO_ASPECT_RATIO', 'VIDEO_DURATION', 'VIDEO_RESOLUTION']) {
    delete process.env[name];
  }
  fal.subscribe = async (endpoint, options) => {
    calls.push({ endpoint, input: options.input });
    throw new Error('stubbed: nothing is submitted');
  };
  // The published schema of the endpoint under test, as catalogOpenapi reads it.
  globalThis.fetch = async (url) => {
    const model = new URL(String(url)).searchParams.get('endpoint_id');
    const props = Object.fromEntries(current.declared.map((name) => [name, {}]));
    const schemas = { TestInput: { properties: props, required: current.required } };
    return new Response(JSON.stringify({ models: [{ endpoint_id: model, openapi: { components: { schemas } } }] }), { status: 200 });
  };
});

afterEach(() => {
  fal.subscribe = realSubscribe;
  globalThis.fetch = realFetch;
  process.env = { ...env };
});

for (const c of cases) {
  test(`${c.tool} sends ${c.refused ? 'nothing' : c.sends.join(', ')} for ${c.model}`, async () => {
    current = c;
    await RUN[c.tool](c.model, c.references);
    if (c.refused) {
      assert.deepEqual(calls, []);
      return;
    }
    // The worker passes the endpoint it priced: naming it must run the same one.
    if (c.references) await RUN[c.tool](c.endpoint, c.references);
    assert.equal(calls.length, c.references ? 2 : 1);
    for (const { endpoint, input } of calls) {
      assert.equal(endpoint, c.endpoint);
      assert.deepEqual(Object.keys(input).sort(), [...c.sends].sort());
      if (c.references) assert.equal(input.image_urls.length, c.references);
    }
  });
}

test('the options the caller priced replace the saved ones', async () => {
  current = { declared: ['prompt', 'image_url'], required: ['image_url'] };
  const saved = JSON.stringify({ seed: 1, num_images: 4 });
  for (const name of ['IMAGE_EDIT_MODEL_PARAMS', 'I2V_MODEL_PARAMS', 'AUDIO_TO_AUDIO_MODEL_PARAMS', 'IMAGE_TO_3D_MODEL_PARAMS']) {
    process.env[name] = saved;
  }
  for (const extra_params of [{ seed: 2 }, {}]) {
    calls = [];
    await editImage({ image_path: image, prompt: 'x', model: 'fal-ai/flux-pro/kontext', extra_params });
    await generateWithReference({ reference_images: [image], prompt: 'x', model: 'fal-ai/flux-pro/kontext', extra_params });
    await imageToVideo({ image_path: image, prompt: 'x', model: 'fal-ai/example/image-to-video', extra_params });
    await audioToAudio({ audio_path: audio, model: 'fal-ai/demucs', extra_params });
    await imageTo3D({ image_path: image, model: 'fal-ai/trellis', extra_params });
    assert.deepEqual(calls.map(({ input }) => [input.seed, input.num_images]), Array(5).fill([extra_params.seed, undefined]));
  }
});

// Every argument a handler or provider type has ever named, tried one at a time.
const LEGACY = {
  aspect_ratio: '9:16', duration: 10, negative_prompt: 'blurry', resolution: '1080p', seed: 7, person_generation: 'allow_all',
  image_size: '4K', number_of_images: 4, mask_path: image, topology: 'quad', target_polycount: 5000, enable_pbr: true,
  art_style: 'realistic', wait_for_completion: true, generate_audio: true, output_format: 'png', provider: 'fal-ai',
};
const FULL = {
  editImage: (more) => editImage({ image_path: image, prompt: 'x', model: 'fal-ai/flux-pro/kontext', ...more }),
  generateWithReference: (more) => generateWithReference({ reference_images: [image], prompt: 'x', model: 'fal-ai/flux-pro/kontext', ...more }),
  imageToVideo: (more) => imageToVideo({ image_path: image, prompt: 'x', model: 'fal-ai/example/image-to-video', ...more }),
  extendVideo: (more) => extendVideo({ video_path: video, prompt: 'x', model: 'fal-ai/example/extend', ...more }),
  audioToAudio: (more) => audioToAudio({ audio_path: audio, prompt: 'x', model: 'fal-ai/demucs', ...more }),
  imageTo3D: (more) => imageTo3D({ image_path: image, prompt: 'x', model: 'fal-ai/meshy/image-to-3d', ...more }),
};
for (const [tool, run] of Object.entries(FULL)) {
  test(`${tool} passes on ${used[tool].join(', ') || 'no further argument'}`, async () => {
    current = { declared: ['prompt', 'image_url'], required: ['image_url'] };
    await run({});
    const found = [];
    for (const [name, value] of Object.entries(LEGACY)) {
      await run({ [name]: value });
      const [plain, changed] = [calls[0], calls.at(-1)];
      if (JSON.stringify(plain) !== JSON.stringify(changed)) found.push(name);
    }
    assert.equal(calls.length, Object.keys(LEGACY).length + 1);
    assert.deepEqual(found.sort(), used[tool]);
  });
}

test('a negative prompt in the call reaches fal over the saved one', async () => {
  current = { declared: ['prompt', 'image_url'], required: ['image_url'] };
  await FULL.imageToVideo({ negative_prompt: 'blurry', extra_params: { negative_prompt: 'saved' } });
  await FULL.extendVideo({ negative_prompt: 'blurry' });
  assert.deepEqual(calls.map(({ input }) => input.negative_prompt), ['blurry', 'blurry']);
});

test('imageToVideo sends Kling the length that was priced', async () => {
  current = { declared: ['prompt', 'image_url', 'duration'], required: ['image_url'] };
  for (const duration of [5, 10]) {
    await imageToVideo({ image_path: image, prompt: 'x', model: 'fal-ai/kling-video/v3/image-to-video', duration });
  }
  assert.deepEqual(calls.map(({ input }) => input.duration), ['5', '10']);
});

test('a 3D result hands back the model it was paid for, whatever its format, and never mislabels one', async () => {
  current = { declared: ['prompt', 'image_url'], required: ['image_url'] };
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
      const result = await FULL.imageTo3D({});
      assert.equal(result.success, true, result.error);
      assert.equal(result.model_url, link(primary));
      if (urls) assert.deepEqual(result.model_urls, Object.fromEntries(Object.entries(urls).map(([format, name]) => [format, link(name)])));
      assert.equal(Boolean(result.file_path), status === 200);
    }
  }
});

test("a finished run whose file cannot be saved is a success with fal's link, for every handler", async () => {
  current = { declared: ['prompt', 'image_url'], required: ['image_url'] };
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
    const result = await FULL[tool]({});
    assert.equal(result.success, true, `${tool}: ${result.error}`);
    assert.equal(result[field], link, tool);
    assert.match(result.note, /could not be saved here/, tool);
    assert.equal(result.file_path, undefined, tool);
  }
});
