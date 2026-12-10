/**
 * What the pinned agent row says (issue #2261): the agent's status in a word
 * or two, and the count of what is waiting. Pure, so the rules are tested
 * here and AgentRow only renders them.
 *
 * The server's status (idle, working, quiet) comes from the agent's home
 * worker and can be up to a minute old. The conversation's own row, which
 * the sidebar keeps live, wins where it knows better: a turn running, a
 * prompt waiting for the owner (the row is not in Needs you, so the agent
 * row has to say it), or the home worker being offline.
 */
import type { SessionCardStatus } from '../session-card-data';

export type AgentRowKind = 'idle' | 'working' | 'quiet' | 'needs' | 'offline';

export interface AgentRowState {
	kind: AgentRowKind;
	label: string;
	/** What is waiting for the owner; null shows no count. */
	waiting: number | null;
}

const LABELS: Record<AgentRowKind, string> = {
	idle: 'Idle',
	working: 'Working',
	quiet: 'Quiet hours',
	needs: 'Needs you',
	offline: 'Offline'
};

const LIVE: ReadonlySet<SessionCardStatus> = new Set(['working', 'queued', 'parked']);
const NEEDS: ReadonlySet<SessionCardStatus> = new Set(['needs_permission', 'has_question', 'await']);

export function agentRowState(
	agent: { status?: string | null; waiting_count?: number | null },
	conversation: SessionCardStatus | null | undefined
): AgentRowState {
	let kind: AgentRowKind;
	if (conversation && NEEDS.has(conversation)) kind = 'needs';
	else if (conversation && LIVE.has(conversation)) kind = 'working';
	else if (conversation === 'offline') kind = 'offline';
	else if (agent.status === 'working' || agent.status === 'quiet') kind = agent.status;
	else kind = 'idle';
	const count = Number(agent.waiting_count);
	return { kind, label: LABELS[kind], waiting: Number.isFinite(count) && count > 0 ? Math.floor(count) : null };
}
