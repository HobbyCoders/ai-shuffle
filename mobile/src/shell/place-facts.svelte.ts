/**
 * The one short fact a place in the menu can carry, when there is something to
 * know. Read when the menu opens, never on a timer, and never waited for: a
 * place without its fact is still the place.
 */
import { getAutomations } from '$lib/api/automations';
import { prWatches } from '$lib/stores/pr-watches.svelte';

const FRESH_MS = 60_000;
let failedAutomations = $state(0);
let askedAt = 0;

export function loadPlaceFacts(isAdmin: boolean): void {
	void prWatches.load().catch(() => {});
	if (!isAdmin || Date.now() - askedAt < FRESH_MS) return;
	askedAt = Date.now();
	getAutomations().then(
		(all) => { failedAutomations = all.filter((a) => a.is_enabled && a.status === 'error').length; },
		// Nothing to say is better than something old.
		() => { failedAutomations = 0; askedAt = 0; }
	);
}

export function placeFact(place: string): string | null {
	if (place === 'automations') return failedAutomations ? `${failedAutomations} failed` : null;
	if (place === 'prs') {
		const waiting = Object.values(prWatches.byKey).filter((w) => w.status === 'active' && w.needs_owner).length;
		return waiting ? `${waiting} waiting` : null;
	}
	return null;
}
