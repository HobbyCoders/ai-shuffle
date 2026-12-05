import { describe, it, expect, vi, beforeEach } from 'vitest';

const api = vi.hoisted(() => ({
	list: vi.fn(), targets: vi.fn(), create: vi.fn(), get: vi.fn(), close: vi.fn(), restart: vi.fn(), paste: vi.fn(),
}));
vi.mock('$lib/api/terminals', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api/terminals')>();
	return { ...actual, terminalsApi: api };
});

import { TerminalApiError, type TerminalInfo, type TerminalTargets } from '$lib/api/terminals';
import { terminals, probeFromError, WORKER_TERMINALS } from './terminals.svelte';
import { sidePanel, sessionPanelKey } from './side-panel.svelte';

const info = (id: string, over: Partial<TerminalInfo> = {}): TerminalInfo => ({
	id, target: { kind: 'worker' }, shell: 'bash', cwd: '/workspace/app', folder_source: 'project', session_id: 's1',
	state: 'live', exit_code: null, created_at: '', exited_at: null, busy: false, cols: 80, rows: 24, attached: 0, ...over,
});
const targets: TerminalTargets = {
	worker: { id: 'w', name: 'ServerWorker', platform: 'linux' }, supported: true, unsupported_reason: null, targets: [],
	shells: [{ name: 'bash', default: true }, { name: 'sh', default: false }], default_shell: 'bash',
	default_folder: { path: '/workspace/app', source: 'project' }, limit: 8, open: 0,
};

beforeEach(() => {
	terminals.reset();
	Object.values(api).forEach((fn) => fn.mockReset());
	sidePanel.close(sessionPanelKey('s1'));
});

describe('probe mapping', () => {
	it('treats 401 and 403 as denied and keeps service codes', () => {
		expect(probeFromError(new TerminalApiError('no', 403, 'http_403'))).toEqual({ status: 'denied' });
		expect(probeFromError(new TerminalApiError('no', 401, 'http_401'))).toEqual({ status: 'denied' });
		expect(probeFromError(new TerminalApiError('Elsewhere', 409, 'chat_on_other_worker')))
			.toEqual({ status: 'error', code: 'chat_on_other_worker', message: 'Elsewhere' });
	});
});

