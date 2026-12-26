import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import ControlsDock from '$lib/components/chat/ControlsDock.svelte';
import { activeSession } from '$lib/stores/active-session';
import { appMode } from '$lib/stores/sessionMode.svelte';
import { api } from '$lib/api/client';
import { installMobileShell } from './register';
import '$lib/test-stubs/composer-dom';

installMobileShell();
vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }));
});
vi.mock('$lib/api/client', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(),
	getUsageLimits: vi.fn().mockResolvedValue({ available: false, buckets: {}, provider_buckets: {} })
}));

// A new session starts without a project (#371 step 4), where Accept edits is
// not offered; these cover a project session's full Tool access set.
function newProjectCompose() {
	activeSession.newChat();
	activeSession.setProject('proj-mobile', null);
}

beforeEach(async () => {
	appMode.set('code');
	newProjectCompose();
	await activeSession.setPermissionModeOverride('default');
});
afterEach(() => {
	cleanup();
	document.querySelectorAll('.mcp-portal').forEach((n) => n.remove());
	vi.restoreAllMocks();
	delete window.__SHUFFLE_MOBILE__;
	activeSession.current.sessionId = null;
	activeSession.newChat();
});
afterAll(() => vi.unstubAllGlobals());

type Dock = { setMobileSheetOpen(open: boolean, row?: null, kind?: 'permissions' | null): void };
/** Setup's permission choices. */
const sheetAccess = () => within(document.querySelector<HTMLElement>('.mcp [role="radiogroup"][aria-label="Permission"]')!);
/** The quick bar's permission chip: it shows the choice once the sheet has closed. */
const chip = () => document.querySelector<HTMLElement>('.qbar [data-cell="access"]')!;
const sheetOpen = () => document.querySelector('.mcp')?.getAttribute('aria-hidden') === 'false';
/** Open Permissions the way the chip does (a pick leaves it open). */
async function openPermissions(dock: Dock) {
	dock.setMobileSheetOpen(true, null, 'permissions');
	await tick();
	return sheetAccess();
}
async function openControls() {
	// A compose screen, as ChatInput renders it.
	const view = render(ControlsDock, { props: { newChat: true } });
	return { ...view, access: await openPermissions(view.component) };
}

