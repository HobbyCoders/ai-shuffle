/**
 * Which thoughts the reader opened or closed, per chat (transcript-organization
 * spec §6). Kept outside the transcript, which New chat takes off the page. In
 * memory only: a reload starts from the preference again. The oldest go first.
 */
import { SvelteMap } from 'svelte/reactivity';

/**
 * How a thought came to be open, or that the reader closed it:
 *  - `auto`: from the pill, by "Expand thinking by default";
 *  - `pill`: from the pill, by the reader;
 *  - `row`: from its own header, like any other row.
 */
export type ThoughtView = 'auto' | 'pill' | 'row' | 'closed';

export interface ThoughtChoices {
	/** By message id. */
	readonly views: SvelteMap<string, ThoughtView>;
	/** The latest turn in which the reader closed a thought: its next ones do not open by themselves. */
	closedTurn: string | null;
}

export const CHATS_MAX = 100;
const chats = new Map<string, ThoughtChoices>();

export const thoughtChoices = {
	of(chat: string | null | undefined): ThoughtChoices {
		const key = chat ?? '';
		const choices = chats.get(key) ?? { views: new SvelteMap<string, ThoughtView>(), closedTurn: null };
		chats.delete(key);
		chats.set(key, choices);
		if (chats.size > CHATS_MAX) chats.delete(chats.keys().next().value!);
		return choices;
	},
	/** The chat was deleted. */
	forget(chat: string): void { chats.delete(chat); },
	/** Another account signed in. */
	clear(): void { chats.clear(); }
};
