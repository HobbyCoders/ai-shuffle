import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import { createRawSnippet } from 'svelte';
import MirrorSyncGate from './MirrorSyncGate.svelte';
import { MIRROR_SYNC_POLL_MS, MIRROR_SYNC_WAITING_POLL_MS } from './mirror-sync.svelte';

const children = createRawSnippet(() => ({ render: () => '<div>2 running tasks, 2 agents</div>' }));
const status = (state: string, pending_updates = 0) => new Response(JSON.stringify({ state, pending_updates }));
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });
// The status slot stays mounted (a live region) once the chat is shown; it is
// empty while the chat is current.
const statusText = () => screen.queryByRole('status')?.textContent?.trim() ?? '';

describe('mirrored session freshness', () => {
	it('withholds stale content without unmounting it at an opening freshness barrier', async () => {
		vi.useFakeTimers();
		vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(status('syncing', 4)).mockImplementation(() => Promise.resolve(status('current'))));
		// Opened as a mirror. (A chat this worker ran, handed off while open, is
		// its own transcript and stays shown: see mirror-sync.svelte.test.ts.)
		render(MirrorSyncGate, { sessionId: 'chat', remote: true, children });
		const transcript = screen.getByText('2 running tasks, 2 agents');
		await vi.advanceTimersByTimeAsync(0);
		expect(transcript.isConnected).toBe(true);
		const withheld = transcript.closest('[aria-hidden="true"]') as HTMLElement;
		expect(withheld).not.toBeNull();
		expect(withheld.style.visibility).toBe('hidden');
		expect(withheld.inert).toBe(true);
		// The "Catching up" loader carries the class that turns it (a bare
		// LoaderCircle is a still arc).
		expect(screen.getByRole('status').querySelector('svg')?.classList.contains('mirror-spin')).toBe(true);
		await vi.advanceTimersByTimeAsync(2000);
		expect(screen.getByText('2 running tasks, 2 agents')).toBe(transcript);
		expect(withheld.inert).toBe(false);
		expect(withheld.hasAttribute('aria-hidden')).toBe(false);
	});

	it('reveals a fixed opening checkpoint while live updates keep arriving', async () => {
		vi.useFakeTimers();
		const target = { seq: 10, epoch: 'first/event', tail_id: 'tail&event' };
		const reply = (initial_caught_up: boolean, initial_pending_updates: number, pending_updates: number) => new Response(JSON.stringify({
			state: 'syncing', scope: 'session', initial_target: target,
			initial_caught_up, initial_pending_updates, pending_updates,
		}));
		const fetch = vi.fn().mockResolvedValueOnce(reply(false, 4, 4))
			.mockRejectedValueOnce(new Error('temporary outage'))
			.mockResolvedValueOnce(reply(false, 2, 15))
			.mockImplementation(() => Promise.resolve(reply(true, 0, 20)));
		vi.stubGlobal('fetch', fetch);
		const onCaughtUp = vi.fn();
		render(MirrorSyncGate, { sessionId: 'busy', onCaughtUp, children });
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.getByText('4 updates remaining')).toBeTruthy();
		expect(screen.getByText('2 running tasks, 2 agents').closest('[aria-hidden="true"]')).not.toBeNull();
		// A quick re-check while hidden fails; the retry after it comes at the normal pace.
		await vi.advanceTimersByTimeAsync(MIRROR_SYNC_WAITING_POLL_MS + MIRROR_SYNC_POLL_MS);
		expect(screen.getByText('2 updates remaining')).toBeTruthy();
		expect(onCaughtUp).not.toHaveBeenCalled();
		for (const call of fetch.mock.calls.slice(1)) {
			const url = new URL(String(call[0]), 'http://test');
			expect(url.searchParams.get('initial_seq')).toBe('10');
			expect(url.searchParams.get('initial_epoch')).toBe(target.epoch);
			expect(url.searchParams.get('initial_tail_id')).toBe(target.tail_id);
		}
		await vi.advanceTimersByTimeAsync(2000);
		expect(onCaughtUp).toHaveBeenCalledOnce();
		expect(screen.getByText('2 running tasks, 2 agents')).toBeTruthy();
		expect(statusText()).toContain('20 updates remaining');
		await vi.advanceTimersByTimeAsync(2000);
		expect(onCaughtUp).toHaveBeenCalledOnce();
		expect(String(fetch.mock.calls.at(-1)![0])).not.toContain('initial_seq');
	});

	it('adopts a replacement checkpoint on clear and discards it on session switch', async () => {
		vi.useFakeTimers();
		const reply = (epoch: string) => new Response(JSON.stringify({ state: 'syncing',
			initial_target: { seq: 4, epoch, tail_id: `${epoch}-tail` }, initial_caught_up: false,
		}));
		const fetch = vi.fn().mockResolvedValueOnce(reply('old'))
			.mockImplementation(() => Promise.resolve(reply('new')));
		vi.stubGlobal('fetch', fetch);
		const props = { sessionId: 'one', onCaughtUp: vi.fn(), children };
		const view = render(MirrorSyncGate, props);
		await vi.advanceTimersByTimeAsync(4000);
		expect(String(fetch.mock.calls[1][0])).toContain('initial_epoch=old');
		expect(String(fetch.mock.calls[2][0])).toContain('initial_epoch=new');
		expect(props.onCaughtUp).not.toHaveBeenCalled();
		await view.rerender({ ...props, sessionId: 'two' });
		await vi.advanceTimersByTimeAsync(0);
		expect(String(fetch.mock.calls.at(-1)![0])).toContain('/two/sync-status');
		expect(String(fetch.mock.calls.at(-1)![0])).not.toContain('initial_seq');
	});

	it('does not label owner-wide operation counts as this chat remaining updates', async () => {
		vi.useFakeTimers();
		vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({
			state: 'syncing', scope: 'owner', pending_updates: 900,
		}))));
		render(MirrorSyncGate, { sessionId: 'new', onCaughtUp: vi.fn(), children });
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.queryByText('900 updates remaining')).toBeNull();
		expect(screen.getByText('2 running tasks, 2 agents').closest('[aria-hidden="true"]')).not.toBeNull();
	});

	it('checks a session before its sidebar ownership row has arrived', async () => {
		vi.useFakeTimers();
		vi.stubGlobal('fetch', vi.fn().mockResolvedValue(status('syncing', 7)));
		render(MirrorSyncGate, { sessionId: 'not-in-sidebar', onCaughtUp: vi.fn(), children });
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.getByText('7 updates remaining')).toBeTruthy();
		expect(screen.getByText('2 running tasks, 2 agents').closest('[aria-hidden="true"]')).not.toBeNull();
	});

	it('does not gate a new conversation before it has a session id', () => {
		const fetch = vi.fn();
		vi.stubGlobal('fetch', fetch);
		render(MirrorSyncGate, { sessionId: null, onCaughtUp: vi.fn(), children });
		expect(screen.queryByRole('status')).toBeNull();
		expect(fetch).not.toHaveBeenCalled();
	});

	it('labels offline saved history and leaves local sessions alone', async () => {
		const fetch = vi.fn().mockResolvedValue(status('offline'));
		vi.stubGlobal('fetch', fetch);
		const props = { sessionId: 'remote', remote: true, onCaughtUp: vi.fn(), children };
		const view = render(MirrorSyncGate, props);
		expect(await screen.findByText('Owning worker offline. Showing the last saved conversation.')).toBeTruthy();
		await view.rerender({ ...props, remote: false });
		expect(screen.queryByRole('status')).toBeNull();
		expect(fetch).toHaveBeenCalledOnce();
	});
});