describe('mobile tool-access persistence', () => {
	it.each([['Ask first', 'default'], ['Accept edits', 'acceptEdits'], ['Bypass', 'bypassPermissions']])('carries the explicit %s choice across sheet reopen and a new compose screen', async (label, mode) => {
		const { component, access } = await openControls();
		await fireEvent.click(access.getByRole('radio', { name: label }));
		if (mode === 'bypassPermissions') {
			// Bypass asks once more before it runs everything unasked.
			expect(activeSession.current.permissionModeOverride).toBe('default');
			await fireEvent.click(screen.getByRole('button', { name: 'Turn on Bypass' }));
		}
		await waitFor(() => expect(activeSession.current.permissionModeOverride).toBe(mode));
		// The sheet stays: the choice shows on it.
		expect(sheetOpen()).toBe(true);
		newProjectCompose();
		const again = await openPermissions(component);
		expect(again.getByRole('radio', { name: label }).getAttribute('aria-checked')).toBe('true');
		// The quick bar names the same choice.
		expect(chip().getAttribute('aria-label')).toMatch(new RegExp(`^Permission mode: ${label}`, 'i'));
	});

	it('offers Accept edits in the phone sheet without a project too (#641)', async () => {
		activeSession.clearProject();
		const { access } = await openControls();
		const names = access.getAllByRole('radio').map((r) => r.getAttribute('aria-label') ?? r.textContent ?? '');
		expect(names.some((n) => /accept/i.test(n))).toBe(true);
		expect(access.getByRole('radio', { name: 'Ask first' })).toBeTruthy();
		expect(access.getByRole('radio', { name: 'Bypass' })).toBeTruthy();
	});

	it('keeps the saved selection while saving and disables ignored repeat taps until acknowledgement', async () => {
		activeSession.current.sessionId = 'mobile-permissions';
		let acknowledge!: (value: { permission_mode: string }) => void;
		const put = vi.spyOn(api, 'put').mockImplementation(() => new Promise(resolve => { acknowledge = resolve; }));
		const { component, access } = await openControls();
		await fireEvent.click(access.getByRole('radio', { name: 'Accept edits' }));
		expect(put).toHaveBeenCalledWith('/sessions/mobile-permissions/permission-mode', { permission_mode: 'acceptEdits' });
		// The chip still names the saved mode, and says it is saving.
		await waitFor(() => expect(chip().getAttribute('aria-label')).toBe('Permission mode: Ask first, saving'));
		expect(chip().getAttribute('aria-busy')).toBe('true');
		// Mid-save the saved mode is still the checked one and no tap is taken.
		const saving = await openPermissions(component);
		expect(saving.getByRole('radio', { name: 'Ask first' }).getAttribute('aria-checked')).toBe('true');
		expect(document.querySelector('.mcp [role="radiogroup"]')?.getAttribute('aria-busy')).toBe('true');
		for (const button of saving.getAllByRole('radio')) expect((button as HTMLButtonElement).disabled).toBe(true);
		await fireEvent.click(saving.getByRole('radio', { name: 'Bypass' }));
		expect(put).toHaveBeenCalledOnce();
		acknowledge({ permission_mode: 'acceptEdits' });
		await waitFor(() => expect(sheetAccess().getByRole('radio', { name: 'Accept edits' }).getAttribute('aria-checked')).toBe('true'));
		for (const button of sheetAccess().getAllByRole('radio')) expect((button as HTMLButtonElement).disabled).toBe(false);
		expect(document.querySelector('.mcp [role="radiogroup"]')?.hasAttribute('aria-busy')).toBe(false);
		expect(chip().getAttribute('aria-label')).toBe('Permission mode: Accept edits');
		expect(chip().hasAttribute('aria-busy')).toBe(false);
	});

	it('sends the mobile selection to the paired worker with the bundled runtime authentication', async () => {
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://paired-worker.test', token: 'test-paired-session' };
		activeSession.current.sessionId = 'mobile-permissions';
		const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (url) =>
			String(url).endsWith('/sessions/mobile-permissions/permission-mode')
				? Response.json({ permission_mode: 'acceptEdits' })
				: new Response('{}', { status: 404 })
		);
		const { access } = await openControls();
		await fireEvent.click(access.getByRole('radio', { name: 'Accept edits' }));
		await waitFor(() => expect(chip().getAttribute('aria-label')).toBe('Permission mode: Accept edits'));
		expect(fetch).toHaveBeenCalledWith('https://paired-worker.test/api/v1/sessions/mobile-permissions/permission-mode', expect.objectContaining({
			method: 'PUT', credentials: 'omit', redirect: 'error',
			headers: expect.objectContaining({ Authorization: 'Bearer test-paired-session' }),
			body: JSON.stringify({ permission_mode: 'acceptEdits' })
		}));
	});

	it('preserves the saved choice after a failed write and permits retry', async () => {
		activeSession.current.sessionId = 'mobile-permissions';
		const put = vi.spyOn(api, 'put').mockRejectedValueOnce(new Error('Worker unavailable'))
			.mockResolvedValueOnce({ permission_mode: 'acceptEdits' });
		const { component, access } = await openControls();
		await fireEvent.click(access.getByRole('radio', { name: 'Accept edits' }));
		await waitFor(() => expect(put).toHaveBeenCalledOnce());
		await waitFor(() => expect(chip().hasAttribute('aria-busy')).toBe(false));
		// The write failed: the chip and the store keep the saved mode.
		expect(chip().getAttribute('aria-label')).toBe('Permission mode: Ask first');
		expect(activeSession.current.permissionModeOverride).toBe('default');
		const retry = await openPermissions(component);
		expect(retry.getByRole('radio', { name: 'Ask first' }).getAttribute('aria-checked')).toBe('true');
		await fireEvent.click(retry.getByRole('radio', { name: 'Accept edits' }));
		await waitFor(() => expect(chip().getAttribute('aria-label')).toBe('Permission mode: Accept edits'));
		expect(put).toHaveBeenCalledTimes(2);
	});
});
