/**
 * Text the app or a model put into a message the user sends: an accepted reply
 * suggestion, a terminal selection, a starter, a marked page element, a diff.
 * The user may send it as it is, edit it, or unsend it and send it again, so
 * where it came from cannot travel with the draft. This remembers the text
 * itself, and a send leaves it out of what it calls the user's own words
 * (`owner_words`, read by the memory learner). When unsure, text is not theirs.
 *
 * Kept over a reload, like the drafts that may hold it.
 */
const KEY = 'aih-app-written';
const MAX_CHUNKS = 600;
const MAX_CHARS = 120_000;
/** Shorter text is matched only at the start of a line: "Yes" is in many words. */
const ANYWHERE = 12;

let chunks: string[] | null = null;

const clean = (line: string) => line.replace(/\s+/g, ' ').trim();
const linesOf = (text: string) => text.split('\n').map(clean).filter(Boolean);

function load(): string[] {
	if (chunks) return chunks;
	try {
		const saved: unknown = JSON.parse(localStorage.getItem(KEY) ?? '[]');
		chunks = Array.isArray(saved) ? saved.filter((c): c is string => typeof c === 'string') : [];
	} catch {
		chunks = [];
	}
	return chunks;
}

/** `line` without `chunk`, as the pieces around it. */
function without(line: string, chunk: string): string[] {
	if (chunk.length >= ANYWHERE) return line.split(chunk);
	if (!line.startsWith(chunk)) return [line];
	const rest = line.slice(chunk.length);
	return /^[\p{L}\p{N}]/u.test(rest) && /[\p{L}\p{N}]$/u.test(chunk) ? [line] : [rest];
}

/** `line` without what it shares with a much alike `chunk`, for an edited copy. */
function withoutEdited(line: string, chunk: string): string {
	const most = Math.min(line.length, chunk.length);
	let start = 0;
	while (start < most && line[start] === chunk[start]) start++;
	let end = 0;
	while (end < most - start && line[line.length - 1 - end] === chunk[chunk.length - 1 - end]) end++;
	return start + end >= ANYWHERE && (start + end) * 2 >= chunk.length ? line.slice(start, line.length - end) : line;
}

/** Remember `text` as the app's, but for `typed`, the part the user wrote in it. */
export function noteAppWritten(text: string, typed = ''): void {
	const own = linesOf(typed).sort((a, b) => b.length - a.length);
	// What the user wrote is a whole line, or ends one ("- request: shorter").
	const added = linesOf(text)
		.map(line => clean(line.slice(0, line.length - (own.find(words => line.endsWith(words))?.length ?? 0))))
		.filter(part => part.length > 1 && /[\p{L}\p{N}]/u.test(part));
	if (!added.length) return;
	const next = [...new Set([...added.reverse(), ...load()])].slice(0, MAX_CHUNKS);
	let size = 0;
	chunks = next.filter(chunk => (size += chunk.length) <= MAX_CHARS);
	try {
		localStorage.setItem(KEY, JSON.stringify(chunks));
	} catch {
		// Storage is full or refused: this page still knows.
	}
}

/** What the user wrote in `prompt`: undefined for all of it, '' for none. */
export function typedPart(prompt: string): string | undefined {
	const known = [...load()].sort((a, b) => b.length - a.length);
	if (!known.length) return undefined;
	let changed = false;
	const left = linesOf(prompt).flatMap(line => {
		let parts = [line];
		for (const chunk of known) parts = parts.flatMap(part => without(part, chunk)).map(clean).filter(Boolean);
		if (parts.length === 1 && parts[0] === line) {
			for (const chunk of known) {
				const rest = clean(withoutEdited(line, chunk));
				if (rest !== line) { parts = [rest]; break; }
			}
		}
		if (parts.length !== 1 || parts[0] !== line) changed = true;
		return parts.filter(part => /[\p{L}\p{N}]/u.test(part));
	});
	return changed ? left.join('\n') : undefined;
}

/** Forget everything (tests). */
export function resetAppWritten(): void {
	chunks = null;
	try { localStorage.removeItem(KEY); } catch { /* nothing kept */ }
}
