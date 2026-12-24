/**
 * Fetches the base of a new chat's branch while its first message is written,
 * so sending it need not wait for the network. The server lets a new branch
 * start from a base up to a minute old and fetches again otherwise, so this
 * only ever saves time: every failure is silent.
 */
import { api } from '$lib/api/client';
import type { ActiveSessionState } from '$lib/stores/active-session';

const DEBOUNCE_MS = 300;
/** Half of the minute the server accepts: a message still being written keeps a fresh base. */
const REPEAT_MS = 30_000;

export type NewBranchBase = {
	project_id?: string;
	project_v2_id?: string;
	base_branch?: string;
	target_instance_id?: string;
};

type Compose = Pick<ActiveSessionState, 'sessionId' | 'project' | 'projectV2Id' | 'worktreeIntent' | 'worktreeMode'
	| 'worktreeBranch' | 'worktreeCreateNewBranch' | 'worktreeBaseBranch' | 'deviceIntent'>;

/** What sending this compose would fork a new branch from, or null when it would not create one. */
export function newBranchBase(state: Compose): NewBranchBase | null {
	if (state.sessionId || state.worktreeIntent !== 'worktree' || state.worktreeMode === 'existing') return null;
	if (state.worktreeBranch && !state.worktreeCreateNewBranch) return null;
	if (!state.project && !state.projectV2Id) return null;
	return {
		...(state.project ? { project_id: state.project } : { project_v2_id: state.projectV2Id! }),
		...(state.worktreeBaseBranch ? { base_branch: state.worktreeBaseBranch } : {}),
		...(state.deviceIntent?.id ? { target_instance_id: state.deviceIntent.id } : {}),
	};
}

export function createEarlyBaseFetch(
	post: (body: NewBranchBase) => Promise<unknown> = body => api.post('/sessions/with-worktree/base', body),
) {
	const asked = new Map<string, number>();
	const running = new Set<string>();
	let timer: ReturnType<typeof setTimeout> | undefined;

	async function ask(base: NewBranchBase): Promise<void> {
		const key = JSON.stringify(base);
		const project = base.project_id ?? base.project_v2_id!;
		if (running.has(project) || Date.now() - (asked.get(key) ?? -Infinity) < REPEAT_MS) return;
		running.add(project);
		asked.set(key, Date.now());
		try {
			await post(base);
		} catch {
			// Offline, or an older server: creating the branch does its own fetch.
		} finally {
			running.delete(project);
		}
	}

	return {
		/** Call on every change of the draft, with null when no new branch would be created. */
		typed(base: NewBranchBase | null): void {
			clearTimeout(timer);
			if (base) timer = setTimeout(() => void ask(base), DEBOUNCE_MS);
		},
		stop(): void {
			clearTimeout(timer);
		},
	};
}
