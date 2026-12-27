/**
 * Application updates in the Workers sheet: the one next step, and what each
 * worker says about its own. The state, the rules and the requests are the
 * update button's (update-control); only the sheet's wording is here.
 *
 * An update reaches the account's workers, the sheet lists the ones this phone
 * knows. Neither list holds the other, so a step names the workers it reaches.
 */
import { checkError, resultText, resultTrouble, list } from '$lib/components/layout/sidebar/update-check-result';
import { reached, type UpdateAction } from '$lib/components/layout/sidebar/update-reach';
import type { UpdateControl, Worker } from '$lib/components/layout/sidebar/update-control.svelte';
import type { ConnectionWorker } from './worker-connection';

export interface UpdateStep {
	label: string;
	/** Under it: what went wrong, how the check ended, or what to expect. */
	note: string;
	/** The workers it reaches. */
	scope: string;
	/** Something is under way. */
	busy: boolean;
	/** There is an update to take, or a choice to make. */
	next: boolean;
	/** A tap opens the choices instead of sending anything. */
	opens: boolean;
	/** A tap restarts workers, or asks to. */
	restarts?: boolean;
	run?: () => void;
	/** For a screen reader, when it changes by itself. */
	said: string;
}

type Listed = readonly ConnectionWorker[];
type Named = { device_id?: string | null; device_name: string; is_self?: boolean };

/** The listed worker behind one of the update's: this one, or the same device. A name alone is no proof. */
function listed({ is_self, device_id, device_name }: Named, workers: Listed): ConnectionWorker | undefined {
	return workers.find((w) => (!!device_id && device_id === w.deviceId) || (w.current && (is_self ?? (device_name === 'Current worker' || device_id === 'local'))));
}
const current = (workers: Listed) => workers.find((w) => w.current)?.name ?? 'This worker';
/** By the name the list gives it. The snapshot calls the worker it came from "Current worker". */
export const updateName = (worker: Named, workers: Listed) => listed(worker, workers)?.name ?? own(worker.device_name, workers);
const own = (text: string, workers: Listed) => text.replaceAll('Current worker', current(workers));

/** The workers a step reaches, by name: those this phone does not list, or cannot reach itself, too. */
export function updateScope(u: UpdateControl, workers: Listed, action: UpdateAction): string {
	const { sure, maybe } = reached(u.rows.map((row) => row.worker), u.all, action);
	const names = (some: Worker[]) => list(some.map((w) => updateName(w, workers)));
	return [names(sure), maybe.length ? `${names(maybe)} may be included` : ''].filter(Boolean).join('. ');
}

function steps(u: UpdateControl, workers: Listed) {
	// A listed worker that says it itself says it once.
	const speaker = u.rows.find((row) => row.role !== 'excluded' && row.label === u.error);
	const trouble = !speaker ? own(u.error, workers) : says(u, speaker.worker, workers, u.error) ? '' : `${updateName(speaker.worker, workers)}: ${u.error}`;
	const last = u.receipt ? `Last request: ${own(u.receipt, workers).replace(/\.$/, '')}` : '';
	const step = (label: string, more: Partial<UpdateStep> = {}): UpdateStep => {
		const note = more.note ?? (u.notSent || answerText(u, workers, true) || trouble || last);
		return { label, busy: false, next: false, opens: false, scope: '', said: [label, note].filter(Boolean).join('. '), ...more, note };
	};
	const open = (kind: 'waiting' | 'installer' | 'outcome') => ({ next: true, opens: true, run: () => u.openPanel({ kind }) });
	return { step, open, trouble, last };
}

