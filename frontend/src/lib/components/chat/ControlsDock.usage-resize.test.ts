/**
 * ControlsDock — a window that crosses phone width swaps the floating Usage
 * panel and the phone's sheet. What was open closes, and the dock must stop
 * refreshing for it.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import ControlsDock from './ControlsDock.svelte';
import { getUsageLimits } from '$lib/api/client';
import '../../test-stubs/composer-dom';

/** The media query phone-layout.svelte.ts follows, moved as a browser moves it. */
const phoneWidth = vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: vi.fn().mockResolvedValue({}) }));
	const listeners = new Set<(event: { matches: boolean }) => void>();
	const query = { matches: false, addEventListener: (_: string, fn: (event: { matches: boolean }) => void) => listeners.add(fn), removeEventListener() {} };
	vi.stubGlobal('matchMedia', (text: string) => (text === '(max-width: 480px)' ? query : { matches: false, addEventListener() {}, removeEventListener() {} }));
	return { set(matches: boolean) { query.matches = matches; listeners.forEach((fn) => fn({ matches })); } };
});

vi.mock('$lib/api/client', async (importOriginal) => ({ ...(await importOriginal<Record<string, unknown>>()), getUsageLimits: vi.fn() }));

// The worker is still asking the providers, so an open panel asks again every second.
beforeEach(() => {
	vi.mocked(getUsageLimits).mockReset();
	vi.mocked(getUsageLimits).mockResolvedValue({ windows: [], available: false, provider_refreshing: true, providers: [] });
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

const sheet = () => document.querySelector('.mcp.shown:not(.floating)');
const floating = () => document.querySelector('.mcp.shown.floating');
const pass = async (ms: number) => { await vi.advanceTimersByTimeAsync(ms); await tick(); };

it.each([
	['widened with the sheet open', true, sheet],
	['narrowed with the panel open', false, floating]
])('stops refreshing usage once the window is %s', async (_what, phone, panel) => {
	phoneWidth.set(phone);
	vi.useFakeTimers();
	const view = render(ControlsDock, { props: {} });
	await pass(50);
	view.component.setMobileSheet('usage');
	await pass(50);
	expect(panel()).not.toBeNull();
	const opened = vi.mocked(getUsageLimits).mock.calls.length;
	await pass(2_500);
	expect(vi.mocked(getUsageLimits).mock.calls.length).toBeGreaterThan(opened);

	phoneWidth.set(!phone);
	await pass(50);
	expect(document.querySelector('.mcp.shown')).toBeNull();
	const closed = vi.mocked(getUsageLimits).mock.calls.length;
	await pass(5_000);
	expect(getUsageLimits).toHaveBeenCalledTimes(closed);
}, 30_000);
