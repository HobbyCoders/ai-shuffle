/**
 * What an approval card shows for one of the agent's pending actions (#2261,
 * phase 2), and the words for every state it can reach.
 *
 * A card is drawn from two sources. The post's `proposed_actions` item says
 * what was proposed (its card envelope and the `payload_hash` of exactly
 * that content); the actions API says what happened since (status, decision,
 * when and where). Approving sends the hash of the content on screen, so
 * nothing the owner was not shown can be approved.
 *
 * Everything inside a card envelope came from the agent, which may have read
 * it in mail or on a web page: it is shown as plain text, never as markdown
 * or HTML, so a link or image in it is inert text.
 */
import type { AgentAction, AgentActionCard, StoredAgentActionDecision } from '$lib/api/owner-agent';
import { formatMessageTime } from './message-time';
import { revealInTranscript } from './transcript-reveal';

/** One item of a post's `proposed_actions` (app/core/agent_actions.py:proposed_entry). */
export interface ProposedAction {
	action_id: string;
	code: string;
	kind: string;
	summary: string;
	card: AgentActionCard;
	payload_hash: string;
}

const HASH = /^[0-9a-f]{64}$/;

function str(value: unknown): string {
	return typeof value === 'string' ? value : '';
}

/** The well-formed `proposed_actions` items of a post's data, in order, each once. */
export function proposedActions(data: unknown): ProposedAction[] {
	const list = data && typeof data === 'object' ? (data as Record<string, unknown>).proposed_actions : null;
	if (!Array.isArray(list)) return [];
	const seen = new Set<string>();
	const out: ProposedAction[] = [];
	for (const item of list) {
		if (!item || typeof item !== 'object') continue;
		const v = item as Record<string, unknown>;
		const id = str(v.action_id);
		if (!id || seen.has(id) || !HASH.test(str(v.payload_hash))) continue;
		seen.add(id);
		out.push({
			action_id: id,
			code: str(v.code),
			kind: str(v.kind),
			summary: str(v.summary),
			card: v.card && typeof v.card === 'object' && !Array.isArray(v.card) ? (v.card as AgentActionCard) : {},
			payload_hash: str(v.payload_hash)
		});
	}
	return out;
}

// ── The card envelope ───────────────────────────────────────────────────

export interface CardRow {
	label: string;
	value: string;
	/** The envelope field it lists, for a row drawn from one. */
	key?: string;
}

export interface CardView {
	/**
	 * `email`, `trash`, `session` (start a coding session), `handoff`, or
	 * `fields`: a type this app does not know yet, every field listed.
	 */
	layout: 'email' | 'trash' | 'session' | 'handoff' | 'fields';
	/** What the body is called on the card ("Prompt"); null for an email's body. */
	bodyLabel: string | null;
	/** The connection it goes through ("Support inbox"), when named. */
	account: string | null;
	/** Address lines (From, To, Cc, Bcc), each only when it has someone. */
	addresses: CardRow[];
	subject: string | null;
	body: string | null;
	/** A reply's original message: "From · Subject". */
	inReplyTo: string | null;
	/** The app's live sentence when it can't perform this yet (shown while undecided). */
	note: string | null;
	/** Every other field of the envelope, so nothing that goes out is hidden. */
	rows: CardRow[];
}

// Fields an email or trash card draws in its own place, never in `rows`.
const EMAIL_KEYS = new Set(['type', 'kind', 'account', 'from', 'to', 'cc', 'bcc', 'subject', 'body',
	'in_reply_to', 'note', 'editable']);
const TRASH_KEYS = new Set(['type', 'kind', 'account', 'from', 'message', 'note', 'editable']);
const SESSION_KEYS = new Set(['type', 'kind', 'account', 'project', 'prompt', 'model', 'model_label', 'note', 'editable']);

/** A prompt over 1,200 characters or more than 18 lines starts folded, with a way to read all of it. */
export const LONG_BODY_CHARS = 1200;
export const LONG_BODY_LINES = 18;

export function isLongBody(text: string | null | undefined): boolean {
	return !!text && (text.length > LONG_BODY_CHARS || text.split('\n').length > LONG_BODY_LINES);
}

/** A field's key as a label: `reply_to` → "Reply to". */
export function fieldLabel(key: string): string {
	const words = key.replace(/[_-]+/g, ' ').trim();
	return words ? words.charAt(0).toUpperCase() + words.slice(1) : key;
}

/** A field's value as one plain string: lists joined, objects as JSON. */
export function plainValue(value: unknown): string {
	if (value === null || value === undefined) return '';
	if (typeof value === 'string') return value;
	if (typeof value === 'number' || typeof value === 'boolean') return String(value);
	if (Array.isArray(value)) return value.map(plainValue).filter(Boolean).join(', ');
	try {
		return JSON.stringify(value);
	} catch {
		return String(value);
	}
}

