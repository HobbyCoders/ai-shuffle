import type { ComposerSetupRow } from '../composer-shell';

/** What a new chat on the phone knows about where it will run. */
export interface NewChatFacts {
	/** Why Send waits for an agent (agentRequirement), or null. */
	agentNeeded?: string | null;
	/** The worker picked for this chat, when it is not the usual one. */
	pickedWorkerName?: string | null;
	/** The branch picked for this chat; null leaves the usual one. */
	pickedBranch?: string | null;
}

/** One quiet note under a new chat's text, and the Setup row a tap on it opens. */
export interface NewChatNote {
	row: ComposerSetupRow;
	text: string;
	/** Send waits for this. */
	needed?: boolean;
}

/** Only what differs from the usual: a new chat with nothing special says nothing. */
export function newChatNotes(facts: NewChatFacts): NewChatNote[] {
	const notes: NewChatNote[] = [];
	if (facts.agentNeeded) notes.push({ row: 'agent', text: facts.agentNeeded, needed: true });
	if (facts.pickedWorkerName) notes.push({ row: 'worker', text: `Runs on ${facts.pickedWorkerName}` });
	if (facts.pickedBranch) notes.push({ row: 'branch', text: `On ${facts.pickedBranch}` });
	return notes;
}

/** The question a new chat asks: it is the empty field's own text. */
export function newChatQuestion(projectName: string | null): string {
	return projectName ? `What should change in ${projectName}?` : 'What should we work on?';
}

/**
 * Written large while it is short; from about 90 characters it is a message to
 * read back, so it takes the chat's own size. It grows back only well below
 * that, so a word at the boundary never flips it to and fro.
 */
export function writtenLarge(length: number, large: boolean): boolean {
	return length < (large ? 90 : 70);
}
