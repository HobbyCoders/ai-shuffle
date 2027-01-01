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

/** Each fingerprint and when it was last seen. */
type Marks = Map<number, number>;

/** What is stored: marks by time, and when a page last left out recent marks. */
interface Saved {
	marks: number[][];
	cut?: { at: number; page: string };
}

/** Whose cut it was: the page that made it still knows all of its marks. */
const page = Math.random().toString(36).slice(2);
let here: Marks = new Map();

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

function saved(): Saved {
	try {
		const value: Partial<Saved> | null = JSON.parse(localStorage.getItem(KEY) ?? 'null');
		if (Array.isArray(value?.marks)) return { marks: value.marks.filter(Array.isArray), cut: value.cut };
	} catch { /* unreadable: nothing known */ }
	return { marks: [] };
}

/** What this page and the browser's other tabs remember. */
function known(): Marks {
	const since = Date.now() - KEEP_FOR;
	const all: Marks = new Map();
	const add = (mark: number, at: number) => { if (at > since && at > (all.get(mark) ?? 0)) all.set(mark, at); };
	for (const [at, ...marks] of saved().marks) for (const m of marks) add(m, at);
	for (const [m, at] of here) add(m, at);
	return all;
}

/** Whether another page's marks from the last day did not fit in storage. */
function forgot(): boolean {
	const { cut } = saved();
	return !!cut && cut.page !== page && cut.at > Date.now() - DAY;
}

/** `lines` without the ones the user wrote: each once, the last that is exactly it. */
function withoutTyped(lines: string[], typed: string): string[] {
	const left = lines.map(line => line.trim());
	for (const own of typed.split('\n').map(line => line.trim()).filter(Boolean)) {
		const at = left.lastIndexOf(own);
		if (at >= 0) left.splice(at, 1);
	}
	return left;
}

/** Remember `text` as the app's, but for the whole lines of it in `typed`. */
export function noteAppWritten(text: string, typed = ''): void {
	const marks = withoutTyped(text.split('\n'), typed).flatMap(line => marksOf(wordsOf(line)));
	if (!marks.length) return;
	here = known();
	for (const m of marks) here.set(m, Date.now());
	const newest = [...here].sort((a, b) => b[1] - a[1]);
	const times = new Map<number, number[]>();
	for (const [m, at] of newest.slice(0, MAX_MARKS)) {
		const found = times.get(at);
		if (found) found.push(m);
		else times.set(at, [m]);
	}
	const lost = newest[MAX_MARKS]?.[1] ?? 0;
	let { cut } = saved();
	// Over another page's cut, no page knows everything that was left out.
	if (lost > Date.now() - DAY) cut = forgot() ? { at: Math.max(lost, cut!.at), page: '' } : { at: lost, page };
	try {
		localStorage.setItem(KEY, JSON.stringify({ marks: [...times].map(([at, found]) => [at, ...found]), cut }));
	} catch {
		// Storage is full or refused: this page still knows.
	}
}

/** What the user wrote in `prompt`: undefined for all of it, '' for none. */
export function typedPart(prompt: string): string | undefined {
	if (forgot()) return '';
	const marks = known();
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
	here = new Map();
	try { localStorage.removeItem(KEY); } catch { /* nothing kept */ }
}
