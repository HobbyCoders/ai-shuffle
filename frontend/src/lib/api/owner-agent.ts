/**
 * The owner's always-on agent (backend: app/api/owner_services.py, issue #2261).
 *
 * `GET /owner/agent` answers the agent this worker holds, the display copy
 * another worker published (`remote: true`), or null when none exists.
 * `POST /owner/agent` creates it on `worker_id`, or returns the one that
 * already exists; a refusal is a 409 whose detail is a sentence for the owner.
 * `PATCH /owner/agent` renames it and `DELETE /owner/agent` retires it.
 * `GET /owner/agent/actions` and `POST /owner/agent/actions/{id}/decide` list
 * and decide what the agent asked to send, post or delete (below).
 */
import { api } from './client';

export type OwnerAgentStatus = 'idle' | 'working' | 'quiet';

export interface OwnerAgent {
	id: string;
	name: string;
	conversation_session_id: string | null;
	home_device_id: string | null;
	status: OwnerAgentStatus | string;
	waiting_count: number;
	/** It waits for the owner to write back: a post asked, or its own NotifyDevices request stands.
	 *  Absent (an older worker): no. */
	needs_reply?: boolean;
	/** Set when this worker only shows another worker's agent. */
	remote?: boolean;
}

function isOwnerAgent(value: unknown): value is OwnerAgent {
	if (!value || typeof value !== 'object') return false;
	const v = value as Record<string, unknown>;
	return typeof v.id === 'string' && !!v.id && typeof v.name === 'string';
}

/** The agent, or null when none exists (or the answer is not one). */
export async function getOwnerAgent(): Promise<OwnerAgent | null> {
	const body = await api.get<unknown>('/owner/agent', { cache: 'no-store' });
	return isOwnerAgent(body) ? body : null;
}

/**
 * Retire the agent (`DELETE /owner/agent`): it stops, its duties stop, and its
 * conversation becomes an ordinary chat. Resolves whether this call retired
 * one (false: none was active). Throws the API error, a 409 whose detail is
 * a sentence when the agent's worker is offline.
 */
export async function retireOwnerAgent(): Promise<boolean> {
	const body = await api.delete<unknown>('/owner/agent');
	return !!body && typeof body === 'object' && (body as Record<string, unknown>).retired === true;
}

/** The longest name the server takes. */
export const AGENT_NAME_MAX = 80;

/**
 * Rename the agent and its conversation (`PATCH /owner/agent`), wherever it
 * lives. Resolves to the renamed agent; throws the API error, a 409 whose
 * detail is a sentence when nothing was renamed.
 */
export async function renameOwnerAgent(name: string): Promise<OwnerAgent> {
	const body = await api.patch<unknown>('/owner/agent', { name });
	if (!isOwnerAgent(body)) throw new Error('The agent could not be renamed.');
	return body;
}

/** Create the agent on `workerId` (or get the existing one). Throws the API error. */
export async function startOwnerAgent(workerId: string | null): Promise<OwnerAgent> {
	const body = await api.post<unknown>('/owner/agent', workerId ? { worker_id: workerId } : {});
	if (!isOwnerAgent(body)) throw new Error('The agent could not be started.');
	return body;
}

// ── Pending actions (phase 2) ─────────────────────────────────────────────
// What the agent wants to send, post or delete, stored by the app with its
// exact content and performed by the app once the owner approves it. Any
// worker answers; another worker forwards to the agent's own.

export type AgentActionStatus =
	| 'waiting' | 'approved' | 'executing' | 'done' | 'failed' | 'unsure'
	| 'skipped' | 'handed' | 'replaced' | 'cancelled';

/**
 * `done` / `dismiss` settle a hand-off, or an unsure send the owner checked
 * ("it went" / "it didn't go"); `send_again` sends an unsure one once more.
 */
export type AgentActionDecision = 'approve' | 'skip' | 'done' | 'dismiss' | 'send_again';

/**
 * A row's stored decision: one of the above, or `resend`, the first name of
 * Send again (rows decided with it before the attempt check). Only ever read.
 */
export type StoredAgentActionDecision = AgentActionDecision | 'resend';

/** What the card shows: the executor's envelope, a hand-off, or `unavailable`. */
export type AgentActionCard = { type?: string } & Record<string, unknown>;

export interface AgentAction {
	id: string;
	agent_id: string;
	/** Four digits, the same on every surface (typed and chat-app approvals name it). */
	code: string;
	kind: string;
	provider: string;
	status: AgentActionStatus | string;
	summary: string;
	why: string | null;
	rule: string;
	payload: Record<string, unknown> | null;
	payload_hash: string;
	original_payload: Record<string, unknown> | null;
	edited: boolean;
	post_id: string | null;
	replaces_id: string | null;
	depends_on: string | null;
	decision: StoredAgentActionDecision | null;
	decided_via: string | null;
	attempts: number;
	result: unknown;
	error: string | null;
	decided_at: string | null;
	executed_at: string | null;
	created_at: string | null;
	updated_at: string | null;
	card: AgentActionCard;
}

