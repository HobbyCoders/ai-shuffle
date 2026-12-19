import type { ChatMessage } from '$lib/stores/types';
import { marked, type Token } from 'marked';
import {
	embedKind,
	mayHoldMediaEmbed,
	resolveMediaUrl,
	toolResultMedia,
	type MediaKind,
	type ToolResultMediaItem
} from './media';
import { stripUntrustedFence } from './untrusted-fence';

export interface GalleryMedia {
	kind: 'image' | 'video';
	src: string;
	label: string;
}

// Svelte bindings don't pass through the markdown sanitizer. Reject active URLs
// before they reach either the gallery or its download link.
export function safeMediaSource(src: string): boolean {
	return /^(?:https?:\/\/|blob:|data:(?:image|video)\/|\/(?!\/))/i.test(src);
}

/**
 * `kind` is null for a markdown image whose URL names no media kind: the
 * markdown renderer still draws it as a picture, so a tool row must count it
 * as shown, but it only joins the gallery through the tool row that made it.
 */
type ProseEmbed = readonly [kind: MediaKind | null, src: string, label: string];

/**
 * Media embeds of one finished prose row, before URL resolution. Lexing is the
 * expensive part and depends only on the text, so it runs once per content
 * string: a transcript rebuild re-reads every settled answer, and re-lexing all
 * of history there cost a long session ~1,000 lexer calls per update (#1282).
 * Keyed by the content string itself; the bound keeps a long session's history
 * resident while dropping the oldest entries first.
 */
const proseEmbeds = new Map<string, readonly ProseEmbed[]>();
const PROSE_EMBED_CACHE_MAX = 4000;
const NO_EMBEDS: readonly ProseEmbed[] = [];

/**
 * The image and link tokens the chat renderer draws, each read from its own
 * href by the renderer's classifier (`embedKind`). The walk enters exactly the
 * children the renderer renders: code has none, an image's alt text renders as
 * plain text, and a media link becomes a player that replaces its whole label,
 * so none of those is entered. marked's own walkTokens concatenates arrays per
 * token, which is quadratic on a long reply.
 */
function collectEmbeds(tokens: readonly Token[], embeds: ProseEmbed[]): void {
	for (const token of tokens) {
		if (token.type === 'image' || token.type === 'link') {
			const kind = embedKind(token.type, token.href);
			// Audio is kept here so a tool row can tell its clip is already in
			// the reply; the gallery itself takes only images and video.
			if (kind || token.type === 'image') {
				embeds.push([kind, token.href, token.text ?? '']);
				continue;
			}
		}
		if (token.type === 'table') {
			for (const cell of token.header) collectEmbeds(cell.tokens, embeds);
			for (const row of token.rows) for (const cell of row) collectEmbeds(cell.tokens, embeds);
		} else if (token.type === 'list') {
			collectEmbeds(token.items, embeds);
		} else if ('tokens' in token && token.tokens) {
			collectEmbeds(token.tokens, embeds);
		}
	}
}

/** Number of `marked.lexer` calls `embedsOf` has made (for the perf ratchet). */
export let proseEmbedLexCount = 0;

function embedsOf(content: string): readonly ProseEmbed[] {
	// A long chat's cold open reads every settled answer here; lexing all of them
	// cost a phone ~2.4 s. Text that cannot embed anything skips the lexer and,
	// like a plain tool result, stays out of the cache.
	if (!mayHoldMediaEmbed(content)) return NO_EMBEDS;
	const cached = proseEmbeds.get(content);
	if (cached) return cached;
	const embeds: ProseEmbed[] = [];
	proseEmbedLexCount++;
	collectEmbeds(marked.lexer(content), embeds);
	return remember(proseEmbeds, content, embeds.length ? embeds : NO_EMBEDS);
}

function remember<T>(cache: Map<string, T>, key: string, value: T): T {
	if (cache.size >= PROSE_EMBED_CACHE_MAX) {
		const oldest = cache.keys().next().value;
		if (oldest !== undefined) cache.delete(oldest);
	}
	cache.set(key, value);
	return value;
}

