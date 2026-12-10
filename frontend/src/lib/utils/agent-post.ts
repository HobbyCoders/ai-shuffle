/**
 * What an owner-agent post card shows (issue #2261). A post arrives as a
 * `system.note` event with subtype `agent_post`; its data comes from
 * `app/core/agent_poster.py:note_data`. Every field but the text may be
 * missing, and a missing one is left out: the source line never says "null",
 * "0s" or "$0.00".
 */
import type { ChatMessage } from '$lib/stores/types';
import { formatDuration } from './work-log';
import { formatUsd } from './generation-choice';

export const AGENT_POST_SUBTYPE = 'agent_post';

export interface AgentPostView {
	/** The post, as the agent wrote it (untrusted markdown). */
	text: string;
	/** The quiet source line, in order: duty, trigger, duration, cost. */
	source: string[];
	/** The run's own session, for "Show the work". */
	runSessionId: string | null;
	/** The morning brief's title line ("Morning brief, Wed 9 Dec"), host-written; null otherwise. */
	title: string | null;
}

export function isAgentPost(message: Pick<ChatMessage, 'type' | 'systemSubtype'>): boolean {
	return message.type === 'system' && message.systemSubtype === AGENT_POST_SUBTYPE;
}

function text(value: unknown): string | null {
	if (typeof value !== 'string') return null;
	const trimmed = value.trim();
	return trimmed ? trimmed : null;
}

function positive(value: unknown): number | null {
	const n = typeof value === 'number' ? value : typeof value === 'string' && value.trim() ? Number(value) : NaN;
	return Number.isFinite(n) && n > 0 ? n : null;
}

export function agentPostView(message: Pick<ChatMessage, 'content' | 'systemData'>): AgentPostView {
	const data = (message.systemData ?? {}) as Record<string, unknown>;
	const source: string[] = [];
	const duty = text(data.duty_name);
	if (duty) source.push(duty);
	const trigger = text(data.trigger);
	if (trigger) source.push(trigger);
	const duration = positive(data.duration_ms);
	// Under half a second rounds to "0s", which says nothing.
	if (duration !== null && duration >= 500) source.push(formatDuration(duration));
	const cost = positive(data.cost_usd);
	if (cost !== null) source.push(formatUsd(cost));
	return {
		text: text(data.text) ?? text(message.content) ?? '',
		source,
		runSessionId: text(data.run_session_id),
		title: data.kind === 'brief' ? text(data.title) : null
	};
}
