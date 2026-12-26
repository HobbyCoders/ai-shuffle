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
 *
 * "Needs you" is what the phone's alert follows (backend:
 * app/services/attention_dispatcher.py): a card in the conversation, an
 * undecided action, or the agent waiting for him to write back (a post that
 * asked, its own NotifyDevices request). A typed question is not one
 * ($lib/stores/session/prose-waits).
 */
import type { Session } from '$lib/api/client';
import { deriveStatus, type OpenSessionNeeds, type SessionCardStatus } from '../session-card-data';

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
const NEEDS: ReadonlySet<SessionCardStatus> = new Set(['needs_permission', 'has_question']);

type AgentStatus = { status?: string | null; waiting_count?: number | null; needs_reply?: boolean | null };

export function agentRowState(
	agent: AgentStatus,
	conversation: SessionCardStatus | null | undefined
): AgentRowState {
	const count = Number(agent.waiting_count);
	const waiting = Number.isFinite(count) && count > 0 ? Math.floor(count) : null;
	let kind: AgentRowKind;
	if (conversation && NEEDS.has(conversation)) kind = 'needs';
	// An offline worker can take neither a decision nor an answer; the count still shows.
	else if (conversation === 'offline') kind = 'offline';
	else if (waiting !== null || agent.needs_reply === true) kind = 'needs';
	else if (conversation && LIVE.has(conversation)) kind = 'working';
	else if (agent.status === 'working' || agent.status === 'quiet') kind = agent.status;
	else kind = 'idle';
	return { kind, label: LABELS[kind], waiting };
}

/** What the conversation shows that can make the row say "Needs you". */
export interface AgentConversationNeeds {
	session: Pick<Session, 'is_remote' | 'remote_runtime_state'>;
	attention: { count: number; kind: 'permission' | 'question' } | null;
	vault: boolean;
	open: OpenSessionNeeds | null;
}

/**
 * Whether the row says "Needs you", for the tab title: the page has no rows
 * to read a status from (in a narrow window the sidebar mounts only while its drawer
 * is open). `conversation` is null when the chat is not in the list. The rest
 * of what a row's status is derived from (a run, a pull request, a failure)
 * only tells the other states apart.
 */
export function agentNeedsYou(agent: AgentStatus, conversation: AgentConversationNeeds | null): boolean {
	const status = conversation && deriveStatus({
		remoteRuntimeState: conversation.session.is_remote ? conversation.session.remote_runtime_state ?? 'unknown' : null,
		streaming: false,
		attention: conversation.attention,
		vault: conversation.vault,
		isActive: true,
		open: conversation.open
	});
	return agentRowState(agent, status).kind === 'needs';
}
