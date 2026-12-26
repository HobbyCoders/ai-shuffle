/**
 * The one short fact a place in the menu can carry, when there is something to
 * know. Read each time the menu opens, never on a timer, and never waited for: a
 * place without its fact is still the place. Nothing to say is better than
 * something old, so a fact lasts until the next opening asks again. Both lists
 * are the owner's alone (HTTP 403 for anyone else), so nobody else asks.
 */
import { getAutomations } from '$lib/api/automations';
import { listPrWatches } from '$lib/api/pr-watches';

let facts = $state.raw<Record<string, string>>({});
let opening = 0;

export function loadPlaceFacts(isAdmin: boolean): void {
	const mine = ++opening;
	facts = {};
	if (!isAdmin) return;
	const say = (place: string, count: number, word: string) => {
		if (mine === opening && count) facts = { ...facts, [place]: `${count} ${word}` };
	};
	getAutomations().then((all) => say('automations', all.filter((a) => a.is_enabled && a.status === 'error').length, 'failed'), () => {});
	listPrWatches().then(({ watches }) => say('prs', watches.filter((w) => w.status === 'active' && w.needs_owner).length, 'waiting'), () => {});
}

export function placeFact(place: string): string | null {
	return facts[place] ?? null;
}
