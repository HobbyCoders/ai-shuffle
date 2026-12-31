import { describe, expect, it } from 'vitest';
import { hasStoppableWork, scheduledWake } from './stoppable-work';
import type { Task } from '$lib/stores/types';

const idle = { sessionId: 'remote-session', isStreaming: false, activeTasks: [] as Task[] };
const remote = { id: 'remote-session', is_remote: true, controllable: true };

describe('session Stop visibility', () => {
	it('keeps Stop for a turn held for database room after a reload (#583)', () => {
		expect(hasStoppableWork(idle, { id: 'remote-session', is_remote: false, start_queued: true })).toBe(true);
		expect(hasStoppableWork(idle, { id: 'other', is_remote: false, start_queued: true })).toBe(false);
	});

	it.each(['working', 'parked', 'permission', 'question'] as const)(
		'exposes Stop for an owner-reported %s session without faking streaming', remote_runtime_state => {
			expect(hasStoppableWork(idle, { ...remote, remote_runtime_state })).toBe(true);
			expect(idle.isStreaming).toBe(false);
		}
	);
	it.each(['idle', 'offline', 'unknown', null, undefined] as const)(
		'does not invent work from a %s summary', remote_runtime_state => {
			expect(hasStoppableWork(idle, { ...remote, remote_runtime_state })).toBe(false);
		}
	);
	it('does not leak another session or offline/local summaries into the composer', () => {
		const working = { ...remote, remote_runtime_state: 'working' as const };
		expect(hasStoppableWork(idle, { ...working, id: 'other' })).toBe(false);
		expect(hasStoppableWork(idle, { ...working, controllable: false })).toBe(false);
		expect(hasStoppableWork(idle, { ...working, is_remote: false })).toBe(false);
		expect(hasStoppableWork({ ...idle, sessionId: null }, working)).toBe(false);
	});
	it('uses durable task presence for this session even when its local task feed has not hydrated', () => {
		expect(hasStoppableWork(idle, { id: idle.sessionId, is_remote: false, has_running_tasks: true })).toBe(true);
		expect(hasStoppableWork(idle, { id: 'other', is_remote: false, has_running_tasks: true })).toBe(false);
		expect(hasStoppableWork(idle, { id: idle.sessionId, controllable: false, has_running_tasks: true })).toBe(false);
	});
	it('preserves foreground Stop including a not-yet-created session', () => {
		expect(hasStoppableWork({ ...idle, isStreaming: true })).toBe(true);
		expect(hasStoppableWork({ ...idle, sessionId: null, isStreaming: true })).toBe(true);
	});
	it('keeps Stop available for running background work after streaming ends', () => {
		const task = { status: 'running' } as Task;
		expect(hasStoppableWork({ ...idle, activeTasks: [task] })).toBe(true);
		for (const status of ['completed', 'error', 'killed'] as const) {
			expect(hasStoppableWork({ ...idle, activeTasks: [{ ...task, status }] })).toBe(false);
		}
	});

	describe('a chat that waits only on its own wake-up', () => {
		const next_wake_at = '2027-01-01T15:00:00+00:00';
		const local = { id: idle.sessionId, is_remote: false, has_running_tasks: true, next_wake_at };
		const parked = { ...remote, has_running_tasks: true, remote_runtime_state: 'parked' as const, next_wake_at };

		it('lists the wake-up and offers no Stop, here and on another worker', () => {
			for (const row of [local, parked]) {
				expect(scheduledWake(idle, row)).toBe(next_wake_at);
				expect(hasStoppableWork(idle, row)).toBe(false);
			}
		});
		it('keeps Stop, and lists no wake-up, once anything runs', () => {
			const task = { status: 'running' } as Task;
			const cases = [
				[{ ...idle, isStreaming: true }, local],
				[{ ...idle, activeTasks: [task] }, local],
				[idle, { ...local, parked_task_kind: 'agent' }],
				[idle, { ...local, start_queued: true }],
				[idle, { ...parked, remote_runtime_state: 'working' as const }],
				[idle, { ...parked, remote_runtime_state: 'question' as const }]
			] as const;
			for (const [state, row] of cases) {
				expect(scheduledWake(state, row)).toBeNull();
				expect(hasStoppableWork(state, row)).toBe(true);
			}
		});
		it('is never read off another chat', () => {
			expect(scheduledWake(idle, { ...local, id: 'other' })).toBeNull();
			expect(scheduledWake({ ...idle, sessionId: null }, local)).toBeNull();
		});
	});
});