const isProse = (message: ChatMessage) =>
	message.role === 'assistant' && (message.type === 'text' || !message.type) && !!message.content;

/**
 * Resolved sources of every media embed in finished assistant prose: what the
 * reply already shows, so a tool row does not show the same picture again.
 */
export function proseMediaSources(messages: readonly ChatMessage[], sessionId?: string | null): Set<string> {
	const sources = new Set<string>();
	for (const message of messages) {
		if (message.streaming || !isProse(message)) continue;
		for (const [, src] of embedsOf(message.content)) sources.add(resolveMediaUrl(src, sessionId));
	}
	return sources;
}

// Parsed per result string, like prose embeds: a transcript rebuild re-reads
// every settled tool row, and most results are not generations at all.
// `toolResultMedia` reads only a JSON object with `success: true` and one of
// these keys, so a result naming neither skips the parse AND the cache: plain
// shell output and file reads must not evict the entries that matter (#792).
const MEDIA_RESULT_KEY = /"(?:(?:video|audio|image|file|model|output)_url|(?:image|audio)_base64|images|outputs)"/;
const toolMediaCache = new Map<string, readonly ToolResultMediaItem[]>();
const NO_MEDIA: readonly ToolResultMediaItem[] = [];

/**
 * What a finished tool call generated (#784): media and files named by a
 * COMPLETED result, unresolved. A running or streaming call, an error, and a
 * refused, skipped, needs-confirmation or choose outcome have none, so they
 * stay text-only rows exactly as before. Same reading as ToolUseMessage.
 */
export function completedToolMedia(message: ChatMessage): readonly ToolResultMediaItem[] {
	if (message.type !== 'tool_use' || message.streaming || !message.toolResult) return NO_MEDIA;
	// Persisted history has used both spellings of a finished call.
	const status = message.toolStatus as string | undefined;
	if (status !== 'complete' && status !== 'completed') return NO_MEDIA;
	const result = message.toolResult;
	if (!result.includes('"success"') || !MEDIA_RESULT_KEY.test(result)) return NO_MEDIA;
	const cached = toolMediaCache.get(result);
	if (cached) return cached;
	const items = toolResultMedia(stripUntrustedFence(result));
	return remember(toolMediaCache, result, items.length ? items : NO_MEDIA);
}

export function galleryMediaForTurn(messages: ChatMessage[], sessionId?: string | null): GalleryMedia[] {
	const found = new Map<string, GalleryMedia>();
	function add(kind: MediaKind | 'file' | null, raw: string, label: string) {
		if (kind !== 'image' && kind !== 'video') return;
		const src = resolveMediaUrl(raw, sessionId);
		if (!safeMediaSource(src) || found.has(src)) return;
		found.set(src, { kind, src, label: label || `${kind === 'image' ? 'Image' : 'Video'} ${found.size + 1}` });
	}
	for (const message of messages) {
		if (message.streaming) continue;
		if (message.type === 'tool_use' && message.toolScreenshot && message.toolStatus !== 'running') {
			add('image', message.toolScreenshot, `Screenshot from ${message.toolName || 'tool'}`);
		}
		// Generated media joins the gallery exactly as a screenshot does (#784).
		for (const item of completedToolMedia(message)) {
			add(item.kind, item.src, item.filename ?? `Generated ${item.kind}`);
		}
		if (isProse(message)) {
			for (const [kind, src, label] of embedsOf(message.content)) add(kind, src, label);
		}
	}
	return found.size > 1 ? [...found.values()] : [];
}

/**
 * The hrefs of `text`'s embeds that the turn's gallery already shows, in
 * order: the chat renderer draws nothing for them (`renderChatMarkdown`'s
 * `hide`). Read from the same cached tokens as the dedupe, so code and an
 * image's alt text are never dropped.
 */
export function galleryHiddenEmbeds(text: string, sources: ReadonlySet<string>, sessionId?: string | null): string[] {
	const hidden = new Set<string>();
	for (const [, src] of embedsOf(text)) if (sources.has(resolveMediaUrl(src, sessionId))) hidden.add(src);
	return [...hidden];
}
