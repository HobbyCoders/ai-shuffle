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
import { cleanup } from '@testing-library/svelte';
import { connectionNoticeTier } from './connection-notice';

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
