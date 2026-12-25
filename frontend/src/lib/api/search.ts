import { api, type Session } from './client';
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
 session?: Session;
 /** The Settings place a Settings hit opens (its `action` opens it). */
 setting?: SettingsTarget;
 action?: () => void;
}
export interface SearchGroup { id: string; label: string; items: SearchItem[]; total?: number; hasMore?: boolean; nextOffset?: number }
interface Named { id: string; name: string; description?: string }
interface Source { id: string; label: string; load: (query: string, offset?: number) => Promise<SearchItem[]>; /** Stop a load that is still under way. */ cancel?: () => void; total?: number; hasMore?: boolean; nextOffset?: number }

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
	const hit = findMatch(text, query) ?? findMatch(text, query.trim().split(/\s+/)[0] ?? '');
	const at = hit?.index ?? 0;
	const length = hit?.length ?? 0;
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
	const hit = findMatch(text, query);
	const at = hit ? hit.index : -1;
	const matchLength = hit?.length ?? 0;
	// strpos finds the first match, so it sits at the window's 60th character
	// exactly when the window was cut out of a longer message.
	const cutStart = !marked && at >= CHAT_SNIPPET_BEFORE;
	const cutEnd = !marked && [...text].length >= CHAT_SNIPPET_LENGTH;
	if (cutEnd) {
		const partial = /[\p{L}\p{N}_]+$/u.exec(text);
		if (partial && (at < 0 || partial.index >= at + matchLength)) text = text.slice(0, partial.index);
	}
	if (cutStart) {
		// Only a word that ends before the match: a match at the end of a long
		// token (a hash, a path) must survive.
		const partial = /^[\p{L}\p{N}_]+/u.exec(text);
		if (partial && (at < 0 || partial[0].length <= at)) text = text.slice(partial[0].length);
	}
	return wordSnippet(dropStrayBold(plainKeepingMatch(text, query), query), query, { radius: 110, cutStart, cutEnd });
}

/**
 * The query's first case-insensitive occurrence in `text`, as offsets into
 * `text` itself (lower-casing can change a string's length: "İ").
 */
export function findMatch(text: string, query: string): { index: number; length: number } | null {
	const q = query.trim().toLowerCase();
	if (!q) return null;
	// Remember where each lower-case unit came from, so a hit maps back to the
	// characters it covers. The text is lower-cased whole, as the query is
	// (a word-final Σ becomes ς in both); that context rule never changes a
	// length, so the per-character map still lines up.
	let perChar = '';
	const origin: number[] = [];
	let source = 0;
	for (const ch of text) {
		const low = ch.toLowerCase();
		for (let k = 0; k < low.length; k++) origin.push(source);
		perChar += low;
		source += ch.length;
	}
	const whole = text.toLowerCase();
	const lowered = whole.length === perChar.length ? whole : perChar;
	const at = lowered.indexOf(q);
	if (at < 0) return null;
	const start = origin[at];
	const last = origin[at + q.length - 1];
	const end = last + String.fromCodePoint(text.codePointAt(last) ?? 0).length;
	return { index: start, length: end - start };
}

/**
 * `text` read as plain text. A window can cut one of a pair of marks, and the
 * Markdown reader may then pair the other with a mark in the match and eat
 * it; when that happens the text either side is read on its own and the
 * match is kept as written (without its own code ticks).
 */
export function plainKeepingMatch(text: string, query: string): string {
	const plain = markdownToPlainText(text);
	const hit = findMatch(text, query);
	if (!hit || findMatch(plain, query)) return plain;
	const end = hit.index + hit.length;
	const beforeSource = text.slice(0, hit.index).replace(/`$/, '');
	const afterSource = text.slice(end).replace(/^`/, '');
	const before = markdownToPlainText(beforeSource);
	const after = markdownToPlainText(afterSource);
	// A space only where the message had one, outside the match's own ticks.
	const gap = (side: string, edge: string | undefined) => (side && edge !== undefined && /\s/.test(edge) ? ' ' : '');
	return `${before}${gap(before, beforeSource.at(-1))}${text.slice(hit.index, end)}${gap(after, afterSource[0])}${after}`;
}

/**
 * Whatever `**` is left after the Markdown is read is a half of a pair the
 * window cut, or literal text: chat rows have always dropped it. The one
 * exception is the searched-for text itself, which is never changed.
 * (Pairing the marks by Markdown's rules was tried and kept erasing literal
 * text in new cases: globs, file names, fences.)
 */
export function dropStrayBold(text: string, query: string): string {
	const hit = findMatch(text, query);
	if (!hit) return text.replace(/\*\*/g, '');
	const end = hit.index + hit.length;
	return text.slice(0, hit.index).replace(/\*\*/g, '') + text.slice(hit.index, end) + text.slice(end).replace(/\*\*/g, '');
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
 let chatSearch: AbortController | undefined;
 const chats: Source = { id: 'sessions', label: 'Chats', cancel: () => chatSearch?.abort(), load: async (query, offset = 0) => {
  chatSearch?.abort();
  const { signal } = chatSearch = new AbortController();
  const page = await searchSessionsPaginated(query, { limit: 20, offset, adminOnly: true, signal });
  // The search stops at a full page, so all matches are counted only on the last one.
  chats.total = page.has_more ? undefined : page.total;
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
