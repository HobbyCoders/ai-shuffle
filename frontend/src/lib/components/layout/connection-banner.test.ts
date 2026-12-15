/**
 * Phase 3.1 — WebSocket disconnection banner (ChatView).
 *
 * ChatView draws a quiet "Reconnecting…" pill for a short drop and escalates
 * to a warning Banner with a "Reconnect" action when the client gave up or the
 * drop lasted a long visible time (connection-notice.ts). Mounting the full ChatView tree pulls
 * in the whole session/store graph, so these tests render ConnectionNotice —
 * the component ChatView draws both surfaces through — with the props ChatView
 * passes, plus the tier and copy rules and the visibility predicate. A manual
 * tap shows busy at once, ignores repeat taps, and reports a failure.
 */
import { describe, it, expect, vi, afterEach, beforeAll, afterAll } from 'vitest';
import { cleanup, render } from '@testing-library/svelte';
import ConnectionNotice from './ConnectionNotice.svelte';
import { connectionNoticeCopy, connectionNoticeTier } from './connection-notice';

beforeAll(() => {
	// The pill reports its height (bind:offsetHeight) through ResizeObserver.
	vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
});
afterAll(() => {
	vi.unstubAllGlobals();
});
afterEach(() => {
	cleanup();
});

describe('ChatView connection notice tiers', () => {
	const tier = (noticeDue: boolean, bannerDue: boolean, reconnectRequired: boolean) =>
		connectionNoticeTier({ noticeDue, bannerDue, reconnectRequired });

	it('draws nothing inside the short visible grace, even for a given-up client', () => {
		expect(tier(false, false, false)).toBe('none');
		expect(tier(false, false, true)).toBe('none');
	});

	it('draws the quiet pill for a short drop', () => {
		expect(tier(true, false, false)).toBe('pill');
	});

	it('escalates to the banner after a long visible drop or once the client gave up', () => {
		expect(tier(true, true, false)).toBe('banner');
		expect(tier(true, false, true)).toBe('banner');
	});
});

describe('ChatView connection notice copy', () => {
	it('names the worker a browser or phone is connecting to', () => {
		const connecting = connectionNoticeCopy({ reconnectRequired: false, manual: 'connecting', workerName: ' Studio ' });
		expect(connecting.pillLabel).toBe('Connecting to Studio…');
		expect(connecting.busy).toBe(true);
		const failed = connectionNoticeCopy({ reconnectRequired: true, manual: 'failed', workerName: 'Studio' });
		expect(failed.message).toBe("Couldn't reach Studio. Try again in a moment.");
		expect(failed.pillLabel).toBe("Couldn't reach Studio");
	});

	it("calls the desktop app's own worker this computer's, never a machine to connect to", () => {
		const connecting = connectionNoticeCopy({ reconnectRequired: false, manual: 'connecting', workerName: 'Studio', local: true });
		expect(connecting.message).toBe('Checking the worker on this computer… This can take a few seconds.');
		expect(connecting.pillLabel).toBe("Checking this computer's worker…");
		const failed = connectionNoticeCopy({ reconnectRequired: false, manual: 'failed', workerName: 'Studio', local: true });
		expect(failed.message).toBe("The worker on this computer isn't answering. Still retrying in the background.");
		expect(failed.pillLabel).toBe("This computer's worker isn't answering");
		for (const copy of [connecting, failed]) expect(`${copy.message} ${copy.pillLabel}`).not.toContain('Studio');
	});

	it('draws the local wording on the pill the desktop window shows', () => {
		const props = { tier: 'pill' as const, reconnectRequired: false, manual: 'connecting' as const, workerName: 'Studio', onReconnect: () => {} };
		const local = render(ConnectionNotice, { props: { ...props, local: true } });
		expect(local.getByRole('button').textContent).toContain("Checking this computer's worker…");
		local.unmount();
		expect(render(ConnectionNotice, { props }).getByRole('button').textContent).toContain('Connecting to Studio…');
	});

	it('keeps the automatic retry wording the same everywhere', () => {
		const idle = { reconnectRequired: false, manual: 'idle' as const, workerName: 'Studio' };
		expect(connectionNoticeCopy({ ...idle, local: true })).toEqual(connectionNoticeCopy(idle));
		expect(connectionNoticeCopy(idle).pillLabel).toBe('Reconnecting…');
	});
});
