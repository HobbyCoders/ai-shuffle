/** The workers a request reaches, for the phone: its Workers sheet names them, and a restart goes no further. */
import type { Worker } from './update-control.svelte';

export type UpdateAction = 'check' | 'download' | 'install';
/** Who takes what is sent, as each worker decides it for itself (app/core/update_workers.py local_action). */
const TAKES: Record<UpdateAction, (phase: string) => boolean> = {
	check: (phase) => phase !== 'image-required',
	// An idle one checks first, and downloads what it finds.
	download: (phase) => ['idle', 'available', 'error'].includes(phase),
	install: (phase) => phase === 'ready'
};

/**
 * `maybe`: sent to it as well, but how it stands is not known. Another worker's
 * state comes from an earlier reading, so for a restart only "ready" is sure: it
 * may have finished its download since.
 */
export function reached(workers: Worker[], all: boolean, action: UpdateAction): { sure: Worker[]; maybe: Worker[] } {
	const online = workers.filter((w) => w.online && (all || w.is_self !== false));
	return {
		sure: online.filter((w) => w.supported && w.allow_updates && TAKES[action](w.phase)),
		maybe: online.filter((w) => w.phase === 'unknown'
			|| (action === 'install' && w.is_self === false && w.supported && w.allow_updates && !TAKES.install(w.phase)))
	};
}
