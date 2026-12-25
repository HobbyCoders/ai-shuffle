import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { computerUse as store } from '$lib/stores/computerUse.svelte';
import { sidePanel, sessionPanelKey } from '$lib/stores/side-panel.svelte';
import { getComputerUseStatus, controlComputerUse, type ComputerUseStatus } from '$lib/api/computerUse';
import ComputerUsePanel from './ComputerUsePanel.svelte';
import ComputerUseBanner from './ComputerUseBanner.svelte';

vi.mock('$lib/api/computerUse', () => ({ getComputerUseStatus: vi.fn(), controlComputerUse: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: vi.fn() }));
const getStatus = vi.mocked(getComputerUseStatus);
const command = vi.mocked(controlComputerUse);
const base: ComputerUseStatus = { active: true, mode: 'working', control_id: 'id', app: 'Notes',
	available: true, enabled: true, display: 1, reason: 'ok', display_label: 'Display 1', can_front: true };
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
		open({ mode });
		expect(await screen.findByText(message)).toBeTruthy();
		expect(screen.getByText(mode === 'paused' ? 'Hand back' : 'Take over')).toBeTruthy();
		expect(Boolean(screen.queryByText('Use the mouse now'))).toBe(mode === 'waiting');
		expect(screen.getByText('Bring window to front')).toBeTruthy();
		expect(screen.getByText('Stop')).toBeTruthy();
	});
	it('does not offer conflicting controls during a call or after turn end', async () => {
		open({ voice_control: true, control_id: null });
		expect(await screen.findByText(/call/i)).toBeTruthy();
		expect(screen.queryByRole('button')).toBeNull();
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
		open({ mode: 'waiting' });
		await fireEvent.click(await screen.findByRole('button', { name: label }));
		expect(command).toHaveBeenCalledWith('chat', 'id', action);
	});
	it('does not change mode on a slow or failed request', async () => {
		open({ mode: 'paused' });
		let fail!: () => void;
		command.mockReturnValue(new Promise((_, reject) => { fail = reject; }));
		const button = await screen.findByRole('button', { name: 'Hand back' });
		await fireEvent.click(button);
		expect(command).toHaveBeenCalledWith('chat', 'id', 'resume');
		expect(button.hasAttribute('disabled')).toBe(true);
		fail();
		await waitFor(() => expect(button.hasAttribute('disabled')).toBe(false));
		expect(screen.getByRole('alert')).toBeTruthy();
		expect(screen.getByText(/you have control/i)).toBeTruthy();
	});
});
