/**
 * One page of a long chat's older turns (`GET /sessions/{id}/events/earlier`),
 * read backwards from the first event the page already holds.
 *
 * The read looks after itself: a drop, a refused request or a phone that slept
 * in the middle of it is tried again before the reader hears about it.
 */

import { apiBase, withAuth } from '$lib/api/runtime';

export interface OlderPage {
	/** First seq held once these events are in; null when nothing older is left. */
	start: number | null;
	/** Log epoch the events were read from (see sse-feed). */
	epoch: string;
	/** The chats and agents started before `start`, as events. */
	launches: unknown[];
	events: unknown[];
}

/** An attempt that hears nothing for this long has failed. Silence, not total
 *  time: a slow line that keeps sending is fine. */
export const OLDER_SILENCE_MS = 15_000;
/** Pause before each further attempt; after the last one the read has failed. */
export const OLDER_RETRY_MS = [1_000, 3_000];

class Unreadable extends Error {}

async function readOnce(url: string, signal: AbortSignal): Promise<OlderPage> {
	const attempt = new AbortController();
	const stop = () => attempt.abort();
	signal.addEventListener('abort', stop);
	let silence: ReturnType<typeof setTimeout> | undefined;
	const heard = () => {
		clearTimeout(silence);
		silence = setTimeout(stop, OLDER_SILENCE_MS);
	};
	// Aborting settles the wait itself, whatever the reader below is stuck on.
	const aborted = new Promise<never>((_, reject) =>
		attempt.signal.addEventListener('abort', () => reject(new Error('older page: no answer'))));
	aborted.catch(() => {});
	const waitFor = <T>(step: Promise<T>): Promise<T> => Promise.race([step, aborted]);
	try {
		heard();
		const res = await waitFor(fetch(url, withAuth({ method: 'GET', signal: attempt.signal })));
		// The session is gone or not this viewer's: no retry changes that.
		if (res.status === 403 || res.status === 404) throw new Unreadable(`older page: HTTP ${res.status}`);
		if (!res.ok || !res.body) throw new Error(`older page: HTTP ${res.status}`);
		const reader = res.body.getReader();
		const decoder = new TextDecoder();
		let text = '';
		for (;;) {
			heard();
			const { value, done } = await waitFor(reader.read());
			if (done) break;
			text += decoder.decode(value, { stream: true });
		}
		const page = JSON.parse(text + decoder.decode()) as OlderPage;
		if (!Array.isArray(page.events)) throw new Error('older page: not a page');
		return page;
	} finally {
		clearTimeout(silence);
		signal.removeEventListener('abort', stop);
	}
}

/** Resolves after `ms`, and not before the page can use the network again. */
function pause(ms: number, signal: AbortSignal): Promise<void> {
	return new Promise((resolve) => {
		const away = () => typeof document !== 'undefined' && (document.hidden || navigator.onLine === false);
		const done = () => {
			if (!signal.aborted && away()) return;
			clearTimeout(timer);
			document.removeEventListener('visibilitychange', done);
			window.removeEventListener('online', done);
			signal.removeEventListener('abort', done);
			resolve();
		};
		const timer = setTimeout(done, ms);
		document.addEventListener('visibilitychange', done);
		window.addEventListener('online', done);
		signal.addEventListener('abort', done);
	});
}

/** The page in front of event `before`, or null when it cannot be read. */
export async function readOlderPage(
	sessionId: string, before: number, turns: number | undefined, signal: AbortSignal
): Promise<OlderPage | null> {
	const url = `${apiBase()}/sessions/${encodeURIComponent(sessionId)}/events/earlier?before=${before}` +
		(turns ? `&turns=${turns}` : '');
	for (let attempt = 0; !signal.aborted; attempt++) {
		try {
			return await readOnce(url, signal);
		} catch (error) {
			if (signal.aborted) break;
			console.info(`[older-page] ${(error as Error).message}`);
			if (error instanceof Unreadable || attempt >= OLDER_RETRY_MS.length) break;
			await pause(OLDER_RETRY_MS[attempt], signal);
		}
	}
	return null;
}
