/** Spotlight rows: readable snippets, one row per place, no repeated labels. */
import { describe, expect, it, vi } from 'vitest';
const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get } }));
vi.mock('$lib/api/sessions', () => ({ searchSessionsPaginated: vi.fn() }));
import { chatSnippet, createSearchSources, dropStrayBold, findMatch, mergeSameTargets, placeOf, searchPages, settingsResults, wordSnippet, type SearchGroup } from './search';
import { buildIndex, query } from '$lib/settings/search';

/** What the server's native chat match sends: 60 characters before the first match, 240 in all (`sessions.py`). */
function serverWindow(content: string, q: string): string {
	const p = content.toLowerCase().indexOf(q.toLowerCase());
	const start = Math.max(0, p - 60);
	return content.slice(start, start + 240);
}

/** Whether `piece` sits in `text` between words at both ends. */
function wholeWords(text: string, piece: string): boolean {
	const at = text.indexOf(piece);
	const end = at + piece.length;
	return at >= 0 && (at === 0 || /\s/.test(text[at - 1])) && (end === text.length || /[\s.,;:!?)]/.test(text[end]));
}

const LONG_ANSWER = [
	'Here is a long answer for write a long explanation.',
	'',
	'### 1. About the request path',
	'',
	'This paragraph exists to make the transcript long enough to scroll. It talks about the **request path** in plain words, repeats a few ideas, and wraps across several lines with `inline code` and a [link](https://example.com/docs).',
	'',
	'| Column | Value |',
	'| --- | --- |',
	'| request path | /api/v1/sessions |',
	'',
	'```sh',
	'curl https://example.com/api',
	'```'
].join('\n');

