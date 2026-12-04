import type { ChatMessage } from '$lib/stores/types';
import { agentDelivery } from './agent-delivery';

/** A steer has no independent checkpoint. Legacy normal prompts retain content resolution. */
export function canRewindUserMessage(message: ChatMessage, earlierPromptInTurn = false): boolean {
	if (message.role !== 'user' || message.type === 'command' || agentDelivery(message)) return false;
	if (message.metadata?.not_sent) return true; // row-only restore, not a model checkpoint
	if (message.checkpointBacked === false) return false;
	if (message.checkpointBacked === true || message.jsonlUuid) return true;
	return !earlierPromptInTurn;
}

/** A stretch of a user message: its words, or an upload the send recorded. */
export type UploadMentionPart = string | { path: string };

/** Cut `@path` mentions of the recorded uploads out of `text`, keeping their place. */
export function splitUploadMentions(text: string, uploadPaths: string[]): UploadMentionPart[] {
	const paths = [...new Set(uploadPaths.filter(Boolean))].sort((a, b) => b.length - a.length);
	const parts: UploadMentionPart[] = [];
	let offset = 0;
	while (offset < text.length) {
		let at = -1;
		let path = '';
		for (const candidate of paths) {
			const index = text.indexOf('@' + candidate, offset);
			if (index !== -1 && (at === -1 || index < at)) { at = index; path = candidate; }
		}
		if (at === -1) { parts.push(text.slice(offset)); break; }
		if (at > offset) parts.push(text.slice(offset, at));
		parts.push({ path });
		offset = at + path.length + 1;
	}
	return parts;
}

// Python's str.strip() whitespace (str.isspace), so a title trims exactly as
// the server's does; JS trim() differs (\ufeff in, \x1c-\x1f and \x85 out).
const PY_SPACE = '\\t\\n\\x0b\\x0c\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const PY_STRIP = new RegExp(`^[${PY_SPACE}]+|[${PY_SPACE}]+$`, 'g');
const pyStrip = (text: string): string => text.replace(PY_STRIP, '');

/** `_cut_known_references`: the prompt with its attachments' `@path`
 *  mentions cut out, the spaces they leave folded; the prompt itself when it
 *  mentions none, '' when it is only attachments. */
function cutKnownReferences(prompt: string, uploadPaths: readonly string[]): string {
	const parts = splitUploadMentions(prompt, [...uploadPaths]);
	if (!parts.some(part => typeof part !== 'string')) return prompt;
	return pyStrip(parts
		.map(part => typeof part === 'string' ? part : ' ')
		.join('')
		.replace(/[ \t]{2,}/g, ' ')
		.replace(/[ \t]*\n[ \t]*/g, '\n'));
}

/** `_attachment_names`: the file names of the attachments a prompt mentions,
 *  in order, once each. */
function attachmentNames(prompt: string, uploadPaths: readonly string[]): string {
	const names = splitUploadMentions(prompt, [...uploadPaths])
		.flatMap(part => typeof part === 'string' ? [] : [uploadFileName(part.path)]);
	return [...new Set(names)].join(', ');
}

/**
 * The typed words of a prompt: its attachments' `@path` mentions cut out
 * wherever they sit (#1654). An automatic branch name is named from these;
 * empty when the prompt is only attachments.
 */
export function typedWords(prompt: string, uploadPaths: readonly string[] | undefined): string {
	return pyStrip(cutKnownReferences(prompt, uploadPaths ?? []));
}

