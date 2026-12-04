import { api } from './client';
import { searchSessionsPaginated, type SessionSearchResult } from './sessions';
import type { ViewType } from '$lib/stores/layout.svelte';
import type { SearchItem as SettingsSearchItem, SettingsTarget } from '$lib/settings/types';
import { markdownToPlainText } from '$lib/docs/markdown';

export interface SearchItem {
 id: string;
 label: string;
 description?: string;
 view?: ViewType;
 itemId?: string;
 session?: SessionSearchResult;
 /** The Settings place a Settings hit opens (its `action` opens it). */
 setting?: SettingsTarget;
 action?: () => void;
}
export interface SearchGroup { id: string; label: string; items: SearchItem[]; total?: number; hasMore?: boolean; nextOffset?: number }
interface Named { id: string; name: string; description?: string }
interface Source { id: string; label: string; load: (query: string, offset?: number) => Promise<SearchItem[]>; total?: number; hasMore?: boolean; nextOffset?: number }

export const searchPages: SearchItem[] = [
 ['profile', 'Agents', 'Configure profiles, models, instructions and tools'],
 ['mcp', 'MCP servers', 'Manage configured Model Context Protocol servers'],
 ['plugins', 'Plugins', 'Installed plugins, skills and connectors'],
 ['hooks', 'Hooks', 'Event handlers and command hooks'],
 ['automations', 'Automations', 'Schedules, cron jobs and webhooks'],
 ['notes', 'Notes', 'Saved ideas and notes'],
 ['docs', 'Documentation', 'Guides and API reference'],
 ['project', 'Projects', 'Repositories and project configuration'],
 ['file-browser', 'Files', 'Browse workspace files'],
 ['prs', 'Pull requests', 'Open pull requests, reviews and checks across every project'],
 ['stats', 'Usage statistics', 'Costs, tokens and analytics'],
 ['settings', 'Settings', 'Appearance, voice, providers, default models, plugins, MCP servers, hooks, devices and security']
].map(([view, label, description]) => ({ id: `page:${view}`, view: view as ViewType, label, description }));

/**
 * The Terminal page. Listed only when the worker admits this viewer to
 * terminals (the palette checks), so it is not in `searchPages`.
 */
export const terminalPage: SearchItem = {
 id: 'page:terminal', view: 'terminal', label: 'Terminal',
 description: 'Open a shell on this worker without a chat: sign in to a CLI or finish setup'
};

/** At most this many Settings rows in the palette; the Settings page shows the rest. */
export const SETTINGS_RESULT_LIMIT = 5;

/** The settings search module's query, over an index built once per palette opening. */
export type SettingsQuery = (text: string, index: SettingsSearchItem[]) => SettingsSearchItem[];

/**
 * Settings hits as palette rows. The index is the Settings page's own (so it
 * carries the same platform filtering: desktop-app rows only in the desktop
 * app), and each row opens the exact setting through `open`.
 */
export function settingsResults(
	text: string,
	index: SettingsSearchItem[],
	query: SettingsQuery,
	open: (target: SettingsTarget) => void
): SearchItem[] {
	if (!text.trim() || !index.length) return [];
	const rows: SearchItem[] = query(text, index).map(hit => ({
		id: `setting:${hit.title}\u0000${hit.where}`,
		label: hit.title,
		description: tidyWhere(hit.title, hit.where),
		setting: hit.target,
		action: () => open(hit.target)
	}));
	// Merged before the limit, so a duplicate doesn't take a slot.
	return mergeSameTargets([{ id: 'settings', label: 'Settings', items: rows }])[0].items.slice(0, SETTINGS_RESULT_LIMIT);
}

/**
 * A Settings breadcrumb without repeats: "Hooks, Hooks" (a category whose
 * section has its name) reads "Hooks", and a breadcrumb that only repeats the
 * row's own title is dropped, so a row never reads "Hooks — Hooks, Hooks".
 */
export function tidyWhere(title: string, where: string): string | undefined {
	const parts: string[] = [];
	for (const part of where.split(',').map(p => p.trim()).filter(Boolean)) {
		if (parts.at(-1)?.toLowerCase() !== part.toLowerCase()) parts.push(part);
	}
	if (parts.every(part => part.toLowerCase() === title.trim().toLowerCase())) return undefined;
	return parts.join(', ');
}

/** Settings views that now open a Settings category (see `settingsTargetForView`). */
const SETTINGS_VIEWS = new Set<string>(['plugins', 'mcp', 'hooks']);
const KNOWN_PLUGIN_ITEMS = new Set(['explore', 'sources', 'projects']);

