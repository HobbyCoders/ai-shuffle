/**
 * What a manual check found out: the button's notice, the phone's Workers sheet
 * and its bell all say what is decided here. A worker is up to date only on evidence that
 * this check ran for it (update-check.ts); anything else is named as failed or not answered.
 */
import { checkError, checkRan, type SentCheck } from '$lib/components/settings/pages/update-check';
import { outstanding } from '$lib/components/settings/pages/update-providers';
import type { Worker, WorkerRow } from './update-control.svelte';

export interface CheckResult {
	/** Has an update to take: AI Shuffle's, or a provider's. */
	offered: Worker[];
	failed: { worker: Worker; reason: string }[];
	silent: Worker[];
	current: Worker[];
}

/** `rows`: the workers in scope. */
export function checkResult(rows: WorkerRow[], sent: SentCheck): CheckResult {
	const result: CheckResult = { offered: [], failed: [], silent: [], current: [] };
	for (const { worker, role } of rows) {
		const reason = checkError(worker) || (!sent.seen.has(worker.device_id) && sent.refused.get(worker.device_id)) || '';
		if (!worker.online || worker.phase === 'unknown') result.silent.push(worker);
		else if (reason) result.failed.push({ worker, reason });
		else if (role === 'staged' || (worker.providers ?? []).some(outstanding) || (role !== 'excluded' && ['available', 'downloading'].includes(worker.phase))) result.offered.push(worker);
		else if (role === 'excluded' && !worker.request_pending && !worker.providers_checking && checkRan(worker, sent)) result.current.push(worker);
		else result.silent.push(worker);
	}
	return result;
}

type Name = (worker: Worker) => string;
type Said = (worker: Worker, reason: string) => boolean;
export const list = (names: string[]) => (names.length > 1 ? `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}` : names[0] ?? '');
const sentences = (parts: (string | false)[]) => parts.filter(Boolean).join('. ');

/** Who gave no good answer. `said`: that reason already shows next to it. */
export function resultTrouble({ failed, silent }: CheckResult, name: Name, said: Said = () => false): string {
	// Those with a reason first: at the end it would seem to be everyone's.
	const why = failed.filter(({ worker, reason }) => !said(worker, reason)).map(({ worker, reason }) => `${name(worker)} (${reason.replace(/\.$/, '')})`);
	const known = failed.filter(({ worker, reason }) => said(worker, reason)).map(({ worker }) => name(worker));
	return sentences([
		failed.length > 0 && `Check failed on ${list([...why, ...known])}`,
		silent.length > 0 && `No answer from ${list(silent.map(name))}`
	]);
}
/** All of it. `every`: those up to date are all there are. */
export function resultText(result: CheckResult, name: Name, { said, every = false }: { said?: Said; every?: boolean } = {}): string {
	const { offered, current } = result;
	return sentences([
		offered.length > 0 && `${list(offered.map(name))} ${offered.length > 1 ? 'have' : 'has'} an update`,
		resultTrouble(result, name, said),
		current.length > 0 && (every ? 'Every worker is up to date' : `${list(current.map(name))} ${current.length > 1 ? 'are' : 'is'} up to date`)
	]);
}
