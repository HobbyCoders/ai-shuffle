/**
 * Text the app or a model put into a message the user sends: an accepted reply
 * suggestion, a terminal selection, a starter, a marked page element, a diff.
 * The user may send it as it is, edit it, or unsend it and send it again, so
 * where it came from cannot travel with the draft. This remembers fingerprints
 * of its words, never the text, and a send leaves out of what it calls the
 * user's own words (`owner_words`, read by the memory learner) every line that
 * holds some of it. A whole line: what is left of a half line can say the
 * opposite of what was meant. When unsure, a line is not the user's.
 *
 * Kept over a reload, like the drafts that may hold it, and dropped with them
 * when the account changes (`bindSessionOwner`).
 */
const KEY = 'aih-app-written';
const DAY = 86_400_000;
const KEEP_FOR = 7 * DAY;
const MAX_MARKS = 40_000;
/** Words in a row that make text the app's. */
const RUN = 3;

interface Insertion {
	at: number;
	marks: number[];
	/** Too long to keep whole: until it is a day old, nothing counts as typed. */
	cut?: boolean;
}

let insertions: Insertion[] = [];

/** Words, or single characters in scripts written without spaces. */
const wordsOf = (line: string) =>
	line.toLowerCase().match(/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Thai}]|[\p{L}\p{N}]+/gu) ?? [];

/** FNV-1a. */
function mark(words: string[]): number {
	let hash = 0x811c9dc5;
	for (const char of words.join(' ')) hash = Math.imul(hash ^ char.codePointAt(0)!, 0x01000193);
	return hash >>> 0;
}

function runs(words: string[], length: number): number[] {
	const found: number[] = [];
	for (let i = 0; i + length <= words.length; i++) found.push(mark(words.slice(i, i + length)));
	return found;
}

/** What is remembered of a line: each run of words, or a shorter line whole. */
const marksOf = (words: string[]) => (words.length ? runs(words, Math.min(RUN, words.length)) : []);

function saved(): Insertion[] {
	try {
		const value: unknown = JSON.parse(localStorage.getItem(KEY) ?? '[]');
		return Array.isArray(value) ? value.filter((i): i is Insertion => typeof i?.at === 'number' && Array.isArray(i.marks)) : [];
	} catch {
		return [];
	}
}

/** What this page and the browser's other tabs remember, newest first. */
function known(): Insertion[] {
	const since = Date.now() - KEEP_FOR;
	const all = new Map<string, Insertion>();
	// This page's own last: it holds an insertion whole that storage cut.
	for (const i of [...saved(), ...insertions]) if (i.at > since) all.set(`${i.at}:${i.marks[0]}`, i);
	return [...all.values()].sort((a, b) => b.at - a.at);
}

/** Remember `text` as the app's, but for `typed` where the user's words end it. */
export function noteAppWritten(text: string, typed = ''): void {
	const own = typed.trim();
	const given = own && text.trimEnd().endsWith(own) ? text.trimEnd().slice(0, -own.length) : text;
	const marks = [...new Set(given.split('\n').flatMap(line => marksOf(wordsOf(line))))];
	if (!marks.length) return;
	const same = (i: Insertion) => i.marks.length === marks.length && i.marks.every((m, n) => m === marks[n]);
	insertions = [{ at: Date.now(), marks }, ...known().filter(i => !same(i))];
	let room = MAX_MARKS;
	const kept = insertions.flatMap((i, n) => {
		const fits = i.marks.length <= room;
		// Only the newest is cut to fit; an older one that does not fit goes whole.
		const keep = fits ? i : n === 0 ? { ...i, marks: i.marks.slice(0, room), cut: true } : null;
		room -= keep?.marks.length ?? 0;
		return keep ? [keep] : [];
	});
	try {
		localStorage.setItem(KEY, JSON.stringify(kept));
	} catch {
		// Storage is full or refused: this page still knows.
	}
}

/** What the user wrote in `prompt`: undefined for all of it, '' for none. */
export function typedPart(prompt: string): string | undefined {
	const all = known();
	if (!all.length) return undefined;
	if (all.some(i => i.cut && i.at > Date.now() - DAY)) return '';
	const marks = new Set(all.flatMap(i => i.marks));
	// Lines without words (a code fence, a blank one) say nothing either way.
	const lines = prompt.split('\n').filter(line => wordsOf(line).length);
	const typed = lines.filter(line => {
		const words = wordsOf(line);
		// Two words in a row count when the app's line was just those; one word only as the whole line.
		return ![...runs(words, RUN), ...runs(words, 2), ...(words.length === 1 ? runs(words, 1) : [])].some(m => marks.has(m));
	});
	return typed.length === lines.length ? undefined : typed.map(line => line.trim()).join('\n');
}

/** Forget everything: the account changed. */
export function resetAppWritten(): void {
	insertions = [];
	try { localStorage.removeItem(KEY); } catch { /* nothing kept */ }
}