/**
 * Where a row takes you, or undefined for an action that opens nothing
 * nameable. Settings hits and the views that now live in Settings (Hooks, MCP
 * servers, Plugins) share one form, so the Hooks page and the Settings
 * category Hooks are the same place. The anchor a Settings hit scrolls to is
 * left out: the same name on the same page is the same thing to the reader.
 */
export function placeOf(item: SearchItem): string | undefined {
	if (item.session) return `session:${item.session.id}`;
	if (item.setting) return `settings:${item.setting.category}:${item.setting.item ?? ''}:${item.setting.tab ?? ''}`;
	if (!item.view) return undefined;
	if (item.view === 'settings') return 'settings:::';
	if (SETTINGS_VIEWS.has(item.view)) {
		let entry = item.itemId ?? '';
		// As `pluginsSettingsTarget` names a plugin's Settings item.
		if (item.view === 'plugins' && entry && !entry.startsWith('connection:') && !entry.startsWith('plugin:') && !KNOWN_PLUGIN_ITEMS.has(entry)) entry = `plugin:${entry}`;
		return `settings:${item.view}:${entry}:`;
	}
	return `view:${item.view}:${item.itemId ?? ''}`;
}

/**
 * One row per place: a later row with the same name that opens the same place
 * as an earlier one is dropped, in its own group or a later one. Only later
 * rows go, so rows already on screen never move when slower groups arrive
 * (#1600). Rows with different names stay even on one page (the Providers
 * category and its "Claude API key" row are two things).
 */
export function mergeSameTargets(groups: SearchGroup[]): SearchGroup[] {
	const seen = new Set<string>();
	return groups.map(group => {
		const items = group.items.filter(item => {
			const place = placeOf(item);
			if (!place) return true;
			const key = `${item.label.trim().toLowerCase()}\u0000${place}`;
			if (seen.has(key)) return false;
			seen.add(key);
			return true;
		});
		return items.length === group.items.length ? group : { ...group, items };
	});
}

export function matches(item: SearchItem, query: string): boolean {
 const text = `${item.label} ${item.description ?? ''}`.toLowerCase();
 return query.toLowerCase().split(/\s+/).every(term => text.includes(term));
}

const WORD_CHAR = /[\p{L}\p{N}_]/u;

/**
 * About `radius` characters of plain `text` either side of the query's first
 * occurrence (else its first word's, else the start), cut only between words,
 * with "…" where text was left out. `cutStart` and `cutEnd` say the text is
 * itself a piece of something longer, so that edge gets "…" too.
 */
export function wordSnippet(text: string, query: string, { radius = 80, cutStart = false, cutEnd = false } = {}): string {
	const lower = text.toLowerCase();
	const q = query.trim().toLowerCase();
	let at = q ? lower.indexOf(q) : -1;
	let length = q.length;
	if (at < 0) {
		const first = q.split(/\s+/)[0] ?? '';
		at = first ? lower.indexOf(first) : -1;
		length = first.length;
	}
	if (at < 0) { at = 0; length = 0; }
	let start = Math.max(0, at - radius);
	let end = Math.min(text.length, at + length + radius);
	const midWord = (i: number) => i > 0 && i < text.length && WORD_CHAR.test(text[i - 1]) && WORD_CHAR.test(text[i]);
	if (start > 0 && start < at && midWord(start)) {
		const space = text.slice(start, at).search(/\s/);
		start = space === -1 ? at : start + space + 1;
	}
	if (end < text.length && end > at + length && midWord(end)) {
		const tail = text.slice(at + length, end);
		const space = Math.max(tail.lastIndexOf(' '), tail.lastIndexOf('\n'), tail.lastIndexOf('\t'));
		end = space === -1 ? at + length : at + length + space;
	}
	const body = text.slice(start, end).trim();
	const left = start > 0 || cutStart;
	const right = end < text.length || cutEnd;
	return `${left && body ? '…' : ''}${body}${right && body ? '…' : ''}`;
}

/** The server's window for a chat match it cuts out of a message (`sessions.py`, native matches). */
const CHAT_SNIPPET_BEFORE = 60;
const CHAT_SNIPPET_LENGTH = 240;

/**
 * A chat match as plain text. The server sends either a highlighted excerpt
 * (whole words, with `<b>` marks) or a raw window of the message's Markdown:
 * the 60 characters before the first match and 240 in all, so it may start or
 * end inside a word. The marks and the Markdown go; a partial word at a cut
 * edge goes too.
 */
