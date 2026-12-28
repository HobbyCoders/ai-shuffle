/**
 * TerminalPanel with the emulator and the socket faked (#1945 security
 * review): what reaches the paste route, what reaches the socket's input
 * channel, when focus moves, and which tab a paste goes to.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';

const api = vi.hoisted(() => ({
	list: vi.fn(), targets: vi.fn(), create: vi.fn(), get: vi.fn(), close: vi.fn(), restart: vi.fn(), paste: vi.fn(),
	deviceLinks: vi.fn(),
}));
vi.mock('$lib/api/terminals', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api/terminals')>();
	return { ...actual, terminalsApi: api };
});

/** Every fake emulator, in the order the tabs mounted. */
const fx = vi.hoisted(() => ({
	terms: [] as {
		options: Record<string, unknown>;
		input: HTMLTextAreaElement | null;
		onData: ((data: string) => void) | null;
		keyHandler: ((event: KeyboardEvent) => boolean) | null;
		selection: string;
		onSelection: (() => void) | null;
		addons: unknown[];
	}[],
	/** Every string sent over a socket's input channel, with its terminal. */
	socketInput: [] as { id: string; data: string }[],
}));

vi.mock('@xterm/xterm', () => ({
	Terminal: class {
		cols = 80;
		rows = 24;
		buffer = { active: { length: 0, getLine: () => null } };
		record: (typeof fx.terms)[number];
		constructor(options: Record<string, unknown>) {
			this.record = { options, input: null, onData: null, keyHandler: null, selection: '', onSelection: null, addons: [] };
			fx.terms.push(this.record);
		}
		loadAddon(addon: unknown) { this.record.addons.push(addon); }
		open(host: HTMLElement) {
			const input = document.createElement('textarea');
			input.className = 'xterm-helper-textarea';
			host.appendChild(input);
			this.record.input = input;
		}
		onData(cb: (data: string) => void) { this.record.onData = cb; }
		onSelectionChange(cb: () => void) { this.record.onSelection = cb; }
		attachCustomKeyEventHandler(cb: (event: KeyboardEvent) => boolean) { this.record.keyHandler = cb; }
		focus() { this.record.input?.focus(); }
		write() {}
		reset() {}
		clear() {}
		dispose() {}
		hasSelection() { return !!this.record.selection; }
		getSelection() { return this.record.selection; }
		clearSelection() {}
	},
}));
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { fit() {} } }));
vi.mock('@xterm/addon-web-links', () => ({
	WebLinksAddon: class {
		constructor(public handler: (event: MouseEvent, uri: string) => void, public options: Record<string, unknown>) {}
	},
}));
vi.mock('@xterm/addon-search', () => ({ SearchAddon: class { findNext() { return false; } findPrevious() { return false; } clearDecorations() {} } }));
vi.mock('$lib/terminal/connection', () => ({
	TerminalConnection: class {
		constructor(private id: string, private handlers: { onStatus(s: string, m: string | null): void }) {}
		connect() { this.handlers.onStatus('live', null); }
		input(data: string) { fx.socketInput.push({ id: this.id, data }); return true; }
		resize() {}
		retry() {}
		dispose() {}
	},
}));

import TerminalPanel from './TerminalPanel.svelte';
import { get } from 'svelte/store';
import { composerInsert } from '$lib/stores/composer-insert';
import TerminalPage from './TerminalPage.svelte';
import { TerminalApiError, type TerminalInfo, type TerminalTargets } from '$lib/api/terminals';
import { terminals, WORKER_TERMINALS } from '$lib/stores/terminals.svelte';
import { sidePanel as viewPanel } from '$lib/stores/view-panel.svelte';
import { peerTerminals } from '$lib/stores/peer-terminals.svelte';
import { resourceSync } from '$lib/services/resource-sync';
import { sidePanel, sessionPanelKey } from '$lib/stores/side-panel.svelte';
import type { CommandBlock } from '$lib/terminal/commands';

