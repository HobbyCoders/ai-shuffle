/**
 * The New chat page reads two things from one finger: the line is pulled up or
 * down for the worktree, the page is swiped sideways for the project. One touch
 * does one of them, through both real handlers.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import ChatInput from '$lib/components/chat/ChatInput.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { activeSession } from '$lib/stores/active-session';
import '$lib/test-stubs/composer-dom';
import '$lib/test-stubs/composer-range';
import { installMobileShell } from './register';

const step = vi.hoisted(() => vi.fn(() => true));
vi.mock('$lib/components/chat/phone/new-chat-projects.svelte', async (original) => ({ ...await original<object>(), stepProject: step }));
vi.mock('$lib/components/chat/contextPills', async (original) => ({ ...await original<object>(), draftIsGitRepo: () => true }));
vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn(async () => new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } })));
});

let forks: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
	installMobileShell();
	platform.set('mobile');
	localStorage.clear();
	step.mockClear();
	activeSession.newChat();
	Object.assign(activeSession.current, { mode: 'code', project: 'repo', projectV2Id: null });
	forks = vi.spyOn(activeSession, 'setWorktreeIntent').mockImplementation(() => {});
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

/** One finger, as a phone reports it: pointer and touch events together. */
async function finger(dx: number, dy: number) {
	const line = document.querySelector<HTMLElement>('[data-fork-line]')!;
	const at = (part: number) => ({ clientX: 200 + dx * part, clientY: 300 + dy * part });
	await fireEvent.pointerDown(line, { button: 0, pointerId: 1, ...at(0) });
	await fireEvent.touchStart(line, { touches: [at(0)] });
	for (const part of [0.1, 0.4, 0.7, 1]) await fireEvent.pointerMove(line, { pointerId: 1, ...at(part) });
	await fireEvent.pointerUp(line, { pointerId: 1, ...at(1) });
	await fireEvent.touchEnd(line, { touches: [], changedTouches: [at(1)] });
}

it.each([
	['a level swipe', -80, 0, 0, 1],
	['a swipe that drifts a little', 80, -4, 0, 1],
	['a slanted swipe', -100, -30, 0, 1],
	['a tap', 1, 1, 1, 0],
	['a pull', 3, -40, 1, 0],
	['a slanted pull', 40, -60, 1, 0],
	['a short sideways move', 20, 4, 0, 0]
])('%s does one thing', async (_name, dx, dy, forked, stepped) => {
	render(ChatInput, { props: { newSession: true } });
	await tick();
	forks.mockClear();
	await finger(dx, dy);
	expect([forks.mock.calls.length, step.mock.calls.length]).toEqual([forked, stepped]);
});