describe('terminals store', () => {
	it('restores tabs from the list, keeping the existing order', async () => {
		api.list.mockResolvedValueOnce({ terminals: [info('a'), info('b')], open: 2, running: 0, limit: 8, worker: targets.worker });
		await terminals.load('s1');
		expect(terminals.tabsFor('s1')).toMatchObject({ ids: ['a', 'b'], active: 'b', loaded: true });
		terminals.select('s1', 'a');
		api.list.mockResolvedValueOnce({ terminals: [info('c'), info('b'), info('a')], open: 3, running: 1, limit: 8, worker: targets.worker });
		await terminals.load('s1');
		expect(terminals.tabsFor('s1')).toMatchObject({ ids: ['a', 'b', 'c'], active: 'a' });
		expect(terminals.counts).toEqual({ open: 3, running: 1, limit: 8 });
	});

	it('adds a created terminal as the active tab', async () => {
		api.create.mockResolvedValue(info('n'));
		const created = await terminals.create('s1', { cwd: null, shell: 'sh' });
		expect(api.create).toHaveBeenCalledWith({ session_id: 's1', cwd: null, shell: 'sh' });
		expect(created?.id).toBe('n');
		expect(terminals.tabsFor('s1')).toMatchObject({ ids: ['n'], active: 'n' });
	});

	it('shows the cap as a notice and marks the worker full', async () => {
		api.create.mockRejectedValue(new TerminalApiError('8 terminals are open. Close one first.', 429, 'limit_reached'));
		expect(await terminals.create('s1')).toBeNull();
		expect(terminals.notice('s1')).toBe('8 terminals are open. Close one first.');
		expect(terminals.counts.open).toBe(terminals.counts.limit);
	});

	it('drops a closed tab and picks its neighbour; a missing terminal is fine', async () => {
		api.list.mockResolvedValue({ terminals: [info('a'), info('b'), info('c')], open: 3, running: 0, limit: 8, worker: targets.worker });
		await terminals.load('s1');
		terminals.select('s1', 'b');
		api.close.mockResolvedValue({ closed: true });
		await terminals.close('s1', 'b');
		expect(terminals.tabsFor('s1')).toMatchObject({ ids: ['a', 'c'], active: 'c' });
		api.close.mockRejectedValue(new TerminalApiError('gone', 404, 'not_found'));
		await terminals.close('s1', 'c');
		expect(terminals.tabsFor('s1').ids).toEqual(['a']);
		expect(terminals.terminal('c')).toBeNull();
	});

	it('keeps the tab and shows why when closing fails', async () => {
		api.list.mockResolvedValue({ terminals: [info('a')], open: 1, running: 0, limit: 8, worker: targets.worker });
		await terminals.load('s1');
		api.close.mockRejectedValue(new TerminalApiError('Offline', 0, 'network'));
		await terminals.close('s1', 'a');
		expect(terminals.tabsFor('s1').ids).toEqual(['a']);
		expect(terminals.notice('s1')).toBe('Offline');
	});

	it('pastes through the paste route and returns the mode', async () => {
		api.list.mockResolvedValue({ terminals: [info('a')], open: 1, running: 0, limit: 8, worker: targets.worker });
		await terminals.load('s1');
		api.paste.mockResolvedValue({ mode: 'bracketed', terminal: info('a') });
		expect(await terminals.paste('s1', 'a', 'ls')).toBe('bracketed');
		expect(api.paste).toHaveBeenCalledWith('a', 'ls');
		api.paste.mockRejectedValue(new TerminalApiError('sh takes one line at a time.', 422, 'paste_multiline_unsupported'));
		expect(await terminals.paste('s1', 'a', 'a\nb')).toBeNull();
		expect(terminals.notice('s1')).toBe('sh takes one line at a time.');
	});

	it('ignores socket updates for terminals it does not own', () => {
		terminals.update(info('x'));
		terminals.setConnection('x', 'live');
		expect(terminals.terminal('x')).toBeNull();
		expect(terminals.connection('x').status).toBe('connecting');
	});

	it('queues a command block request, opens the panel, and hands it over once', () => {
		const block = { command: 'ls', cwd: null, shell: null, on: null, host: false };
		terminals.request('s1', 'paste', block);
		expect(sidePanel.forScope(sessionPanelKey('s1')).active).toBe('terminal');
		const pending = terminals.pendingRequest('s1')!;
		expect(pending).toMatchObject({ action: 'paste', block });
		expect(terminals.takeRequest('s1', pending.seq + 1)).toBeNull();
		expect(terminals.takeRequest('s1', pending.seq)).toMatchObject({ action: 'paste' });
		expect(terminals.takeRequest('s1', pending.seq)).toBeNull();
	});

	it('never writes terminal state to storage', async () => {
		const setItem = vi.spyOn(Storage.prototype, 'setItem');
		api.list.mockResolvedValue({ terminals: [info('a')], open: 1, running: 0, limit: 8, worker: targets.worker });
		api.paste.mockResolvedValue({ mode: 'plain', terminal: info('a') });
		await terminals.load('s1');
		await terminals.paste('s1', 'a', 'echo secret');
		const keys = setItem.mock.calls.map(([key]) => key);
		expect(setItem.mock.calls.some(([, value]) => String(value).includes('echo secret'))).toBe(false);
		expect(keys.some((key) => /terminal/i.test(key))).toBe(false);
		setItem.mockRestore();
	});

	it('drops a waiting request when the toggle closes the panel', () => {
		terminals.request('s1', 'paste', { command: 'ls', cwd: null, shell: null, on: null, host: false });
		expect(terminals.isOpen('s1')).toBe(true);
		terminals.toggle('s1');
		expect(terminals.isOpen('s1')).toBe(false);
		expect(terminals.pendingRequest('s1')).toBeNull();
		expect(terminals.notice('s1')).toBeNull();
	});
});

describe('terminals with no chat (the Terminal page)', () => {
	it('probes, lists and creates without a chat id', async () => {
		api.targets.mockResolvedValue({ ...targets, default_folder: { path: '/workspace', source: 'workspace' } });
		await terminals.ensureProbe(WORKER_TERMINALS);
		expect(api.targets).toHaveBeenCalledWith(null);
		expect(terminals.probeFor(WORKER_TERMINALS)).toMatchObject({ status: 'ready', folder: '/workspace', folderSource: 'workspace' });

		api.create.mockResolvedValue(info('t9', { session_id: null, cwd: '/workspace', folder_source: 'workspace' }));
		const made = await terminals.create(WORKER_TERMINALS, { shell: 'bash' });
		expect(api.create).toHaveBeenCalledWith({ session_id: null, shell: 'bash' });
		expect(made?.id).toBe('t9');
		expect(terminals.tabsFor(WORKER_TERMINALS)).toMatchObject({ ids: ['t9'], active: 't9' });
	});

	it("lists only the worker's chatless terminals, never a chat's", async () => {
		api.list.mockResolvedValue({
			terminals: [info('chat', { session_id: 's1' }), info('own', { session_id: null })],
			open: 2, running: 2, limit: 8, worker: { id: 'w', name: 'ServerWorker', platform: 'linux' },
		});
		await terminals.load(WORKER_TERMINALS);
		expect(api.list).toHaveBeenCalledWith(null);
		expect(terminals.tabsFor(WORKER_TERMINALS).ids).toEqual(['own']);
		expect(terminals.terminal('chat')).toBeNull();
		// The worker-wide count still includes the chat's terminal.
		expect(terminals.counts.open).toBe(2);
	});
});
