import type { ComposerPlanLow } from '../composer-shell';

/** What a new chat on the phone knows that is out of the ordinary. */
export interface NewChatFacts {
	/** Why Send waits for an agent (agentRequirement), or null. */
	agentNeeded?: string | null;
	/** The plan the chosen model spends, once it is nearly or fully used up. */
	plan?: ComposerPlanLow | null;
	/** The worker picked for this chat, when it is not the usual one. */
	pickedWorkerName?: string | null;
}

/** One quiet note under a new chat's line; a tap on it opens what it is about. */
export interface NewChatNote {
	about: 'agent' | 'usage' | 'worker';
	text: string;
	tone?: 'warning' | 'danger';
}

/** Only what differs from the usual: a new chat with nothing special says nothing. */
export function newChatNotes(facts: NewChatFacts): NewChatNote[] {
	const notes: NewChatNote[] = [];
	if (facts.agentNeeded) notes.push({ about: 'agent', text: facts.agentNeeded, tone: 'warning' });
	if (facts.plan) notes.push({ about: 'usage', text: facts.plan.text, tone: facts.plan.over ? 'danger' : 'warning' });
	if (facts.pickedWorkerName) notes.push({ about: 'worker', text: `Runs on ${facts.pickedWorkerName}` });
	return notes;
}

/**
 * Written large while it is short; from about 90 characters it is a message to
 * read back, so it takes the chat's own size. It grows back only well below
 * that, so a word at the boundary never flips it to and fro.
 */
export function writtenLarge(length: number, large: boolean): boolean {
	return length < (large ? 90 : 70);
}

/** A sideways swipe on the page: 1 is the next project, -1 the one before, 0 is not a swipe. */
export function projectSwipe(dx: number, dy: number): 1 | -1 | 0 {
	if (Math.abs(dx) < 44 || Math.abs(dx) < Math.abs(dy) * 1.5) return 0;
	return dx < 0 ? 1 : -1;
}
