/**
 * Tests for the gap-indicator derivation (the recurring "streaming indicator
 * not showing after tools" bug).
 *
 * The gap indicator fills the dead air while a turn is still streaming but no
 * visible element signals activity — most importantly the pause AFTER a tool
 * call completes and BEFORE the next assistant message, while the model thinks.
 *
 * The historical failure: the turn-start synthetic (an EMPTY streaming
 * assistant-text) gets re-appended to the tail by the WS-merge and, naively,
 * looked like live streaming — suppressing the dots and stealing the streaming
 * anchor. These tests pin the "phantom is transparent" contract.
 */

import { holdNotSentRows } from '$lib/utils/not-sent-hold';
import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '../types';
import {
	findStreamingAnchorIndex,
	streamingAnchorId,
	isEmptyStreamingAssistantText,
	shouldRenderAssistantText,
	shouldShowGapIndicator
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
		// The same message either way, so its inline cursor shows instead of neither indicator.
		expect(streamingAnchorId(shown)).toBe('late');
		expect(shouldShowGapIndicator(shown, true, true)).toBe(false);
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

describe('shouldShowGapIndicator', () => {
	it('is false when the turn is not streaming', () => {
		expect(shouldShowGapIndicator([completeTool()], false, SHOWN)).toBe(false);
	});

	// ── THE BUG: dead air after a completed tool call ──────────────────────
	it('shows the dots after a completed tool while the model thinks', () => {
		const msgs = [userMsg(), finalText('Found #1...'), completeTool('Grep')];
		expect(shouldShowGapIndicator(msgs, true, SHOWN)).toBe(true);
	});

	// ── THE PHANTOM: empty streaming synthetic re-appended at the tail ─────
	it('shows the dots when a phantom synthetic sits at the tail after a tool', () => {
		const msgs = [userMsg(), completeTool('Grep'), phantom()];
		expect(shouldShowGapIndicator(msgs, true, SHOWN)).toBe(true);
	});

	it('shows the dots when the tail is nothing but a phantom (turn start)', () => {
		const msgs = [userMsg(), phantom()];
		expect(shouldShowGapIndicator(msgs, true, SHOWN)).toBe(true);
	});

	// ── Already-visible activity: do NOT double up ─────────────────────────
	it('is false while a real text is streaming (inline cursor covers it)', () => {
		expect(shouldShowGapIndicator([userMsg(), streamingText('typing…')], true, SHOWN)).toBe(false);
	});

	it('is false while a tool is running (spinner covers it)', () => {
		expect(shouldShowGapIndicator([userMsg(), runningTool()], true, SHOWN)).toBe(false);
	});

	it('is false while a subagent is running/pending (its status covers it)', () => {
		expect(shouldShowGapIndicator([userMsg(), runningSubagent()], true, SHOWN)).toBe(false);
	});

	it('shows the dots when a HIDDEN streaming thinking block is masked by a trailing phantom', () => {
		const msgs = [userMsg(), completeTool(), streamingThinking(), phantom()];
		expect(shouldShowGapIndicator(msgs, true, HIDDEN)).toBe(true);
		// And when shown, the thinking block's own indicator covers it.
		expect(shouldShowGapIndicator(msgs, true, SHOWN)).toBe(false);
	});

	it('shows the dots when a HIDDEN streaming thinking block is masked by a trailing streaming TEXT (SDK reorder)', () => {
		// live_session_store.append_thinking inserts the thinking block AHEAD of an
		// unfinalized streaming text (block_stop never cleared its streaming flag),
		// so the tail is a streaming text while the model is actually thinking.
		// Hidden thinking renders nothing → the dots are still needed.
		const msgs = [userMsg(), completeTool(), streamingThinking('reasoning'), streamingText('partial…')];
		expect(shouldShowGapIndicator(msgs, true, HIDDEN)).toBe(true);
		// Shown: the thinking block's own header dots cover it → no double indicator.
		expect(shouldShowGapIndicator(msgs, true, SHOWN)).toBe(false);
	});
});
