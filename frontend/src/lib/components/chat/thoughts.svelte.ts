/**
 * What the pill says about the running turn's thinking, and which thoughts are
 * open (transcript-organization spec §2). MessageArea holds one of these, above
 * every place the pill can stand and every row a thought can be drawn as, so
 * moving or remounting either changes nothing here.
 *
 *  - The word ("Thinking" or "Working") belongs to the presented chat's running turn.
 *  - Open or closed belongs to each thought of a chat (thought-choices.ts).
 */
import { untrack } from 'svelte';
import { thoughtChoices, type ThoughtView } from '$lib/stores/session/thought-choices';

/** How long the turn must have started or stopped thinking before the pill says
 *  so: a thought that is over at once, or a call between two, changes nothing. */
export const WORD_SETTLE_MS = 600;

export interface ThinkingNow {
	readonly chat: string | null | undefined;
	/** Its transcript is there, not still loading. */
	readonly loaded: boolean;
	readonly turn: string | null | undefined;
	/** The model is thinking, whether or not there is text to show for it. */
	readonly thinking: boolean;
	/** That thought has text to read. */
	readonly readable: boolean;
	/** The thought the pill speaks for; null while the pill says something else. */
	readonly pillThought: string | null;
	/** The "Expand thinking by default" preference. */
	readonly expand: boolean;
}

/** `now` is read through its getters, so each effect follows only what it uses. */
export function createThoughts(now: ThinkingNow) {
	let said = $state(false);
	let opens = $state(false);
	let seen: { chat: unknown; turn: unknown } | null = null;
	$effect.pre(() => {
		const { chat, loaded, turn, thinking } = now;
		// Nothing is known of a chat before its transcript: that is not opening it yet.
		if (!loaded) { seen = null; return; }
		// A chat opened in the middle of a thought says so at once; a turn starts from Working.
		if (chat !== seen?.chat) said = thinking;
		else if (turn !== seen?.turn) said = false;
		seen = { chat, turn };
		if (thinking === untrack(() => said)) return;
		const settle = setTimeout(() => { said = thinking; }, WORD_SETTLE_MS);
		return () => clearTimeout(settle);
	});
	// Outlives the thought by as long as the word does.
	$effect.pre(() => { if (now.thinking) opens = now.readable; });

	const choices = $derived(thoughtChoices.of(now.chat));
	const views = $derived(choices.views);
	$effect.pre(() => {
		const id = now.pillThought;
		if (!id || !now.expand || untrack(() => views.has(id))) return;
		if (now.turn && choices.closedTurn === now.turn) views.set(id, 'closed');
		else if (said && now.readable) views.set(id, 'auto');
	});

	/** With no choice made, the preference decides for a row; the pill's thought waits for the word. */
	function isOpen(id: string): boolean {
		const view = views.get(id);
		return view ? view !== 'closed' : now.expand && id !== now.pillThought;
	}
	function set(id: string, view: ThoughtView, inRunningTurn: boolean) {
		if (view === 'closed' && inRunningTurn) choices.closedTurn = now.turn ?? null;
		views.set(id, view);
	}
	const liveOpen = $derived(!!now.pillThought && isOpen(now.pillThought));
	const word = $derived(said || liveOpen);

	return {
		/** The pill says Thinking. */
		get thinking() { return word; },
		/** The pill has something to open. */
		get opens() { return word && opens; },
		get liveOpen() { return liveOpen; },
		isOpen,
		/** Opened from the pill: it scrolls inside a box, also once it is over. */
		isBoxed: (id: string) => id === now.pillThought || views.get(id) === 'pill' || views.get(id) === 'auto',
		/** The reader opened it from the pill and has not closed it. */
		isRead: (id: string) => views.get(id) === 'pill',
		/** No fold hides it: open from the pill. A finished turn folds what only the preference opened. */
		keeps: (id: string, mode: 'live' | 'settled') =>
			views.get(id) === 'pill' || (mode === 'live' && views.get(id) === 'auto'),
		toggleLive() {
			if (now.pillThought) set(now.pillThought, liveOpen ? 'closed' : 'pill', true);
		},
		/** From its own header, also when this page never saw it live. */
		toggleRow(id: string, open: boolean, inRunningTurn: boolean) { set(id, open ? 'row' : 'closed', inRunningTurn); }
	};
}
