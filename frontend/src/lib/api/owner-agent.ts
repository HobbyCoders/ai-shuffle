/**
 * The owner's always-on agent (backend: app/api/owner_services.py, issue #2261).
 *
 * `GET /owner/agent` answers the agent this worker holds, the display copy
 * another worker published (`remote: true`), or null when none exists.
 * `POST /owner/agent` creates it on `worker_id`, or returns the one that
 * already exists; a refusal is a 409 whose detail is a sentence for the owner.
 * `DELETE /owner/agent` retires it.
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

/** Create the agent on `workerId` (or get the existing one). Throws the API error. */
export async function startOwnerAgent(workerId: string | null): Promise<OwnerAgent> {
	const body = await api.post<unknown>('/owner/agent', workerId ? { worker_id: workerId } : {});
	if (!isOwnerAgent(body)) throw new Error('The agent could not be started.');
	return body;
}
