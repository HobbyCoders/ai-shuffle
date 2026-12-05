import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const transport = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn(), patch: vi.fn() }));
const fetchAndDownload = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/client', () => ({
	api: transport,
	fetchAndDownload,
	getErrorMessage: (e: { detail?: string; message?: string }, fallback: string) => e?.detail ?? e?.message ?? fallback,
	isApiError: (e: unknown) => typeof e === 'object' && e !== null && 'status' in e
}));
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { loadProjects: vi.fn() } }));

import SystemPage from './SystemPage.svelte';
import { NIGHTLY_RETURN_TEXT } from './update-channel.svelte';
import { resourceSync } from '$lib/services/resource-sync';
import { aiContentPrefill, supportCaps, supportReportDialog } from '$lib/stores/support-report.svelte';

let policy: { allow_updates: boolean; update_all_workers: boolean };
let workspace: string;
let workers: Record<string, unknown>[];
let channelStatus: { channel: string; available: string[]; source: string; editable: boolean; restart_required: boolean };

beforeEach(() => {
	vi.resetAllMocks();
	policy = { allow_updates: true, update_all_workers: false };
	workspace = '/data/workspace';
	workers = [{ device_id: 'self', device_name: 'Current worker', online: true, supported: true, phase: 'idle' }];
	channelStatus = { channel: 'stable', available: ['stable', 'nightly'], source: 'default', editable: true, restart_required: false };
	transport.get.mockImplementation(async (path: string) => {
		if (path === '/support/capabilities') return { basic_report: true, can_report_ai_content: true };
		if (path === '/updates/channel') return { ...channelStatus };
		if (path === '/settings/application-updates') return { ...policy };
		if (path === '/settings/application-updates/workers') return { ...policy, workers };
		if (path === '/workspace/config') return { workspace_path: workspace, is_configured: true, is_local_mode: false, default_path: '', exists: true };
		return {};
	});
	transport.put.mockImplementation(async (path: string, body: Record<string, boolean>) => {
		if (path === '/settings/application-updates') {
			policy = { ...policy, ...body };
			return { ...policy };
		}
		if (path === '/updates/channel') {
			// A container: saved at once, applied after a restart.
			channelStatus = { ...channelStatus, channel: (body as unknown as { channel: string }).channel, source: 'file', restart_required: true };
			return { ...channelStatus };
		}
		return {};
	});
});
afterEach(() => {
	cleanup();
	resourceSync.clear();
	supportCaps.reset();
	supportReportDialog.close();
	vi.useRealTimers();
});

const sw = (name: string) => screen.getByRole('switch', { name }) as HTMLButtonElement;

const mainRevision = '02e97673a';
const publicationRefusal = `2 behind; check for updates; publish nightly first if none is offered. Nightly refused ${mainRevision}: dispatch CI and Build worker source on main.`;
const refusalEvidence = { revision: mainRevision, reason: 'Nightly publication waits for a local full-suite pass on main. Run on a clean checkout of main: python scripts/local_ci.py full --attest' };
const unpublishedExplanation = /The newest main revision is not published as a nightly worker update yet/;

async function openDeployReport(worker: Record<string, unknown>, originMain: string | null = mainRevision) {
	const get = transport.get.getMockImplementation()!;
	transport.get.mockImplementation(async (path: string) => path === '/settings/application-updates/deploy-status'
		? { origin_main: originMain, workers: [{ label: 'ServerWorker', is_self: true, short: '83e64013c', ...worker }] }
		: get(path));
	render(SystemPage);
	const row = document.querySelector('[data-setting-anchor="system.deployStatus"]')!;
	await fireEvent.click(within(row as HTMLElement).getByRole('button', { name: /^Running revisions/ }));
	await waitFor(() => expect(screen.getByText('ServerWorker (this worker)')).toBeTruthy());
}

it('shows unpublished main only for a current-main nightly publication refusal and renders the full reason', async () => {
	await openDeployReport({ online: true, channel: 'nightly', behind: 2, action: publicationRefusal, edge_publication_refusal: refusalEvidence });
	expect(screen.getByText(unpublishedExplanation)).toBeTruthy();
	expect(document.querySelector('.st-update-results .st-status')?.textContent).toContain(publicationRefusal);
	expect(document.querySelector('.st-update-results .st-status')?.textContent).toContain('Build worker source on main.');
});

