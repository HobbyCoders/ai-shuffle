/**
 * Where a chat that has not started yet will run: one answer, on the worker it
 * is for. The words on the page, the Git status read for the draft and the
 * create request all take it from here, so they cannot disagree.
 */
import { writable } from 'svelte/store';
import { getClusterGitState } from '$lib/api/installs';
import type { ActiveSessionState } from '../active-session';

type Draft = Pick<ActiveSessionState, 'sessionId' | 'project' | 'projectV2Id' | 'deviceIntent'> & Partial<CheckoutFields>;

export type DraftCheckout =
	/** The project's own checkout, on whatever branch it is. */
	| { in: 'project' }
	/** A worktree picked by its row (an older project), files and all. */
	| { in: 'row'; id: string; branch: string | null }
	/** A worktree for a branch the first send makes (null: it also names it). */
	| { in: 'new-branch'; branch: string | null }
	/** The worktree of a branch there already. Whether the worker has that
	 *  worktree (the chat works in it) or makes one; null while not known. */
	| { in: 'branch'; branch: string; exists: boolean | null }
	/** A picked worktree this worker does not have: nothing can be sent. */
	| { in: 'nowhere'; branch: string | null };

/**
 * What the user picked for a new chat, as one value. A pick replaces the whole
 * pick before it, so half of an old one can never be left beside a new one.
 * `from` is the branch a new branch forks from ('' is the project's default).
 */
export type CheckoutPick = { from?: string } & (
	/** Worktree off: the project's own checkout. */
	| { kind: 'off' }
	/** A new worktree whose branch the first send names. */
	| { kind: 'auto' }
	/** A worktree for a named branch, made new or there already. */
	| { kind: 'branch'; branch: string; create?: boolean }
	/** An older project's worktree by its row, which only this worker has. */
	| { kind: 'row'; id: string; branch: string | null }
	/** A saved worktree this worker does not have. */
	| { kind: 'unavailable'; branch: string | null });

type CheckoutFields = Pick<ActiveSessionState, 'worktreeIntent' | 'worktreeMode' | 'worktreeId' | 'worktreeBranch' | 'worktreeBaseBranch'
	| 'worktreeCreateNewBranch' | 'selectedWorktreeBranch' | 'worktreeDeleted'>;

/**
 * A pick as the store and the tab's slot hold it. The only thing that writes a
 * new chat's checkout: every field is set, so no older pick shows through.
 * `worker` is the other worker it is for, null for this one. A row is of this
 * worker alone, so for another one it becomes the branch it is on.
 */
export function checkoutFields(pick: CheckoutPick, worker: { id: string } | null = null): CheckoutFields {
	if (worker?.id && (pick.kind === 'row' || pick.kind === 'unavailable') && pick.branch) {
		pick = { kind: 'branch', branch: pick.branch, from: pick.from };
	} else if (worker?.id && pick.kind === 'row') pick = { ...pick, kind: 'unavailable' };
	return {
		worktreeIntent: pick.kind === 'off' ? 'local' : 'worktree',
		worktreeMode: pick.kind === 'row' || pick.kind === 'unavailable' ? 'existing' : 'new',
		worktreeId: pick.kind === 'row' ? pick.id : null,
		worktreeBranch: pick.kind === 'branch' ? pick.branch : '',
		worktreeBaseBranch: pick.from ?? '',
		worktreeCreateNewBranch: pick.kind === 'branch' && !!pick.create,
		selectedWorktreeBranch: pick.kind === 'row' || pick.kind === 'unavailable' ? pick.branch : null,
		worktreeDeleted: false,
	};
}

/** The pick those fields hold. A slot saved by an older app may lack some. */
export function pickOf(d: Partial<CheckoutFields>): CheckoutPick {
	const from = d.worktreeBaseBranch || '';
	const branch = d.selectedWorktreeBranch || d.worktreeBranch || null;
	if (d.worktreeIntent !== 'worktree') return { kind: 'off', from };
	if (d.worktreeId) return { kind: 'row', id: d.worktreeId, branch, from };
	if (d.worktreeMode === 'existing') return { kind: 'unavailable', branch, from };
	return d.worktreeBranch ? { kind: 'branch', branch: d.worktreeBranch, create: !!d.worktreeCreateNewBranch, from } : { kind: 'auto', from };
}

/** A compose's checkout once an opening has spent it: Worktree on or off is
 *  the user's and stays, the branch or worktree went with the opening. */
export const spentCheckout = (d: Partial<CheckoutFields>) => checkoutFields({ kind: d.worktreeIntent === 'worktree' ? 'auto' : 'off' });

/** Per worker and project, the branches whose worktree is on its disk. No
 *  entry: not asked yet; null: it could not say (offline, or an older app). */
export type WorkerWorktrees = Record<string, string[] | null>;
const lists = writable<WorkerWorktrees>({});
export const workerWorktrees = { subscribe: lists.subscribe };

const LOCAL = 'local';
const placeKey = (d: Pick<Draft, 'project' | 'projectV2Id' | 'deviceIntent'>) =>
	JSON.stringify([d.deviceIntent?.id ?? LOCAL, d.projectV2Id || d.project]);

const asked = new Map<string, number>();
/** Ask the draft's worker which branches have a worktree there. */
export async function loadWorkerWorktrees(d: Pick<Draft, 'project' | 'projectV2Id' | 'deviceIntent'>): Promise<void> {
	if (!d.project && !d.projectV2Id) return;
	const key = placeKey(d);
	const turn = (asked.get(key) ?? 0) + 1;
	asked.set(key, turn);
	const state = await getClusterGitState(d.projectV2Id ? null : d.project, d.projectV2Id, d.deviceIntent?.id ?? LOCAL).catch(() => null);
	if (asked.get(key) !== turn) return;
	lists.update(all => ({ ...all, [key]: state?.installs?.[0]?.worktree_branches ?? null }));
}

export function draftCheckout(d: Draft, worktrees: WorkerWorktrees = {}): DraftCheckout {
	const pick = pickOf(d);
	switch (pick.kind) {
		case 'off': return { in: 'project' };
		case 'row': return { in: 'row', id: pick.id, branch: pick.branch };
		case 'auto': return { in: 'new-branch', branch: null };
		case 'unavailable': return { in: 'nowhere', branch: pick.branch };
		case 'branch': return pick.create ? { in: 'new-branch', branch: pick.branch }
			: { in: 'branch', branch: pick.branch, exists: worktrees[placeKey(d)]?.includes(pick.branch) ?? null };
	}
}
