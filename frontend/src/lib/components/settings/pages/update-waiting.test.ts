import { describe, expect, it } from 'vitest';
import {
	operationOutcome,
	outcomeView,
	receiptRows,
	receiptText,
	waitingSummary,
	waitingView,
	LEGACY_FAILED,
	type Blocker,
	type UpdateOperation,
	type WaitingFields
} from './update-waiting';

// Fixed clock and zone so the client-timezone copy is deterministic.
const NOW = Date.parse('2026-10-21T15:00:00Z');
const T = { now: NOW, locale: 'en-US', timeZone: 'America/New_York' };
const at = (iso: string) => Date.parse(iso) / 1000;

const service: Blocker = {
	session_id: 's1',
	title: 'Fix login',
	kind: 'service',
	task_id: 't1',
	label: 'npm run preview -- --port 5173',
	port: 5173,
	started_at: '2026-10-21T13:02:00Z',
	since: '2026-10-21T13:02:00Z',
	live: true,
	liveness: 'live',
	running_turn: false,
	turn_ended_at: '2026-10-21T13:10:00Z',
	stop_will_stop: true,
	monitor_serving_idle_seconds: 1800,
	idle_stop_at: at('2026-10-21T15:40:00Z')
};

const staged: WaitingFields = { phase: 'ready', version: 'a'.repeat(40), staged_version: 'a'.repeat(40), monitor_serving_idle_seconds: 1800 };

describe('waitingView', () => {
	it('is null for legacy peers, unknown and idle state', () => {
		expect(waitingView({ phase: 'ready' })).toBeNull();
		expect(waitingView({ phase: 'ready', install_state: null })).toBeNull();
		expect(waitingView({ phase: 'idle', install_state: 'idle' })).toBeNull();
	});
	it('ready', () => {
		const view = waitingView({ ...staged, install_state: 'ready', blocked_by: [] }, T)!;
		expect(view.text).toBe('Downloaded and ready to restart.');
		expect(view.controls).toEqual({ stop: false, whenIdle: false, cancel: false });
	});
	it('blocked by a service offers both restart choices and no force', () => {
		const view = waitingView({ ...staged, install_state: 'blocked', wait_reason: 'running_work', blocked_by: [service] }, T)!;
		expect(view.text).toBe('Downloaded and ready.');
		expect(view.blockers?.[0].text).toMatch(/^Service npm run preview/);
		expect(view.controls).toEqual({ stop: true, whenIdle: true, cancel: false });
		expect(view.locked).toBe(false);
		expect(waitingSummary(view)).not.toMatch(/fail/i);
	});
	it('blocked with unknown blockers says so instead of claiming nothing runs', () => {
		const view = waitingView({ ...staged, install_state: 'blocked', wait_reason: 'running_work', blocked_by: null }, T)!;
		expect(view.blockers).toBeNull();
		expect(view.text).toBe('Downloaded and ready. Running work details are unavailable.');
	});
	it('still busy after stop names what still runs and the stop reason', () => {
		const view = waitingView(
			{
				...staged,
				install_state: 'blocked',
				wait_reason: 'still_busy_after_stop',
				blocked_by: [service],
				stop_result: { request_id: 'r', accepted: false, reason: 'Busy with running work: Preview server still running', completed_at: at('2026-10-21T14:58:00Z') }
			},
			T
		)!;
		expect(view.text).toBe(
			'The stop attempt finished, but work is still running. Restart was not queued.'
		);
		expect(view.notes).toEqual(['Last stop attempt 10:58 AM.']);
		expect(view.controls.stop && view.controls.whenIdle).toBe(true);
	});
	it('does not render an old stop failure once the worker is ready', () => {
		const view = waitingView({ ...staged, install_state: 'ready', blocked_by: [], stop_result: { accepted: false, reason: 'Old failure' } }, T)!;
		expect(waitingSummary(view)).not.toContain('Old failure');
	});
	it('stopping locks out duplicates', () => {
		const view = waitingView({ ...staged, install_state: 'stopping', wait_reason: 'stopping_work', blocked_by: [service] }, T)!;
		expect(view.text).toBe('Stop requested. Stopping running work, then requesting restart…');
		expect(view.locked).toBe(true);
		expect(view.controls).toEqual({ stop: false, whenIdle: false, cancel: false });
	});
	it('waiting for idle shows the service estimate, expiry and cancel', () => {
		const view = waitingView(
			{ ...staged, install_state: 'waiting_for_idle', wait_reason: 'running_work', blocked_by: [service], restart_expires_at: at('2026-10-22T14:00:00Z') },
			T
		)!;
		expect(view.text).toBe('Will restart when running work finishes.');
		expect(view.blockers?.[0].meta[0]).toBe('Stops on its own around 11:40 AM, if the chat stays idle.');
		expect(view.notes).toEqual(['Waits until Oct 22, 10:00 AM at most; a worker restart drops the schedule.']);
		expect(view.controls).toEqual({ stop: true, whenIdle: false, cancel: true });
	});
	it('legacy deferred flag still reads as a scheduled restart', () => {
		expect(waitingView({ phase: 'ready', deferred: true })?.state).toBe('waiting_for_idle');
	});
	it('queued is a delivery wait, not startup success', () => {
		const view = waitingView({ ...staged, install_state: 'queued', wait_reason: 'updater_acknowledgement' }, T)!;
		expect(view.text).toBe('Restart requested; waiting for the updater…');
		expect(view.locked).toBe(true);
	});
	it('newer offer names the staged revision, never the offer', () => {
		const view = waitingView(
			{ phase: 'available', version: 'b'.repeat(40), staged_version: 'a'.repeat(40), install_state: 'unavailable', wait_reason: 'newer_offer' },
			T
		)!;
		expect(view.text).toBe('Downloaded aaaaaaaaaaaa is retained. A newer update is available; download it to continue.');
		expect(view.text).not.toContain('bbbb');
	});
});

