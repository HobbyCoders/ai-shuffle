/**
 * Updates of AI Shuffle, Claude Code and Antigravity in the Workers sheet: the one next step, and what each
 * worker says about its own. The state, the rules and the requests are the
 * update button's (update-control); only the sheet's wording is here.
 *
 * An update reaches the account's workers, the sheet lists the ones this phone
 * knows. Neither list holds the other, so a step names the workers it reaches.
 */
import { outstanding, providerLine } from '$lib/components/settings/pages/update-providers';
import { checkError } from '$lib/components/settings/pages/update-check';
import { resultText, resultTrouble, list } from '$lib/components/layout/sidebar/update-check-result';
import { alongsideText, reached, type UpdateAction } from '$lib/components/layout/sidebar/update-reach';
import type { UpdateControl, Worker, WorkerRow } from '$lib/components/layout/sidebar/update-control.svelte';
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
	const { sure, maybe } = reached(u.rows, u.all, action);
	const names = (some: Worker[]) => list(some.map((w) => updateName(w, workers)));
	return [names(sure), maybe.length ? `${names(maybe)} may be included` : ''].filter(Boolean).join('. ');
}

/** The provider updates a restart takes along, on workers it does not restart. */
export const updateAlong = (u: UpdateControl, workers: Listed) => alongsideText(u.rows, u.all, (w) => updateName(w, workers));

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

/** What one tap does next. Nothing while "Allow updates" is off and no provider has an update. */
export function updateStep(u: UpdateControl, workers: Listed): UpdateStep | null {
	const { step, open, trouble, last } = steps(u, workers);

	if (u.waiting) {
		// Only the workers that needed the update restart, and this may not be one of them.
		const restarting = u.operation?.workers.filter((w) => w.status !== 'skipped');
		return step('Restarting…', { busy: true, note: 'Starting the new version can take a few minutes.', scope: restarting?.length ? list(restarting.map((w) => updateName(w, workers))) : updateScope(u, workers, 'install') });
	}
	if (u.celebrating) return step(u.headline, { note: '', scope: '' });
	if (u.locked || u.deferred) return step(u.headline, { busy: u.locked, note: trouble, scope: updateScope(u, workers, 'install'), ...(u.restartWaits.length ? open('waiting') : {}) });
	if (u.updatingProviders) return step(u.updatingProviders, { busy: true, note: '', scope: list(u.rows.filter((row) => row.worker.providers?.some((item) => item.state === 'updating')).map((row) => updateName(row.worker, workers))) || updateScope(u, workers, 'providers') });
	if (u.pending || u.preparing || (u.checking && !u.available && !u.ready)) {
		const preparing = u.rows.filter((row) => row.role === 'preparing');
		const checks = preparing.length ? preparing.every((row) => row.worker.phase === 'checking' || u.checking) : !u.available;
		const restarts = !preparing.length && (u.ready || u.restartWaits.length > 0);
		return step(restarts ? 'Requesting restart…' : checks ? 'Checking…' : 'Downloading update…', { busy: true, note: '',
			// A download begins with a check: only the workers it was sent to are at it, unless this screen asked all to check.
			scope: preparing.length && !(checks && u.checking) ? list(preparing.map((row) => updateName(row.worker, workers))) : updateScope(u, workers, restarts ? 'install' : checks ? 'check' : 'download') });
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
	if (!u.canCheck) return null;
	const note = u.notSent || answer || trouble || own(u.checkFirst, workers) || last;
	return step('Check for updates', { note, scope: updateScope(u, workers, 'check'), run: () => void u.check() });
}

/** Download, update the providers, or restart: null when there is none of them. */
function takeStep(u: UpdateControl, workers: Listed): UpdateStep | null {
	const { step, open } = steps(u, workers);
	if (u.available) return step('Download update', { scope: updateScope(u, workers, 'download'), next: true, run: () => void u.advance() });
	// They need no restart, but one would end them: a worker's own come before its restart, others only when nothing waits for one.
	if (u.providerAction && (u.providersFirst || (!u.ready && !u.checkFirst && !u.restartWaits.length))) return providerStep(u, workers, () => void u.advance());
	const scope = [updateScope(u, workers, 'install'), updateAlong(u, workers)].filter(Boolean).join('. ');
	// The worker's own row says what it waits for; the tap asks before anything stops.
	if (u.restartWaits.length) return step('Update and restart', { scope, restarts: true, ...open('waiting') });
	if (u.ready) return step('Update and restart', { scope, restarts: true, next: true, run: () => void u.advance() });
	return null;
}

function providerStep(u: UpdateControl, workers: Listed, run: () => void): UpdateStep {
	const { step } = steps(u, workers);
	// Why one failed is in its worker's row, for the workers this phone lists.
	const failed = u.rows.flatMap(({ worker }) => (worker.providers ?? []).filter((item) => item.state === 'failed' && !says(u, worker, workers, sentence(providerLine(item)))).map((item) => `${updateName(worker, workers)}: ${providerLine(item)}`));
	return step(u.providerAction, { ...(failed.length ? { note: failed.join(' ') } : {}), scope: updateScope(u, workers, 'providers'), next: true, run });
}

/** On the installer's page: the update of the other workers, when it goes ahead without those that need the installer, or else the provider updates. */
export function updateOthers(u: UpdateControl, workers: Listed): UpdateStep | null {
	return (u.installer.every((row) => row.role === 'excluded') && takeStep(u, workers)) || (u.providerAction ? providerStep(u, workers, () => void u.updateProviders()) : null);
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

const sentence = (text: string) => text.replace(/\.$/, '');
/** How a worker's updates stand, or nothing: up to date, not part of it, or not known. */
export function updateLine(u: UpdateControl, worker: ConnectionWorker): string {
	if (worker.online === false && !u.waiting) return '';
	const row = u.rows.find((r) => listed(r.worker, [worker]));
	if (!row || (!u.all && row.worker.is_self === false && !u.waiting)) return '';
	const target = u.waiting && u.operation?.workers.find((w) => w.device_id === row.worker.device_id);
	if (target) {
		if (target.status === 'skipped') return `Not restarted: ${target.message}`;
		return target.status === 'waiting' ? 'Restarting…' : target.status === 'error' ? target.message : '';
	}
	const providers = (row.worker.providers ?? []).filter((item) => outstanding(item) || item.state === 'updating').map(providerLine);
	return [appLine(row), ...providers].filter(Boolean).map(sentence).join('. ').replaceAll('…. ', '… ');
}
/** AI Shuffle's own update there. */
function appLine(row: WorkerRow): string {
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
