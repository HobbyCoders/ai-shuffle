/** The workers a request reaches, for the phone: its Workers sheet names them, and a restart goes no further. */
import { outstanding } from '$lib/components/settings/pages/update-providers';
import type { Worker, WorkerRow } from './update-control.svelte';

/** `providers`: only the Claude Code and Antigravity updates. */
export type UpdateAction = 'check' | 'download' | 'install' | 'providers';
type Row = Pick<WorkerRow, 'worker' | 'role'>;

const provides = ({ worker }: Row) => (worker.providers ?? []).some(outstanding);
/**
 * Who is sent what (app/core/update_workers.py _send): a check goes to all, a
 * download only to those that are behind or have a provider update, a restart
 * only to those that are ready. One that is up to date is in neither.
 */
const TAKES: Record<UpdateAction, (row: Row) => boolean> = {
	check: ({ worker: w }) => w.supported && w.allow_updates && w.phase !== 'image-required',
	// An idle one that has not seen the update checks first, and downloads what it finds. One that is busy at it refuses.
	download: (row) => provides(row) || ((row.role === 'available' || row.role === 'unknown') && ['idle', 'available', 'error'].includes(row.worker.phase)),
	install: ({ role }) => role === 'staged',
	providers: provides
};
/** Not known now, or, for a restart, what another worker may have finished getting ready since this reading. */
const MAY: Record<UpdateAction, (row: Row) => boolean> = {
	check: ({ worker: w }) => w.phase === 'unknown',
	download: ({ worker: w }) => w.phase === 'unknown',
	install: ({ worker: w, role }) => w.phase === 'unknown' || (w.is_self === false && role !== 'excluded'),
	providers: () => false
};

export function reached(rows: Row[], all: boolean, action: UpdateAction): { sure: Worker[]; maybe: Worker[] } {
	const online = rows.filter(({ worker: w }) => w.online && (all || w.is_self !== false));
	return {
		sure: online.filter(TAKES[action]).map(({ worker }) => worker),
		maybe: online.filter((row) => !TAKES[action](row) && MAY[action](row)).map(({ worker }) => worker)
	};
}