function rowsOf(source: Record<string, unknown>, skip: Set<string>): CardRow[] {
	return Object.entries(source)
		.filter(([key, value]) => !skip.has(key) && plainValue(value) !== '')
		.map(([key, value]) => ({ label: fieldLabel(key), value: plainValue(value), key }));
}

function record(value: unknown): Record<string, unknown> | null {
	return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

function filled(value: unknown): string | null {
	const text = plainValue(value);
	return text.trim() ? text : null;
}

/**
 * How to draw an envelope (app/core/action_executors.py `card()`): an email
 * (`type: email`, or no type and an address or a body), one message to
 * Trash (`type: trash`), a coding session to start (`type: session.start`),
 * a hand-off, or every field listed.
 */
export function cardView(card: AgentActionCard | null | undefined): CardView {
	const c = record(card) ?? {};
	const base = { account: filled(c.account), addresses: [], subject: null, body: null, bodyLabel: null, inReplyTo: null, note: filled(c.note) };
	if (c.type === 'session.start') {
		// The project, the model and the whole prompt the session starts with.
		const project = record(c.project);
		const rows: CardRow[] = [];
		const where = project ? filled(project.name) ?? filled(project.id) : filled(c.project);
		if (where) rows.push({ label: 'Project', value: where });
		const model = filled(c.model_label) ?? filled(c.model);
		if (model) rows.push({ label: 'Model', value: model });
		return {
			...base, layout: 'session', addresses: rows, body: typeof c.prompt === 'string' ? c.prompt : null,
			bodyLabel: 'Prompt', rows: rowsOf(c, SESSION_KEYS)
		};
	}
	if (c.type === 'handoff' || c.type === 'unavailable') {
		return { ...base, account: null, note: null, layout: c.type === 'handoff' ? 'handoff' : 'fields', rows: rowsOf(record(c.fields) ?? {}, new Set()) };
	}
	if (c.type === 'trash') {
		const message = record(c.message) ?? {};
		const addresses: CardRow[] = [];
		const mailbox = filled(c.from);
		if (mailbox) addresses.push({ label: 'Mailbox', value: mailbox });
		const sender = filled(message.from);
		if (sender) addresses.push({ label: 'From', value: sender });
		const date = filled(message.date);
		return {
			...base, layout: 'trash', addresses, subject: filled(message.subject),
			rows: [...(date ? [{ label: 'Date', value: date }] : []), ...rowsOf(message, new Set(['from', 'subject', 'date'])), ...rowsOf(c, TRASH_KEYS)]
		};
	}
	const addresses: CardRow[] = [];
	for (const [key, name] of [['from', 'From'], ['to', 'To'], ['cc', 'Cc'], ['bcc', 'Bcc']] as const) {
		const value = filled(c[key]);
		if (value) addresses.push({ label: name, value });
	}
	const body = typeof c.body === 'string' ? c.body : null;
	// An email says so, or names no type and has an address or a body. A type
	// this app does not know is listed field by field, even with a `body`.
	const email = c.type === 'email' || (c.type == null && (addresses.length > 0 || body !== null));
	if (!email) return { ...base, layout: 'fields', rows: rowsOf(c, new Set(['type', 'kind', 'account', 'editable', 'note'])) };
	const original = record(c.in_reply_to);
	const inReplyTo = original ? [filled(original.from), filled(original.subject)].filter(Boolean).join(' · ') || null : null;
	return { ...base, layout: 'email', addresses, subject: filled(c.subject), body, inReplyTo, rows: rowsOf(c, EMAIL_KEYS) };
}

/** Card types that are a message, whose `text` the owner may edit when the envelope allows it. */
const MESSAGE_TYPES = new Set(['chat.post']);

/**
 * The payload key the owner may edit on the card, never a recipient: an
 * email's `body` (unless its envelope names other editable keys), or a
 * message's `text` when the envelope names it as editable. A type this app
 * does not know offers no edit, whatever it says. Null: no Edit.
 */
export function editableBodyKey(card: AgentActionCard | null | undefined, payload: Record<string, unknown> | null | undefined): string | null {
	if (!card || !payload) return null;
	const email = cardView(card).layout === 'email';
	const message = typeof card.type === 'string' && MESSAGE_TYPES.has(card.type);
	const named = Array.isArray(card.editable) ? card.editable.filter((k): k is string => typeof k === 'string') : null;
	// The body only on an email; `text` only on a message whose envelope says so.
	const key = named ? named.find((k) => (k === 'body' && email) || (k === 'text' && message)) : email ? 'body' : undefined;
	return key && typeof payload[key] === 'string' ? key : null;
}

/** The payload with only `key` replaced by the owner's text. */
export function editedPayload(payload: Record<string, unknown>, key: string, text: string): Record<string, unknown> {
	return { ...payload, [key]: text };
}

// ── Words ───────────────────────────────────────────────────────────────

/** What a kind is called on its card. */
export function kindLabel(kind: string): string {
	switch (kind) {
		case 'mail.send': return 'Email';
		case 'mail.reply': return 'Email reply';
		case 'mail.forward': return 'Forward';
		case 'mail.trash': return 'Delete';
		case 'chat.post': return 'Message';
		case 'session.start': return 'Coding session';
		default: return kind.startsWith('money.') || kind.startsWith('account.') ? 'Handed to you' : 'Action';
	}
}

/** The approve button's words. */
export function approveLabel(kind: string, card: AgentActionCard | null | undefined): string {
	if (kind === 'mail.trash') {
		const c = (card ?? {}) as Record<string, unknown>;
		const count = typeof c.count === 'number' ? c.count : 1;
		return count > 1 ? `Move ${count} to Trash` : 'Move to Trash';
	}
	if (kind.startsWith('mail.')) return 'Approve and send';
	if (kind === 'chat.post') return 'Approve and post';
	if (kind === 'session.start' || (card as Record<string, unknown> | null | undefined)?.type === 'session.start') return 'Approve and start';
	return 'Approve';
}

/** The pressed button's words while the decision is on its way. */
export function busyLabel(kind: string): string {
	if (kind === 'session.start') return 'Starting…';
	if (kind === 'chat.post') return 'Posting…';
	if (kind === 'mail.trash') return 'Moving…';
	if (kind.startsWith('mail.')) return 'Sending…';
	return 'Saving…';
}

/** An approved action on its way, in its own words: a session starts, mail sends. */
function progressWords(kind: string): { waiting: string; now: string; not: string } {
	if (kind === 'session.start') return { waiting: 'Waiting to start.', now: 'Starting now…', not: 'Not started' };
	if (kind === 'chat.post') return { waiting: 'Waiting to post.', now: 'Posting now…', not: 'Not posted' };
	if (kind === 'mail.trash') return { waiting: 'Waiting to move it.', now: 'Moving to Trash…', not: 'Not moved' };
	if (kind.startsWith('mail.')) return { waiting: 'Waiting to send.', now: 'Sending now…', not: 'Not sent' };
	return { waiting: 'Waiting to run.', now: 'Running now…', not: 'Not done' };
}

function doneVerb(kind: string): string {
	if (kind === 'mail.trash') return 'Moved to Trash';
	if (kind === 'chat.post') return 'Posted';
	if (kind === 'session.start') return 'Started';
	if (kind.startsWith('mail.')) return 'Sent';
	return 'Done';
}

/** The never-kinds' rule, in one line. */
export function handedRule(kind: string): string {
	if (kind === 'account.password') return 'Change passwords: never. Handed to you.';
	return 'Pay, refund, move money: never. Handed to you.';
}

const VIA: Record<string, string> = {
	app: 'in the app',
	typed: 'in the conversation',
	chat_app: 'from the chat app',
	rule: 'by a standing rule'
};

/** "9:41 AM" today, "Yesterday 9:41 AM" or "Dec 9, 9:41 AM" before. */
export function whenLabel(iso: string | null | undefined, now: Date = new Date()): string {
	if (!iso || Number.isNaN(Date.parse(iso))) return '';
	const d = new Date(iso);
	const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
	return sameDay ? d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }) : formatMessageTime(d, { now });
}

