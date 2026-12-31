/**
 * Chats whose result arrived while they were not on screen: the sidebar's
 * "New reply" mark and the "new" count of its workload summary.
 *
 * A chat is marked when this device SAW it running and then saw its turn end
 * normally, while another chat (or nothing, or a hidden window) was on screen.
 * Opening the chat clears the mark; so does settling it, and so does a new
 * turn starting, because the result it pointed at is no longer the latest.
 *
 * The mark is only ever set from a change this device watched happen. The
 * session row carries no read receipt, and its `updated_at` also moves for a
 * rename, a settle or a git refresh, so a chat that finished while the app
 * was closed is NOT marked here: a missing mark is honest, a wrong one teaches
 * the user to ignore it. Marks are kept in localStorage, so they survive a
 * reload on this device and are shared by its tabs; they do not travel to
 * another device.
 *
 * A stopped turn is the user's own doing and a failed or asking one already
 * sits in Needs you, so only a turn that ended normally is marked. An offline
 * or unknown worker says nothing about the turn, so the last state seen
 * stands until the worker reports again.
 */

import { createStore } from '../store-utils';
import type { SessionCardStatus } from '$lib/components/layout/session-card-data';

const STORAGE_KEY = 'aihub_sidebarUnreadResults';
/** Marks kept at most; the oldest go first. */
const MAX_MARKS = 200;

type Phase = 'running' | 'finished' | 'other';

function phaseOf(status: SessionCardStatus): Phase | null {
	switch (status) {
		case 'working':
		case 'queued':
		case 'parked':
		// Its reply is not the last word: the chat picks the work up again.
		case 'scheduled':
		case 'needs_permission':
		case 'has_question':
			return 'running';
		case 'done':
		case 'pr':
		case 'pr_merged':
			return 'finished';
		case 'offline':
		case 'unknown':
			return null;
		default:
			return 'other';
	}
}

function load(): Map<string, number> {
	try {
		const raw = typeof localStorage === 'undefined' ? null : localStorage.getItem(STORAGE_KEY);
		const parsed: unknown = raw ? JSON.parse(raw) : null;
		if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return new Map();
		const marks = new Map<string, number>();
		for (const [id, at] of Object.entries(parsed)) {
			if (typeof at === 'number' && Number.isFinite(at)) marks.set(id, at);
		}
		return marks;
	} catch {
		return new Map();
	}
}

function save(marks: ReadonlyMap<string, number>): void {
	try {
		if (typeof localStorage === 'undefined') return;
		if (marks.size === 0) localStorage.removeItem(STORAGE_KEY);
		else localStorage.setItem(STORAGE_KEY, JSON.stringify(Object.fromEntries(marks)));
	} catch {
		// Storage full or blocked: the marks still hold for this page.
	}
}

const _store = createStore<ReadonlyMap<string, number>>(load());
/** The last phase seen per chat, for this page only. */
const _phases = new Map<string, Phase>();

/** The marked chats, each with the time its result was seen to arrive (ms). */
export const unreadResults = {
	get current() { return _store.current; },
	subscribe: _store.subscribe
};

export interface ResultObservation {
	id: string;
	status: SessionCardStatus;
	/** In the working set. A settled or snoozed chat holds no mark. */
	active: boolean;
}

/**
 * Feed the list's current rows. `seenId` is the chat on screen right now
 * (null when another page, a hidden window or nothing is). Rows missing from
 * `rows` keep their mark: a filter or a page of history must not clear one.
 */
export function observeResults(rows: Iterable<ResultObservation>, seenId: string | null, now: number): void {
	const next = new Map(_store.current);
	let changed = false;
	for (const { id, status, active } of rows) {
		const phase = phaseOf(status);
		const before = _phases.get(id);
		if (phase) _phases.set(id, phase);
		if (id === seenId || !active || phase === 'running') {
			if (next.delete(id)) changed = true;
		} else if (!next.has(id) && phase === 'finished' && before === 'running') {
			next.set(id, now);
			changed = true;
		}
	}
	if (!changed) return;
	if (next.size > MAX_MARKS) {
		const oldest = [...next].sort((a, b) => a[1] - b[1]).slice(0, next.size - MAX_MARKS);
		for (const [id] of oldest) next.delete(id);
	}
	_store.set(next);
	save(next);
}

/**
 * The list stopped watching (a narrow window closed it). What it last saw
 * running may finish in front of the user before it looks again, so nothing
 * it remembered may turn into a mark: forget the phases, keep the marks.
 */
export function stopObservingResults(): void {
	_phases.clear();
}

/** This chat is on screen: its result is read, whatever the list shows. */
export function seeResult(id: string): void {
	if (!_store.current.has(id)) return;
	const next = new Map(_store.current);
	next.delete(id);
	_store.set(next);
	save(next);
}

/** The chat on screen in this page, as the layout reports it. */
let _onScreen: string | null = null;

/**
 * The layout says which chat is on screen (null for none, another page or a
 * hidden window). It is read now, and stays read while it is shown: a mark
 * another tab sets for it is dropped as it arrives, with or without the list
 * mounted to notice.
 */
export function showResult(id: string | null): void {
	_onScreen = id;
	if (id) seeResult(id);
}

// Another tab marked or read a result: take its marks, so this tab neither
// keeps a mark that was read there nor writes a stale set back over it. It
// only ever writes back to drop the mark of the chat it is showing.
if (typeof window !== 'undefined') {
	window.addEventListener('storage', (event) => {
		if (event.key !== STORAGE_KEY && event.key !== null) return;
		const next = load();
		const shown = _onScreen !== null && next.delete(_onScreen);
		_store.set(next);
		if (shown) save(next);
	});
}

/** Tests only: forget everything, then read storage again. */
export function resetUnreadResultsForTest(): void {
	_phases.clear();
	_onScreen = null;
	_store.set(load());
}