describe('receipts', () => {
	it('keeps delivered refusals as the worker’s own reason and flags unknown waiting details', () => {
		const rows = [
			{ device_name: 'Peer', accepted: false, reason: 'Offline; not queued' },
			{ device_name: 'Current worker', accepted: true, reason: 'Request queued', install_state: null },
			{ device_name: 'Other', accepted: true, reason: 'Request queued', install_state: 'queued' }
		];
		expect(receiptRows(rows).map((r) => r.device_name)).toEqual(['Peer', 'Current worker']);
		expect(receiptText(receiptRows(rows))).toBe('Peer: Offline; not queued; Current worker: Waiting details unavailable; Request queued');
	});
});

const op = (extra: Partial<UpdateOperation>): UpdateOperation => ({ id: 'op', phase: 'waiting', workers: [], ...extra });
const w = (device_name: string, status: string, message: string) => ({ device_id: device_name, device_name, status, message });

describe('operation outcome', () => {
	it('refused: names the worker and reason, never startup failure', () => {
		const view = outcomeView(
			op({
				phase: 'error',
				outcome: 'refused',
				refused_workers: [{ device_id: 'local', device_name: 'Current worker', reason: 'Busy with running work: Fix login' }],
				workers: [w('Current worker', 'skipped', 'Busy with running work: Fix login')]
			})
		);
		expect(view.headline).toBe('Restart was not started');
		expect(view.detail).toBe('Restart was not started: Current worker: Busy with running work: Fix login.');
		expect(view.detail).not.toMatch(/could not be confirmed/);
		expect(view.celebrate).toBe(false);
	});
	it('partial: names the workers left behind and does not celebrate', () => {
		const view = outcomeView(
			op({
				phase: 'complete',
				outcome: 'partial',
				refused_workers: [{ device_name: 'Current worker', reason: 'Busy with running work' }],
				workers: [w('Peer', 'verified', 'Updated and verified'), w('Current worker', 'skipped', 'Busy with running work')]
			})
		);
		expect(view.detail).toBe('Update finished on some workers. Not restarted: Current worker: Busy with running work.');
		expect(view.celebrate).toBe(false);
	});
	it('failed only says startup was not confirmed when the server says so', () => {
		const view = outcomeView(op({ phase: 'error', outcome: 'failed', workers: [w('Peer', 'error', 'Startup not confirmed. Check this worker before retrying.')] }));
		expect(view.detail).toBe('Peer: Startup not confirmed. Check this worker before retrying.');
	});
	it('prefers outcome over legacy phase', () => {
		expect(operationOutcome(op({ phase: 'complete', outcome: 'partial' }))).toBe('partial');
		expect(operationOutcome(op({ phase: 'error', outcome: 'refused' }))).toBe('refused');
	});
	it('derives an older server’s outcome: skipped is a refusal, not a failed boot', () => {
		expect(operationOutcome(op({ phase: 'error', workers: [w('A', 'skipped', 'Busy')] }))).toBe('refused');
		expect(operationOutcome(op({ phase: 'complete', workers: [w('A', 'verified', ''), w('B', 'skipped', 'Busy')] }))).toBe('partial');
		expect(operationOutcome(op({ phase: 'complete', workers: [w('A', 'verified', '')] }))).toBe('complete');
		expect(operationOutcome(op({ phase: 'error', workers: [w('A', 'waiting', '')] }))).toBe('failed');
		expect(outcomeView(op({ phase: 'error', workers: [w('A', 'waiting', '')] })).detail).toBe(LEGACY_FAILED);
		expect(outcomeView(op({ phase: 'complete', workers: [w('A', 'verified', ''), w('B', 'skipped', 'Busy')] })).detail).toBe(
			'Update finished on some workers. Not restarted: B: Busy.'
		);
	});
});
