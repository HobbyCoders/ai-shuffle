import { writable } from 'svelte/store';

/**
 * Chats this tab knows are a subagent's own (a Task or Swarm child; the
 * server's `is_worker` flag). Such a chat is for reading the transcript and
 * messaging the subagent: it shows no Git controls and no Vault UI.
 * The subagent's Vault requests and approvals show in its main chat
 * instead. Fed by the row a chat is opened with, the session's /live metadata
 * on switch-in (covers reloads and deep links), and the Task and Swarm cards'
 * "open transcript" links.
 */
export const subagentChats = chatSet();

/**
 * Subagent chats an API key's chat started (the server's `agent_fixed`). What
 * the owner sends there runs with the subagent's own agent and model, so the
 * composer shows both and offers neither to pick.
 */
export const fixedAgentChats = chatSet();
export const FIXED_AGENT_NOTE = 'An API key’s chat started this subagent, so it keeps its own agent and model.';

function chatSet() {
	const store = writable<ReadonlySet<string>>(new Set());
	return {
		subscribe: store.subscribe,
		/** Record whether `sessionId` is such a chat. No-op when nothing changes. */
		mark(sessionId: string, included: boolean) {
			store.update((ids) => {
				if (ids.has(sessionId) === included) return ids;
				const next = new Set(ids);
				if (included) next.add(sessionId);
				else next.delete(sessionId);
				return next;
			});
		},
	};
}
