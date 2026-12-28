/**
 * The one short fact a place in the menu can carry, when there is something to
 * know. Read each time the menu opens, never on a timer, and never waited for: a
 * place without its fact is still the place. Nothing to say is better than
 * something old, so a fact lasts until the next opening asks again. Both lists
 * are the owner's alone (HTTP 403 for anyone else), so nobody else asks.
 */
import { getAutomations } from '$lib/api/automations';
import { nextRun, whenText } from '$lib/components/deck/cards/automations/schedule';
import { listPrWatches } from '$lib/api/pr-watches';

let facts = $state.raw<Record<string, string>>({});
/** Said quietly while nothing waits: when an automation runs next. */
let quiet = $state.raw<Record<string, string>>({});
let opening = 0;

export function loadPlaceFacts(isAdmin: boolean): void {
	const mine = ++opening;
	facts = {};
	quiet = {};
	if (!isAdmin) return;
	const say = (place: string, count: number, word: string) => {
		if (mine === opening && count) facts = { ...facts, [place]: `${count} ${word}` };
	};
	getAutomations().then((all) => {
		say('automations', all.filter((a) => a.is_enabled && a.status === 'error').length, 'failed');
		const now = Date.now();
		const next = Math.min(...all.map((a) => nextRun(a, now) ?? Infinity));
		if (mine === opening && Number.isFinite(next)) quiet = { automations: whenText(next, now).replace(/^today at /, 'next ') };
	}, () => {});
	listPrWatches().then(({ watches }) => say('prs', watches.filter((w) => w.status === 'active' && w.needs_owner).length, 'waiting'), () => {});
}

export function placeFact(place: string): string | null {
	return facts[place] ?? null;
}

export function quietFact(place: string): string | null {
	return quiet[place] ?? null;
}
