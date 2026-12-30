import { apiUrl, withAuth } from '$lib/api/runtime';

export interface BackgroundActivity {
	/** When each running agent or swarm last did something, in epoch ms. */
	times: Record<string, number>;
	/** Those that only wait for background work of their own. */
	waiting: ReadonlySet<string>;
}

/** What the running agents and swarms of a chat last did, and which ones wait. */
export async function backgroundActivity(sessionId: string): Promise<BackgroundActivity> {
	const response = await fetch(
		apiUrl(`/api/sessions/${encodeURIComponent(sessionId)}/background-activity`),
		withAuth({ headers: { Accept: 'application/json' } })
	);
	// A worker that has not updated yet has no such endpoint: show no line.
	if (response.status === 404) return { times: {}, waiting: new Set() };
	if (!response.ok) throw new Error(`Background activity: HTTP ${response.status}`);
	const body: unknown = await response.json();
	const activity = body && typeof body === 'object' && 'activity' in body ? body.activity : null;
	const times: Record<string, number> = {};
	for (const [id, stamp] of Object.entries(activity ?? {})) {
		const ms = typeof stamp === 'string' ? Date.parse(stamp) : NaN;
		if (!Number.isNaN(ms)) times[id] = ms;
	}
	// Absent from a worker that has not updated yet: nothing is known to wait.
	const waiting = body && typeof body === 'object' && 'waiting' in body ? body.waiting : null;
	return {
		times,
		waiting: new Set(Array.isArray(waiting) ? waiting.filter((id) => typeof id === 'string') : [])
	};
}