/** What one tap does next. */
export function updateStep(u: UpdateControl, workers: Listed): UpdateStep {
	const { step, open, trouble, last } = steps(u, workers);

	if (u.waiting) return step('Restarting…', { busy: true, note: 'Starting the new version can take a few minutes.', scope: '' });
	if (u.celebrating) return step(u.headline, { note: '', scope: '' });
	if (u.locked || u.deferred) return step(u.headline, { busy: u.locked, note: trouble, scope: updateScope(u, workers, 'install'), ...(u.restartWaits.length ? open('waiting') : {}) });
	if (u.pending || u.preparing || (u.checking && !u.available && !u.ready)) {
		const preparing = u.rows.filter((row) => row.role === 'preparing');
		const checks = preparing.length ? preparing.every((row) => row.worker.phase === 'checking' || u.checking) : !u.available;
		const restarts = !preparing.length && (u.ready || u.restartWaits.length > 0);
		return step(restarts ? 'Requesting restart…' : checks ? 'Checking…' : 'Downloading update…', { busy: true, note: '',
			scope: !checks && preparing.length ? list(preparing.map((row) => updateName(row.worker, workers))) : updateScope(u, workers, restarts ? 'install' : checks ? 'check' : 'download') });
	}
	const answer = answerText(u, workers);
	// Downloading or restarting again would fail the same way.
	if (u.installer.length) {
		const unseen = u.installer.filter((row) => !says(u, row.worker, workers)).map((row) => updateName(row.worker, workers));
		return step('Update needs the latest installer', { note: u.notSent || answer || trouble || last || list(unseen), ...open('installer') });
	}
	const take = takeStep(u, workers);
	if (take) return take;
	if (u.outcomeOnly) return step(u.headline, open('outcome'));
	const note = u.notSent || answer || trouble || own(u.checkFirst, workers) || last;
	return step('Check for updates', { note, scope: updateScope(u, workers, 'check'), run: () => void u.check() });
}

/** Download, or restart: null when there is neither. */
function takeStep(u: UpdateControl, workers: Listed): UpdateStep | null {
	const { step, open } = steps(u, workers);
	if (u.available) return step('Download update', { scope: updateScope(u, workers, 'download'), next: true, run: () => void u.advance() });
	const scope = updateScope(u, workers, 'install');
	// The worker's own row says what it waits for; the tap asks before anything stops.
	if (u.restartWaits.length) return step('Update and restart', { scope, restarts: true, ...open('waiting') });
	if (u.ready) return step('Update and restart', { scope, restarts: true, next: true, run: () => void u.advance() });
	return null;
}

/** On the installer's page: the update of the other workers, when it goes ahead without those that need the installer. */
export function updateOthers(u: UpdateControl, workers: Listed): UpdateStep | null {
	return u.installer.every((row) => row.role === 'excluded') ? takeStep(u, workers) : null;
}

/** How the last check ended. `trouble`: only who gave no good answer, beside a step that shows the rest. */
function answerText(u: UpdateControl, workers: Listed, trouble = false): string {
	if (!u.answer) return '';
	const name = (w: Worker) => updateName(w, workers);
	const said = (w: Worker, reason: string) => says(u, w, workers, reason);
	if (trouble) return own(resultTrouble(u.answer, name, said), workers);
	const { offered, failed, silent, current: fine } = u.answer;
	// A worker only this phone knows was not asked.
	const every = fine.length > 1 && !offered.length && !failed.length && !silent.length && workers.every((w) => fine.some((f) => listed(f, workers) === w));
	return own(resultText(u.answer, name, { said, every }), workers);
}
/** Its own row in the list already says this, or anything about its update. */
function says(u: UpdateControl, worker: Named, workers: Listed, what = ''): boolean {
	const row = listed(worker, workers);
	const line = row && updateLine(u, row);
	return !!line && line.includes(what);
}

/** How a worker's update stands, or nothing: up to date, not part of it, or not known. */
export function updateLine(u: UpdateControl, worker: ConnectionWorker): string {
	if (worker.online === false && !u.waiting) return '';
	const row = u.rows.find((r) => listed(r.worker, [worker]));
	if (!row || (!u.all && row.worker.is_self === false && !u.waiting)) return '';
	const target = u.waiting && u.operation?.workers.find((w) => w.device_id === row.worker.device_id);
	if (target) {
		if (target.status === 'skipped') return `Not restarted: ${target.message}`;
		return target.status === 'waiting' ? 'Restarting…' : target.status === 'error' ? target.message : '';
	}
	const { phase, remedy, error, supported, allow_updates } = row.worker;
	if (remedy === 'installer') return 'Needs the latest installer';
	// A container that cannot read its feed reports the version it runs, a desktop goes back to idle.
	if (row.role === 'excluded' && phase !== 'image-required') return supported && allow_updates ? checkError(row.worker) : '';
	if (phase === 'unknown') return '';
	return row.role === 'staged' && !error && (!row.wait || row.wait.state === 'ready') ? 'Downloaded and ready to restart' : row.label;
}

export function choicesTitle(u: UpdateControl): string {
	switch (u.panel?.kind) {
		case 'installer': return 'Latest installer needed';
		case 'outcome': return 'Some workers not restarted';
		case 'waiting': return u.panelLabel;
		default: return 'Work is still running';
	}
}
