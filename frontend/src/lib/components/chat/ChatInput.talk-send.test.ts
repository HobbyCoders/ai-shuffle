/**
 * The composer's circles: attach left of the text; dictate, then one slot
 * that is Talk while there is nothing to send and Send once there is, then
 * Stop while work runs. Attach, dictate and the call are not in the controls
 * row any more.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { activeSession } from '$lib/stores/active-session';
import { auth } from '$lib/stores/auth.svelte';
import { initialState, reduce } from '$lib/stores/session/v2/reducer';
import { bumpInitGeneration } from '$lib/stores/session/session-init';
import '$lib/test-stubs/composer-dom';

const voice = vi.hoisted(() => ({ enabled: true }));
vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
		const url = String(input);
		const data = url.includes('/auth/status')
			? { authenticated: true, has_any_credential: true, onboarding_complete: true }
			: url.includes('/commands') ? { commands: [] } : [];
		return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
	}));
});
vi.mock('$lib/api/voice', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, isVoiceEnabled: vi.fn(async () => voice.enabled) };
});

import ChatInput from './ChatInput.svelte';

Object.defineProperties(Range.prototype, {
	getClientRects: { configurable: true, value: () => [] },
	getBoundingClientRect: { configurable: true, value: () => new DOMRect() }
});

beforeEach(async () => {
	voice.enabled = true;
	sessionStorage.clear();
	activeSession.newChat();
	activeSession.setDraft('');
	await auth.checkAuth();
});
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
});

/** The visible circles after dictate, left to right, by accessible name. */
function circles(container: HTMLElement): string[] {
	const cluster = container.querySelector('.send-cluster')!;
	return [...cluster.querySelectorAll<HTMLButtonElement>('button')]
		.filter((b) => !b.closest('[hidden]') && !b.closest('.stash'))
		.map((b) => b.getAttribute('aria-label') ?? '');
}

async function type(container: HTMLElement, text: string) {
	const editor = container.querySelector<HTMLElement>('.tiptap')!;
	editor.focus();
	editor.innerHTML = `<p>${text}</p>`;
	await fireEvent.input(editor, { inputType: 'insertText', data: text.slice(-1) });
	await tick();
}

function startTurn(sessionId = 'local-working') {
	Object.assign(activeSession.current, { sessionId, mode: 'code', profile: 'coding', draft: '' });
	const live = reduce(initialState(), { type: 'turn.started', id: 'started', seq: 1,
		session_id: sessionId, turn_id: 'live-turn' });
	Object.assign(activeSession.current, { isStreaming: live.isStreaming, liveTurnId: live.liveTurnId });
	activeSession.setDraft('');
}

describe('Talk turns into Send', () => {
	it('shows Talk, not Send, in an empty composer, and Send once there is text', async () => {
		const { container } = render(ChatInput);
		await waitFor(() => expect(circles(container)).toEqual(['Start voice input', 'Start a call in a new conversation']));
		expect(screen.queryByRole('button', { name: 'Send' })).toBeNull();

		await type(container, 'Fix the flaky test');
		await waitFor(() => expect(circles(container)).toEqual(['Start voice input', 'Send']));
		expect((screen.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(false);
		// Talk stays mounted (hidden), so a keystroke never tears down a starting call.
		expect(container.querySelector('.talk-slot[hidden] .call-circle')).toBeTruthy();

		await type(container, '');
		await waitFor(() => expect(circles(container)).toEqual(['Start voice input', 'Start a call in a new conversation']));
	});

	describe('Stop under a double tap on Send', () => {
		// With no seat held, Stop arrives in the place Send just left: the second
		// press of a double tap on Send must not cancel the turn it started.
		// fireEvent.click's detail is 0, a keyboard click; a tap has detail 1.
		const tap = (el: HTMLElement) => fireEvent.click(el, { detail: 1 });
		let stops: ReturnType<typeof vi.spyOn>;
		let sends: ReturnType<typeof vi.spyOn>;

		function idle(extra: Record<string, unknown> = {}) {
			voice.enabled = false;
			Object.assign(activeSession.current, { sessionId: 'local-idle', mode: 'code', profile: 'coding',
				isStreaming: false, liveTurnId: null, error: null, worktreeError: null, activeTasks: [], ...extra });
			activeSession.setDraft('');
			sends = vi.spyOn(activeSession, 'sendMessage').mockImplementation(async () => { startTurn('local-idle'); return true; });
			stops = vi.spyOn(activeSession, 'stopGeneration').mockImplementation(() => {});
		}

		async function sendDraft(container: HTMLElement) {
			await type(container, 'Ship it');
			await waitFor(() => expect(circles(container)).toContain('Send'));
			await tap(screen.getByRole('button', { name: 'Send' }));
			return screen.findByRole('button', { name: 'Stop generating' });
		}

		it('ignores the second tap, but not Stop from the keyboard or a later tap', async () => {
			idle();
			const { container } = render(ChatInput, { props: { compact: true } });
			const stop = await sendDraft(container);
			await tap(stop);
			expect(stops).not.toHaveBeenCalled();
			await fireEvent.click(stop);
			expect(stops).toHaveBeenCalledOnce();

			vi.spyOn(performance, 'now').mockReturnValue(performance.now() + 1000);
			await tap(screen.getByRole('button', { name: 'Stop generating' }));
			expect(stops).toHaveBeenCalledTimes(2);
		});

		it('never ignores Stop after a send from the start screen (the composer moves away)', async () => {
			idle();
			const { container } = render(ChatInput);
			const stop = await sendDraft(container);
			await tap(stop);
			expect(stops).toHaveBeenCalledOnce();
		});

		it("never ignores another chat's Stop after a switch inside the window", async () => {
			idle();
			const { container } = render(ChatInput, { props: { compact: true } });
			await sendDraft(container);
			// Switch to chat B, already running (as switchSession does: a new
			// navigation, then B's state).
			bumpInitGeneration();
			startTurn('chat-b');
			await tap(await screen.findByRole('button', { name: 'Stop generating' }));
			expect(stops).toHaveBeenCalledOnce();
		});
	});
});