/** `open`: not yet finished; `needs_owner`: waiting, handed or unsure (the sidebar's count). */
export type AgentActionState = 'open' | 'needs_owner' | 'all';

/** The most ids one list request takes. */
export const MAX_ACTION_IDS = 100;

/** Codes a refused decision carries in `detail.code`. */
export type AgentActionRefusal = 'needs_card' | 'already_decided' | 'refused' | 'unavailable' | 'not_found';

/** A refused list or decision: the server's sentence, and the action as it stands now. */
export class AgentActionError extends Error {
	constructor(
		message: string,
		readonly code: AgentActionRefusal | 'error',
		readonly action: AgentAction | null = null,
		readonly status = 0
	) {
		super(message);
		this.name = 'AgentActionError';
	}
}

export function isAgentAction(value: unknown): value is AgentAction {
	if (!value || typeof value !== 'object') return false;
	const v = value as Record<string, unknown>;
	return typeof v.id === 'string' && !!v.id && typeof v.status === 'string'
		&& typeof v.payload_hash === 'string' && typeof v.kind === 'string';
}

const REFUSALS: ReadonlySet<string> = new Set(['needs_card', 'already_decided', 'refused', 'unavailable', 'not_found']);

/** The API's refusal (`409 {detail: {code, message, action}}`) as an AgentActionError. */
function actionError(error: unknown, fallback: string): AgentActionError {
	const status = typeof (error as { status?: unknown })?.status === 'number' ? (error as { status: number }).status : 0;
	const body = (error as { body?: unknown })?.body;
	const detail = body && typeof body === 'object' ? (body as Record<string, unknown>).detail : null;
	if (detail && typeof detail === 'object') {
		const d = detail as Record<string, unknown>;
		const code = typeof d.code === 'string' && REFUSALS.has(d.code) ? (d.code as AgentActionRefusal) : 'error';
		const message = typeof d.message === 'string' && d.message.trim() ? d.message : fallback;
		return new AgentActionError(message, code, isAgentAction(d.action) ? d.action : null, status);
	}
	const text = typeof (error as { detail?: unknown })?.detail === 'string' ? (error as { detail: string }).detail : '';
	return new AgentActionError(text || fallback, 'error', null, status);
}

/**
 * The agent's actions, newest first. `ids` (at most MAX_ACTION_IDS) narrows
 * the answer to those. Throws an AgentActionError (`unavailable` when the
 * agent's worker can't be reached).
 */
export async function listAgentActions(
	state: AgentActionState,
	{ ids, limit }: { ids?: string[]; limit?: number } = {}
): Promise<AgentAction[]> {
	const query = new URLSearchParams({ state });
	if (ids?.length) query.set('ids', ids.slice(0, MAX_ACTION_IDS).join(','));
	if (limit) query.set('limit', String(limit));
	let body: unknown;
	try {
		body = await api.get<unknown>(`/owner/agent/actions?${query}`, { cache: 'no-store' });
	} catch (error) {
		throw actionError(error, 'The waiting actions could not be loaded.');
	}
	const actions = body && typeof body === 'object' ? (body as Record<string, unknown>).actions : null;
	return Array.isArray(actions) ? actions.filter(isAgentAction) : [];
}

/**
 * Decide one action. `expectedHash` is the hash of what the card showed;
 * a different stored version is refused with `needs_card` and the current
 * action, so the card redraws instead of approving text the owner did not
 * see. `editedPayload` (approve only) carries the owner's edit. `requestId`
 * makes a retry safe. `send_again` also carries `expectedAttempts`, the attempt
 * count the card showed: a card drawn before the last send again is refused
 * with `needs_card` instead of sending once more. Throws an AgentActionError.
 */
export async function decideAgentAction(
	id: string,
	decision: AgentActionDecision,
	{ expectedHash, editedPayload = null, requestId, expectedAttempts }: {
		expectedHash: string;
		editedPayload?: Record<string, unknown> | null;
		requestId: string;
		expectedAttempts?: number;
	}
): Promise<{ action: AgentAction; already: boolean }> {
	let body: unknown;
	try {
		body = await api.post<unknown>(`/owner/agent/actions/${encodeURIComponent(id)}/decide`, {
			decision, expected_hash: expectedHash, edited_payload: editedPayload, request_id: requestId,
			...(decision === 'send_again' ? { expected_attempts: expectedAttempts ?? 0 } : {})
		});
	} catch (error) {
		throw actionError(error, 'That decision could not be saved.');
	}
	const b = (body && typeof body === 'object' ? body : {}) as Record<string, unknown>;
	if (!isAgentAction(b.action)) throw new AgentActionError('That decision could not be saved.', 'error');
	return { action: b.action, already: b.already === true };
}