export function chatSnippet(raw: string, query: string): string {
	const marked = /<\/?b>/i.test(raw);
	let text = raw.replace(/<\/?b>/gi, '');
	const q = query.trim().toLowerCase();
	const at = q ? text.toLowerCase().indexOf(q) : -1;
	// strpos finds the first match, so it sits at the window's 60th character
	// exactly when the window was cut out of a longer message.
	const cutStart = !marked && at >= CHAT_SNIPPET_BEFORE;
	const cutEnd = !marked && [...text].length >= CHAT_SNIPPET_LENGTH;
	if (cutEnd) {
		const partial = /[\p{L}\p{N}_]+$/u.exec(text);
		if (partial && (at < 0 || partial.index >= at + q.length)) text = text.slice(0, partial.index);
	}
	if (cutStart) {
		// Only a word that ends before the match: a match at the end of a long
		// token (a hash, a path) must survive.
		const partial = /^[\p{L}\p{N}_]+/u.exec(text);
		if (partial && (at < 0 || partial[0].length <= at)) text = text.slice(partial[0].length);
	}
	if (marked || cutStart || cutEnd) {
		// A highlighted excerpt may be cut at either end; where is unknown.
		const edges = marked ? { cutStart: true, cutEnd: true } : { cutStart, cutEnd };
		text = dropOrphanDelimiters(text, { ...edges, query });
	}
	return wordSnippet(markdownToPlainText(text), query, { radius: 110, cutStart, cutEnd });
}

/** Code marks, longest first so a fence isn't read as three code ticks. */
const TICKS: [RegExp, number][] = [[/```/g, 3], [/(?<!`)`(?!`)/g, 1]];
const EMPHASIS: [RegExp, string][] = [[/\*\*/g, '**'], [/__/g, '__'], [/~~/g, '~~']];
const PUNCT = /[\p{P}\p{S}]/u;

type Edges = { cutStart?: boolean; cutEnd?: boolean; query?: string };

/**
 * An excerpt cut out of a message can hold one half of a pair (`needle** and
 * more`), which the Markdown reader then shows as literal text. The message's
 * own marks were whole, so a half can only come from a cut edge: at most the
 * first unpaired closer goes when the start was cut, and at most the last
 * unpaired opener when the end was cut. Anything else unpaired (`2**3`,
 * `DATABASE__HOST`, `4 ** 5`, a path glob) is literal text and stays,
 * and a mark inside the searched-for text is never removed. Emphasis opens and
 * closes by CommonMark's flanking rules; marks inside code are never touched.
 */
export function dropOrphanDelimiters(text: string, edges: Edges = {}): string {
	const q = (edges.query ?? '').trim().toLowerCase();
	// True when removing [at, at+size) would cut into the match.
	const inMatch = (at: number, size: number) => {
		if (!q) return false;
		const m = text.toLowerCase().indexOf(q);
		return m >= 0 && at < m + q.length && at + size > m;
	};
	const remove = (at: number | undefined, size: number) => {
		if (at !== undefined && !inMatch(at, size)) text = text.slice(0, at) + text.slice(at + size);
	};

	for (const [pattern, size] of TICKS) {
		const hits = [...text.matchAll(pattern)].map(m => m.index ?? 0);
		if (hits.length % 2 === 0) continue;
		const first = hits[0];
		const closes = first > 0 ? !/\s/.test(text[first - 1]) : !!edges.cutStart;
		if (edges.cutStart && closes) remove(first, size);
		else if (edges.cutEnd) remove(hits[hits.length - 1], size);
	}

	for (const [pattern, mark] of EMPHASIS) {
		const scanned = text.replace(/(`+)[^`]*?\1/g, m => ' '.repeat(m.length));
		const before = (i: number) => (i > 0 ? text[i - 1] : edges.cutStart ? 'x' : ' ');
		const after = (i: number) => (i + 2 < text.length ? text[i + 2] : edges.cutEnd ? 'x' : ' ');
		const open: { at: number; strict: boolean }[] = [];
		const lone: number[] = [];
		for (const { index: at = 0 } of scanned.matchAll(pattern)) {
			const [b, a] = [before(at), after(at)];
			const space = (c: string) => /\s/.test(c);
			const left = !space(a) && (!PUNCT.test(a) || space(b) || PUNCT.test(b));
			const right = !space(b) && (!PUNCT.test(b) || space(a) || PUNCT.test(a));
			const canOpen = mark === '__' ? left && (!right || PUNCT.test(b)) : left;
			const canClose = mark === '__' ? right && (!left || PUNCT.test(a)) : right;
			if (canClose && open.length) open.pop();
			else if (canOpen) open.push({ at, strict: !canClose });
			else if (canClose) lone.push(at);
		}
		// The later removal first, so the earlier index still holds.
		const opener = open.filter(o => o.strict).at(-1)?.at;
		if (edges.cutEnd) remove(opener, 2);
		if (edges.cutStart) remove(lone[0], 2);
	}
	return text;
}