const info = (id: string, over: Partial<TerminalInfo> = {}): TerminalInfo => ({
	id, target: { kind: 'worker' }, shell: 'bash', cwd: '/workspace/app', folder_source: 'project', session_id: 's1',
	state: 'live', exit_code: null, created_at: '', exited_at: null, busy: false, cols: 80, rows: 24, attached: 0, ...over,
});
const targets: TerminalTargets = {
	worker: { id: 'w', name: 'ServerWorker', platform: 'linux' }, supported: true, unsupported_reason: null, targets: [],
	shells: [{ name: 'bash', default: true }, { name: 'sh', default: false }], default_shell: 'bash',
	default_folder: { path: '/workspace/app', source: 'project' }, limit: 8, open: 0,
};
const block = (command: string, over: Partial<CommandBlock> = {}): CommandBlock => ({ command, cwd: null, shell: null, on: null, host: false, ...over });

let created = 0;

beforeEach(() => {
	terminals.reset();
	sidePanel.close(sessionPanelKey('s1'));
	Object.values(api).forEach((fn) => fn.mockReset());
	fx.terms.length = 0;
	fx.socketInput.length = 0;
	created = 0;
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	api.targets.mockResolvedValue(targets);
	api.list.mockResolvedValue({ terminals: [], open: 0, running: 0, limit: 8, worker: targets.worker });
	api.create.mockImplementation(async (body: { cwd?: string | null; shell?: string | null }) => {
		created += 1;
		return info(`t${created}`, { shell: body.shell ?? 'bash', cwd: body.cwd ?? '/workspace/app' });
	});
	api.deviceLinks.mockResolvedValue({ links: [], requests: [] });
	api.paste.mockImplementation(async (id: string) => ({ mode: 'bracketed', terminal: terminals.terminal(id) ?? info(id) }));
});
afterEach(() => {
	cleanup();
	peerTerminals.reset();
	document.body.innerHTML = '';
	vi.unstubAllGlobals();
	vi.useRealTimers();
});

async function mount(listed: TerminalInfo[] = []) {
	api.list.mockResolvedValue({ terminals: listed, open: listed.length, running: 0, limit: 8, worker: targets.worker });
	const view = render(TerminalPanel, { sessionId: 's1' });
	await waitFor(() => expect(terminals.tabsFor('s1').loaded && terminals.probeFor('s1').status === 'ready').toBe(true));
	return view;
}

function clipboardPaste(index: number, text: string) {
	const host = fx.terms[index].input!.parentElement!;
	const event = new Event('paste', { bubbles: true, cancelable: true });
	Object.defineProperty(event, 'clipboardData', { value: { getData: () => text } });
	host.dispatchEvent(event);
	return event;
}

const sentText = () => fx.socketInput.map((entry) => entry.data).join('');

describe('Monitor watch mode', () => {
	it('removes process controls and the mobile key bar while watching, then returns to shells', async () => {
		vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ tasks: [] }))));
		const view = await mount([info('t9', { busy: true })]);
		await fireEvent.click(view.getByRole('button', { name: 'Watch command' }));
		expect(await view.findByText('Read-only')).toBeTruthy();
		expect(view.queryByRole('button', { name: 'Stop' })).toBeNull();
		expect(view.queryByRole('button', { name: 'New terminal' })).toBeNull();
		expect(view.queryByRole('button', { name: 'Close terminal 1' })).toBeNull();
		await fireEvent.click(view.getByRole('button', { name: 'Back to shells' }));
		expect(view.getByRole('button', { name: 'Stop' })).toBeTruthy();
		expect(fx.socketInput).toEqual([]);
	});
});

