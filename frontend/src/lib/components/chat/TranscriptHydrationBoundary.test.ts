import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Writable } from 'svelte/store';
import { activeSession, type ActiveSessionState } from '$lib/stores/active-session';
import Harness from './test-fixtures/TranscriptHydrationHarness.svelte';
import { TRANSCRIPT_LOADING_GRACE_MS as GRACE_MS, TRANSCRIPT_LOADING_MIN_VISIBLE_MS as MIN_VISIBLE_MS } from './TranscriptHydrationBoundary.svelte';

vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { activeSession: writable({}) };
});
const live = activeSession as unknown as Writable<ActiveSessionState>;
function state(id: string | null, content = '', loading = false): ActiveSessionState {
	return {
		sessionId: id,
		messages: content ? [{ id: `${id}-answer`, role: 'assistant', type: 'text', content }] : [],
		pendingPeerMessages: [], pendingPermissions: id ? [{ session_id: id }] : [],
		isLoadingSession: loading, isRestoringSession: false
	} as unknown as ActiveSessionState;
}
const nativeInert = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'inert');
beforeEach(() => {
	// jsdom has no native inert reflection; Chromium's real setter is covered
	// separately by the running-app journey.
	Object.defineProperty(HTMLElement.prototype, 'inert', {
		configurable: true,
		get(this: HTMLElement) { return this.hasAttribute('inert'); },
		set(this: HTMLElement, value: boolean) { this.toggleAttribute('inert', Boolean(value)); }
	});
	vi.useFakeTimers(); live.set(state('outgoing', 'Previous conversation'));
});
afterEach(() => {
	cleanup(); vi.useRealTimers(); vi.unstubAllEnvs();
	if (nativeInert) Object.defineProperty(HTMLElement.prototype, 'inert', nativeInert);
	else delete (HTMLElement.prototype as { inert?: boolean }).inert;
});

describe('transcript hydration presentation', () => {
	it('does not manufacture an outgoing presentation on a cold first load', async () => {
		live.set(state('incoming', '', true));
		const view = render(Harness);
		await vi.advanceTimersByTimeAsync(500); await tick();
		expect(view.getByTestId('presented').dataset.session).toBe('incoming');
		expect(view.container.querySelector('[data-transcript-pending="true"]')).toBeNull();
		expect(view.container.querySelector('.is-concealed')).toBeNull();
		expect(view.queryByText('Loading conversation…')).toBeNull();
		live.set(state('incoming', 'First conversation')); await tick();
		expect(view.getByText('First conversation')).toBeTruthy();
	});

	it('snapshots the outgoing state shell even when the native store reuses its mutable object', async () => {
		const current = state('outgoing', 'Previous conversation');
		live.set(current);
		const view = render(Harness);
		Object.assign(current, state('incoming', '', true));
		live.set(current); await tick();
		expect(view.getByText('Previous conversation')).toBeTruthy();
		expect(view.getByTestId('presented').dataset.session).toBe('outgoing');
		Object.assign(current, state('incoming', 'Incoming conversation'));
		live.set(current); await tick();
		expect(view.getByText('Incoming conversation')).toBeTruthy();
		expect(view.queryByText('Previous conversation')).toBeNull();
	});

	it('delegates inertness and the loading notice to the remote gate while it is blocking', async () => {
		const view = render(Harness, { mirrorPending: true });
		live.set(state('incoming', '', true)); await tick();
		await vi.advanceTimersByTimeAsync(GRACE_MS + 50); await tick();
		expect(view.queryByText('Loading conversation…')).toBeNull();
		expect(view.container.querySelectorAll('[inert]')).toHaveLength(1);
		expect(view.getByText('Previous conversation').closest('[inert]')).toBe(view.getByTestId('mirror-owner'));
	});

	it('reports the session and count actually painted, not the incoming empty vector', async () => {
		const frames: { surface: string; count: number; id: string | null | undefined }[] = [];
		render(Harness, { onSurface: (surface, count, id) => { frames.push({ surface, count, id }); } });
		live.set(state('incoming', '', true)); await tick();
		expect(frames.at(-1)).toEqual({ surface: 'active', count: 1, id: 'outgoing' });
		await vi.advanceTimersByTimeAsync(GRACE_MS); await tick();
		expect(frames.at(-1)).toEqual({ surface: 'loading', count: 0, id: 'incoming' });
		live.set(state('incoming', 'Incoming conversation')); await tick();
		expect(frames.at(-1)).toEqual({ surface: 'active', count: 1, id: 'incoming' });
	});

	it('does not leave old content behind when the target settles empty or the chat is cleared', async () => {
		const view = render(Harness);
		live.set(state('empty', '', true)); await tick();
		live.set(state('empty')); await tick();
		expect(view.queryByText('Previous conversation')).toBeNull();
		expect(view.getByTestId('presented').dataset.session).toBe('empty');
		live.set(state(null)); await tick();
		await vi.advanceTimersByTimeAsync(500); await tick();
		expect(view.getByTestId('presented').dataset.session).toBeUndefined();
		expect(view.queryByText('Loading conversation…')).toBeNull();
	});

	it('(#913) keeps the retained rows and offers Retry when the load is released without any history', async () => {
		const reloadSession = vi.fn();
		Object.assign(live, { reloadSession });
		const surfaces: string[] = [];
		const view = render(Harness, { onSurface: surface => surfaces.push(surface) });
		const outgoing = view.getByText('Previous conversation');
		live.set(state('incoming', '', true)); await tick();
		await vi.advanceTimersByTimeAsync(GRACE_MS); await tick();
		vi.advanceTimersToNextFrame(); await tick();
		// The feed's ceiling: loading ends (sends stop waiting), nothing arrived.
		live.set({ ...state('incoming'), historyStall: 'timeout' }); await tick();
		await vi.advanceTimersByTimeAsync(MIN_VISIBLE_MS * 4); await tick();
		expect(outgoing.isConnected).toBe(true);
		expect(view.queryByText('No messages')).toBeNull();
		expect(view.getByText('This is taking longer than usual.')).toBeTruthy();
		expect(surfaces).not.toContain('cleared');
		expect(surfaces.at(-1)).toBe('loading');
		view.getByRole('button', { name: 'Retry loading the conversation' }).click();
		expect(reloadSession).toHaveBeenCalledTimes(1);
		// A failed request says so instead, in the same slot.
		live.set({ ...state('incoming'), historyStall: 'error' }); await tick();
		expect(view.getByText('Could not load the conversation.')).toBeTruthy();
		// The late history paints in place of the retained rows.
		live.set(state('incoming', 'Incoming conversation')); await tick();
		expect(view.getByText('Incoming conversation').closest('[inert]')).toBeNull();
		expect(view.queryByText('Previous conversation')).toBeNull();
		expect(view.queryByText('Could not load the conversation.')).toBeNull();
		expect(surfaces).not.toContain('cleared');
		expect(surfaces.at(-1)).toBe('active');
	});
});
