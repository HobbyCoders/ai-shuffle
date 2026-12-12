/**
 * What an owner-agent post card shows (issue #2261). A post arrives as a
 * `system.note` event with subtype `agent_post`; its data comes from
 * `app/core/agent_poster.py:note_data`. Every field but the text may be
 * missing, and a missing one is left out: the source line never says "null",
 * "0s" or "$0.00".
 */
import type { ChatMessage } from '$lib/stores/types';
import { apiBase } from '$lib/api/runtime';
import { formatDuration } from './work-log';
import { formatUsd } from './generation-choice';

export const AGENT_POST_SUBTYPE = 'agent_post';

/** A long task's progress line (`kind: progress`), updated in place. */
export interface AgentPostProgress {
	done: boolean;
	/** When the line last changed (host time, ISO); null when missing or unreadable. */
	updatedAt: string | null;
}

/** A file a run attached to the post, downloaded from the artifact store. */
export interface AgentPostFile {
	hash: string;
	/** Untrusted text: render it as text only. */
	name: string;
	size: number | null;
	/** The download link; the conversation authorizes it on any worker. */
	href: string;
}

const HASH = /^[0-9a-f]{64}$/;

export interface AgentPostView {
	/** The post, as the agent wrote it (untrusted markdown). */
	text: string;
	/** The quiet source line, in order: duty, trigger, duration, cost. */
	source: string[];
	/** The run's own session, for "Show the work". */
	runSessionId: string | null;
	/** The morning brief's title line ("Morning brief, Wed 9 Dec"), host-written; null otherwise. */
	title: string | null;
	/** Set for a task's progress line; null for any other post. */
	progress: AgentPostProgress | null;
	/** At most five, in the order attached; a malformed entry is left out. */
	files: AgentPostFile[];
}

function progressOf(data: Record<string, unknown>): AgentPostProgress | null {
	if (data.kind !== 'progress') return null;
	const at = text(data.updated_at);
	return { done: data.done === true, updatedAt: at && !isNaN(new Date(at).getTime()) ? at : null };
}

function filesOf(data: Record<string, unknown>): AgentPostFile[] {
	if (!Array.isArray(data.files)) return [];
	const session = text(data.session_id);
	const query = session ? `?session_id=${encodeURIComponent(session)}` : '';
	const files: AgentPostFile[] = [];
	for (const entry of data.files.slice(0, 5)) {
		const file = entry && typeof entry === 'object' ? (entry as Record<string, unknown>) : null;
		const hash = typeof file?.hash === 'string' && HASH.test(file.hash) ? file.hash : null;
		if (!file || !hash) continue;
		const size = typeof file.size === 'number' && Number.isFinite(file.size) && file.size >= 0 ? file.size : null;
		files.push({ hash, name: text(file.name) ?? 'file', size, href: `${apiBase()}/artifacts/${hash}${query}` });
	}
	return files;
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
		title: data.kind === 'brief' ? text(data.title) : null,
		progress: progressOf(data),
		files: filesOf(data)
	};
}