describe('Windows picker', () => {
	it('opens the seeded Windows folder using the discovered PowerShell shell', async () => {
		api.targets.mockResolvedValue({ ...targets,
			worker: { id: 'w', name: 'DesktopWorker', platform: 'windows' },
			shells: [{ name: 'powershell', default: true }], default_shell: 'powershell',
			default_folder: { path: String.raw`C:\Projects\app`, source: 'project' },
		});
		const view = await mount();
		expect((view.getByRole('textbox', { name: /^Folder/ }) as HTMLInputElement).value).toBe(String.raw`C:\Projects\app`);
		const button = view.getByRole('button', { name: 'Open terminal' }) as HTMLButtonElement;
		expect(button.disabled).toBe(false);
		await fireEvent.click(button);
		await waitFor(() => expect(api.create).toHaveBeenCalledWith({ session_id: 's1', cwd: null, shell: 'powershell' }));
	});
});

describe('pasting', () => {
	it('asks before a multi-line paste and sends nothing until Paste', async () => {
		const view = await mount();
		terminals.request('s1', 'paste', block('echo one\necho two\necho three'));
		await waitFor(() => expect(view.getByRole('alertdialog')).toBeTruthy());
		expect(view.getByText('Paste 3 lines?')).toBeTruthy();
		expect(api.paste).not.toHaveBeenCalled();
		expect(fx.socketInput).toEqual([]);
		await fireEvent.click(view.getByRole('button', { name: 'Paste' }));
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t1', 'echo one\necho two\necho three'));
		expect(sentText()).not.toContain('echo');
	});

	it('sends a block through the paste route, never the socket input', async () => {
		const view = await mount();
		terminals.request('s1', 'paste', block('npm test'));
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t1', 'npm test'));
		await waitFor(() => expect(view.getByText('Press Enter to run · Esc to clear')).toBeTruthy());
		expect(sentText()).not.toContain('npm test');
		expect(fx.socketInput).toEqual([]);
	});

	it('catches a clipboard paste and takes the same path', async () => {
		const view = await mount([info('t9')]);
		await waitFor(() => expect(fx.terms).toHaveLength(1));
		const event = clipboardPaste(0, 'ls -la');
		expect(event.defaultPrevented).toBe(true);
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t9', 'ls -la'));
		clipboardPaste(0, 'a\nb');
		await waitFor(() => expect(view.getByText('Paste 2 lines?')).toBeTruthy());
		expect(api.paste).toHaveBeenCalledTimes(1);
		expect(fx.socketInput).toEqual([]);
	});

	it('clears a waiting paste with Esc', async () => {
		const view = await mount();
		terminals.request('s1', 'paste', block('make build'));
		await waitFor(() => expect(view.getByText('Press Enter to run · Esc to clear')).toBeTruthy());
		const handled = fx.terms[0].keyHandler!({ type: 'keydown', key: 'Escape', preventDefault() {} } as KeyboardEvent);
		expect(handled).toBe(false);
		expect(fx.socketInput).toEqual([{ id: 't1', data: '\x05\x15' }]);
		await waitFor(() => expect(view.queryByText('Press Enter to run · Esc to clear')).toBeNull());
	});

	it('refuses a multi-line paste into an sh terminal', async () => {
		const view = await mount([info('t9', { shell: 'sh' })]);
		await waitFor(() => expect(fx.terms).toHaveLength(1));
		clipboardPaste(0, 'echo a\necho b');
		await waitFor(() => expect(view.getByRole('alert').textContent).toContain('sh can take one line at a time'));
		expect(view.queryByRole('alertdialog')).toBeNull();
		expect(api.paste).not.toHaveBeenCalled();
		// One line is fine in sh.
		clipboardPaste(0, 'echo a');
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t9', 'echo a'));
	});
});

