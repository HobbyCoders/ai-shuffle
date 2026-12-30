/**
 * The agent post card a tapped phone notification should show (#2261).
 *
 * The Android app opens `/?session=<chat>&focus=<post id>`. Boot reads the
 * focus beside the session (AppPage), and the chat scrolls to that card once it
 * is drawn (MessageArea), with a short ring so the eye finds it.
 *
 * `focusAgentPost` is the one way to bring a post's card into view; the
 * waiting strip's jump uses it too. The id is checked against the post id
 * pattern before it is kept, and the card is found by comparing attribute
 * values, never by building a selector from the address.
 */
import { writable } from 'svelte/store';
import { revealInTranscript } from '$lib/utils/transcript-reveal';

/**
 * The ids the server issues for posts (and the phone accepts): a task's
 * progress line is `task-progress:<task id>`, and task ids may hold `.` and
 * `:`. No other punctuation beyond - and _. The same rule as
 * `agent_notification._POST_ID` on the server and `AgentNotice.validFocus`.
 */
const POST_ID = /^[A-Za-z0-9_.:-]{1,200}$/;
/** How long the ring stays on the card. */
export const FOCUS_RING_MS = 2000;

export interface PendingFocus {
	sessionId: string;
	postId: string;
}

/** The card a deep link is waiting to show, or null. */
export const pendingFocus = writable<PendingFocus | null>(null);

export function validPostId(value: unknown): value is string {
	return typeof value === 'string' && POST_ID.test(value);
}

/** The focus of a `?session=&focus=` link; null without a chat or with a malformed id. */
export function deepLinkFocus(search: string, sessionId: string | null): PendingFocus | null {
	const postId = new URLSearchParams(search).get('focus');
	return sessionId && validPostId(postId) ? { sessionId, postId } : null;
}

/**
 * The rendered card of one agent post under `root`, or null when it is not
 * drawn. A card carries its post's stable id (AgentPostCard), not the id of
 * the event it was drawn from, which can carry a revision.
 */
export function agentPostCard(root: ParentNode, postId: string): HTMLElement | null {
	if (!validPostId(postId)) return null;
	for (const element of root.querySelectorAll<HTMLElement>('[data-agent-post]')) {
		if (element.getAttribute('data-agent-post') === postId) return element;
	}
	return null;
}

/**
 * Scroll the post's card to the middle of its scroller and ring it briefly.
 * False when the card is not drawn under `root` (nothing moves then). A caller
 * that pins its scroller to the bottom releases that pin first.
 */
export function focusAgentPost(postId: string, root: ParentNode = document): boolean {
	const card = agentPostCard(root, postId);
	if (!card) return false;
	const reduced = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
	revealInTranscript(card, 'center');
	// The theme's focus ring colour; no stylesheet in any card is needed.
	card.animate?.(
		[
			{ outline: '2px solid var(--ring)', outlineOffset: '4px', borderRadius: 'var(--radius)' },
			{ outline: '2px solid transparent', outlineOffset: '4px', borderRadius: 'var(--radius)' }
		],
		// Reduced motion: the ring holds, then goes, with no fade.
		{ duration: FOCUS_RING_MS, easing: reduced ? 'step-end' : 'ease-in' }
	);
	return true;
}
