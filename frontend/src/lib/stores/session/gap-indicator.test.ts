/**
 * Tests for the streaming anchor and what the working line leaves to the rows
 * above it.
 *
 * The turn-start synthetic (an EMPTY streaming assistant-text) gets re-appended
 * to the tail by the WS-merge and, naively, looks like live streaming: it once
 * stole the streaming anchor. These tests pin that the phantom is transparent.
 */

import { holdNotSentRows } from '$lib/utils/not-sent-hold';
import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '../types';
import {
	findStreamingAnchorIndex,
	streamingAnchorId,
	isEmptyStreamingAssistantText,
	shouldRenderAssistantText,
	thinkingBlockLive,
	workingLineShown
} from './gap-indicator';

let _id = 0;
function msg(partial: Partial<ChatMessage>): ChatMessage {
	return {
		id: partial.id ?? `m${_id++}`,
		role: partial.role ?? 'assistant',
		content: partial.content ?? '',
		...partial
	} as ChatMessage;
}

const userMsg = (content = 'do the thing') => msg({ role: 'user', type: 'text', content });
const streamingText = (content: string) =>
	msg({ role: 'assistant', type: 'text', content, streaming: true });
const finalText = (content: string) =>
	msg({ role: 'assistant', type: 'text', content, streaming: false });
/** The turn-start synthetic / SDK pre-content text: empty + streaming. */
const phantom = (content = '') => msg({ role: 'assistant', type: 'text', content, streaming: true });
const runningTool = (name = 'Bash') =>
	msg({ role: 'assistant', type: 'tool_use', toolName: name, toolStatus: 'running', streaming: false });
const completeTool = (name = 'Bash') =>
	msg({ role: 'assistant', type: 'tool_use', toolName: name, toolStatus: 'complete', streaming: false });
const streamingThinking = (content = 'hmm') =>
	msg({ role: 'assistant', type: 'thinking', content, streaming: true });
const runningSubagent = () =>
	msg({ role: 'assistant', type: 'subagent', agentStatus: 'running' });

const SHOWN = true; // thinking blocks shown (default)
const HIDDEN = false; // thinking blocks hidden by preference

describe('isEmptyStreamingAssistantText', () => {
	it('flags an empty streaming assistant text (the synthetic phantom)', () => {
		expect(isEmptyStreamingAssistantText(phantom())).toBe(true);
		expect(isEmptyStreamingAssistantText(phantom('   '))).toBe(true);
		// type omitted defaults to text
		expect(isEmptyStreamingAssistantText(msg({ role: 'assistant', streaming: true, content: '' }))).toBe(true);
	});
});

describe('streamingAnchorId', () => {
	it('finds late output past a row Stop held back, in the array the transcript shows', () => {
		const heldRow = msg({ id: 'row', role: 'user', content: 'queued', metadata: { not_sent: true, not_sent_during_turn: 'live' } });
		const late = msg({ id: 'late', role: 'assistant', type: 'text', content: 'late words', streaming: true });
		const raw = [userMsg(), heldRow, late];
		const shown = holdNotSentRows(raw, 'live').messages;
		expect(findStreamingAnchorIndex(raw)).toBe(2);
		expect(findStreamingAnchorIndex(shown)).toBe(1);
		// The same message either way, so its inline cursor shows.
		expect(streamingAnchorId(shown)).toBe('late');
	});

	it('is null when nothing is streaming', () => {
		expect(streamingAnchorId([userMsg(), finalText('done')])).toBeNull();
	});
});

describe('findStreamingAnchorIndex', () => {
	it('skips a trailing phantom and anchors on the real streaming message before it', () => {
		const msgs = [userMsg(), streamingThinking('reasoning'), phantom()];
		// thinking (index 1) is the real streaming message; phantom (2) is skipped
		expect(findStreamingAnchorIndex(msgs)).toBe(1);
	});

	it('returns -1 when the only streaming message is a phantom', () => {
		const msgs = [userMsg(), completeTool(), phantom()];
		expect(findStreamingAnchorIndex(msgs)).toBe(-1);
	});
});

describe('shouldRenderAssistantText', () => {
	// The empty phantom that is NOT the streaming anchor must be suppressed so the
	// chat never shows a bare "Principal Engineer • time" header with no body.
	it('suppresses an empty phantom that is not the streaming anchor', () => {
		expect(shouldRenderAssistantText('', false)).toBe(false);
		expect(shouldRenderAssistantText(undefined, false)).toBe(false);
	});

	it('renders the active streaming anchor even before its first delta', () => {
		// Anchor owns the inline cursor / placeholder dots; render it even empty.
		expect(shouldRenderAssistantText('', true)).toBe(true);
	});
});

describe('workingLineShown', () => {
	it.each([
		['the prompt', []], ['a running tool', [runningTool()]], ['a finished tool', [completeTool()]],
		['a reply being written', [streamingText('typing…')]], ['thinking', [streamingThinking()]],
		['a running subagent', [runningSubagent()]], ['a phantom', [completeTool(), phantom()]]
	])('stands under %s while the turn runs, and goes when it ends', (_name, tail) => {
		const messages = [userMsg(), ...tail];
		expect(workingLineShown(messages, true, false)).toBe(true);
		expect(workingLineShown(messages, false, false)).toBe(false);
	});

	it('gives way to a question that waits for the owner', () => {
		expect(workingLineShown([userMsg(), runningTool()], true, true)).toBe(false);
	});
});

describe('thinkingBlockLive', () => {
	it('sees a shown thinking block, also one a streaming text or phantom follows', () => {
		expect(thinkingBlockLive([userMsg(), streamingThinking()], SHOWN)).toBe(true);
		expect(thinkingBlockLive([userMsg(), streamingThinking(), phantom()], SHOWN)).toBe(true);
		expect(thinkingBlockLive([userMsg(), streamingThinking('reasoning'), streamingText('partial…')], SHOWN)).toBe(true);
	});

	it('is false when thinking is hidden, over, or not what the turn is doing', () => {
		expect(thinkingBlockLive([userMsg(), streamingThinking()], HIDDEN)).toBe(false);
		expect(thinkingBlockLive([userMsg(), streamingThinking(), completeTool()], SHOWN)).toBe(false);
		expect(thinkingBlockLive([userMsg(), runningTool()], SHOWN)).toBe(false);
	});
});