describe('stale requests', () => {
	it('drops a waiting request when the panel closes', async () => {
		let answer!: (value: TerminalTargets) => void;
		api.targets.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; })); // a slow check
		const view = render(TerminalPanel, { sessionId: 's1' });
		terminals.request('s1', 'paste', block('ls'));
		view.unmount();
		expect(terminals.pendingRequest('s1')).toBeNull();
		answer(targets);
		// Opening the panel again later pastes nothing.
		await mount();
		await new Promise((r) => setTimeout(r, 0));
		expect(api.create).not.toHaveBeenCalled();
		expect(api.paste).not.toHaveBeenCalled();
	});

	it('drops it with a notice when the check refuses', async () => {
		api.targets.mockRejectedValue(new TerminalApiError('no', 403, 'http_403'));
		const view = render(TerminalPanel, { sessionId: 's1' });
		terminals.request('s1', 'open', block('ls'));
		await waitFor(() => expect(terminals.pendingRequest('s1')).toBeNull());
		expect(view.getByRole('alert').textContent).toContain('No terminal opened.');
		expect(api.create).not.toHaveBeenCalled();
	});
});

describe('tab reuse', () => {
	it('never pastes into a tab that still shows a paste hint', async () => {
		const view = await mount();
		terminals.request('s1', 'paste', block('echo a'));
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t1', 'echo a'));
		await waitFor(() => expect(view.getByText('Press Enter to run · Esc to clear')).toBeTruthy());
		terminals.request('s1', 'paste', block('rm -rf build'));
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t2', 'rm -rf build'));
		expect(api.create).toHaveBeenCalledTimes(2);
	});

	it('reuses a tab once Enter has cleared its prompt', async () => {
		await mount();
		terminals.request('s1', 'paste', block('echo a'));
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t1', 'echo a'));
		fx.terms[0].onData!('\r');
		terminals.request('s1', 'paste', block('echo b'));
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t1', 'echo b'));
		expect(api.create).toHaveBeenCalledTimes(1);
	});

	it('opens a new tab rather than paste after half-typed text', async () => {
		await mount();
		terminals.request('s1', 'open', block('ls'));
		await waitFor(() => expect(fx.terms).toHaveLength(1));
		fx.terms[0].onData!('git sta');
		terminals.request('s1', 'paste', block('ls'));
		await waitFor(() => expect(api.paste).toHaveBeenCalledWith('t2', 'ls'));
	});
});

describe('tab strip', () => {
	it('keeps the current tab in view when the strip gets narrower, and stops watching on unmount (#1394)', async () => {
		const observers: { target?: Element; fire: (width: number) => void; disconnected: boolean }[] = [];
		vi.stubGlobal('ResizeObserver', class {
			entry: (typeof observers)[number];
			constructor(cb: (entries: { contentRect: { width: number } }[]) => void) {
				this.entry = { fire: (width) => cb([{ contentRect: { width } }]), disconnected: false };
				observers.push(this.entry);
			}
			observe(el: Element) { this.entry.target = el; }
			disconnect() { this.entry.disconnected = true; }
		});
		const view = await mount([info('t1'), info('t2')]);
		const strip = await waitFor(() => view.getByRole('tablist'));
		await waitFor(() => expect(view.getByRole('tab', { selected: true }).id).toBe('terminal-tab-t2'));
		const watcher = observers.find((o) => o.target === strip);
		expect(watcher).toBeDefined();
		let scrollLeft = 0;
		Object.defineProperty(strip, 'scrollLeft', { get: () => scrollLeft, set: (v: number) => { scrollLeft = v; } });
		let stripRight = 332;
		const rect = (left: number, right: number) => ({ left, right, top: 0, bottom: 30, width: right - left, height: 30, x: left, y: 0, toJSON() {} }) as DOMRect;
		vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
			if (this === strip) return rect(6, stripRight);
			if (this.classList?.contains('tab') && this.querySelector('[role="tab"]')?.id === 'terminal-tab-t2') return rect(262 - scrollLeft, 338 - scrollLeft);
			return rect(0, 60);
		});
		// The strip narrows from 332 to 302 px: the current tab's right edge is cut off.
		stripRight = 308;
		watcher!.fire(302);
		expect(scrollLeft).toBe(30);
		// A height-only change (same width) leaves a swipe through the tabs alone.
		scrollLeft = 0;
		watcher!.fire(302);
		expect(scrollLeft).toBe(0);
		// A hidden panel reports 0 wide: nothing to measure, nothing scrolls.
		watcher!.fire(0);
		expect(scrollLeft).toBe(0);
		view.unmount();
		expect(watcher!.disconnected).toBe(true);
		vi.restoreAllMocks();
	});
});

