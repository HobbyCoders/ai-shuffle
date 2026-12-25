/**
 * Generic fal.ai Model Executor
 *
 * Executes ANY fal.ai model by endpoint_id, without requiring
 * a hardcoded provider implementation. Runs it with runFal(), which
 * works with any endpoint in their catalog.
 *
 * Models return data in different shapes, so the output files are found at
 * any depth of the reply and ranked for the expected output type (image,
 * video, 3d, audio). A paid reply is never dropped: what is not saved comes
 * back as data or as fal's own URLs.
 */

import { createFalClient, fal } from '@fal-ai/client';
import { File } from 'buffer';
import { readFileSync, statSync, openSync, readSync, closeSync, renameSync } from 'fs';
import { basename, dirname, join } from 'path';
import { fileURLToPath } from 'url';
import { falKey, jobResult, jobStatus, readFailure, runFal, submitTimeLeft, type FalJobRef, type FalOutputType, type FalTarget } from './shared/fal-queue.js';
import {
  downloadToFile,
  type DownloadOptions,
  handleFalError,
  getGeneratedImagesDir,
  getGeneratedVideosDir,
  getGeneratedModelsDir,
} from './shared/fal-helpers.js';

// ============================================================================
// Types
// ============================================================================

export interface RunFalModelInput {
  /** fal.ai endpoint ID (e.g., "fal-ai/imagen4/preview") */
  endpoint_id: string;
  /** Input parameters for the model */
  input: Record<string, any>;
  /** The model's inputs that take a file; without it their names tell. */
  file_inputs?: string[];
  /** Expected output type for proper file handling; 'text' returns the reply without downloading */
  output_type?: FalOutputType;
}

export interface GenericResult {
  success: boolean;
  /** Primary output URL (for display in chat) */
  output_url?: string;
  /** Local file path where output was saved */
  file_path?: string;
  /** Filename of the saved output */
  filename?: string;
  /** MIME type of the output */
  mime_type?: string;
  /** fal's own URL of the primary output */
  provider_url?: string;
  /** Why the primary output is at fal's URL and not saved here */
  note?: string;
  /** Multiple outputs (for image models that generate multiple) */
  outputs?: SavedOutput[];
  /** The model's reply, when it is the result itself (text, a voice ID, ...) or says what the files are */
  data?: unknown;
  /** Files of the reply that were not saved here, at fal's own URLs */
  files?: Array<{ key: string; url: string }>;
  /** A reply without the output that was asked for: its fields, and the reply itself, shortened */
  raw_keys?: string[];
  reply?: string;
  /** 3D: fal's own links, always plain strings (they expire; the saved file does not) */
  model_url?: string;
  model_urls?: Record<string, string>;
  thumbnail_url?: string;
  /**
   * Some of the files could not be saved here yet, and collecting the job again
   * tries that again. What stands is a whole result, with fal's own links in
   * their place, for when that never works; `source_urls` are those links.
   */
  download_failed?: boolean;
  /** fal's links to the files themselves */
  source_urls?: string[];
  /** Error message if failed */
  error?: string;
  /** Model that was used */
  model_used?: string;
}

// ============================================================================
// Helpers
// ============================================================================

export function getAudioDir(): string {
  return process.env.GENERATED_AUDIO_DIR || `${process.cwd()}/generated-audio`;
}

/**
 * Auto-detect output type from the endpoint ID if not specified.
 */
function inferOutputType(endpointId: string): 'image' | 'video' | '3d' | 'audio' {
  const id = endpointId.toLowerCase();

  if (id.includes('video') || id.includes('wan') || id.includes('kling')
      || id.includes('veo') || id.includes('sora') || id.includes('lipsync')
      || id.includes('animate') || id.includes('seedance')) {
    return 'video';
  }
  if (id.includes('3d') || id.includes('mesh') || id.includes('hunyuan-3d')) {
    return '3d';
  }
  if (id.includes('speech') || id.includes('tts') || id.includes('audio')
      || id.includes('whisper') || id.includes('kokoro') || id.includes('chatterbox')
      || id.includes('lyria') || id.includes('music') || id.includes('song')
      || id.includes('ace-step') || id.includes('diffrhythm') || id.includes('stable-audio')
      || id.includes('cassetteai') || id.includes('mmaudio') || id.includes('elevenlabs')
      || id.includes('minimax-music') || id.includes('sound')) {
    return 'audio';
  }
  return 'image';
}

// ============================================================================
// Media type detection (#2111)
// ============================================================================

/**
 * An output of a finished run. `url` is this worker's own route to the saved
 * file; when it could not be saved, fal's link, with a `note` and no path.
 */
export interface SavedOutput {
  url: string;
  mime_type: string;
  file_path?: string;
  filename?: string;
  /** Where fal itself serves the file (absent for inline data). */
  provider_url?: string;
  note?: string;
  /** Where the file was in the reply ("stems.0.audio"), when the model has no usual output key */
  key?: string;
}

/** A file fal returned: its URL plus any type hints fal sent with it. */
export interface FalOutputFile {
  url: string;
  content_type?: string;
  file_name?: string;
}

export interface MediaType {
  mimeType: string;
  extension: string;
}

