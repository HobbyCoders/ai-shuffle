/**
 * What a chat that is not open waits on the user for (the sidebar's Needs you).
 *
 * The server owns the numbers: it publishes them (`session_attention`, and the
 * `session_attention_snapshot` on connect) after every prompt is opened or
 * closed. Permissions and questions are two queues, so a frame about one of
 * them replaces that part only. Nothing here adds prompts up frame by frame.
 */
export interface SessionAttention {
	/** Outstanding prompts (permissions + questions) for the session. */
	count: number;
	/** The row's label; a permission outranks a question. */
	kind: 'permission' | 'question';
	/** How many of `count` are questions. */
	questions: number;
}

export type AttentionMap = Map<string, SessionAttention>;

/** An entry from the two queues' sizes, or null when neither waits. */
export function attentionOf(permissions: number, questions: number): SessionAttention | null {
	const count = permissions + questions;
	return count > 0 ? { count, kind: permissions > 0 ? 'permission' : 'question', questions } : null;
}

/** An entry from the server's count. A worker from before the split sends no
 *  `questions`: its kind then stands for the whole count. */
export function serverAttention(data: { count?: unknown; kind?: unknown; questions?: unknown }): SessionAttention | null {
	const count = Number(data.count) || 0;
	const questions = typeof data.questions === 'number' ? data.questions : data.kind === 'question' ? count : 0;
	return attentionOf(count - questions, questions);
}

/** The map with one session's entry set, or removed for null. */
export function withAttention(map: AttentionMap, sessionId: string, entry: SessionAttention | null): AttentionMap {
	if (!entry && !map.has(sessionId)) return map;
	const next = new Map(map);
	if (entry) next.set(sessionId, entry);
	else next.delete(sessionId);
	return next;
}

/** The map with one of a session's two queues set to `size`; the other stays. */
export function withQueue(map: AttentionMap, sessionId: string, kind: SessionAttention['kind'], size: number): AttentionMap {
	const prev = map.get(sessionId);
	const questions = prev?.questions ?? 0;
	const permissions = (prev?.count ?? 0) - questions;
	return withAttention(map, sessionId, kind === 'question' ? attentionOf(permissions, size) : attentionOf(size, questions));
}