describe('links in output', () => {
	it('opens web addresses in a new tab and refuses other schemes', async () => {
		const open = vi.fn();
		vi.stubGlobal('open', open);
		await mount([info('t9')]);
		await waitFor(() => expect(fx.terms).toHaveLength(1));
		const links = fx.terms[0].addons.find((addon) => typeof (addon as { handler?: unknown }).handler === 'function') as
			{ handler: (event: MouseEvent, uri: string) => void } | undefined;
		expect(links).toBeTruthy();
		links!.handler(new MouseEvent('click'), 'http://localhost:5173/');
		expect(open).toHaveBeenCalledWith('http://localhost:5173/', '_blank', 'noopener,noreferrer');
		// OSC 8 hyperlinks take the same path, so a program cannot open a script URL.
		const osc8 = fx.terms[0].options.linkHandler as { activate: (event: MouseEvent, text: string) => void; allowNonHttpProtocols: boolean };
		expect(osc8.allowNonHttpProtocols).toBe(false);
		osc8.activate(new MouseEvent('click'), 'javascript:alert(1)');
		osc8.activate(new MouseEvent('click'), 'https://example.com/docs');
		expect(open).toHaveBeenCalledTimes(2);
		expect(open).toHaveBeenLastCalledWith('https://example.com/docs', '_blank', 'noopener,noreferrer');
	});
});

describe('send selection to chat', () => {
	afterEach(() => composerInsert.set(null));

	it('is off until text is selected, then hands a fenced block to the composer without sending', async () => {
		const view = await mount([info('t9')]);
		await waitFor(() => expect(fx.terms).toHaveLength(1));
		const button = view.getByRole('button', { name: 'Send selection to chat' }) as HTMLButtonElement;
		expect(button.disabled).toBe(true);

		fx.terms[0].selection = 'npm ERR! missing script: dev   \n';
		fx.terms[0].onSelection?.();
		await waitFor(() => expect(button.disabled).toBe(false));
		await fireEvent.click(button);

		expect(get(composerInsert)).toMatchObject({ sessionId: 's1', text: '```text\nnpm ERR! missing script: dev\n```' });
		// Nothing typed into the shell, nothing pasted.
		expect(fx.socketInput).toEqual([]);
		expect(api.paste).not.toHaveBeenCalled();
		expect(view.getByText('Selection added to your message. Nothing was sent.')).toBeTruthy();
	});
});

/** The desktop's side panel, which holds the page's list; the card has the shell or the picker. */
let sidePanelList: HTMLElement;
function withSidePanel() {
	beforeEach(() => {
		sidePanelList = document.body.appendChild(document.createElement('div'));
		viewPanel.list = sidePanelList;
	});
	afterEach(() => { cleanup(); viewPanel.list = null; sidePanelList.remove(); });
}

