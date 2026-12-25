import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { computerUse as store, localComputer } from '$lib/stores/computerUse.svelte';
import { notify } from '$lib/stores/notifications';
import { sidePanel, sessionPanelKey } from '$lib/stores/side-panel.svelte';
import { getComputerUseStatus, stopComputerUse, controlComputerUse, type ComputerUseStatus } from '$lib/api/computerUse';
import ComputerUsePanel from './ComputerUsePanel.svelte';
import ComputerUseBanner from './ComputerUseBanner.svelte';

vi.mock('$lib/api/computerUse', () => ({ getComputerUseStatus: vi.fn(), stopComputerUse: vi.fn(), controlComputerUse: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: vi.fn() }));
const getStatus = vi.mocked(getComputerUseStatus);
const command = vi.mocked(controlComputerUse);
const base: ComputerUseStatus = { active: true, mode: 'working', control_id: 'id', app: 'Notes', host_session_id: 'chat',
	available: true, enabled: true, display: 1, reason: 'ok', display_label: 'Display 1', can_front: true, can_authorize: true };
function open(status: Partial<ComputerUseStatus>) {
	getStatus.mockResolvedValue({ ...base, ...status });
	store.selectSession('chat');
	return render(ComputerUsePanel, { sessionId: 'chat' });
}
afterEach(() => {
	cleanup();
	store.selectSession(null);
	sidePanel.close(sessionPanelKey('chat'));
	vi.resetAllMocks();
});