const MIME_EXTENSIONS: Record<string, string> = {
  'audio/mpeg': 'mp3', 'audio/mp3': 'mp3', 'audio/wav': 'wav', 'audio/x-wav': 'wav',
  'audio/wave': 'wav', 'audio/vnd.wave': 'wav', 'audio/ogg': 'ogg', 'audio/opus': 'ogg',
  'audio/flac': 'flac', 'audio/x-flac': 'flac', 'audio/mp4': 'm4a', 'audio/x-m4a': 'm4a',
  'audio/aac': 'aac', 'audio/webm': 'webm', 'video/mp4': 'mp4', 'video/webm': 'webm',
  'video/quicktime': 'mov', 'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp',
  'image/gif': 'gif', 'image/avif': 'avif', 'image/svg+xml': 'svg', 'model/gltf-binary': 'glb',
  'model/gltf+json': 'gltf', 'model/obj': 'obj', 'model/stl': 'stl', 'model/vnd.usdz+zip': 'usdz',
  'application/zip': 'zip', 'application/json': 'json', 'application/pdf': 'pdf',
};

const EXTENSION_MIMES: Record<string, string> = {
  mp3: 'audio/mpeg', wav: 'audio/wav', ogg: 'audio/ogg', oga: 'audio/ogg', opus: 'audio/ogg',
  flac: 'audio/flac', m4a: 'audio/mp4', aac: 'audio/aac', aiff: 'audio/aiff', mid: 'audio/midi',
  mp4: 'video/mp4', m4v: 'video/mp4', webm: 'video/webm', mov: 'video/quicktime',
  mkv: 'video/x-matroska', avi: 'video/x-msvideo',
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif',
  avif: 'image/avif', heic: 'image/heic', bmp: 'image/bmp', tif: 'image/tiff', tiff: 'image/tiff',
  svg: 'image/svg+xml', exr: 'image/x-exr',
  glb: 'model/gltf-binary', gltf: 'model/gltf+json', obj: 'model/obj', stl: 'model/stl',
  usdz: 'model/vnd.usdz+zip', '3mf': 'model/3mf', mtl: 'model/mtl', fbx: 'application/octet-stream',
  ply: 'application/octet-stream', blend: 'application/octet-stream', splat: 'application/octet-stream',
  spz: 'application/octet-stream', safetensors: 'application/octet-stream',
  zip: 'application/zip', json: 'application/json', pdf: 'application/pdf', txt: 'text/plain',
  srt: 'application/x-subrip', vtt: 'text/vtt',
};

/** Mesh formats, the most widely viewable first. */
const MESH_FORMATS = ['glb', 'gltf', 'obj', 'fbx', 'usdz', 'stl', 'ply', '3mf', 'blend', 'splat', 'spz'];

