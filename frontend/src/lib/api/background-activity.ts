import { apiUrl, withAuth } from '$lib/api/runtime';

/** When each running agent or swarm of a chat last did something, in epoch ms. */
export async function backgroundActivity(sessionId: string): Promise<Record<string, number>> {
	const response = await fetch(
		apiUrl(`/api/sessions/${encodeURIComponent(sessionId)}/background-activity`),
		withAuth({ headers: { Accept: 'application/json' } })
	);
	// A worker that has not updated yet has no such endpoint: show no line.
	if (response.status === 404) return {};
	if (!response.ok) throw new Error(`Background activity: HTTP ${response.status}`);
	const body: unknown = await response.json();
	const activity = body && typeof body === 'object' && 'activity' in body ? body.activity : null;
	const times: Record<string, number> = {};
	for (const [id, stamp] of Object.entries(activity ?? {})) {
		const ms = typeof stamp === 'string' ? Date.parse(stamp) : NaN;
		if (!Number.isNaN(ms)) times[id] = ms;
	}
	return times;
}