/** How long something has waited: "12 min", "4 h 38 min", "2 days". */
export function waitedFor(iso: string | null | undefined, now: number = Date.now()): string {
	if (!iso || Number.isNaN(Date.parse(iso))) return '';
	const minutes = Math.max(0, Math.floor((now - Date.parse(iso)) / 60_000));
	if (minutes < 1) return 'just now';
	if (minutes < 60) return `${minutes} min`;
	const hours = Math.floor(minutes / 60);
	if (hours < 24) return minutes % 60 ? `${hours} h ${minutes % 60} min` : `${hours} h`;
	const days = Math.floor(hours / 24);
	return days === 1 ? '1 day' : `${days} days`;
}

export type CardPhase = 'waiting' | 'handed' | 'sending' | 'settled';
export type CardTone = 'live' | 'done' | 'warn' | 'failed' | 'quiet';

/** Statuses a decision can no longer change. */
const FINISHED = new Set(['done', 'failed', 'skipped', 'replaced', 'cancelled']);

/** Whether an action can still change on its own or by a decision. */
export function isFinished(status: string): boolean {
	return FINISHED.has(status);
}

export function cardPhase(action: Pick<AgentAction, 'status'>): CardPhase {
	switch (action.status) {
		case 'waiting': return 'waiting';
		case 'handed': return 'handed';
		case 'approved':
		case 'executing': return 'sending';
		default: return 'settled';
	}
}