// Port of `plain_title_text` in `app/core/session_title.py`: the Markdown
// markers a title drops (line-start quote, list and heading markers, in that
// order; fences; bold, *italic*, strike, code and links). Code keeps its
// contents exactly as typed. Underscore emphasis stays.
const FENCED_CODE = /^[ \t]*(?<fence>`{3,}|~{3,})[^`\r\n]*(?:\r?\n|(?![\s\S]))(?<code>[\s\S]*?)(?:(?:\r?\n)?^[ \t]*\k<fence>[ \t]*(?=\r?\n|(?![\s\S]))|(?![\s\S]))/gm;
const INLINE_CODE = /(`+)([^`\n]+?)\1/g;
const QUOTE = /^[ \t]{0,3}(?:>[ \t]?)+/gm;
const DEST_TITLE = String.raw`(?:[ \t]+"[^"\n]*")?`;
const LINK_DEST = String.raw`\((?:<[^<>\n]*>|(?:[^()\s]|\([^()\s]*\))*)${DEST_TITLE}\)`;
const IMAGE_DEST = String.raw`\((?:<[^<>\n]*>${DEST_TITLE}|(?:[^()\n]|\([^()\n]*\))*)\)`;
const MD_TITLE_RULES: ReadonlyArray<[RegExp, string]> = [
	[/^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+/gm, ''],
	[/^[ \t]{0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/gm, '$1'],
	[new RegExp(String.raw`!\[([^\]\n]*)\]` + IMAGE_DEST, 'g'), '$1'],
	[new RegExp(String.raw`\[([^\]\n]+)\]` + LINK_DEST, 'g'), '$1'],
	[/\*\*(?=\S)([^\n]*?\S)\*\*/g, '$1'],
	[/~~(?=\S)([^\n]*?\S)~~/g, '$1'],
	[/(?<![A-Za-z0-9_*])\*(?=[^\s*])([^\n*]*?[^\s*])\*(?![A-Za-z0-9_*])/g, '$1'],
];
const PARKED = /(\d+)/g;

function plainTitleText(text: string): string {
	const parked: string[] = [];
	const park = (code: string): string => `${parked.push(code) - 1}`;
	const fenced = (...match: unknown[]): string => park((match[match.length - 1] as { code: string }).code);
	let out = text;
	if (!out.includes('')) {
		// Fences, then quote markers outside them, then the fences a quote held.
		out = out
			.replace(FENCED_CODE, fenced)
			.replace(QUOTE, '')
			.replace(FENCED_CODE, fenced)
			.replace(INLINE_CODE, (_all, _ticks, code: string) => park(code));
	} else {
		out = out.replace(QUOTE, '');
	}
	out = MD_TITLE_RULES.reduce((acc, [pattern, replacement]) => acc.replace(pattern, replacement), out);
	// Parked code can hold an earlier placeholder (a quoted fence that runs on
	// past an unquoted one), so restore until none is left. Each holds only
	// lower numbers, so this ends.
	while (parked.length && out.search(PARKED) !== -1) {
		out = out.replace(PARKED, (_all, index: string) => parked[Number(index)]);
	}
	return out;
}

/** Plain text, unless the markers were all there was ("```"). */
function plainOrTyped(text: string): string {
	const plain = plainTitleText(text);
	return plain.trim() ? plain : text;
}

/**
 * A first message's chat title. A port of the server's `derive_session_title`
 * (`app/core/session_title.py`, the definition) for a caller that knows the
 * message's attachments, which the composer always does: the attachments'
 * references cut out (their file names when that leaves nothing), then cut to
 * `maxChars` code points at the last space, with '...'. Both suites assert the
 * same final strings from `attachment-title-cases.json`.
 */
export function deriveSessionTitle(prompt: string, uploadPaths: readonly string[] | undefined, maxChars = 100): string {
	const known = uploadPaths ?? [];
	// Only attachments: titled by their file names, never read as Markdown.
	const typed = cutKnownReferences(prompt, known);
	const body = [...(typed ? plainOrTyped(typed) : attachmentNames(prompt, known))];
	let title = pyStrip(body.slice(0, maxChars).join(''));
	if (body.length > maxChars) {
		const space = title.lastIndexOf(' ');
		title = (space === -1 ? title : title.slice(0, space)) + '...';
	}
	return title;
}

/** What a sent bubble shows: words with chips in place, then any upload never mentioned. */
export function userBubbleParts(content: string, uploadPaths: string[]): UploadMentionPart[] {
	if (!uploadPaths.length) return [content];
	const parts = splitUploadMentions(content, uploadPaths);
	const shown = new Set(parts.flatMap(part => typeof part === 'string' ? [] : [part.path]));
	return [...parts, ...[...new Set(uploadPaths.filter(Boolean))].filter(path => !shown.has(path)).map(path => ({ path }))];
}

export const uploadFileName = (path: string): string => path.split(/[/\\]/).pop() || 'attachment';

export const MAX_COLLAPSED_USER_MESSAGE_LINES = 8;
export const MAX_COLLAPSED_USER_MESSAGE_LENGTH = 600;

/** T3-style guard: only genuinely long prompts get disclosure chrome. */
export function shouldCollapseUserMessage(content: string): boolean {
	if (!content.trim()) return false;
	return (
		content.length > MAX_COLLAPSED_USER_MESSAGE_LENGTH ||
		content.split('\n').length > MAX_COLLAPSED_USER_MESSAGE_LINES
	);
}
