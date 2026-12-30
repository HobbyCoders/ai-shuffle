/** The workers a request reaches: the button and the phone's Workers sheet name them, and it goes no further. */
import { outstanding, providerNames } from '$lib/components/settings/pages/update-providers';
import type { Worker, WorkerRow } from './update-control.svelte';

/** `providers`: only the Claude Code and Antigravity updates. */
export type UpdateAction = 'check' | 'download' | 'install' | 'providers';
type Row = Pick<WorkerRow, 'worker' | 'role'>;

const provides = ({ worker }: Row) => (worker.providers ?? []).some(outstanding);
// An idle one that has not seen the update checks first, and downloads what it finds. One that is busy at it refuses.
const downloads = ({ worker: w, role }: Row) => (role === 'available' || role === 'unknown') && ['idle', 'available', 'error'].includes(w.phase);
/**
 * Who is sent what (app/core/update_workers.py _send): a check goes to all, a
 * download only to those that are behind or have a provider update, a restart
 * only to those that are ready. One that is up to date is in neither.
 */
const TAKES: Record<UpdateAction, (row: Row) => boolean> = {
	check: ({ worker: w }) => w.supported && w.allow_updates && w.phase !== 'image-required',
	download: (row) => provides(row) || downloads(row),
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

const inScope = <T extends Row>(rows: T[], all: boolean) => rows.filter(({ worker: w }) => w.online && (all || w.is_self !== false));
export function reached(rows: Row[], all: boolean, action: UpdateAction): { sure: Worker[]; maybe: Worker[] } {
	const online = inScope(rows, all);
	return {
		sure: online.filter(TAKES[action]).map(({ worker }) => worker),
		maybe: online.filter((row) => !TAKES[action](row) && MAY[action](row)).map(({ worker }) => worker)
	};
}

/** Provider updates a restart takes along, on workers that do not restart themselves. A new one takes it there; that
 *  worker then runs all it has, those that failed before too (app/core/provider_updates.py start). */
const alongside = (rows: Row[], all: boolean) => inScope(rows, all).filter(({ role, worker }) => role !== 'staged' && worker.providers?.some((item) => item.state === 'available'))
	.map(({ worker }) => ({ worker, items: worker.providers!.filter(outstanding) }));
export function alongsideText(rows: Row[], all: boolean, name: (worker: Worker) => string): string {
	const each = alongside(rows, all).map(({ worker, items }) => `${providerNames(items)} on ${name(worker)}`);
	return each.length ? `Also updates ${new Intl.ListFormat('en').format(each)}, without a restart` : '';
}

/** Sent with a request, by device id: the server acts on nothing else (app/core/update_workers.py dispatch). */
export interface Targets {
	/** AI Shuffle itself is updated or restarted. */
	app: string[];
	providers: string[];
}
type Sends = Exclude<UpdateAction, 'check'>;
function shownTargets(rows: Row[], all: boolean, action: Sends): Targets {
	const ids = (workers: Worker[]) => workers.map((w) => w.device_id);
	const online = inScope(rows, all);
	return {
		app: action === 'providers' ? [] : ids((action === 'install' ? online.filter(TAKES.install) : online.filter((row) => downloads(row) || MAY.download(row))).map(({ worker }) => worker)),
		providers: ids((action === 'install' ? alongside(rows, all) : online.filter(provides)).map(({ worker }) => worker))
	};
}
/**
 * What a press may send. Every request that updates or restarts something gets its targets here
 * (DesktopUpdateButton): from the workers on screen at the press, by the reading there is once it is sent.
 * That reading can only take workers out of either list, and being in one list allows nothing in the other.
 * `notice`: the desktop's own notice, which offers this worker's update whatever else was on screen.
 */
export function pressed(rows: Row[], all: boolean, notice = false) {
	return (action: Sends, now: Row[], allNow: boolean): Targets => {
		const shown = shownTargets(rows, all, action);
		const own = notice ? now.filter(({ worker: w }) => w.is_self !== false).map(({ worker }) => worker.device_id) : [];
		return narrowed({ ...shown, app: [...shown.app, ...own] }, shownTargets(now, allNow, action));
	};
}
export const narrowed = (shown: Targets, now: Targets): Targets => ({
	app: now.app.filter((id) => shown.app.includes(id)),
	providers: now.providers.filter((id) => shown.providers.includes(id))
});
