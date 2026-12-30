/**
 * Which message owns the streaming cursor while a turn runs, and which thought
 * the working line under the transcript speaks for.
 *
 * Pure and framework-free, so it can be unit-tested in isolation.
 *
 * The phantom: the turn-start synthetic streaming message (`ws-stream-…`, empty
 * content) is re-appended to the tail of the message list by the WS-merge for as
 * long as no real assistant text is streaming (session-init.ts, Phase 2). It
 * renders no body, so it must not take the cursor from a real streaming message.
 */

import type { ChatMessage } from '../types';

/**
 * A "phantom" assistant message: an empty streaming assistant-text that
 * occupies the tail but renders nothing the user perceives as activity. This is
 * the turn-start synthetic (or the SDK's pre-content `start_assistant_message`)
 * before any real text has streamed. Treated as transparent everywhere so it
 * cannot steal the streaming anchor.
 */
export function isEmptyStreamingAssistantText(m: ChatMessage): boolean {
	return (
		m.role === 'assistant' &&
		(m.type === 'text' || m.type === undefined) &&
		m.streaming === true &&
		(m.content ?? '').trim() === ''
	);
}

/**
 * Whether a text/undefined assistant message should render its bubble at all.
 *
 * The turn-start synthetic (an empty streaming assistant-text) is re-appended to
 * the tail during post-tool think-gaps and while parked on a subagent. When it
 * is NOT the streaming anchor it renders only a bare "Name • time" header — no
 * body, no inline cursor — which reads as a second, confusing streaming
 * indicator (the empty "Principal Engineer …" bubble in the chat). Suppress it
 * so the activity signal is the working line under the transcript
 * or the real streaming message's own inline cursor.
 *
 * Renders ⟺ the message has content, OR it is the active streaming anchor (which
 * owns the inline cursor / placeholder dots even before its first delta lands).
 *
 * @param content        The message's text content.
 * @param isStreamAnchor Whether this message is the streaming anchor for the turn
 *                       (i.e. messageIndex === findStreamingAnchorIndex(...)).
 */
export function shouldRenderAssistantText(
	content: string | undefined,
	isStreamAnchor: boolean
): boolean {
	return Boolean(content) || isStreamAnchor;
}

/**
 * Index of the message that should own the single streaming indicator / cursor,
 * or -1 if none. Only ONE message shows the bouncing dots, otherwise a row of
 * them appears after every tool call. Trailing EMPTY streaming assistant-text
 * messages (the phantom) are skipped so the anchor lands on the real streaming
 * message — or on nothing (-1), which keeps the phantom rendering invisibly (streaming=false → empty body).
 */
export function findStreamingAnchorIndex(messages: ChatMessage[]): number {
	for (let i = messages.length - 1; i >= 0; i--) {
		const m = messages[i];
		if (!m.streaming) continue;
		if (isEmptyStreamingAssistantText(m)) continue;
		return i;
	}
	return -1;
}

/** The anchor by identity: an index only holds for the array it was taken from. */
export function streamingAnchorId(messages: ChatMessage[]): string | null {
	return messages[findStreamingAnchorIndex(messages)]?.id ?? null;
}

/**
 * Whether the working line stands under the transcript: for the whole turn,
 * whatever its newest row is. A line that came and went with every call read as
 * flicker. Only a question for the owner takes its place, since nothing works
 * while it waits.
 */
export function workingLineShown(messages: ChatMessage[], isStreaming: boolean, questionWaiting: boolean): boolean {
	return isStreaming && !questionWaiting && messages.length > 0;
}

/**
 * The thought the model is having now, or null. The working line under the
 * transcript speaks for it ("Thinking for 12s") and opens it.
 *
 * `id` is the reducer's: only it knows the thought goes on when another agent's
 * message or a post lands behind it. The search is from the tail, where it is,
 * and there is none while nothing is being thought.
 */
export function liveThought(messages: ChatMessage[], id: string | null | undefined): ChatMessage | null {
	return (id && messages.findLast((message) => message.id === id)) || null;
}
