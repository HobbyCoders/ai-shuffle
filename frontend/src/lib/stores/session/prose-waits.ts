/**
 * Which prose questions wait on the user: every chat's (./prose-questions)
 * but the owner agent's conversation, on its own worker or mirrored here. A
 * question typed there is only text; it waits on the owner through its cards
 * and posts instead (issue #2261, backend: app/services/attention_dispatcher.py).
 *
 * The rule is applied where the marks are read, so it follows the agent: a
 * conversation already marked is let go once the agent is known, and is an
 * ordinary chat again after the agent is retired. Read inside a `$derived`.
 */
import { ownerAgent } from '$lib/stores/agent.svelte';
import type { ChatMessage } from '../types';
import { isTranscriptProseDismissed, withoutSession } from './prose-questions';

/** The remembered questions (`proseQuestionSessions`) that wait on the user. */
export function waitingProseSessions(sessions: ReadonlySet<string>): ReadonlySet<string> {
	return withoutSession(sessions, ownerAgent.conversationId);
}

/** Whether the open session's trailing question does not wait: settled away, or the agent's. */
export function openProseSetAside(
	dismissals: ReadonlyMap<string, ReadonlySet<string>>,
	sessionId: string | null | undefined,
	messages: readonly ChatMessage[] | null | undefined
): boolean {
	return ownerAgent.isConversation(sessionId) || isTranscriptProseDismissed(dismissals, sessionId, messages);
}