describe('desktop panel', () => {
	it.each([
		['working', /mouse and keyboard are free/i], ['borrowing', /using the mouse/i],
		['waiting', /quiet moment/i], ['paused', /you have control/i]
	] as const)('shows %s', async (mode, message) => {
		open({ mode, escape_available: mode === 'borrowing' });
		expect(await screen.findByText(message)).toBeTruthy();
		expect(Boolean(screen.queryByText(/Esc on host/))).toBe(mode === 'borrowing');
		expect(screen.getByText(mode === 'paused' ? 'Hand back' : 'Take over')).toBeTruthy();
		expect(Boolean(screen.queryByText('Use the mouse now'))).toBe(mode === 'waiting');
		expect(screen.getByText('Bring window to front')).toBeTruthy();
		expect(screen.getByText('Stop')).toBeTruthy();
	});
	it('does not offer conflicting controls during a call or after turn end', async () => {
		open({ voice_control: true, control_id: null });
		expect(await screen.findByText(/call/i)).toBeTruthy();
		expect(screen.getAllByRole('button')).toHaveLength(1);
		await fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
		expect(command).toHaveBeenCalledWith('chat', null, 'stop');
		getStatus.mockResolvedValue({ ...base, active: false });
		await store.refresh();
		expect(await screen.findByText(/stopped/i)).toBeTruthy();
		expect(screen.queryByRole('button')).toBeNull();
	});
	it('opens from the summary, hides it, reuses the last image and drops it on close', async () => {
		getStatus.mockResolvedValue(base);
		store.selectSession('chat');
		render(ComputerUseBanner);
		await fireEvent.click(await screen.findByRole('button', { name: 'Show desktop' }));
		expect(sidePanel.forScope(sessionPanelKey('chat')).active).toBe('computer');
		const frame = { frame_id: 'one', possibly_stale: true, region: [10, 20, 90, 40] as [number, number, number, number], cursor: [55, 40] as [number, number] };
		const panel = open({ ...frame, image: 'YWJj' });
		expect(await screen.findByText(/out of date/i)).toBeTruthy();
		expect(screen.queryByTestId('computer-use-banner')).toBeNull();
		expect(screen.getByLabelText('Agent pointer').style.left).toBe('50%');
		getStatus.mockResolvedValue({ ...base, ...frame });
		await store.refresh();
		expect(getStatus).toHaveBeenLastCalledWith('chat', true, 'one');
		expect(screen.getByRole('img').getAttribute('src')).toContain('YWJj');
		panel.unmount();
		expect(store.status?.image).toBeFalsy();
		await store.refresh();
		expect(getStatus).toHaveBeenLastCalledWith('chat', false, undefined);
	});
	it('drops a late image when the viewer switches chats', async () => {
		open({ mode: 'working' });
		await screen.findByText('Take over');
		let finish!: (status: ComputerUseStatus) => void;
		getStatus.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
		const old = store.refresh();
		getStatus.mockResolvedValue({ ...base, active: false, stop_reason: 'completed' });
		store.selectSession('other');
		finish({ ...base, image: 'YWJj', frame_id: 'one' });
		await old;
		expect(store.status?.image).toBeFalsy();
		expect(store.modeText).toContain('turn ended');
	});
	it.each([['Take over', 'pause'], ['Stop', 'stop'], ['Use the mouse now', 'borrow'],
		['Bring window to front', 'front']])('sends %s only to this chat', async (label, action) => {
		open({ mode: action === 'borrow' ? 'waiting' : 'working' });
		await fireEvent.click(await screen.findByRole('button', { name: label }));
		expect(command).toHaveBeenCalledWith('chat', ['pause', 'stop'].includes(action) ? null : 'id', action);
	});
	it('keeps a single local indicator and toast across chat switches, then explains the stop once', async () => {
		let host = { ...base, chat_title: 'Invoices' };
		getStatus.mockImplementation(async id => id ? { ...base, active: id === 'chat' } : host);
		store.selectSession('other');
		render(ComputerUseBanner);
		const label = await screen.findByText('Invoices');
		const before = getStatus.mock.calls.filter(([id]) => !id).length;
		store.selectSession('third');
		await waitFor(() => expect(store.status?.active).toBe(false));
		expect(screen.getByText('Invoices')).toBe(label);
		expect(getStatus.mock.calls.filter(([id]) => !id)).toHaveLength(before);
		store.selectSession('chat');
		await screen.findByText('Show desktop');
		await localComputer.refresh();
		expect(screen.getAllByRole('button', { name: 'Stop computer use' })).toHaveLength(1);
		expect(screen.getAllByText('Stop')).toHaveLength(1);
		store.selectSession('third');
		await localComputer.refresh();
		expect(await screen.findByText('Invoices')).toBeTruthy();
		expect(notify).toHaveBeenCalledOnce();
		host = { ...host, active: false, stop_reason: 'escape' };
		await localComputer.refresh();
		expect(await screen.findByText(/Stopped from the host keyboard/)).toBeTruthy();
		expect(screen.queryByText(/Esc\b/)).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Dismiss computer use status' }));
		await localComputer.refresh();
		expect(screen.queryByText(/Stopped from the host keyboard/)).toBeNull();
	});
	it('shows both local and remote safety switches without sharing the stop target', async () => {
		getStatus.mockImplementation(async id => id ? { ...base, remote: true } : { ...base, chat_title: 'Invoices' });
		store.selectSession('remote', 'Desk', 'Laptop');
		render(ComputerUseBanner);
		await screen.findByText('Invoices');
		expect(screen.getByRole('button', { name: 'Stop on Desk' })).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Stop on Laptop' })).toBeTruthy();
		expect(screen.getAllByText('Show desktop')).toHaveLength(1);
		expect(screen.getAllByRole('heading').map(node => node.textContent)).toEqual(['Desk', 'Laptop']);
		expect(screen.getAllByText('Stop')).toHaveLength(2);
	});
	it('keeps host Stop while switching from a stalled peer to the controlling chat', async () => {
		let finish!: (state: ComputerUseStatus) => void;
		const peer = new Promise<ComputerUseStatus>(resolve => { finish = resolve; });
		let answer!: (state: ComputerUseStatus) => void;
		const own = new Promise<ComputerUseStatus>(resolve => { answer = resolve; });
		getStatus.mockImplementation(async id => id === 'peer' ? peer : id === 'chat' ? own : base);
		try {
			store.selectSession('peer');
			render(ComputerUseBanner);
			const stop = await screen.findByRole('button', { name: 'Stop computer use' });
			store.selectSession('chat');
			await Promise.resolve();
			expect(screen.getByRole('button', { name: 'Stop computer use' })).toBe(stop);
			expect(getStatus.mock.calls.some(([id]) => id === 'chat')).toBe(true);
			answer(base);
			await screen.findByText('Show desktop');
			finish({ ...base, remote: true, active: false });
			await peer;
			await fireEvent.click(screen.getByRole('button', { name: 'Stop computer use' }));
			expect(command).toHaveBeenCalledWith('chat', null, 'stop');
		} finally {
			answer(base);
			finish(base);
		}
	});
	it('offers host Stop if status for the controlling chat fails', async () => {
		getStatus.mockImplementation(async id => {
			if (id) throw new Error('offline');
			return base;
		});
		store.selectSession('chat');
		render(ComputerUseBanner);
		await waitFor(() => expect(store.connectionLost).toBe(true));
		await fireEvent.click(screen.getByRole('button', { name: 'Stop computer use' }));
		expect(stopComputerUse).toHaveBeenCalledOnce();
	});
	it('takes over immediately during a five-second Bring window to front', async () => {
		open({ mode: 'working' });
		const front = await screen.findByText('Bring window to front');
		vi.useFakeTimers();
		try {
			command.mockImplementationOnce(() => new Promise(resolve => setTimeout(() => resolve({ ok: true }), 5000)));
			await fireEvent.click(front);
			await fireEvent.click(screen.getByText('Take over'));
			expect(command.mock.calls.map(call => call[2])).toEqual(['front', 'pause']);
		} finally {
			await vi.advanceTimersByTimeAsync(5000);
			vi.useRealTimers();
		}
	});
	it('shows local Stop within 300 ms even if the remote worker never answers', async () => {
		vi.useFakeTimers();
		let answer!: (state: ComputerUseStatus) => void;
		const pending = new Promise<ComputerUseStatus>(resolve => { answer = resolve; });
		getStatus.mockImplementation(async id => id ? pending : { ...base, chat_title: 'Invoices' });
		try {
			store.selectSession('offline');
			render(ComputerUseBanner);
			await vi.advanceTimersByTimeAsync(300);
			expect(screen.getByText('Invoices')).toBeTruthy();
			await fireEvent.click(screen.getByRole('button', { name: 'Stop computer use' }));
			expect(stopComputerUse).toHaveBeenCalledOnce();
		} finally {
			answer({ ...base, active: false });
			await pending;
			vi.useRealTimers();
		}
	});
	it.each(['panel', 'banner'])('removes the %s shortcut after a failed Stop or lost connection', async surface => {
		const armed = { ...base, mode: 'borrowing', escape_available: true } as const;
		if (surface === 'panel') open(armed);
		else {
			getStatus.mockResolvedValue(armed);
			store.selectSession('chat');
			render(ComputerUseBanner);
		}
		expect(await screen.findByText(/Esc on host/)).toBeTruthy();
		getStatus.mockRejectedValueOnce(new Error('lost'));
		await store.refresh();
		expect(await screen.findByText(/Connection lost/)).toBeTruthy();
		expect(screen.queryByText(/Esc\b/)).toBeNull();
		await store.refresh();
		expect(await screen.findByText(/Esc on host/)).toBeTruthy();
		command.mockRejectedValueOnce(new Error('failed'));
		await fireEvent.click(screen.getByText('Stop'));
		expect(await screen.findByText(/Could not confirm Stop. Use Stop in chat./)).toBeTruthy();
		expect(screen.queryByText(/Esc\b/)).toBeNull();
	});
	it('keeps Stop and unavailable safety notices in another chat', async () => {
		getStatus.mockImplementation(async id => id ? { ...base, active: false } : { ...base, chat_title: 'Invoices' });
		store.selectSession('another');
		render(ComputerUseBanner);
		expect(await screen.findByText(/Invoices/)).toBeTruthy();
		expect(screen.getByText(/Use Stop/i).textContent).toMatch(/overlay unavailable/i);
		expect(screen.queryByText(/Esc\b/)).toBeNull();
		expect(screen.queryByText('Show desktop')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Stop computer use' }));
		expect(stopComputerUse).toHaveBeenCalledOnce();
	});
	it('offers Stop for an approved live task from the summary too', async () => {
		getStatus.mockResolvedValue({ ...base, voice_control: true, control_id: null });
		store.selectSession('chat');
		render(ComputerUseBanner);
		await fireEvent.click(await screen.findByRole('button', { name: 'Stop computer use' }));
		expect(command).toHaveBeenCalledWith('chat', null, 'stop');
	});
	it('explains disabled front and shows the age of the last view', async () => {
		open({ mode: 'waiting', busy: true, can_front: false, frame_age: 7, image: 'YWJj', frame_id: 'one' });
		expect((await screen.findByText('Bring window to front')).hasAttribute('disabled')).toBe(true);
		expect(screen.getByText(/between actions/i)).toBeTruthy();
		expect(screen.getByText(/7 seconds ago/i)).toBeTruthy();
	});
	it('holds the old control disabled until the status after a successful pause arrives', async () => {
		open({ mode: 'working' });
		const button = await screen.findByText('Take over');
		let answer!: (state: ComputerUseStatus) => void;
		getStatus.mockReturnValueOnce(new Promise(resolve => { answer = resolve; }));
		command.mockResolvedValue({ ok: true });
		await fireEvent.click(button);
		await waitFor(() => expect(getStatus).toHaveBeenCalledTimes(2));
		await fireEvent.click(button);
		expect(command).toHaveBeenCalledOnce();
		answer({ ...base, mode: 'paused' });
		expect(await screen.findByText('Hand back')).toBe(button);
		await fireEvent.click(button);
		expect(command).toHaveBeenCalledOnce();
	});
	it('does not change mode on a slow or failed request', async () => {
		open({ mode: 'paused' });
		let fail!: () => void;
		command.mockReturnValue(new Promise((_, reject) => { fail = reject; }));
		const button = await screen.findByRole('button', { name: 'Hand back' });
		expect(button.getAttribute('aria-disabled') === 'true').toBe(true);
		await fireEvent.click(button);
		expect(command).not.toHaveBeenCalled();
		await waitFor(() => expect(button.getAttribute('aria-disabled') === 'true').toBe(false));
		await fireEvent.click(button);
		expect(command).toHaveBeenCalledWith('chat', 'id', 'resume');
		await fireEvent.click(button);
		expect(command).toHaveBeenCalledOnce();
		expect(button.getAttribute('aria-disabled') === 'true').toBe(true);
		fail();
		await waitFor(() => expect(button.getAttribute('aria-disabled') === 'true').toBe(false));
		expect(screen.getByRole('alert')).toBeTruthy();
		expect(screen.getByText(/you have control/i)).toBeTruthy();
		getStatus.mockResolvedValue({ ...base, active: false, control_id: null });
		await store.refresh();
		expect(screen.getByRole('alert')).toBeTruthy();
	});
});
