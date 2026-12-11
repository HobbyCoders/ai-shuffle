/** Runs MessageArea's real deep-link focus effect (#2261), cut from the
 * component source, with each `$store` read replaced by a counted getter. Not
 * a render: the rendered scroll is checked in the running app. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import ts from 'typescript';

const source = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/MessageArea.svelte'), 'utf8');
const start = source.indexOf('const FOCUS_WAIT_MS');
const end = source.indexOf('// Observe container size changes', start);
if (start < 0 || end < 0) throw new Error('MessageArea deep-link focus effect not found');
const effectJs = ts.transpile(
	source.slice(start, end)
		.replace(/\$(pendingFocus|activeSession|pendingDeepLink)\b/g, 'read.$1()')
		.replace('$effect(', 'effect('),
	{ target: ts.ScriptTarget.ES2022 }
);

interface World {
	focus: { sessionId: string; postId: string } | null;
	session: { sessionId: string | null; isLoadingSession: boolean };
	deepLink: string | null;
	card: boolean;
}

function run(world: World) {
	const reads = { pendingFocus: 0, activeSession: 0, pendingDeepLink: 0 };
	const read = {
		pendingFocus: () => (reads.pendingFocus++, world.focus),
		activeSession: () => (reads.activeSession++, world.session),
		pendingDeepLink: () => (reads.pendingDeepLink++, world.deepLink)
	};
	const pendingFocus = { set: vi.fn((value: World['focus']) => (world.focus = value)) };
	const focusAgentPost = vi.fn(() => true);
	const disengageAutoScroll = vi.fn();
	const agentPostCard = vi.fn(() => (world.card ? ({} as HTMLElement) : null));
	let body: () => unknown = () => undefined;
	const effect = (fn: () => unknown) => (body = fn);
	new Function('read', 'effect', 'containerRef', 'pendingFocus', 'agentPostCard', 'focusAgentPost', 'disengageAutoScroll', effectJs)(
		read, effect, {} as HTMLElement, pendingFocus, agentPostCard, focusAgentPost, disengageAutoScroll
	);
	const cleanup = body();
	return { reads, pendingFocus, focusAgentPost, disengageAutoScroll, cleanup };
}

const linked = (card: boolean): World => ({
	focus: { sessionId: 'agent-chat', postId: 'post-1' },
	session: { sessionId: 'agent-chat', isLoadingSession: false },
	deepLink: null,
	card
});

describe('MessageArea deep-link focus effect', () => {
	beforeEach(() => vi.useFakeTimers());
	afterEach(() => vi.useRealTimers());

	it('reads nothing but the pending focus when none waits, so streaming never re-runs it', () => {
		const result = run({ focus: null, session: { sessionId: 'chat', isLoadingSession: false }, deepLink: null, card: true });
		expect(result.reads).toEqual({ pendingFocus: 1, activeSession: 0, pendingDeepLink: 0 });
		vi.advanceTimersByTime(20_000);
		expect(result.focusAgentPost).not.toHaveBeenCalled();
	});

	it('releases the bottom pin and brings the drawn card into view once', () => {
		const result = run(linked(true));
		vi.advanceTimersByTime(60);
		expect(result.disengageAutoScroll).toHaveBeenCalledOnce();
		expect(result.focusAgentPost).toHaveBeenCalledWith('post-1', expect.anything());
		expect(result.pendingFocus.set).toHaveBeenCalledWith(null);
	});

	it('gives up on a card that is never drawn, leaving the chat where it is', () => {
		const result = run(linked(false));
		vi.advanceTimersByTime(14_000);
		expect(result.pendingFocus.set).not.toHaveBeenCalled();
		vi.advanceTimersByTime(1_500);
		expect(result.pendingFocus.set).toHaveBeenCalledWith(null);
		expect(result.disengageAutoScroll).not.toHaveBeenCalled();
		expect(result.focusAgentPost).not.toHaveBeenCalled();
	});

	it('drops the focus when the reader has opened another chat', () => {
		const world = linked(true);
		world.session.sessionId = 'other-chat';
		const result = run(world);
		expect(result.pendingFocus.set).toHaveBeenCalledWith(null);
		vi.advanceTimersByTime(1_000);
		expect(result.focusAgentPost).not.toHaveBeenCalled();
	});
});