/** A note's text around the match, as plain text cut between words. */
function excerpt(text: string, query: string): string {
	return wordSnippet(markdownToPlainText(text), query, { radius: 80 });
}

// One registry per palette opening: configuration lists are reused while typing,
// then refreshed on reopen. Only public labels/descriptions enter search results.
export function createSearchSources(projectId?: string): Source[] {
 function configured(id: string, label: string, path: string, view: ViewType): Source {
  let pending: Promise<Named[]> | undefined;
  return { id, label, load: async query => {
   pending ??= api.get<Named[]>(path).catch(error => { pending = undefined; throw error; });
   return (await pending).map(row => ({ id: row.id, itemId: row.id, label: row.name, description: row.description, view }))
    .filter(item => matches(item, query)).slice(0, 10);
  } };
 }
 let mcp: Promise<SearchItem[]> | undefined;
 const chats: Source = { id: 'sessions', label: 'Chats', load: async (query, offset = 0) => {
  const page = await searchSessionsPaginated(query, { limit: 20, offset, adminOnly: true });
  chats.total = page.total;
  chats.hasMore = page.has_more;
  chats.nextOffset = page.offset + page.limit;
  return page.items.map(session => ({
   id: session.id, label: session.title || 'Untitled session',
   description: session.match_type === 'content' && session.match_snippet ? chatSnippet(session.match_snippet, query) || undefined : undefined, session
  }));
 } };
 return [
  chats,
  configured('agents', 'Agents', '/agents', 'profile'),
  { id: 'mcp', label: 'MCP servers', load: async query => {
   mcp ??= (async () => {
    type Server = { name: string; description?: string; scope: string };
    const response = projectId
     ? await api.get<Record<string, Server[]>>(`/projects/${encodeURIComponent(projectId)}/mcp/servers`)
     : { user: await api.get<Server[]>('/mcp/servers') };
    return ['user', 'installed', 'local', 'project'].flatMap(scope => (response[scope] ?? []).map(server => ({
     id: `${scope}:${server.name}`, label: server.name, itemId: scope === 'user' ? server.name : projectId, view: scope === 'user' ? 'mcp' as const : 'project' as const,
     description: `${scope} · ${server.description ?? 'MCP server'}`
    })));
   })().catch(error => { mcp = undefined; throw error; });
   return (await mcp).filter(item => matches(item, query)).slice(0, 10);
  } },
  configured('plugins', 'Plugins', '/plugins/installed', 'plugins'),
  { id: 'notes', label: 'Notes', load: async query => {
   const notes = await api.get<Array<{ id: string; title: string; content: string }>>(`/notes?${new URLSearchParams({ search: query, limit: '10' })}`);
   return notes.map(note => ({ id: note.id, itemId: note.id, label: note.title, description: excerpt(note.content, query), view: 'notes' }));
  } },
  { id: 'docs', label: 'Documentation', load: async query => {
   const response = await api.get<{ results: Array<{ category: string; slug: string; title: string; description: string; snippets: string[] }> }>(`/documentation/search?${new URLSearchParams({ q: query, limit: '10' })}`);
   return response.results.map(doc => ({ id: `${doc.category}/${doc.slug}`, itemId: `${doc.category}/${doc.slug}`, label: doc.title,
    description: doc.snippets[0] || doc.description, view: 'docs' }));
  } },
  configured('projects', 'Projects', '/projects', 'project'),
  configured('connectors', 'Connectors', '/connectors', 'plugins'),
  configured('automations', 'Automations', '/automations', 'automations'),
  configured('hooks', 'Hooks', '/hooks/app', 'hooks'),
  ...(projectId ? [configured('project-hooks', 'Project hooks', `/hooks/project/${encodeURIComponent(projectId)}`, 'hooks')] : [])
 ];
}