export interface Outcome {
	/** The one line a decided card collapses to. */
	text: string;
	/** Who decided it and where ("approved from the chat app"); empty when not decided. */
	by: string;
	tone: CardTone;
}

function ownerResult(result: unknown): string | null {
	const owner = result && typeof result === 'object' ? (result as Record<string, unknown>).owner : null;
	return typeof owner === 'string' ? owner : null;
}

/** Whether a stored decision was Send again, under its name or its first one (`resend`). */
export function sentAgain(decision: StoredAgentActionDecision | null | undefined): boolean {
	return decision === 'send_again' || decision === 'resend';
}

/** The line a card shows once it is no longer waiting for the owner. */
export function outcomeLine(action: AgentAction, now: Date = new Date()): Outcome {
	const decided = whenLabel(action.decided_at, now);
	const at = (iso: string | null) => {
		const when = whenLabel(iso, now);
		return when ? `, ${when}` : '';
	};
	const via = action.decided_via ? VIA[action.decided_via] ?? '' : '';
	// An unsure send the owner settled after checking Sent.
	const owner = ownerResult(action.result);
	const verb = owner ? 'checked' : action.decision === 'skip' ? 'skipped' : action.decision === 'dismiss' ? 'dismissed'
		: action.decision === 'done' ? 'marked done' : sentAgain(action.decision) ? 'sent again' : 'approved';
	const by = action.decision && via ? `${verb.charAt(0).toUpperCase() + verb.slice(1)} ${via}` : '';
	switch (action.status) {
		case 'done':
			if (owner === 'confirmed_sent') return { text: `You checked: it was sent${at(action.decided_at)}`, by, tone: 'done' };
			if (action.decision === 'done') return { text: `Done by you${at(action.decided_at)}`, by, tone: 'done' };
			return {
				text: `${doneVerb(action.kind)} ${action.edited ? 'with your edits' : 'exactly as approved'}${at(action.executed_at ?? action.decided_at)}`,
				by, tone: 'done'
			};
		case 'approved':
			if (sentAgain(action.decision)) return { text: `Sending again${decided ? `, ${decided}` : ''}…`, by, tone: 'live' };
			return { text: `Approved${decided ? `, ${decided}` : ''}. ${progressWords(action.kind).waiting}`, by, tone: 'live' };
		case 'executing':
			return { text: progressWords(action.kind).now, by, tone: 'live' };
		case 'failed':
			return { text: `${progressWords(action.kind).not}: ${action.error?.trim() || 'the provider refused it.'}`, by, tone: 'failed' };
		case 'unsure':
			return { text: 'Could not tell whether this was sent: check Sent', by, tone: 'warn' };
		case 'skipped':
			if (owner === 'did_not_go') return { text: `You said it didn't go${at(action.decided_at)}. Nothing more will be sent.`, by, tone: 'quiet' };
			return { text: `${action.decision === 'dismiss' ? 'Dismissed' : 'Skipped'}${at(action.decided_at)}`, by, tone: 'quiet' };
		case 'replaced':
			return { text: 'Replaced by a newer version', by: '', tone: 'quiet' };
		case 'cancelled':
			return { text: 'Cancelled when the agent was retired', by: '', tone: 'quiet' };
		case 'handed':
			return { text: 'Handed to you', by: '', tone: 'warn' };
		default:
			return { text: 'Waiting for you', by: '', tone: 'live' };
	}
}

// ── Finding a card ──────────────────────────────────────────────────────

/** How long the ring stays on a card the waiting strip jumped to. */
export const ACTION_RING_MS = 2000;

/** The rendered card of one action under `root`, or null when it is not drawn. */
export function agentActionCard(root: ParentNode, actionId: string): HTMLElement | null {
	// Compared as values, never built into a selector.
	for (const element of root.querySelectorAll<HTMLElement>('[data-agent-action]')) {
		if (element.getAttribute('data-agent-action') === actionId) return element;
	}
	return null;
}

/**
 * Scroll an action's card to the middle of its scroller, move focus to it
 * (a keyboard or screen reader user lands on it too) and ring it for two
 * seconds. False when it is not drawn (nothing moves then). The same
 * behaviour as the phone notification's `focusAgentPost`; once that is on
 * main this calls it with the card's own element.
 */
export function focusAgentAction(actionId: string, root: ParentNode = document): boolean {
	const card = agentActionCard(root, actionId);
	if (!card) return false;
	const reduced = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
	revealInTranscript(card, 'center');
	card.focus?.({ preventScroll: true });
	card.animate?.(
		[
			{ outline: '2px solid var(--ring)', outlineOffset: '3px' },
			{ outline: '2px solid transparent', outlineOffset: '3px' }
		],
		{ duration: ACTION_RING_MS, easing: reduced ? 'step-end' : 'ease-in' }
	);
	return true;
}