describe('chatSnippet', () => {
	it('turns a raw Markdown window into plain text cut between words', () => {
		const raw = serverWindow(LONG_ANSWER, 'request path');
		// The window starts mid-word and holds a heading mark: what the palette showed.
		expect(raw).toMatch(/^[a-z]/);
		expect(raw).toContain('### 1.');
		const snippet = chatSnippet(raw, 'request path');
		expect(snippet).not.toMatch(/[#*`|[\]]/);
		expect(snippet).toContain('request path');
		expect(snippet.startsWith('…') && snippet.endsWith('…')).toBe(true);
		const body = snippet.slice(1, -1);
		const plain = 'Here is a long answer for write a long explanation. 1. About the request path This paragraph exists to make the transcript long enough to scroll. It talks about the request path in plain words, repeats a few ideas, and wraps across several lines with inline code and a link.';
		expect(wholeWords(plain, body)).toBe(true);
	});

	it('drops the lone half of a pair the window cut', () => {
		const message = `${'Background text that runs on for a while before anything matters. '.repeat(2)}**This whole passage is bold and long enough to cut, then the unique needle** and rest.`;
		const raw = serverWindow(message, 'unique needle');
		// The opening ** fell before the window; only the closing one is left.
		expect(raw.match(/\*\*/g)).toHaveLength(1);
		const snippet = chatSnippet(raw, 'unique needle');
		expect(snippet).toContain('unique needle and rest.');
		expect(snippet).not.toContain('*');
	});

	it('never changes the searched-for text', () => {
		const message = `${'The repository layout notes ran on for a good while first. '.repeat(2)}Use **/src or **/tests.`;
		const snippet = chatSnippet(serverWindow(message, '**/tests'), '**/tests');
		expect(snippet).toContain('**/tests.');
		expect(dropStrayBold('Use **/src or **/tests', '**/TESTS')).toBe('Use /src or **/tests');
		// Without a match every leftover mark goes, as chat rows always did.
		expect(dropStrayBold('needle** and **more', 'absent')).toBe('needle and more');
	});

	it('finds the match by offsets in the text itself, whatever lower-casing does', () => {
		expect(chatSnippet('İstanbul and İzmir: use `**/tests`.', '**/tests')).toBe('İstanbul and İzmir: use **/tests.');
		expect(findMatch('İİ needle', 'NEEDLE')).toEqual({ index: 3, length: 6 });
		// The query is literal text, not a pattern.
		expect(findMatch('axb a.b', 'a.b')).toEqual({ index: 4, length: 3 });
		// Lower-casing, not case folding: a final sigma is not the hit for σ.
		const note = `${'Ο τελικός τύπος. '.repeat(15)}σ = 5.`;
		expect(findMatch(note, 'σ')).toEqual({ index: note.indexOf('σ = 5'), length: 1 });
		expect(findMatch('ΣΤΟ', 'σ')).toEqual({ index: 0, length: 1 });
		// A query ending in capital sigma finds the same word written in capitals.
		const heading = `${'Μια εισαγωγή που δεν λέει τίποτα. '.repeat(9)}ΤΥΠΟΣ`;
		expect(findMatch(heading, 'ΤΥΠΟΣ')).toEqual({ index: heading.indexOf('ΤΥΠΟΣ'), length: 5 });
		expect(findMatch(heading, 'τύπος')).toBeNull();
		expect(findMatch('ΤΥΠΟΣ', 'τυπος')).toEqual({ index: 0, length: 5 });
	});
});

describe('wordSnippet', () => {
	const text = 'Endpoints for owner sign-in, local installation setup and development-tool authentication. Local setup and owner access On the desktop app and a native install, requests from the same machine get owner access.';
	it('cuts between words and keeps the match', () => {
		const snippet = wordSnippet(text, 'requests', { radius: 30 });
		expect(snippet).toContain('requests');
		expect(snippet.startsWith('…') && snippet.endsWith('…')).toBe(true);
		expect(wholeWords(text, snippet.slice(1, -1))).toBe(true);
	});
});

describe('Settings rows', () => {
	it('list Hooks once from the real Settings index', () => {
		const rows = settingsResults('hooks', buildIndex({ desktopApp: false }), query, vi.fn());
		expect(rows.filter((r) => r.label === 'Hooks')).toHaveLength(1);
		expect(rows.map((r) => r.description)).not.toContain('Hooks, Hooks');
		// The kept row opens the Hooks category.
		expect(rows.find((r) => r.label === 'Hooks')?.setting?.category).toBe('hooks');
	});
});

describe('mergeSameTargets', () => {
	const settings = (hint: string) => settingsResults(hint, buildIndex({ desktopApp: false }), query, vi.fn());
	const page = (view: string) => searchPages.find((p) => p.view === view)!;

	it('drops the App pages twin of a Settings category, wherever it is listed', () => {
		const groups: SearchGroup[] = [
			{ id: 'settings', label: 'Settings', items: settings('hooks') },
			{ id: 'pages', label: 'App pages', items: [page('hooks'), page('automations')] },
			{ id: 'docs', label: 'Documentation', items: [{ id: 'features/hooks', itemId: 'features/hooks', label: 'Hooks', view: 'docs' }] }
		];
		const [s, pages, docs] = mergeSameTargets(groups);
		expect(s.items).toBe(groups[0].items);
		expect(pages.items.map((i) => i.id)).toEqual(['page:automations']);
		// The guide opens Documentation, another place: kept.
		expect(docs.items).toHaveLength(1);
	});

	it('keeps different names on one page, actions, and different chats', () => {
		const target = { category: 'providers' as const };
		const items = [
			{ id: 'a', label: 'Providers', setting: target },
			{ id: 'b', label: 'Claude API key', setting: { ...target, anchor: 'providers.claude' } },
			{ id: 'c', label: 'New conversation', action: () => {} },
			{ id: 'd', label: 'New conversation', action: () => {} }
		];
		expect(mergeSameTargets([{ id: 'x', label: 'X', items }])[0].items).toHaveLength(4);
		expect(placeOf({ id: 's1', label: 'Chat', session: { id: 's1' } as never })).not.toBe(placeOf({ id: 's2', label: 'Chat', session: { id: 's2' } as never }));
	});
});

describe('note excerpts', () => {
	it('are plain text cut between words', async () => {
		const content = `# Plans\n\n${'Some earlier text about other things. '.repeat(4)}The **orchid** needs [water](https://example.com) weekly. ${'More later text follows here. '.repeat(5)}`;
		mocks.get.mockResolvedValue([{ id: 'n', title: 'Plans', content }]);
		const notes = createSearchSources().find((s) => s.id === 'notes')!;
		const [row] = await notes.load('orchid');
		expect(row.description).toContain('The orchid needs water weekly.');
		expect(row.description).not.toMatch(/[#*[\]]/);
		expect(row.description!.startsWith('…') && row.description!.endsWith('…')).toBe(true);
	});
});
