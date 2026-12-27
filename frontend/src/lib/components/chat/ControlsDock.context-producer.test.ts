import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { activeSession } from '$lib/stores/active-session';
import { appMode } from '$lib/stores/sessionMode.svelte';
import { getContextUsage } from '$lib/api/sessions';
import ComposerControls from '../../test-stubs/ComposerControls.svelte';
import '../../test-stubs/composer-dom';

vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn((url: unknown) => String(url).includes('/events?')
		? new Promise(() => {})
		: Promise.resolve({ ok: false, status: 404, json: vi.fn().mockResolvedValue({}) })));
});
vi.mock('$lib/api/client', async (original) => ({
	...await original<Record<string, unknown>>(),
	getUsageLimits: vi.fn().mockResolvedValue({ available: false, buckets: {}, provider_buckets: {} })
}));
vi.mock('$lib/api/sessions', async (original) => ({
	...await original<Record<string, unknown>>(),
	getContextUsage: vi.fn().mockResolvedValue({ available: false, reason: 'not_connected' })
}));

beforeEach(() => {
	appMode.set('code');
	activeSession.newChat();
	vi.mocked(getContextUsage).mockClear();
});
afterEach(() => { cleanup(); activeSession.newChat(); });
afterAll(() => vi.unstubAllGlobals());

async function openSession(mode: 'code' | 'chat' | 'voice') {
	await activeSession.switchSession('context-fixture');
	await waitFor(() => expect(get(activeSession).sessionId).toBe('context-fixture'));
	activeSession.reconcileSessionMode([{ id: 'context-fixture', mode }]);
	expect(get(activeSession).mode).toBe(mode);
}
function mount() {
	return render(ComposerControls);
}

describe('ControlsDock single responsive context producer', () => {
	it('retains the word, focus and open panel across resize without remounting or rereading', async () => {
		await openSession('chat');
		mount();
		await waitFor(() => expect(getContextUsage).toHaveBeenCalledTimes(1));
		const word = screen.getByRole('button', { name: /^(Context and usage|Usage)/ });
		await fireEvent.click(word);
		const panel = await screen.findByRole('dialog', { name: 'Usage' });
		await waitFor(() => expect(panel.contains(document.activeElement)).toBe(true));
		const focused = document.activeElement;
		// Unavailable load permits one retry on open. Resizing must not trigger another.
		await waitFor(() => expect(getContextUsage).toHaveBeenCalledTimes(2));
		Object.defineProperty(window, 'innerWidth', { value: 390, configurable: true });
		await fireEvent(window, new Event('resize'));
		await tick();
		expect(screen.getByRole('button', { name: /^(Context and usage|Usage)/ })).toBe(word);
		expect(screen.getByRole('dialog', { name: 'Usage' })).toBe(panel);
		expect(document.activeElement).toBe(focused);
		expect(getContextUsage).toHaveBeenCalledTimes(2);
		await fireEvent.keyDown(document, { key: 'Escape' });
		await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Usage' })).toBeNull());
	});
});