describe('Terminal page (no chat)', () => {
	withSidePanel();
	const workspace = { ...targets, default_folder: { path: '/workspace', source: 'workspace' } };

	async function mountPage(listed: TerminalInfo[] = []) {
		api.targets.mockResolvedValue(workspace);
		api.list.mockResolvedValue({ terminals: listed, open: listed.length, running: 0, limit: 8, worker: targets.worker });
		const view = render(TerminalPage);
		await waitFor(() => expect(terminals.tabsFor(WORKER_TERMINALS).loaded && terminals.probeFor(WORKER_TERMINALS).status === 'ready').toBe(true));
		return view;
	}

	it('opens a shell in the workspace folder with no chat id', async () => {
		const view = await mountPage();
		expect(api.targets).toHaveBeenCalledWith(null);
		expect(api.list).toHaveBeenCalledWith(null);
		expect(view.getByText(/Not tied to a chat/)).toBeTruthy();
		expect((view.getByRole('textbox', { name: /^Folder/ }) as HTMLInputElement).value).toBe('/workspace');
		expect(view.getByText('Workspace folder')).toBeTruthy();
		await fireEvent.click(view.getByRole('button', { name: 'Open terminal' }));
		await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
		expect(api.create.mock.calls[0][0]).toMatchObject({ session_id: null, cwd: null, shell: 'bash' });
		await waitFor(() => expect(sidePanelList.querySelector('.view-panel [data-settings-item]')).toBeTruthy());
		expect(view.queryByRole('tablist')).toBeNull();
		expect(fx.terms).toHaveLength(1);
	});

	it("reattaches the worker's chatless shells and leaves a chat's alone", async () => {
		const view = await mountPage([info('own', { session_id: null, cwd: '/workspace' }), info('chat', { session_id: 's1' })]);
		const rows = sidePanelList.querySelectorAll('.view-panel [data-settings-item]');
		expect(rows).toHaveLength(1);
		expect(rows[0].getAttribute('data-settings-item')).toBe('own');
		expect(view.queryByRole('tablist')).toBeNull();
	});

	it('shows the refusal, not a shell, to a viewer the worker denies', async () => {
		api.targets.mockRejectedValue(new TerminalApiError('Agent previews can\'t use terminals.', 403, 'http_403'));
		const view = render(TerminalPage);
		await waitFor(() => expect(view.getByText('Only the owner can use terminals')).toBeTruthy());
		expect(view.queryByRole('button', { name: 'Open terminal' })).toBeNull();
		expect(api.create).not.toHaveBeenCalled();
	});

	it('closing the shell closes it on the worker', async () => {
		api.close.mockResolvedValue({ closed: true });
		const view = await mountPage([info('own', { session_id: null, cwd: '/workspace' })]);
		await fireEvent.click(view.getByRole('button', { name: 'Close terminal 1' }));
		await waitFor(() => expect(api.close).toHaveBeenCalledWith('own'));
		await waitFor(() => expect(terminals.tabsFor(WORKER_TERMINALS).ids).toEqual([]));
	});
});

describe('peer workers', () => {
	withSidePanel();
	const local = { kind: 'worker', worker_id: 'w', name: 'ServerWorker', available: true };
	const peerRow = { kind: 'worker', worker_id: 'peer', name: 'Acceptance Windows B', available: false,
		reason_code: 'recipient_approval_required', reason: 'Approve a shell on Acceptance Windows B.' };
	const withPeer: TerminalTargets = { ...targets, targets: [local, peerRow] };
	const ready = () => terminals.tabsFor(WORKER_TERMINALS).loaded && terminals.probeFor(WORKER_TERMINALS).status === 'ready';

	it('picks up a newly enrolled peer on a page left open, without reopening it', async () => {
		api.targets.mockResolvedValue({ ...targets, targets: [local] });
		const view = render(TerminalPage);
		await waitFor(() => expect(ready()).toBe(true));
		expect(view.queryByRole('radio', { name: /Acceptance Windows B/ })).toBeNull();
		const before = api.targets.mock.calls.length;

		// The worker joins a network: the server announces a `network` change.
		api.targets.mockResolvedValue(withPeer);
		resourceSync.invalidate(['network']);

		await waitFor(() => expect(view.getByRole('radio', { name: /Acceptance Windows B/ })).toBeTruthy());
		expect(api.targets.mock.calls.length).toBe(before + 1);
		expect(api.targets).toHaveBeenLastCalledWith(null);
	});
});
