/**
 * Shared media detection + inline-player markup for chat rendering.
 *
 * One source of truth for: which URLs are media, what kind they are, and the
 * HTML block (player + download + lightbox hook) that represents them. Used by
 * the chat markdown renderer (chat-markdown.ts image/link hooks) and the tool
 * rows (tool-result render).
 *
 * The markup here is rendered via Svelte's {@html} and must survive the
 * sanitizer in sanitize.ts — keep the two in sync (allowed tags/attrs, and the
 * `.media-*` class names). Visibility/hover styling lives in app.css.
 */

import { apiUrl } from '$lib/api/runtime';
import { chatFileUrl } from './chat-files';
import { parseCutObject } from './cut-json';
import { escapeHtml } from './escape-html';

export type MediaKind = 'image' | 'video' | 'audio';

/**
 * Backend-relative media paths (`/api/generated-*`, `/api/files/by-path`) are
 * same-origin on the web UI but must point at the worker when the page is the
 * phone UI in the apps (older Android apps load it from their own origin).
 * Everything else (data:, blob:, absolute) is untouched.
 */
export function resolveMediaUrl(url: string, sessionId?: string | null): string {
	const routed = chatFileUrl(url, sessionId);
	return routed.startsWith('/api/') ? apiUrl(routed) : routed;
}

const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'avif']);
const VIDEO_EXTS = new Set(['mp4', 'webm', 'mov', 'm4v']);
const AUDIO_EXTS = new Set(['mp3', 'wav', 'ogg', 'oga', 'opus', 'flac', 'm4a', 'aac']);

/**
 * The file a media URL targets: the `?path=` of a by-path serve route, else the
 * URL path. Decoded the way the server decodes it (`+` is a space in a query),
 * so it reads the same before and after `chatFileUrl` re-encodes the URL for
 * session-owner routing.
 */
