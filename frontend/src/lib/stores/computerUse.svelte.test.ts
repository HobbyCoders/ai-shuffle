/**
 * Computer-use status poller: one poller per app instance, 2 s while the
 * capability is available, 60 s once the server says it is unavailable, and
 * fully paused while the page is hidden.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const getStatus = vi.fn();
const setEnabled = vi.fn();
const stopControl = vi.fn();
const setInputMode = vi.fn();
vi.mock('$lib/api/computerUse', () => ({
	getComputerUseStatus: (...args: unknown[]) => getStatus(...args),
	setComputerUseEnabled: (...args: unknown[]) => setEnabled(...args),
	setComputerUseInputMode: (...args: unknown[]) => setInputMode(...args),
	stopComputerUse: (...args: unknown[]) => stopControl(...args)
}));
vi.mock('$lib/stores/notifications', () => ({ notify: vi.fn() }));

import { get } from 'svelte/store';
import { notify } from '$lib/stores/notifications';
import { voiceCallState } from '$lib/services/voiceCall';
import { computerUse, stopNotice } from './computerUse.svelte';

function status(available: boolean, enabled = false) {
	return {
		available,
		reason: available ? 'ok' : 'no display',
		enabled,
		active: false,
		display: null,
		display_label: null
	};
}

let visibility: DocumentVisibilityState = 'visible';

// Drain microtasks so an awaited refresh() settles under fake timers.
const tick = async (n = 10) => {
	for (let i = 0; i < n; i++) await Promise.resolve();
};

beforeEach(() => {
	vi.useFakeTimers();
	getStatus.mockReset();
	setEnabled.mockReset();
	setInputMode.mockReset();
	stopControl.mockReset();
	visibility = 'visible';
	Object.defineProperty(document, 'visibilityState', {
		configurable: true,
		get: () => visibility
	});
});

describe('computerUse emergency stop', () => {
	it('keeps safety controls unless this client has its own PC call End button', async () => {
		const idle = get(voiceCallState);
		const activity = { ...status(true, true), active: true };
		getStatus.mockResolvedValue({ ...activity, voice_control: true });
		try {
			voiceCallState.set({ ...idle, status: 'live', computerControl: true, sessionId: 'call' });
			vi.mocked(notify).mockClear();
			await computerUse.refresh();
			expect(computerUse.active).toBe(true);
			expect(computerUse.showControls).toBe(false);
			expect(notify).not.toHaveBeenCalled();
			getStatus.mockResolvedValueOnce(activity);
			await computerUse.refresh();
			expect(computerUse.showControls).toBe(true);
			expect(notify).toHaveBeenCalledOnce();
			await computerUse.refresh();
			voiceCallState.set(idle);
			await computerUse.refresh();
			expect(computerUse.showControls).toBe(true);
			expect(notify).toHaveBeenCalledTimes(2);
		} finally {
			voiceCallState.set(idle);
		}
	});

	it('distinguishes a normal call end from an emergency stop', () => {
		expect(stopNotice('call_ended')).toBeNull();
		for (const reason of ['escape', 'disabled', 'interrupt:user_stop', 'permission_loss']) {
			expect(stopNotice(reason)).not.toBeNull();
		}
	});

	it('says when the owner took over, during the task and after it', async () => {
		getStatus.mockResolvedValue({ ...status(true, true), active: true, voice_control: true,
			approved_task: true, taken_over: true, host_session_id: 'chat' });
		vi.mocked(notify).mockClear();
		await computerUse.refresh();
		expect(notify).not.toHaveBeenCalled();
		expect(computerUse.state.title).toBe('You took over');
		expect(stopNotice('takeover')?.title).toBe('You took over');
	});

	it('names the app in use, and says when the screen overlay is missing', async () => {
		const task = { ...status(true, true), active: true, voice_control: true, approved_task: true,
			apps: ['Notepad'], host_session_id: 'chat', escape_available: true, overlay_available: true };
		getStatus.mockResolvedValue(task);
		await computerUse.refresh();
		expect([computerUse.place, computerUse.warning]).toEqual(['Notepad', '']);
		getStatus.mockResolvedValue({ ...task, apps: ['Calculator', 'Notepad'], escape_available: false });
		await computerUse.refresh();
		expect([computerUse.place, computerUse.state.title, computerUse.warning]).toEqual(['', 'Using this computer', '']);
		getStatus.mockResolvedValue({ ...task, apps: ['Calculator', 'Notepad'], app: 'Notepad', overlay_available: false });
		await computerUse.refresh();
		expect([computerUse.verb, computerUse.place]).toEqual(['Using', 'Notepad']);
		expect(computerUse.warning).toBe('No screen overlay.');
	});

	it('updates display and cursor from the same status snapshot', async () => {
		getStatus.mockResolvedValue({ ...status(true, true), active: true, display: 2,
			display_label: 'Display 2 · 2560×1600', cursor: [-100, 200], action: 'left_click',
			geometry: { left: -2560, top: -200, width: 2560, height: 1600 }, escape_available: true });
		await computerUse.refresh();
		expect(computerUse.display).toBe(2);
		expect(computerUse.cursor).toEqual([-100, 200]);
		expect(computerUse.escapeAvailable).toBe(true);
	});

	it('clears activity only after the server acknowledges Stop', async () => {
		computerUse.active = true;
		let finish!: (value: { stopped: number }) => void;
		stopControl.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
		const pending = computerUse.halt();
		expect(computerUse.stopping).toBe(true);
		expect(computerUse.active).toBe(true);
		await computerUse.halt();
		expect(stopControl).toHaveBeenCalledTimes(1);
		finish({ stopped: 1 });
		await pending;
		expect(computerUse.active).toBe(false);
		expect(computerUse.stopReason).toBe('user');
		expect(computerUse.cursor).toBeNull();
	});

	it('does not let an older in-flight poll undo a successful Stop', async () => {
		let finishPoll!: (value: unknown) => void;
		getStatus.mockImplementationOnce(() => new Promise(resolve => { finishPoll = resolve; }));
		const poll = computerUse.refresh();
		stopControl.mockResolvedValue({ stopped: 1 });
		await computerUse.halt();
		finishPoll({ ...status(true, true), active: true });
		await poll;
		expect(computerUse.active).toBe(false);
	});

	it('does not advertise an old Escape shortcut after losing contact', async () => {
		getStatus.mockResolvedValueOnce({ ...status(true, true), active: true, escape_available: true });
		await computerUse.refresh();
		getStatus.mockRejectedValueOnce(new Error('offline'));
		await computerUse.refresh();
		expect(computerUse.escapeAvailable).toBe(false);
	});

	it('keeps control visible if Stop fails', async () => {
		computerUse.active = true;
		computerUse.escapeAvailable = true;
		vi.mocked(notify).mockClear();
		stopControl.mockRejectedValue(new Error('offline'));
		await computerUse.halt();
		expect(computerUse.active).toBe(true);
		expect(computerUse.stopping).toBe(false);
		expect(computerUse.controlError).toBe('Could not stop computer use. Use Stop in chat.');
		expect(notify).not.toHaveBeenCalled();
		expect(computerUse.escapeAvailable).toBe(false);
	});
});

afterEach(() => {
	// Drain every subscriber a test may have left behind.
	for (let i = 0; i < 5; i++) computerUse.stop();
	vi.useRealTimers();
});

it('reschedules the unavailable timer on worker switches, and slows idle peers only', async () => {
	getStatus.mockResolvedValue(status(false));
	computerUse.start();
	await tick();
	expect(computerUse.pollIntervalMs).toBe(60_000);
	getStatus.mockResolvedValue({ ...status(true, true), active: true, remote: true });
	computerUse.selectSession('worker-chat');
	await tick();
	await vi.advanceTimersByTimeAsync(2000);
	expect(getStatus).toHaveBeenCalledTimes(3);
	computerUse.showPanel(true);
	await tick();
	expect(computerUse.pollIntervalMs).toBeLessThan(2000);
	getStatus.mockResolvedValue({ ...status(true), remote: true });
	computerUse.showPanel(false);
	await tick();
	expect(computerUse.pollIntervalMs).toBeGreaterThan(2000);
	computerUse.selectSession(null);
	await tick();
});

describe('computerUse toggle', () => {
	it('flips optimistically, confirms from the server, and refreshes', async () => {
		getStatus.mockResolvedValue(status(true, false));
		setEnabled.mockResolvedValue({ enabled: true });
		computerUse.start();
		await tick();
		expect(computerUse.enabled).toBe(false);

		const flip = computerUse.setEnabled(true);
		expect(computerUse.enabled).toBe(true); // optimistic
		// The refresh inside setEnabled reads the NEW state back.
		getStatus.mockResolvedValue(status(true, true));
		await flip;
		expect(setEnabled).toHaveBeenCalledWith(true);
		expect(computerUse.enabled).toBe(true);
	});

	it('rolls back when the server rejects the toggle', async () => {
		getStatus.mockResolvedValue(status(true, false));
		setEnabled.mockRejectedValue(new Error('forbidden'));
		computerUse.start();
		await tick();

		await computerUse.setEnabled(true);
		expect(computerUse.enabled).toBe(false);
	});
});

describe('computerUse input mode', () => {
	it('reads the mode from status and treats anything unknown as shared', async () => {
		getStatus.mockResolvedValue({ ...status(true), input_mode: 'dedicated_desktop' });
		await computerUse.refresh();
		expect(computerUse.inputMode).toBe('dedicated_desktop');
		getStatus.mockResolvedValue({ ...status(true), input_mode: 'something_new' });
		await computerUse.refresh();
		expect(computerUse.inputMode).toBe('shared_desktop');
		getStatus.mockResolvedValue(status(true));
		await computerUse.refresh();
		expect(computerUse.inputMode).toBe('shared_desktop');
	});
});