/** The media type a file's leading bytes prove, or null when none is recognised. */
export function sniffMediaType(bytes: Uint8Array): MediaType | null {
  const ascii = (from: number, to: number) => String.fromCharCode(...bytes.subarray(from, to));
  if (bytes.length < 4) return null;
  if (ascii(0, 4) === 'RIFF' && bytes.length >= 12) {
    if (ascii(8, 12) === 'WAVE') return { mimeType: 'audio/wav', extension: 'wav' };
    if (ascii(8, 12) === 'WEBP') return { mimeType: 'image/webp', extension: 'webp' };
  }
  if (ascii(0, 3) === 'ID3') return { mimeType: 'audio/mpeg', extension: 'mp3' };
  if (ascii(0, 4) === 'OggS') return { mimeType: 'audio/ogg', extension: 'ogg' };
  if (ascii(0, 4) === 'fLaC') return { mimeType: 'audio/flac', extension: 'flac' };
  if (ascii(0, 4) === 'glTF') return { mimeType: 'model/gltf-binary', extension: 'glb' };
  if (ascii(0, 4) === 'GIF8') return { mimeType: 'image/gif', extension: 'gif' };
  if (bytes[0] === 0x89 && ascii(1, 4) === 'PNG') return { mimeType: 'image/png', extension: 'png' };
  if (bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return { mimeType: 'image/jpeg', extension: 'jpg' };
  if (bytes[0] === 0x1a && bytes[1] === 0x45 && bytes[2] === 0xdf && bytes[3] === 0xa3) {
    return { mimeType: 'video/webm', extension: 'webm' };
  }
  if (bytes.length >= 12 && ascii(4, 8) === 'ftyp') {
    const brand = ascii(8, 12);
    if (brand.startsWith('M4A') || brand.startsWith('M4B')) return { mimeType: 'audio/mp4', extension: 'm4a' };
    if (brand === 'avif' || brand === 'avis') return { mimeType: 'image/avif', extension: 'avif' };
    if (brand === 'qt  ') return { mimeType: 'video/quicktime', extension: 'mov' };
    return { mimeType: 'video/mp4', extension: 'mp4' };
  }
  // MPEG audio frame sync: 11 set bits. Layer bits 00 are AAC (ADTS), not MP3.
  if (bytes[0] === 0xff && (bytes[1] & 0xe0) === 0xe0) {
    if ((bytes[1] & 0x06) === 0) return { mimeType: 'audio/aac', extension: 'aac' };
    return { mimeType: 'audio/mpeg', extension: 'mp3' };
  }
  return null;
}

/** The type fal declared for a file: its content_type, then its file name or URL extension. */
export function declaredMediaType(file: FalOutputFile): MediaType | null {
  const mime = file.content_type?.split(';')[0].trim().toLowerCase();
  if (mime && MIME_EXTENSIONS[mime]) return { mimeType: mime, extension: MIME_EXTENSIONS[mime] };
  for (const name of [file.file_name, file.url]) {
    if (!name) continue;
    let path = name;
    try { path = new URL(name).pathname; } catch { /* a bare file name */ }
    const ext = path.toLowerCase().match(/\.([a-z0-9]+)$/)?.[1];
    if (ext && EXTENSION_MIMES[ext]) {
      return { mimeType: EXTENSION_MIMES[ext], extension: ext === 'jpeg' ? 'jpg' : ext };
    }
  }
  return null;
}

type OutputKind = 'image' | 'video' | '3d' | 'audio';

const KIND_TYPES: Record<OutputKind, MediaType> = {
  image: { mimeType: 'image/png', extension: 'png' },
  video: { mimeType: 'video/mp4', extension: 'mp4' },
  '3d': { mimeType: 'model/gltf-binary', extension: 'glb' },
  audio: { mimeType: 'audio/wav', extension: 'wav' },
};
const UNKNOWN_TYPE: MediaType = { mimeType: 'application/octet-stream', extension: 'bin' };

/** Words of a reply key that say what its file is, when fal does not. */
const KIND_WORDS: Record<OutputKind, RegExp> = {
  image: /^(images?|img|photo|picture|thumbnails?|posters?|textures?|masks?|layers?|frames?|depths?|normal)$/,
  video: /^videos?$/,
  audio: /^(audios?|speech|songs?|stems?|vocals)$/,
  '3d': /^(models?|mesh(es)?)$/,
};
/** Files made about the product: never the primary output while the product itself is there. */
const PREVIEW_WORDS = /^(thumb|thumbnails?|previews?|posters?|preprocessed|render|renders|rendered|visuali[sz]ation|cover|contact|reference|last|debug|latents|embeddings?|metadata|config|json|logs?|captions?|subtitles?|timestamps?|cache)$/;
const MASK_WORDS = /^(masks?|matte|alpha|depths?|normal|bbox|boundingbox|textures?|materials?|mtl|roughness|metallic)$/;
/** Links that are not output files: an echoed conversation or a cited web page. */
const ECHO_WORDS = /^(conversations?|messages?|history|grounding|citations?|annotations?)$/;
const TEXT_WORDS = /^(prompt|text|description|lyrics|html|code|source|sources)$/;

/** A file in a reply, with the keys that lead to it. */
interface FoundFile extends FalOutputFile {
  /** Where it was, list positions included: "stems.0.audio". */
  key: string;
  path: string[];
  depth: number;
}

function isFileUrl(value: unknown): value is string {
  return typeof value === 'string' && (/^https?:\/\/\S+$/i.test(value) || /^data:[\w.+-]+\/[\w.+-]+[;,]/i.test(value));
}

function outputFile(value: any): FalOutputFile | null {
  if (isFileUrl(value)) return { url: value };
  if (value && typeof value === 'object' && isFileUrl(value.url)) {
    return { url: value.url, content_type: value.content_type ?? undefined, file_name: value.file_name ?? undefined };
  }
  return null;
}

const wordsOf = (key: string) => key.replace(/([a-z0-9])([A-Z])/g, '$1_$2').toLowerCase().split(/[^a-z0-9]+/);

/** Every file in a reply, at any depth, in reply order. */
function findFiles(value: any, key = '', path: string[] = [], depth = 0, found: FoundFile[] = []): FoundFile[] {
  const words = path.flatMap(wordsOf);
  if (words.some((word) => ECHO_WORDS.test(word))) return found;
  const file = outputFile(value);
  if (file && !(typeof value === 'string' && wordsOf(path[path.length - 1] ?? '').some((word) => TEXT_WORDS.test(word)))) {
    found.push({ ...file, key, path, depth });
  }
  if (Array.isArray(value)) {
    // A list sits just behind a single file at the same level.
    value.forEach((item, index) => findFiles(item, `${key}.${index}`, path, depth + 0.5, found));
  } else if (value && typeof value === 'object') {
    for (const [name, item] of Object.entries(value)) {
      if (!(file && name === 'url')) findFiles(item, key ? `${key}.${name}` : name, [...path, name], depth + 1, found);
    }
  }
  return found;
}

/** The type a key names: its last word as a format ("model_glb", "model_urls.fbx"). */
function keyFormat(path: string[]): MediaType | null {
  const extension = wordsOf(path[path.length - 1] ?? '').pop() ?? '';
  return Object.hasOwn(EXTENSION_MIMES, extension) ? { mimeType: EXTENSION_MIMES[extension], extension } : null;
}

/** The kind of media a file is, 'other' for a known non-media type, null when nothing says. */
function kindOf(type: MediaType | null, contentType: string | undefined, path: string[]): OutputKind | 'other' | null {
  if (type && MESH_FORMATS.includes(type.extension)) return '3d';
  const top = (type?.mimeType ?? contentType ?? '').split('/')[0].toLowerCase();
  if (top === 'image' || top === 'video' || top === 'audio') return top;
  if (type) return 'other';
  for (const key of [...path].reverse()) {
    for (const word of wordsOf(key).reverse()) {
      const kind = (Object.keys(KIND_WORDS) as OutputKind[]).find((name) => KIND_WORDS[name].test(word));
      if (kind) return kind;
    }
  }
  return null;
}

/** A 3D file that is not the finished model itself: a part, a rigged or rough copy, a clip, a step before the last. */
const COPY_WORDS = /^(rigged|individual|low|body)$/;
const ANIMATION_WORDS = /^(animat\w*|armature)$/;
const BEFORE_REMESH = /pre_?remesh/i;

/** Where a reply has its finished model, the best first; equal formats are settled by it. */
const MODEL_FIELDS = ['model_glb', 'model_urls.glb', 'glb', 'model_glb_pbr', 'model_mesh', 'model_url', 'model', 'mesh'];

/** Sort order of a file for the requested kind (lower first): [group..., tie breakers]. */
function rankFile(file: FoundFile, outputType: string): { group: number[]; order: number[] } {
  const words = file.path.flatMap(wordsOf);
  const has = (pattern: RegExp) => words.some((word) => pattern.test(word));
  const type = declaredMediaType(file) ?? keyFormat(file.path);
  const kind = kindOf(type, file.content_type, file.path);
  const secondary = has(PREVIEW_WORDS) ? 2 : has(MASK_WORDS) ? 1 : 0;
  const match = kind === outputType || kind === null ? 0 : 1;
  const unsure = kind === null ? 1 : 0;
  if (outputType !== '3d') return { group: [secondary, match], order: [unsure, file.depth] };
  // The model itself, then parts and rigged copies of it, then animation clips, then what it was before its last step.
  const role = BEFORE_REMESH.test(file.key) ? 3 : has(ANIMATION_WORDS) ? 2
    : has(/^(models?|mesh(es)?|glb)$/) && !has(COPY_WORDS) ? 0 : 1;
  const last = (index: number, list: string[]) => (index < 0 ? list.length : index);
  const format = last(MESH_FORMATS.indexOf(type?.extension ?? ''), MESH_FORMATS);
  return { group: [secondary, match, role], order: [unsure, format, last(MODEL_FIELDS.indexOf(file.key), MODEL_FIELDS), file.depth] };
}

function compareNumbers(a: number[], b: number[]): number {
  const at = a.findIndex((value, index) => value !== b[index]);
  return at < 0 ? 0 : a[at] - b[at];
}

/**
 * Extract the output files from a fal.ai response.
 *
 * The usual keys of the requested kind are the whole output when present.
 * Otherwise, and always for a 3D model (its best copy is not always under a
 * usual key), every file in the reply is an output, ranked: the real product
 * first, then its companions, then masks, and previews last. `products`
 * counts the leading files that are the product itself; `others` are the
 * reply's further files (a mask, a last frame); `found` says the files were ranked, not
 * read from a usual key. The returned type is only the fallback for files
 * whose bytes and declared type say nothing.
 */
export function extractOutputs(
  result: any,
  outputType: string
): { files: FalOutputFile[]; fallback: MediaType; products: number; others: FoundFile[]; found: boolean } {
  const data = result?.data || result || {};
  const all = findFiles(data);
  const list = (value: any) => (Array.isArray(value) ? value : []);
  const images = list(data.images).length > 0 ? list(data.images) : list(data.output?.images);
  const usual: Record<string, any[][]> = {
    image: [images, [data.image], [data.image_url], [data.output_url]],
    video: [[data.video], [data.video_url], [data.output?.video], [data.output_url]],
    '3d': [[data.model_mesh], [data.glb], [data.model_url], [data.output_url]],
    audio: [[data.audio], [data.audio_file], [data.audio_url], [data.output_url]],
  };
  const seen = new Set<string>();
  // A file named twice counts where it ranks best, whichever name comes first.
  const ranked = all
    .map((file) => ({ file, ...rankFile(file, outputType) }))
    .sort((a, b) => compareNumbers(a.group, b.group) || compareNumbers(a.order, b.order))
    .filter(({ file }) => !seen.has(file.url) && seen.add(file.url));
  const products = ranked.filter((entry) => compareNumbers(entry.group, ranked[0].group) === 0).length;

  if (outputType === '3d') {
    // The ranking alone picks the model. A usual key only says that a lone file no name or type describes is one.
    const [first, ...rest] = ranked.map((entry) => entry.file);
    const named = products === 1 && usual['3d'].flat().some((value) => outputFile(value)?.url === first.url)
      && !['image', 'video', 'audio'].includes(kindOf(declaredMediaType(first) ?? keyFormat(first.path), first.content_type, first.path) ?? '');
    if (named) return { files: [first], fallback: KIND_TYPES['3d'], products: 1, others: rest, found: false };
    return { files: ranked.map((entry) => entry.file), fallback: UNKNOWN_TYPE, products, others: [], found: true };
  }

  for (const values of usual[outputType] ?? []) {
    const files = values.map(outputFile).filter((file): file is FalOutputFile => file !== null);
    if (files.length > 0) {
      const urls = new Set(files.map((file) => file.url));
      return {
        files, fallback: KIND_TYPES[outputType as OutputKind], products: files.length,
        others: all.filter((file) => !urls.has(file.url)), found: false,
      };
    }
  }

  return { files: ranked.map((entry) => entry.file), fallback: UNKNOWN_TYPE, products, others: [], found: true };
}

/** The declared type of a file, else what its key says, else the fallback. */
function expectedType(file: FalOutputFile, fallback: MediaType): MediaType {
  const path = (file as Partial<FoundFile>).path ?? [];
  const declared = declaredMediaType(file) ?? keyFormat(path);
  if (declared) return declared;
  const kind = kindOf(null, file.content_type, path);
  return kind && kind !== 'other' ? KIND_TYPES[kind] : fallback;
}

const isInline = (file: FalOutputFile) => file.url.startsWith('data:');

/** fal's own links to files that were not saved here. Inline data is not a link. */
function falLinks(files: FalOutputFile[]): NonNullable<GenericResult['files']> {
  return files.filter((file) => !isInline(file))
    .map((file) => ({ key: (file as Partial<FoundFile>).key || 'output', url: file.url }));
}

/** Whether a reply without files is itself the result (a voice ID, a text), not a media run that made nothing. */
function isDataReply(data: any, outputType: string): boolean {
  const empty = (value: any): boolean => value === null || value === undefined || value === ''
    || (typeof value === 'object' && Object.values(value).every(empty));
  if (empty(data)) return false;
  if (typeof data !== 'object') return true;
  return !Object.entries(data).some(([key, value]) => empty(value) && kindOf(keyFormat([key]), undefined, [key]) === outputType);
}

/** A reply as short text for an error message, its links kept whole. */
function describeReply(data: unknown): string {
  const text = JSON.stringify(data, (_key, value) => (
    typeof value === 'string' && value.length > 500 && !/^https?:/i.test(value) ? `${value.slice(0, 100)}... (${value.length} characters)` : value
  )) ?? String(data);
  if (text.length <= 2000) return text;
  const links = [...new Set(text.match(/https?:\/\/[^"\\\s]+/gi) ?? [])].slice(0, 10);
  return `${text.slice(0, 2000)}...${links.length > 0 ? ` Links in the reply: ${links.join(' ')}` : ''}`;
}

/** What a tool that promises one kind takes of a found product: files of that kind, or, when there are none, the reply's own fields whose type nothing says. */
function onlyKind(files: FoundFile[], kind: string): FoundFile[] {
  const typeOf = (file: FoundFile) => declaredMediaType(file) ?? keyFormat(file.path);
  const matching = files.filter((file) => kindOf(typeOf(file), file.content_type, file.path) === kind);
  if (matching.length > 0) return matching;
  return files.filter((file) => file.depth === 1 && !typeOf(file) && !/^(image|video|audio|text)\//i.test(file.content_type ?? '') && !isPreview(file));
}

const isPreview = (file: FoundFile) => file.path.flatMap(wordsOf).some((word) => PREVIEW_WORDS.test(word));

/** Every link in a result this app does not understand, for the user to open. */
function linksIn(value: any): string[] {
  if (typeof value === 'string') return /^https:\/\/\S+$/.test(value) ? [value] : [];
  if (!value || typeof value !== 'object') return [];
  return [...new Set(Object.values(value).flatMap(linksIn))].slice(0, 10);
}

/**
 * Give a downloaded file the type its bytes prove, else the one fal declared,
 * else the fallback, renaming it when the extension changes.
 */
function settleMediaType(
  downloaded: { file_path: string; filename: string },
  declared: MediaType,
): { file_path: string; filename: string; mime_type: string } {
  let head = new Uint8Array();
  try {
    const fd = openSync(downloaded.file_path, 'r');
    try {
      const buffer = Buffer.alloc(16);
      head = buffer.subarray(0, readSync(fd, buffer, 0, 16, 0));
    } finally {
      closeSync(fd);
    }
  } catch { /* keep the declared type */ }
  // Several formats are zip files inside, so a zip only corrects a guess.
  const zipped = String.fromCharCode(...head.subarray(0, 4)) === 'PK\x03\x04' && !['usdz', '3mf'].includes(declared.extension);
  const type = sniffMediaType(head) || (zipped ? { mimeType: 'application/zip', extension: 'zip' } : declared);
  const dot = downloaded.filename.lastIndexOf('.');
  const filename = `${dot > 0 ? downloaded.filename.slice(0, dot) : downloaded.filename}.${type.extension}`;
  if (filename === downloaded.filename) return { ...downloaded, mime_type: type.mimeType };
  const file_path = join(dirname(downloaded.file_path), filename);
  try {
    renameSync(downloaded.file_path, file_path);
  } catch {
    return { ...downloaded, mime_type: type.mimeType };
  }
  return { file_path, filename, mime_type: type.mimeType };
}

// ============================================================================
// Local files in the input
// ============================================================================

// Which input values name a local file. The app says which of a model's inputs
// take one (`file_inputs`), whatever their names; inside a list of objects, or
// without that, the name tells. `Sources.prepare` in
// app/services/generation_sources.py holds chat calls to this same rule
// (`names_local_file` in fal_schema.py): change both together, or a chat could
// read files outside its uploads.
// tools/tests/fixtures/local-file-rule.json holds both to the same answers.
const NAME_WORD = /[A-Z]+s(?![a-z])|[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+/g;
const FILE_KEY = /(?:ur[li]s?|(?:^|_)(?:images?|img|photos?|pictures?|audios?|videos?|files?|masks?|mesh|meshes|(?:key)?frames?|image_source))$/;
/** These also take a name ("owner/repo", "v2", "canny"): only an explicit path is a file. */
const NAME_OR_PATH_KEY = /(?:^|_)(?:paths?|checkpoint|control_method_url)$/;
const EXPLICIT_PATH = /^(?:file:|[/\\~]|\.\.?[/\\]|[a-z]:[/\\])/i;
const REMOTE_VALUE = /^(?:data:|(?!file:)[a-z][a-z0-9+.-]+:\/\/)/i;

export function namesLocalFile(key: string, value: string, isFile?: boolean): boolean {
  if (!value || REMOTE_VALUE.test(value)) return false;
  if (isFile) return true;
  // image_url, imageUrl, image-url and imageURL2 are one name, as in fal_schema.name_words.
  const name = (key.match(NAME_WORD) ?? []).join('_').toLowerCase().replace(/(?<=[^_])(?:_\d+)+$/, '');
  return NAME_OR_PATH_KEY.test(name) ? EXPLICIT_PATH.test(value) : isFile === undefined && FILE_KEY.test(name);
}

/** Some fields also take raw base64, which is not a path. */
const looksBase64 = (value: string) => value.length >= 200 && /^[A-Za-z0-9+/\s]+={0,2}\s*$/.test(value);

/** Local files up to this many bytes per call travel inside the request; the rest are uploaded to fal. */
const INLINE_BYTES = 10 * 1024 * 1024;

/** `value` with every string mapped by `change`; list items keep their list's key. `top`: an input of the model itself. */
function mapStrings(value: any, change: (key: string, text: string, top: boolean) => string, key = '', top = true): any {
  if (typeof value === 'string') return change(key, value, top);
  if (Array.isArray(value)) return value.map((item) => mapStrings(item, change, key, top));
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, mapStrings(item, change, name, top && !key)]));
  }
  return value;
}

/** Upload a file to fal within the time this call has left to submit; the transfer itself ends with it. */
async function upload(file: File): Promise<string> {
  const left = submitTimeLeft();
  if (left === 0) throw new Error('There was no time left to upload it.');
  const signal = left === undefined ? undefined : AbortSignal.timeout(left);
  const client = createFalClient({
    credentials: falKey(),
    fetch: async (url: any, init?: any) => {
      signal?.throwIfAborted(); // a large file goes in parts, each one a request that is tried again
      return fetch(url, { ...init, signal });
    },
  });
  try {
    return await client.storage.upload(file as unknown as Blob);
  } catch (error) {
    if (signal?.aborted) throw new Error('The upload took too long and was stopped; part of the file may have reached fal.ai.');
    throw error;
  }
}

/**
 * What fal can read in place of each local file, by its path: a data URI, or an
 * upload for large files. Every file is checked before the first one is sent.
 */
async function sendFiles(files: Array<{ key: string; value: string }>): Promise<{ sent: Map<string, string> } | { error: string }> {
  const sent = new Map<string, string>();
  const local: Array<{ value: string; path: string; size: number }> = [];
  const missing: string[] = [];
  for (const { key, value } of files) {
    if (sent.has(value)) continue;
    sent.set(value, value);
    try {
      const path = /^file:/i.test(value) ? fileURLToPath(value) : value;
      const stat = statSync(path);
      if (!stat.isFile()) throw new Error('not a file');
      local.push({ value, path, size: stat.size });
    } catch {
      if (!looksBase64(value)) missing.push(`${key}: ${value.slice(0, 300)}`);
    }
  }
  if (missing.length > 0) {
    return { error: `Local file not found (${missing.join('; ')}). Nothing was submitted.` };
  }

  let inline = 0;
  for (const { value, path, size } of local) {
    try {
      const bytes = readFileSync(path);
      const extension = path.toLowerCase().split('.').pop() ?? '';
      const type = Object.hasOwn(EXTENSION_MIMES, extension) ? EXTENSION_MIMES[extension]
        : sniffMediaType(bytes)?.mimeType ?? UNKNOWN_TYPE.mimeType;
      if (inline + size <= INLINE_BYTES) {
        inline += size;
        sent.set(value, `data:${type};base64,${bytes.toString('base64')}`);
      } else {
        sent.set(value, await upload(new File([bytes], basename(path), { type })));
      }
    } catch (error) {
      return { error: `Could not send local file ${basename(path)}: ${handleFalError(error)} Nothing was submitted.` };
    }
  }
  return { sent };
}

/** The input with every local file in it replaced (`sendFiles`). */
async function sendLocalFiles(input: Record<string, any>, fileInputs?: string[]): Promise<{ input: Record<string, any> } | { error: string }> {
  const isLocal = (key: string, value: string, top: boolean) =>
    namesLocalFile(key, value, top && fileInputs ? fileInputs.includes(key) : undefined);
  const files: Array<{ key: string; value: string }> = [];
  mapStrings(input, (key, value, top) => {
    if (isLocal(key, value, top)) files.push({ key, value });
    return value;
  });
  const done = await sendFiles(files);
  if ('error' in done) return done;
  return { input: mapStrings(input, (key, value, top) => (isLocal(key, value, top) ? done.sent.get(value) ?? value : value)) };
}

/** The source files of a call for the one input the app named: a web address or inline data stays as it is. */
export async function sendSources(field: string, sources: string[]): Promise<{ files: string[] } | { error: string }> {
  const done = await sendFiles(sources.filter((value) => !REMOTE_VALUE.test(value)).map((value) => ({ key: field, value })));
  return 'error' in done ? done : { files: sources.map((value) => done.sent.get(value) ?? value) };
}

// ============================================================================
// URL path helpers per output type
// ============================================================================

/** Larger companion files stay at fal: the artifact store refuses a whole result over this size. */
const COMPANION_BYTES = 100 * 1024 * 1024;
/** Companions must not use up the tool call's time: a late result is a lost one. The rest are returned as links. */
const COMPANION_MS = 45_000;
const MAX_COMPANIONS = 12;
const DOWNLOAD_BATCH = 6;

/** The media route plays its own common formats; the files route serves every other one. */
const MEDIA_ROUTES: Record<string, { path: string; extensions: string[] }> = {
  image: { path: '/api/generated-images/by-path', extensions: ['png', 'jpg', 'jpeg', 'gif', 'webp'] },
  video: { path: '/api/generated-videos/by-path', extensions: ['mp4', 'webm', 'mov'] },
  audio: { path: '/api/generated-audio/by-path', extensions: ['mp3', 'wav', 'ogg', 'm4a', 'flac', 'aac'] },
};

function getApiPath(outputType: string, filename: string): string {
  const route = MEDIA_ROUTES[outputType];
  return route?.extensions.includes(filename.split('.').pop() ?? '') ? route.path : '/api/files/by-path';
}

function getOutputDir(outputType: string): string {
  switch (outputType) {
    case 'image': return getGeneratedImagesDir();
    case 'video': return getGeneratedVideosDir();
    case '3d': return getGeneratedModelsDir();
    case 'audio': return getAudioDir();
    default: return getGeneratedImagesDir();
  }
}

const NOT_SAVED = 'The run finished, but this file could not be saved here. '
  + "This is fal.ai's own link, which stops working after a while: download the file soon. Do not run it again for this.";

/** With a request ID, a file's name follows from it, so collecting a job again replaces its files instead of adding copies. */
async function saveFile(
  file: FalOutputFile, index: number, target: FalTarget, fallback: MediaType, requestId?: string, limits?: DownloadOptions,
): Promise<SavedOutput | { error: string }> {
  const declared = expectedType(file, fallback);
  const name = requestId && `${target.prefix}-${requestId.replace(/[^\w-]/g, '')}${index ? `-${index + 1}` : ''}`;
  const downloaded = await downloadToFile(file.url, target.dir, target.prefix, declared.extension, { ...limits, name });
  if ('error' in downloaded) return downloaded;
  const item = settleMediaType(downloaded, declared);
  return { url: `${getApiPath(target.type, item.filename)}?path=${encodeURIComponent(item.file_path)}`, ...item, ...origin(file) };
}

/** What a result says about where fal had the file. */
function origin(file: FalOutputFile): Pick<SavedOutput, 'provider_url' | 'key'> {
  const { key } = file as Partial<FoundFile>;
  return { ...(isInline(file) ? {} : { provider_url: file.url }), ...(key ? { key } : {}) };
}

/**
 * Save what a finished run made. The run is paid for, so a file that cannot be
 * saved is still an output, at fal's own link; saved ones come first. `failure`
 * is why the first one was not saved. Only inline data has no link to stand in.
 */
async function saveProducts(
  files: FalOutputFile[], target: FalTarget, fallback: MediaType, requestId?: string,
): Promise<{ outputs: SavedOutput[]; failure: string }> {
  const saved: SavedOutput[] = [];
  const linked: SavedOutput[] = [];
  let failure = '';
  for (let start = 0; start < files.length; start += DOWNLOAD_BATCH) {
    const batch = files.slice(start, start + DOWNLOAD_BATCH);
    const items = await Promise.all(batch.map((file, index) => saveFile(file, start + index, target, fallback, requestId)));
    for (const [index, item] of items.entries()) {
      const file = batch[index];
      if (!('error' in item)) {
        saved.push(item);
        continue;
      }
      failure ||= item.error;
      if (!isInline(file)) linked.push({ url: file.url, mime_type: expectedType(file, fallback).mimeType, note: NOT_SAVED, ...origin(file) });
    }
  }
  return { outputs: [...saved, ...linked], failure };
}

/**
 * fal's links to the 3D model of a reply in every format it names, and to
 * whatever else its `model_urls` holds. `primary`, the output handed back as
 * the model, is in it under its own format. A format only some other copy has
 * (rigged, a part) stands under that file's own key, never as the model's.
 */
export function meshLinks(result: any, primary: SavedOutput): Record<string, string> {
  const links: Record<string, string> = {};
  const add = (format: string, url: string) => { if (MESH_FORMATS.includes(format)) links[format] ??= url; };
  const formatOf = (file: FoundFile) => expectedType(file, UNKNOWN_TYPE).extension;
  const files = findFiles(result?.data ?? result).filter((file) => !isInline(file))
    .map((file) => ({ file, ...rankFile(file, '3d') }))
    .sort((a, b) => compareNumbers(a.group, b.group) || compareNumbers(a.order, b.order));
  const source = files.find(({ file }) => file.url === primary.provider_url)?.file;
  // The bytes of a saved copy say more than its link.
  add(primary.filename?.split('.').pop() ?? (source ? formatOf(source) : ''), primary.provider_url ?? primary.url);
  const inGroup = (first: boolean) => files.filter(({ file, group }) =>
    file.url !== primary.provider_url && (compareNumbers(group, files[0].group) === 0) === first);
  for (const { file } of inGroup(true)) add(formatOf(file), file.url);
  for (const { file } of files) {
    const name = /^model_urls\.([^.]+)$/.exec(file.key)?.[1];
    if (name && !Object.values(links).includes(file.url)) links[name] ??= file.url;
  }
  for (const { file } of inGroup(false)) {
    const words = file.path.flatMap(wordsOf);
    const copy = BEFORE_REMESH.test(file.key) || words.some((word) => COPY_WORDS.test(word) || ANIMATION_WORDS.test(word));
    if (!copy) add(formatOf(file), file.url);
    else if (MESH_FORMATS.includes(formatOf(file)) && !links[formatOf(file)]) links[file.key] ??= file.url;
  }
  return links;
}

// ============================================================================
// Saving a finished job
// ============================================================================

/**
 * Save a finished job's files and describe them for the chat. The app's
 * collector and every provider here end in this one function. The run is paid
 * for: every return hands back what fal sent.
 */
export async function saveFalResult(result: any, target: FalTarget, endpoint: string, requestId?: string): Promise<GenericResult> {
  const { type } = target;
  const data = result?.data ?? result;
  const { files, fallback, products, others, found } = extractOutputs(result, type);

  let made = files.slice(0, products);
  if (target.only) {
    made = (found ? onlyKind(made as FoundFile[], type) : made).slice(0, type === '3d' ? 1 : undefined);
  } else if (type === '3d' && found) {
    // A picture of a model that was not made is not the model.
    made = made.filter((file) => !isPreview(file as FoundFile));
  }
  if (!target.only && (type === 'text' || (files.length === 0 && isDataReply(data, type)))) {
    const links = falLinks(files);
    return { success: true, data, model_used: endpoint, ...(links.length > 0 ? { files: links } : {}) };
  }
  if (made.length === 0) {
    const reply = describeReply(data);
    return {
      success: false,
      error: `Model ran successfully but no output could be extracted from the response. It replied: ${reply}`,
      raw_keys: Object.keys(data ?? {}).slice(0, 30),
      reply,
      source_urls: linksIn(data),
      model_used: endpoint,
    };
  }

  const { outputs, failure } = await saveProducts(made, target, fallback, requestId);
  const again = Boolean(failure && requestId); // only a job with an ID can be collected again
  const links = { model_used: endpoint, source_urls: made.filter((file) => !isInline(file)).map((file) => file.url) };
  if (outputs.length === 0) {
    return { success: false, download_failed: true, error: `The model ran, but its output could not be saved: ${failure}.`, ...links };
  }

  // Companions are extra: saved within limits once the products are, else linked.
  // A 3D tool hands back one model, with links to its other formats (model_urls).
  const companions = target.only && type === '3d' ? [] : [...files, ...others].filter((file) => !made.includes(file));
  const wanted = again || !outputs[0].file_path ? [] : companions.slice(0, MAX_COMPANIONS);
  const limits = { maxBytes: COMPANION_BYTES, signal: AbortSignal.timeout(COMPANION_MS) };
  const items = await Promise.all(wanted.map((file, index) => saveFile(file, products + index, target, fallback, requestId, limits)));
  outputs.push(...items.filter((item): item is SavedOutput => !('error' in item)));
  const extras = falLinks([...wanted.filter((_, index) => 'error' in items[index]), ...companions.slice(wanted.length)]);

  // The URL field follows the type, so the chat shows the right player.
  const [{ url, key: _, ...primary }] = outputs;
  return {
    success: !again,
    ...(again && { download_failed: true, error: `fal.ai finished this job, but its files could not all be saved here: ${failure}` }),
    ...(type === '3d' ? {
      output_url: url, model_url: primary.provider_url ?? url, model_urls: meshLinks(result, outputs[0]),
      thumbnail_url: outputFile(data.thumbnail_url)?.url ?? outputFile(data.thumbnail)?.url, status: 'SUCCEEDED', progress: 100,
    } : { [`${type}_url`]: url }),
    ...primary,
    ...(outputs.length > 1 && { outputs }),
    ...(extras.length > 0 && { files: extras }),
    ...(found && !target.only && { data }),
    ...target.extra,
    ...links,
  };
}

/** One status read of a submitted job. */
export async function falJobStatus(job: FalJobRef) {
  try {
    return await jobStatus(job);
  } catch (error) {
    return readFailure(error, job);
  }
}

/** Fetch a finished job's result and save its files. */
export async function falJobResult(job: FalJobRef & { target: FalTarget }) {
  let result: any;
  try {
    result = await jobResult(job);
  } catch (error) {
    return readFailure(error, job);
  }
  return { ok: true as const, output: await saveFalResult(result, job.target, job.endpoint, job.request_id) };
}

// ============================================================================
// Main Executor
// ============================================================================

/**
 * Execute any fal.ai model by endpoint ID.
 *
 * This is the core generic executor that replaces the need for
 * per-model provider implementations. It:
 * 1. Configures the fal client with the API key
 * 2. Sends local files named anywhere in the input as data URIs or uploads
 * 3. Runs the endpoint with that input (`runFal`)
 * 4. Saves the outputs and returns normalized results with URLs for display
 *    ('text' output is returned as it is)
 */
export async function executeFalModel(input: RunFalModelInput): Promise<GenericResult> {
  const { endpoint_id, input: modelInput } = input;

  if (!endpoint_id) {
    return { success: false, error: 'endpoint_id is required' };
  }

  const apiKey = falKey();
  if (!apiKey) {
    return {
      success: false,
      error: 'No fal.ai credential available to this worker. Configure fal_api_key in Settings > Integrations (injected as FAL_KEY).',
    };
  }

  const outputType = input.output_type || inferOutputType(endpoint_id);

  try {
    fal.config({ credentials: apiKey });

    const prepared = await sendLocalFiles(modelInput ?? {}, input.file_inputs);
    if ('error' in prepared) {
      return { success: false, error: prepared.error, model_used: endpoint_id };
    }

    const target: FalTarget = { type: outputType, dir: getOutputDir(outputType), prefix: 'fal-gen' };
    return await saveFalResult(await runFal(endpoint_id, prepared.input, target), target, endpoint_id);

  } catch (error) {
    return {
      success: false,
      error: handleFalError(error),
      model_used: endpoint_id,
    };
  }
}

export default executeFalModel;