function mediaTarget(url: string): { path: string; fromQuery: boolean } {
	const bare = url.split(/[?#]/)[0];
	if (url.startsWith('data:')) return { path: bare, fromQuery: false };
	const query = url.match(/\?([^#]*)/);
	const path = query ? new URLSearchParams(query[1]).get('path') : null;
	if (path) return { path, fromQuery: true };
	try {
		return { path: decodeURIComponent(bare), fromQuery: false };
	} catch {
		return { path: bare, fromQuery: false };
	}
}

/** Extract a lowercase file extension from a URL, handling `?path=` serve routes. */
function extOf(url: string): string {
	// The last path segment only: a dot in a host (`https://w.example/…/<hash>`)
	// or a folder is not a file type.
	const candidate = mediaTarget(url).path.split(/[/\\]/).pop() ?? '';
	const dot = candidate.lastIndexOf('.');
	return dot >= 0 ? candidate.slice(dot + 1).toLowerCase() : '';
}

/**
 * Classify a URL into a media kind, or null if it is not embeddable media.
 * Recognizes data: URIs, the /api/generated-* serve routes, and bare file
 * extensions (covers /api/files/by-path and external/direct URLs).
 */
export function classifyMediaUrl(url: string): MediaKind | null {
	if (!url) return null;
	if (url.startsWith('data:image/')) return 'image';
	if (url.startsWith('data:video/')) return 'video';
	if (url.startsWith('data:audio/')) return 'audio';
	if (url.includes('/api/generated-images/')) return 'image';
	if (url.includes('/api/generated-videos/')) return 'video';
	if (url.includes('/api/generated-audio/')) return 'audio';
	const ext = extOf(url);
	if (IMAGE_EXTS.has(ext)) return 'image';
	if (VIDEO_EXTS.has(ext)) return 'video';
	if (AUDIO_EXTS.has(ext)) return 'audio';
	return null;
}

// The artifact store's serve route (app/api/artifacts.py): relative, or on a
// worker's origin. Its content-addressed path names no file type.
const ARTIFACT_URL = /^(?:https?:\/\/[^/?#\s]+)?\/api\/v1\/artifacts\/[^/?#\s]+(?:[?#]|$)/i;

/**
 * The media kind of a markdown image's URL (`![alt](url)` embeds by URL kind).
 * A generated image the reply embeds by its artifact URL is a picture: it gets
 * the same player, download button and lightbox as the tool row (#1603).
 */
function imageEmbedKind(url: string): MediaKind | null {
	return classifyMediaUrl(url) ?? (ARTIFACT_URL.test(url) ? 'image' : null);
}

/**
 * The player a markdown image or link token gets, or null for plain markdown.
 * The one classifier the chat renderer and the gallery dedupe share, so what a
 * reply draws and what a tool row counts as shown agree. Link syntax embeds
 * only video and audio; an image link stays a link.
 */
export function embedKind(type: 'image' | 'link', href: string): MediaKind | null {
	if (type === 'image') return imageEmbedKind(href);
	const kind = classifyMediaUrl(href);
	return kind === 'video' || kind === 'audio' ? kind : null;
}

// What marked does to a link or definition href before `embedKind` reads it:
// trims it, drops `<…>` brackets and removes backslash escapes (it decodes no
// HTML entities). An autolink only prefixes `http://` or `mailto:`, and marked
// expands tabs on indented list continuation lines. So without a backslash,
// each hint below (the `data:` prefix, the generated-media route, the
// extension) that an href contains is also spelled contiguously in the raw
// text: trimming, `<…>` removal, the autolink scheme prefix and tab expansion
// neither create nor split one. A backslash can split a hint (`generated\-videos`,
// `data\:video`), so any backslash means "lex it". `%` covers the
// percent-decoding `extOf` applies to a path or `?path=`.
const LINK_MEDIA_HINT = new RegExp(
	String.raw`\\|%|data:(?:video|audio)/|/api/generated-(?:videos|audio)/|\.(?:${[...VIDEO_EXTS, ...AUDIO_EXTS].join('|')})`,
	'i'
);

/**
 * Whether markdown `text` can hold a token `embedKind` classifies: any image
 * (`![`), or a link whose href could name video or audio. A cheap superset that
 * lets callers skip lexing prose that embeds nothing; true only means "lex it".
 */
export function mayHoldMediaEmbed(text: string): boolean {
	return text.includes('![') || LINK_MEDIA_HINT.test(text);
}

/**
 * The file name a media URL points at, or null when it names none:
 * `/api/.../by-path?path=.../name.ext` or `/api/.../name.ext`.
 */
export function filenameFromMediaUrl(url: string): string | null {
	if (url.startsWith('data:')) return null;
	const { path, fromQuery } = mediaTarget(url);
	const name = path.split(fromQuery ? /[/\\]/ : '/').pop();
	return name && (fromQuery || name.includes('.')) ? name : null;
}

/** Derive a download filename from a URL when none is supplied. */
function filenameFor(url: string, kind: MediaKind): string {
	const fallback = kind === 'image' ? 'png' : kind === 'video' ? 'mp4' : 'mp3';
	return filenameFromMediaUrl(url) ?? `generated-${kind}.${extOf(url) || fallback}`;
}

const DOWNLOAD_ICON =
	'<svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" /></svg>';

const EXPAND_ICON =
	'<svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 8V4m0 0h4M4 4l5 5m11-1V4m0 0h-4m4 0l-5 5M4 16v4m0 0h4m-4 0l5-5m11 5l-5-5m5 5v-4m0 4h-4" /></svg>';

/** The lightbox button's classes; the sanitizer keeps only buttons built from them. */
export const MEDIA_EXPAND_BUTTON_CLASS =
	'media-expand-btn p-1.5 rounded-sm bg-black/60 text-white hover:bg-black/80 transition-colors';

function overlayButtons(url: string, filename: string): string {
	const u = escapeHtml(url);
	const f = escapeHtml(filename);
	return `<div class="media-overlay-buttons absolute top-2 right-2 flex gap-1 transition-opacity">
			<button type="button" class="${MEDIA_EXPAND_BUTTON_CLASS}" title="Expand" aria-label="Expand">${EXPAND_ICON}</button>
			<a href="${u}" download="${f}" class="media-download-btn p-1.5 rounded-sm bg-black/60 text-white hover:bg-black/80 transition-colors no-underline" title="Download" aria-label="Download">${DOWNLOAD_ICON}</a>
		</div>`;
}

/**
 * Build the inline player HTML for a single media item. `label` is used as alt
 * text, and is the visible title of an audio player, which has no picture to
 * tell it apart; `filename` (optional) names the download.
 */
export function mediaHtml(kind: MediaKind, rawUrl: string, label = '', filename?: string): string {
	const url = resolveMediaUrl(rawUrl);
	const u = escapeHtml(url);
	const alt = escapeHtml(label || `Generated ${kind}`);
	const name = filename || filenameFor(url, kind);

	if (kind === 'image') {
		return `<div class="generated-media-container relative my-4 inline-block">
			<img src="${u}" alt="${alt}" class="media-zoomable max-w-full max-h-[500px] aspect-[auto_3/2] rounded-lg shadow-lg border border-border cursor-zoom-in" />
			${overlayButtons(url, name)}
		</div>`;
	}

	if (kind === 'video') {
		return `<div class="generated-media-container relative my-4 inline-block">
			<video src="${u}" controls playsinline preload="metadata" class="max-w-full max-h-[500px] aspect-[auto_3/2] rounded-lg shadow-lg border border-border">
				Your browser does not support the video tag.
			</video>
			${overlayButtons(url, name)}
		</div>`;
	}

	// audio — no lightbox; a title over the player + a download button beside it
	const f = escapeHtml(name);
	const title = escapeHtml(label.trim() || filename || filenameFromMediaUrl(url) || 'Generated audio');
	return `<div class="generated-media-container generated-audio my-4 max-w-md rounded-lg border border-border bg-muted/30 px-3 py-2">
		<div class="generated-audio-title mb-1.5 text-sm font-medium text-foreground line-clamp-2 break-words" title="${title}">${title}</div>
		<div class="flex items-center gap-2">
			<audio src="${u}" controls preload="metadata" class="flex-1 min-w-0" aria-label="${title}"></audio>
			<a href="${u}" download="${f}" class="media-download-btn shrink-0 p-1.5 rounded-sm text-muted-foreground hover:text-foreground transition-colors no-underline" title="Download audio" aria-label="Download audio">${DOWNLOAD_ICON}</a>
		</div>
	</div>`;
}

/**
 * Backoff for a served image that failed to load (about 15s in total).
 * Artifact screenshots can 404 briefly: the recorder stores the bytes
 * fire-and-forget, and a viewer on another worker gets the artifact row a
 * sync pass after the event that names it.
 */
export const IMAGE_RETRY_DELAYS_MS = [500, 1000, 2000, 4000, 8000];

/**
 * The URL of retry `attempt` for `source`: a `retry=N` query parameter, so the
 * browser does not reuse the failed response. It goes before any `#fragment`,
 * where it would otherwise be ignored.
 */
function retryImageUrl(source: string, attempt: number): string {
	const hash = source.indexOf('#');
	const [base, fragment] = hash >= 0 ? [source.slice(0, hash), source.slice(hash)] : [source, ''];
	return `${base}${base.includes('?') ? '&' : '?'}retry=${attempt}${fragment}`;
}

/**
 * `url` without the `retry=N` a retry added, for code that reads an image's
 * live `src` back (the lightbox): a recovered image then opens, downloads and
 * retries under its real address.
 */
export function withoutImageRetry(url: string): string {
	// Only the trailing parameter, which is where retryImageUrl puts it.
	return url.replace(/\?retry=\d+(?=#|$)/, '').replace(/&retry=\d+(?=#|$)/, '');
}

/** False for sources a retry cannot help: inline bytes are either there or not. */
function isRetriable(source: string): boolean {
	return Boolean(source) && !/^(?:data|blob):/.test(source);
}

interface ImageRetry {
	/** The image failed to load: schedule the next attempt, if any are left. */
	failed(): void;
	/** Drop a pending attempt. */
	cancel(): void;
}

/**
 * One image's retry budget: after each failure, reload `img` from `source`
 * with the next delay in {@link IMAGE_RETRY_DELAYS_MS}, then give up. The
 * delegated form below uses the same delays and retry URL, keyed by source.
 */
function imageRetry(img: HTMLImageElement, source: string): ImageRetry {
	let attempts = 0;
	let timer: ReturnType<typeof setTimeout> | undefined;
	return {
		failed() {
			if (attempts >= IMAGE_RETRY_DELAYS_MS.length) return;
			const delay = IMAGE_RETRY_DELAYS_MS[attempts];
			attempts += 1;
			const attempt = attempts;
			timer = setTimeout(() => {
				timer = undefined;
				img.src = retryImageUrl(source, attempt);
			}, delay);
		},
		cancel() {
			if (timer !== undefined) clearTimeout(timer);
			timer = undefined;
		}
	};
}

/** Reload `img` from `source` on error with backoff; returns a cleanup. */
export function retryImageLoad(img: HTMLImageElement, source: string): () => void {
	if (!isRetriable(source)) return () => {};
	const retry = imageRetry(img, source);
	const onError = () => retry.failed();
	img.addEventListener('error', onError);
	return () => {
		img.removeEventListener('error', onError);
		retry.cancel();
	};
}

/**
 * Delegated form of {@link retryImageLoad} for markup no component owns, such
 * as reply text rendered through `{@html}`: the <img> elements are recreated
 * whenever that string changes, so nothing can be bound to them. `error` does
 * not bubble, but it does pass `root` in the capture phase, so one listener
 * there sees every descendant image fail.
 *
 * The budget belongs to the SOURCE (the `src` an element first failed with),
 * not to the element: a streaming reply re-renders its HTML many times, and a
 * per-element budget would start over on every re-render, so a permanently
 * missing image would be retried for as long as the reply streamed. Here a
 * source gets {@link IMAGE_RETRY_DELAYS_MS}.length retries for the life of
 * `root`, however often it is redrawn. When a timer fires it reloads every
 * still-attached image that failed with that source (the browser shares one
 * request between them). Returns a cleanup that also drops pending timers.
 */
export function retryImagesWithin(root: HTMLElement): () => void {
	interface SourceRetry {
		attempts: number;
		timer?: ReturnType<typeof setTimeout>;
		failed: Set<HTMLImageElement>;
	}
	const bySource = new Map<string, SourceRetry>();
	const sourceOf = new WeakMap<HTMLImageElement, string | null>();
	const onError = (event: Event) => {
		const img = event.target;
		if (!(img instanceof HTMLImageElement)) return;
		let source = sourceOf.get(img);
		if (source === undefined) {
			const first = img.getAttribute('src') ?? '';
			source = isRetriable(first) ? first : null;
			sourceOf.set(img, source);
		}
		if (source === null) return;
		let state = bySource.get(source);
		if (!state) bySource.set(source, (state = { attempts: 0, failed: new Set() }));
		// Spent: hold no reference, so re-rendered copies can be collected.
		if (state.timer === undefined && state.attempts >= IMAGE_RETRY_DELAYS_MS.length) return;
		state.failed.add(img);
		if (state.timer !== undefined) return;
		const delay = IMAGE_RETRY_DELAYS_MS[state.attempts];
		state.attempts += 1;
		const attempt = state.attempts;
		const retrying = state;
		const url = retryImageUrl(source, attempt);
		retrying.timer = setTimeout(() => {
			retrying.timer = undefined;
			const targets = [...retrying.failed];
			retrying.failed.clear();
			// A re-render can replace an element while it waits, and a
			// detached <img> would still fetch, for nobody.
			for (const target of targets) if (target.isConnected && root.contains(target)) target.src = url;
		}, delay);
	};
	root.addEventListener('error', onError, true);
	return () => {
		root.removeEventListener('error', onError, true);
		for (const state of bySource.values()) if (state.timer !== undefined) clearTimeout(state.timer);
		bySource.clear();
	};
}

/** Svelte action form of {@link retryImageLoad}: `<img src={s} use:retryImage={s} />`. */
export function retryImage(img: HTMLImageElement, source: string) {
	let stop = retryImageLoad(img, source);
	return {
		update(next: string) {
			stop();
			stop = retryImageLoad(img, next);
		},
		destroy() {
			stop();
		}
	};
}

/** Svelte action form of {@link retryImagesWithin}: `<div use:retryImages>{@html html}</div>`. */
export function retryImages(root: HTMLElement) {
	return { destroy: retryImagesWithin(root) };
}

/** A generated output named by a tool result: playable media, or a plain file (3D model, other). */
export interface ToolResultMediaItem {
	kind: MediaKind | 'file';
	/** '' when the run made it but nothing can be opened; the note says so. */
	src: string;
	filename?: string;
	/** What it is, from the reply's own name for it: `Stems 1 audio`. */
	label?: string;
	/** Not saved with the chat, and why: `src` is fal's own link, which stops working. */
	note?: string;
	/** A further file of the reply, linked and not an output of its own. */
	extra?: true;
}

type JsonObject = Record<string, unknown>;

const isObject = (value: unknown): value is JsonObject =>
	!!value && typeof value === 'object' && !Array.isArray(value);
const text = (value: unknown): string | undefined =>
	typeof value === 'string' && value.trim() ? value : undefined;

// Envelope outcomes that made nothing (app/core/generation_resolver.py
// result()): an envelope in any of these never shows as generated media.
const NOT_GENERATED = new Set([
	'refused', 'skipped', 'needs-confirmation', 'needs_confirmation', 'choose', 'catalog', 'failed'
]);

// Sources the row may hand to {@html}: app/worker paths, web URLs, blobs and
// inline media. Anything else (javascript:, file:, …) is dropped.
const SAFE_SOURCE = /^(?:https?:\/\/|blob:|data:(?:image|video|audio)\/|\/(?!\/))/i;

/**
 * The payload carrying the media fields, or null when the call made nothing.
 *
 * Old tools put the fields at the top: `{success, image_url, …}`. The unified
 * generation tools (#379) wrap the backend's output as
 * `{status: "completed", success: true, price, choice, result: {success, image_url, images, …}}`;
 * refused / skipped / needs-confirmation / choose envelopes carry no `result`
 * and `success: false`.
 */
function generatedPayload(data: unknown): JsonObject | null {
	if (!isObject(data) || data.success !== true) return null;
	if (typeof data.status === 'string' && NOT_GENERATED.has(data.status.toLowerCase())) return null;
	if (isObject(data.result) && (data.status !== undefined || 'success' in data.result)) {
		if (data.status !== undefined && data.status !== 'completed') return null;
		return data.result.success === true ? data.result : null;
	}
	return data;
}

function mimeKind(mime: unknown): MediaKind | 'file' | null {
	const type = text(mime)?.toLowerCase() ?? '';
	if (type.startsWith('image/')) return 'image';
	if (type.startsWith('video/')) return 'video';
	if (type.startsWith('audio/')) return 'audio';
	return type ? 'file' : null;
}

const FAL_FILE_NOTE = "The other files are at fal.ai's own links, which stop working after a while.";

const FORMAT_WORD = /^(?:glb|gltf|obj|fbx|stl|usdz|ply|png|jpe?g|webp|mp4|wav|mp3|zip|json)$/i;

/** `stems.0.audio` as `Stems 1 audio`, `model_urls.obj` as `Model OBJ`. */
function keyLabel(key: unknown): string | undefined {
	const parts = (text(key) ?? '').split(/[^A-Za-z0-9]+/).filter(Boolean);
	const words = parts.filter((word) => parts.length === 1 || !/^urls?$/i.test(word))
		.map((word) => (/^\d+$/.test(word) ? String(Number(word) + 1) : FORMAT_WORD.test(word) ? word.toUpperCase() : word)).join(' ');
	return words ? words[0].toUpperCase() + words.slice(1) : undefined;
}

/** A file's link text: what it is and its type, else its name. */
export function mediaFileLabel(item: ToolResultMediaItem): string {
	const name = item.filename ?? filenameFromMediaUrl(item.src) ?? undefined;
	if (!item.label) return name ?? 'Download file';
	const ext = name && extOf(name);
	if (!ext || item.label.toLowerCase().endsWith(ext)) return item.label;
	// The file's own type, not the one its key promised.
	const words = item.label.split(' ');
	while (words.length > 1 && FORMAT_WORD.test(words[words.length - 1])) words.pop();
	return `${words.join(' ')} (${ext.toUpperCase()})`;
}

/**
 * Every generated output a successful tool result names, primary first and
 * de-duplicated. Reads both result shapes (see {@link generatedPayload}):
 * `image_url` / `video_url` / `audio_url`, inline `image_base64` /
 * `audio_base64`, an `images` list (native and old multi-image results), fal
 * `outputs` lists, and file-only results (`file_url`, `model_url`, a 3D
 * `output_url`), then the links to its other `files` and to a reply too long to show. Returns [] for errors, non-JSON and non-success outcomes.
 */
export function toolResultMedia(content: string | undefined): ToolResultMediaItem[] {
	if (!content) return [];
	const payload = generatedPayload(parseCutObject(content));
	if (!payload) return [];

	const items: ToolResultMediaItem[] = [];
	const seen = new Map<string, ToolResultMediaItem>();
	const add = (kind: ToolResultMediaItem['kind'], src: string | undefined, filename?: unknown, about: JsonObject = {}) => {
		if (!src || !SAFE_SOURCE.test(src)) return;
		const item: ToolResultMediaItem = seen.get(src) ?? { kind, src };
		// The primary is named twice: under its kind, and in the list that says what it is.
		item.filename ??= text(filename);
		// A 3D model in its usual place has no key, and a saved copy's name is only a number.
		item.label ??= keyLabel(about.key) ?? (/^model\//i.test(text(about.mime_type) ?? '') ? '3D model' : undefined);
		item.note ??= text(about.note);
		if (!seen.has(src)) items.push(item);
		seen.set(src, item);
	};
	const name = payload.filename;
	const inline = (b64: unknown, fallback: string) => {
		const body = text(b64);
		const mime = text(payload.mime_type);
		return body ? `data:${mime && mimeKind(mime) !== 'file' ? mime : fallback};base64,${body}` : undefined;
	};

	const about = { note: payload.note };
	add('video', text(payload.video_url), name, about);
	add('audio', text(payload.audio_url), name, about);
	add('image', text(payload.image_url), name, about);
	add('image', inline(payload.image_base64, 'image/png'), name);
	add('audio', inline(payload.audio_base64, 'audio/mpeg'), name);

	// The primary key says what a list's unlabelled entries are: fal artifact
	// URLs (`/api/v1/artifacts/<hash>?…`) have no extension to classify.
	const hint: ToolResultMediaItem['kind'] = items[0]?.kind ?? 'file';
	if (Array.isArray(payload.images)) {
		for (const image of payload.images) {
			if (isObject(image)) add('image', text(image.image_url) ?? text(image.url), image.filename);
			else add('image', text(image));
		}
	}
	if (Array.isArray(payload.outputs)) {
		for (const output of payload.outputs) {
			if (!isObject(output)) continue;
			const src = text(output.url);
			if (src) add(mimeKind(output.mime_type) ?? classifyMediaUrl(src) ?? hint, src, output.filename, output);
			else if (text(output.note)) items.push({ kind: hint, src: '', label: keyLabel(output.key), note: text(output.note) });
		}
	}
	for (const key of ['file_url', 'output_url', 'model_url'] as const) {
		// A 3D result's model_url is fal's own, expiring link to the saved file.
		if (key === 'model_url' && items.length > 0) continue;
		const src = text(payload[key]);
		if (src) add(mimeKind(payload.mime_type) ?? classifyMediaUrl(src) ?? hint, src, name, about);
	}
	if (Array.isArray(payload.files)) {
		for (const file of payload.files) {
			const src = isObject(file) ? text(file.url) : undefined;
			if (!isObject(file) || !src || seen.has(src) || !/^https?:/i.test(src)) continue;
			seen.set(src, { kind: 'file', src });
			items.push({ kind: 'file', src, label: keyLabel(file.key), note: FAL_FILE_NOTE, extra: true });
		}
	}
	const reply = text(payload.data_url);
	// The row shows only the start of a long reply (bound_card_result).
	if (payload.data_truncated === true && reply && SAFE_SOURCE.test(reply)) {
		items.push({ kind: 'file', src: reply, filename: 'reply.json', label: 'Full reply', extra: true });
	}
	return items;
}

const KIND_WORDS: Record<ToolResultMediaItem['kind'], [one: string, many: string]> = {
	image: ['Image', 'images'],
	video: ['Video', 'videos'],
	audio: ['Audio', 'audio clips'],
	file: ['File', 'files']
};

/** "Image generated", "4 images generated", "2 outputs generated" (mixed kinds). */
export function toolResultMediaLabel(all: readonly ToolResultMediaItem[]): string {
	const items = all.filter((item) => !item.extra);
	if (items.length === 0) return '';
	const kinds = new Set(items.map((item) => item.kind));
	if (kinds.size > 1) return `${items.length} outputs generated`;
	const [one, many] = KIND_WORDS[items[0].kind];
	return items.length === 1 ? `${one} generated` : `${items.length} ${many} generated`;
}

// A single complete media-markdown token (image or link syntax). Used to keep
// the typewriter from revealing a half-typed URL mid-stream.
const MEDIA_TOKEN = /!?\[[^\]]*\]\([^)\s]+\)/g;
// A raw base64 image blob accidentally dumped into prose — collapse it instead
// of rendering ~100k chars of literal text.
const RAW_BASE64 = /"image_base64"\s*:\s*"[A-Za-z0-9+/=]{100,}"/g;
export const PLACEHOLDER_OPEN = '<div class="media-placeholder my-4 p-4 bg-muted/30 rounded-lg border border-border text-center text-muted-foreground text-sm">';
/** What a raw blob in prose is drawn as. */
export const PLACEHOLDER = `${PLACEHOLDER_OPEN}Image data omitted</div>`;

/** Never dump a raw base64 image blob as literal text. */
export function collapseRawBase64(text: string): string {
	return text.includes('image_base64') ? text.replace(RAW_BASE64, PLACEHOLDER) : text;
}

/**
 * Clamp a typewriter reveal length so it never stops inside a complete media
 * markdown token: if `cut` lands mid-token, pull back to the token's start so
 * the media pops in whole (no half-typed URL) once the cursor passes its end.
 * Only complete, embeddable media tokens are clamped — plain links type out
 * normally.
 */
export function clampRevealToMediaBoundary(text: string, cut: number): number {
	MEDIA_TOKEN.lastIndex = 0;
	let m: RegExpExecArray | null;
	while ((m = MEDIA_TOKEN.exec(text)) !== null) {
		const start = m.index;
		if (start >= cut) break; // token starts at/after the cut — not revealed yet
		const end = start + m[0].length;
		if (cut < end) {
			// Cut straddles this token. Clamp only if it is embeddable media.
			const urlMatch = m[0].match(/\(([^)\s]+)\)/);
			if (urlMatch && (m[0].startsWith('!') ? imageEmbedKind : classifyMediaUrl)(urlMatch[1])) return start;
			break;
		}
	}
	return cut;
}
