import { describe, it, expect, beforeEach } from 'vitest';
import { browserPanel, flushWidthPersist } from './browser-panel.svelte';
let sequence = 0;
let a: string;
let b: string;
beforeEach(() => { a = `a-${++sequence}`; b = `b-${sequence}`; localStorage.clear(); browserPanel.setAutoOpen(true); browserPanel.setWidth(480); flushWidthPersist(); });
describe('session browser visibility', () => {
 it('starts closed and never borrows another session visibility', () => {
  browserPanel.openPanel(a);
  expect(browserPanel.forSession(b).open).toBe(false);
  expect(browserPanel.forSession(a).open).toBe(true);
 });
 it('keeps dismissal after activity in a background session', () => {
  browserPanel.openPanel(a); browserPanel.closePanel(a); browserPanel.autoOpenFor(b); browserPanel.autoOpenFor(a);
  expect(browserPanel.forSession(a).open).toBe(false); expect(browserPanel.forSession(b).open).toBe(true);
  browserPanel.openPanel(a); expect(browserPanel.forSession(a).userClosedForSession).toBeNull();
 });
 it('does not auto-open without a session or when disabled', () => {
  browserPanel.autoOpenFor(null); browserPanel.setAutoOpen(false); browserPanel.autoOpenFor(a);
  expect(browserPanel.forSession(a).open).toBe(false); browserPanel.openPanel(a); expect(browserPanel.forSession(a).open).toBe(true);
 });
});

describe('browserPanel width clamp + persistence', () => {
	it('clamps below the minimum to 320', () => {
		browserPanel.setWidth(100);
		expect(browserPanel.forSession(a).width).toBe(320);
	});
});

describe('browserPanel page tracking', () => {
	it('once tracked, coarse status frames no longer overwrite the CDP url', () => {
		browserPanel.setPage('https://tracked.example/page2', false, a);
		browserPanel.setStatus('live', 'https://stale-registry.example/', a);
		expect(browserPanel.forSession(a).url).toBe('https://tracked.example/page2');

		// …but before any page frame, registry metadata still fills the gap.
		browserPanel.resetPageTracking(a);
		browserPanel.setStatus('connecting', 'https://registry.example/', a);
		expect(browserPanel.forSession(a).url).toBe('https://registry.example/');
	});

	it('resetPageTracking clears loading, tracking and the previous attachment URL', () => {
		browserPanel.setPage('https://kept.example/', true, a);
		browserPanel.resetPageTracking(a);
		expect(browserPanel.forSession(a).pageLoading).toBe(false);
		expect(browserPanel.forSession(a).pageTracked).toBe(false);
		expect(browserPanel.forSession(a).url).toBeNull();
	});
});

describe('browserPanel design mode', () => {
	it('closePanel and toggle-close turn it off', () => {
		browserPanel.setInspectMode(true, a);
		browserPanel.closePanel(a);
		expect(browserPanel.forSession(a).inspectMode).toBe(false);

		browserPanel.openPanel(a);
		browserPanel.setInspectMode(true, a);
		browserPanel.toggle(a); // closes
		expect(browserPanel.forSession(a).inspectMode).toBe(false);
	});

	it('resetPageTracking (session switch) turns it off', () => {
		browserPanel.setInspectMode(true, a);
		browserPanel.resetPageTracking(a);
		// Design mode never carries over to a different attachment.
		expect(browserPanel.forSession(a).inspectMode).toBe(false);
	});
});
