/**
 * How each worker state of a project reads: list/hero chips, the Workers
 * tab's badge, and the new-chat "Runs on" row notes. One wording table for
 * every surface (cross-worker project sync).
 */
import { describe, expect, it } from 'vitest';
import type { ProjectWorker } from '$lib/api/project-workers';
import {
	heldByNoWorker,
	isOnThisWorker,
	isPending,
	isRunning,
	missingCount,
	missingOnline,
	workerFilterSlot,
	filterGeometry
} from './project-workers-view';

const w = (state: string, extra: Partial<ProjectWorker> = {}): ProjectWorker => ({
	install_id: `id-${state}`, device_name: 'pop-os', is_self: false, online: true, approved: true,
	state, setup: null, ...extra
});

describe('pending, missing and running', () => {
	it('queued_offline is pending but not running (it waits for the worker)', () => {
		const queued = w('queued_offline', { online: false, setup: { op_id: 'op', status: 'queued_offline', progress: null } });
		expect(isRunning(queued)).toBe(false);
		expect(isPending(queued)).toBe(true);
	});

	it('counts what still needs a setup, leaving out ones already under way', () => {
		const list = [w('ready'), w('missing'), w('failed'), w('offline_missing', { online: false }), w('setting_up'), w('queued_offline', { online: false })];
		expect(missingCount(list)).toBe(3);
		expect(missingOnline(list).map((x) => x.state)).toEqual(['missing', 'failed']);
	});

	it('a project is on this worker by its local id or its self row', () => {
		expect(isOnThisWorker({ local_project_id: 'p', workers: [] })).toBe(true);
		expect(isOnThisWorker({ local_project_id: null, workers: [w('missing', { is_self: true })] })).toBe(false);
		expect(isOnThisWorker({ local_project_id: null, workers: [w('ready', { is_self: true })] })).toBe(true);
	});
});

describe('filterGeometry (#1210: the filter row never appears or vanishes under a painted list)', () => {
	const two = [{ approved: true }, { approved: true }];
	const none = { supported: null, overviewWorkerCount: 0, installs: null, registryFailed: false, deadlinePassed: false };

	it('waits while nothing is known', () => {
		expect(filterGeometry(none)).toBeNull();
	});

	it('follows the overview when it has answered', () => {
		expect(filterGeometry({ ...none, supported: true, overviewWorkerCount: 3 })).toBe('row');
		expect(filterGeometry({ ...none, supported: true, overviewWorkerCount: 1, installs: two })).toBe('none');
		// An older worker without the overview never shows the control.
		expect(filterGeometry({ ...none, supported: false, installs: two })).toBe('none');
	});

	it('follows the registry while the overview is out', () => {
		expect(filterGeometry({ ...none, installs: two })).toBe('row');
		// An older server leaves `approved` out: that means approved.
		expect(filterGeometry({ ...none, installs: [{}, {}] })).toBe('row');
		expect(filterGeometry({ ...none, installs: [{ approved: true }] })).toBe('none');
		// A peer waiting for approval is not in the overview either.
		expect(filterGeometry({ ...none, installs: [{ approved: true }, { approved: false }] })).toBe('none');
	});

	it('holds the row when the registry fails or the deadline passes with nothing known', () => {
		// A row is the only choice a late overview can never move.
		expect(filterGeometry({ ...none, registryFailed: true })).toBe('row');
		expect(filterGeometry({ ...none, deadlinePassed: true })).toBe('row');
		// An answer that is in still decides.
		expect(filterGeometry({ ...none, deadlinePassed: true, installs: [{ approved: true }] })).toBe('none');
	});
});

describe('workerFilterSlot', () => {
	it('waits until the visit has decided', () => {
		expect(workerFilterSlot(null, true, 3)).toBe('unknown');
	});

	it('never adds the row when the visit decided against it', () => {
		expect(workerFilterSlot('none', true, 3)).toBe('hidden');
		expect(workerFilterSlot('none', null, 0)).toBe('hidden');
	});

	it('fills the held row only when the overview reports more than one worker, else keeps it blank', () => {
		expect(workerFilterSlot('row', true, 2)).toBe('shown');
		expect(workerFilterSlot('row', null, 0)).toBe('reserved');
		expect(workerFilterSlot('row', true, 1)).toBe('reserved');
		expect(workerFilterSlot('row', false, 0)).toBe('reserved');
	});
});

describe('heldByNoWorker', () => {
	const w = (state: string, status?: string) => ({ state, setup: status ? { op_id: 'op', status, progress: null } : null });

	it('is true only when nothing holds or is getting a copy', () => {
		expect(heldByNoWorker([w('failed', 'error'), w('missing'), w('offline_missing')])).toBe(true);
		expect(heldByNoWorker([w('failed', 'error'), w('offline_has')])).toBe(false);
		expect(heldByNoWorker([w('missing'), w('setting_up', 'running')])).toBe(false);
		expect(heldByNoWorker([w('queued_offline', 'queued_offline')])).toBe(false);
		expect(heldByNoWorker([])).toBe(false);
		expect(heldByNoWorker([w('failed', 'error'), w('unknown')])).toBe(false);
	});
});