describe('workspace', () => {
	it('reports an invalid folder without saving', async () => {
		transport.post.mockResolvedValue({ valid: false, error: 'Not writable', path: '/x', exists: true, writable: false });
		render(SystemPage);
		const input = screen.getByLabelText('Workspace folder') as HTMLInputElement;
		await waitFor(() => expect(input.value).toBe('/data/workspace'));
		await fireEvent.input(input, { target: { value: '/x' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Check path' }));
		expect(await screen.findByText('Not writable')).toBeTruthy();
		expect(transport.post).not.toHaveBeenCalledWith('/workspace/config', expect.anything());
	});

	it('keeps an edited path when the folder changes elsewhere and offers the newer one', async () => {
		render(SystemPage);
		const input = screen.getByLabelText('Workspace folder') as HTMLInputElement;
		await waitFor(() => expect(input.value).toBe('/data/workspace'));
		await fireEvent.input(input, { target: { value: '/data/mine' } });
		workspace = '/data/theirs';
		resourceSync.invalidate(['settings']);
		expect(await screen.findByText(/changed elsewhere, your path kept/)).toBeTruthy();
		expect(input.value).toBe('/data/mine');
		await fireEvent.click(screen.getByRole('button', { name: 'Load latest' }));
		expect(input.value).toBe('/data/theirs');
	});
});

describe('export all data', () => {
	it('downloads one ZIP of everything and says to keep it private', async () => {
		let finish!: () => void;
		fetchAndDownload.mockImplementation(() => new Promise<void>((resolve) => (finish = resolve)));
		render(SystemPage);
		await fireEvent.click(screen.getByRole('button', { name: 'Export' }));
		expect(fetchAndDownload).toHaveBeenCalledExactlyOnceWith('/data-export/all', 'ai-shuffle-export-private.zip');
		const busy = screen.getByRole('button', { name: 'Exporting…' }) as HTMLButtonElement;
		expect(busy.disabled).toBe(true);
		expect(screen.getByText(/A long history takes a few minutes/)).toBeTruthy();
		finish();
		expect(await screen.findByText(/Downloaded\. Chats are raw backups, so keep the file private\./)).toBeTruthy();
		expect((screen.getByRole('button', { name: 'Export' }) as HTMLButtonElement).disabled).toBe(false);
	});
});

describe('updates', () => {
	it('shows the enabled default and saves turning it off without checking', async () => {
		render(SystemPage);
		await waitFor(() => expect(sw('Allow updates').disabled).toBe(false));
		expect(sw('Allow updates').getAttribute('aria-checked')).toBe('true');
		const changed = vi.fn();
		window.addEventListener('application-update-policy', changed);
		await fireEvent.click(sw('Allow updates'));
		await waitFor(() => expect(transport.put).toHaveBeenCalledWith('/settings/application-updates', { allow_updates: false }));
		expect(await screen.findByText('Paused, this version keeps running')).toBeTruthy();
		expect(changed).toHaveBeenCalledOnce();
		window.removeEventListener('application-update-policy', changed);
		expect(transport.post).not.toHaveBeenCalled();
		expect((screen.getByRole('button', { name: 'Check now' }) as HTMLButtonElement).disabled).toBe(true);
	});
});

describe('update channel', () => {
	const channelRow = () => document.querySelector<HTMLElement>('[data-setting-anchor="system.updateChannel"]')!;
	const choice = (name: 'Stable' | 'Nightly') => within(channelRow()).getByRole('button', { name }) as HTMLButtonElement;
	const pressed = () => within(channelRow()).getByRole('button', { pressed: true }).textContent;
	const channelPuts = () => transport.put.mock.calls.filter(([path]) => path === '/updates/channel');
	const ready = () => waitFor(() => expect(choice('Nightly').disabled).toBe(false));

	it('asks before nightly, says when it can be undone, and saves only after confirming', async () => {
		render(SystemPage);
		await ready();
		await fireEvent.click(choice('Nightly'));
		expect(screen.getByText('Move this worker to nightly?')).toBeTruthy();
		expect(screen.getByText(NIGHTLY_RETURN_TEXT)).toBeTruthy();
		expect(pressed()).toBe('Stable');
		await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
		await waitFor(() => expect(screen.queryByText('Move this worker to nightly?')).toBeNull());
		expect(channelPuts()).toHaveLength(0);

		await fireEvent.click(choice('Nightly'));
		await fireEvent.click(screen.getByRole('button', { name: 'Switch to nightly' }));
		await waitFor(() => expect(transport.put).toHaveBeenCalledWith('/updates/channel', { channel: 'nightly' }));
		await waitFor(() => expect(pressed()).toBe('Nightly'));
		expect(within(channelRow()).getByText('Restart to apply')).toBeTruthy();
		expect(screen.getByText('Saved. Restart this worker to apply the nightly channel.')).toBeTruthy();
	});

	it('explains a refused switch from nightly back to stable and keeps nightly', async () => {
		const ahead =
			'This worker runs code that is newer than the current stable release (1.0.2), so it cannot switch back to stable yet: nightly may already have changed how its data is stored. It can switch once a stable release catches up with the version it runs.';
		channelStatus = { ...channelStatus, channel: 'nightly', source: 'file' };
		transport.put.mockRejectedValue({ status: 409, detail: ahead });
		render(SystemPage);
		await waitFor(() => expect(choice('Stable').disabled).toBe(false));
		await fireEvent.click(choice('Stable'));
		expect(screen.queryByText('Move this worker to nightly?')).toBeNull();
		expect((await screen.findByRole('alert')).textContent).toBe(ahead);
		await waitFor(() => expect(pressed()).toBe('Nightly'));
	});
});

describe('help: report a problem', () => {
	const openForm = async () => {
		await fireEvent.click(await screen.findByRole('button', { name: /Describe it/ }));
		return (await screen.findByLabelText('What went wrong?')) as HTMLTextAreaElement;
	};

	it('opens the support report dialog with the description as a frontend error', async () => {
		render(SystemPage);
		expect(screen.getByText('Report a problem')).toBeTruthy();
		const field = await openForm();
		await waitFor(() => expect(document.activeElement).toBe(field));
		await fireEvent.input(field, { target: { value: '  The voice call dropped after a minute  ' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
		expect(supportReportDialog.request?.source).toEqual({
			error: { message: 'The voice call dropped after a minute', source: 'frontend' }
		});
		expect(transport.get).toHaveBeenCalledWith('/support/capabilities');
	});

	describe('in the Android app', () => {
		beforeEach(() => {
			window.__SHUFFLE_MOBILE__ = {
				apiOrigin: 'https://worker.example',
				token: 'shc_test',
				native: { platform: 'android', bridge: 1, capabilities: [] }
			};
		});
		afterEach(() => {
			delete window.__SHUFFLE_MOBILE__;
		});

		it('lets a non-owner open the AI content form without enabling problem reports', async () => {
			const get = transport.get.getMockImplementation()!;
			transport.get.mockImplementation(async (path: string) => path === '/support/capabilities'
				? { basic_report: false, can_report_ai_content: true } : get(path));
			aiContentPrefill.value = { excerpt: 'Reported reply', sessionId: 'sess-42' };
			render(SystemPage);
			expect((await screen.findByLabelText('The AI output') as HTMLTextAreaElement).value).toBe('Reported reply');
			await fireEvent.input(screen.getByLabelText('Why are you reporting it?'), { target: { value: 'Harmful' } });
			await fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
			expect(supportReportDialog.request?.source).toEqual({ kind: 'ai_content', excerpt: 'Reported reply', session_id: 'sess-42' });
			await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
			await waitFor(() => expect(screen.queryByText('Report a problem')).toBeNull());
		});
	});

	it('is hidden when this login cannot send support reports', async () => {
		transport.get.mockImplementation(async (path: string) => {
			if (path === '/support/capabilities') throw Object.assign(new Error('Owner access required'), { status: 403 });
			return {};
		});
		render(SystemPage);
		await waitFor(() => expect(supportCaps.status).toBe('forbidden'));
		await waitFor(() => expect(screen.queryByText('Report a problem')).toBeNull());
		expect(screen.queryByRole('button', { name: /Describe it/ })).toBeNull();
	});
});
