/**
 * Where a message is meant to go, and what happens to it when the user has
 * moved on before it went out (#1077).
 *
 * A send can await before the message leaves: the composer's cold-cache
 * check, and the store's wait for a reloaded chat's restore. The store sends
 * to whichever chat is open when it gets there, so New chat or a chat switch
 * in that window used to carry the message into the view the user moved to.
 *
 * One rule for every send path: capture the destination when the user sends,
 * re-check it after each await (the store re-checks it after its restore wait,
 * see `stillAtDestination` in message-sender), and when it no longer holds,
 * keep the words as the draft of the chat they were typed in and say so.
 */
import { activeSession } from '$lib/stores/active-session';
import { getInitGeneration } from '$lib/stores/session/session-init';
import { get } from 'svelte/store';
import { writeDraft } from '$lib/stores/session/draft-persistence';
import { chatDraftNow } from '$lib/stores/session/rewound-words';
import { hasComposerDraft } from '$lib/stores/session/composer-suggestion';
import { joinDrafts } from './tiptap/serialization';

/** The composer's place right now: the open chat and the chat its editor holds. */
export interface ComposerPlace {
	sessionId: string | null;
	editorOwner: string | null;
}

export interface SendDestination {
	/** The chat the message is for; null for New chat. During a reload's
	 *  restore the store has no chat yet, so it is the chat the editor holds. */
	readonly chat: string | null;
	readonly navigation: number;
	/** Time of sending, so called-off messages are kept in the order they were sent. */
	readonly order: number;
}

export const SEND_MOVED_MESSAGE =
	'Message not sent: the chat changed before it went out. It is kept as a draft in the chat you wrote it in.';

function chatOf(place: ComposerPlace): string | null {
	return place.sessionId ?? place.editorOwner;
}

let sendOrder = 0;

export function captureDestination(place: ComposerPlace): SendDestination {
	return { chat: chatOf(place), navigation: getInitGeneration(), order: sendOrder = Math.max(sendOrder + 1, Date.now()) };
}

/**
 * True while a send may still go to its destination: no navigation since
 * the user sent, and the same chat open. `adoptedOwnChat` admits a New chat
 * that has since taken the session its own send created (#1636).
 */
export function stillAtDestination(
	destination: SendDestination,
	place: ComposerPlace,
	options: { adoptedOwnChat?: boolean } = {}
): boolean {
	if (getInitGeneration() !== destination.navigation) return false;
	if (chatOf(place) === destination.chat) return true;
	return !!options.adoptedOwnChat && destination.chat === null;
}

/** True when the composer now shows another chat than the destination. A New
 *  chat opened since is another one, with a message of its own to send. */
export function movedAwayFrom(destination: SendDestination, place: ComposerPlace): boolean {
	if (destination.chat && chatOf(place) === destination.chat) return false;
	return !stillAtDestination(destination, place, { adoptedOwnChat: true });
}

/**
 * Called-off sends whose words were put back into a chat's draft, in send
 * order. Several can be outstanding at once (Send, Send again once the
 * composer cleared, then a timeout or New chat), and they can come back at
 * different times, with the chat revisited in between. Each one put back
 * takes its send-order place among those still at the head of the draft,
 * ahead of the text the user typed later. Sending the composer retires them
 * (retirePutBack); one edited away is no longer matched and drops out.
 */
interface PutBack {
	order: number;
	blocks: unknown[];
	keys: string[];
}
const putBack = new Map<string | null, PutBack[]>();

/** A stable key for a document block, whatever its property order. */
function blockKey(block: unknown): string {
	const sorted = (value: unknown): unknown =>
		Array.isArray(value) ? value.map(sorted)
		: value && typeof value === 'object'
			? Object.fromEntries(Object.keys(value).sort().map(key => [key, sorted((value as Record<string, unknown>)[key])]))
			: value;
	return JSON.stringify(sorted(block));
}

function docOf(draft: string | null): { type: 'doc'; content?: unknown[] } | null {
	if (!draft) return { type: 'doc', content: [] };
	try {
		const doc = JSON.parse(draft);
		return doc?.type === 'doc' ? doc : null;
	} catch {
		return null;
	}
}

/**
 * Put a called-off send's words back into `current`, the chat's draft now,
 * in send order among the earlier ones put back, and return the result.
 */
export function putBackUnsent(destination: Pick<SendDestination, 'chat' | 'order'>, unsent: string, current: string | null): string {
	const chat = destination.chat;
	const unsentDoc = docOf(unsent);
	const currentDoc = docOf(current);
	if (!unsentDoc || !currentDoc) {
		putBack.delete(chat);
		return current && hasComposerDraft(current) ? joinDrafts(unsent, current) : unsent;
	}
	const blocks = currentDoc.content ?? [];
	const keys = blocks.map(blockKey);
	// The earlier sends put back that still lead the draft, untouched.
	const still: PutBack[] = [];
	let at = 0;
	for (const entry of putBack.get(chat) ?? []) {
		const n = entry.keys.length;
		if (n && entry.keys.every((key, k) => keys[at + k] === key)) {
			still.push(entry);
			at += n;
		}
	}
	const rest = blocks.slice(at);
	const unsentBlocks = unsentDoc.content ?? [];
	const entries = hasComposerDraft(unsent)
		? [...still, { order: destination.order, blocks: unsentBlocks, keys: unsentBlocks.map(blockKey) }].sort((a, b) => a.order - b.order)
		: still;
	putBack.delete(chat);
	putBack.set(chat, entries);
	if (putBack.size > 16) putBack.delete(putBack.keys().next().value!);
	const tail = hasComposerDraft(JSON.stringify({ type: 'doc', content: rest })) ? rest : [];
	const content = [...entries.flatMap(entry => entry.blocks), ...tail];
	return content.length ? JSON.stringify({ ...unsentDoc, content }) : '';
}

/** The composer is sending this chat's draft: the words put back go with it. */
export function retirePutBack(chat: string | null): void {
	putBack.delete(chat);
}

/** Composers showing a chat whose draft a refused send just changed. */
const draftChanged = new Set<(chat: string | null) => void>();

/** Re-show the open chat's draft when keepRefusedSend changes it. */
export function onDraftChanged(show: (chat: string | null) => void): () => void {
	draftChanged.add(show);
	return () => draftChanged.delete(show);
}

/**
 * A send refused after its composer went (#1444) or its chat was left. `chat` is the chat it was
 * for, read now: its destination, or the chat its New chat created. Its words
 * go in front of that chat's draft as it is at this moment (the open chat's
 * live draft, else the saved one), never another chat's and never an earlier
 * copy. The composer showing that chat, if any, re-shows its draft; else the
 * next one opens with it.
 */
export function keepRefusedSend(destination: SendDestination, chat: string | null, unsent: string): void {
	const draft = putBackUnsent({ ...destination, chat }, unsent, chatDraftNow(chat));
	const open = get(activeSession).sessionId === chat;
	if (open) activeSession.setDraft(draft);
	else activeSession.saveDraftForSession(chat, draft);
	writeDraft(chat, draft, { preserveNewChat: true });
	if (open) for (const show of draftChanged) show(chat);
}
