import { describe, expect, it } from 'vitest';
import { draftSetupPending, workerGitTargetFromKey, workerGitTargetKey } from './worker-git-target';

type Draft = NonNullable<Parameters<typeof workerGitTargetKey>[0]>;
const draft = (over: Partial<Draft> = {}): Draft => ({
	sessionId: null, project: 'a', projectV2Id: 'pv2-a', deviceIntent: null, worktreeIntent: 'worktree', worktreeMode: 'new',
	worktreeId: null, worktreeBranch: '', worktreeCreateNewBranch: false, selectedWorktreeBranch: null, ...over,
});
const PEER = { id: 'dev-b', name: 'Other worker' };
/** This worker has feat/x in a worktree, the other one has none. */
const onDisk = { '["local","pv2-a"]': ['feat/x'], '["dev-b","pv2-a"]': [] };
const target = (over: Partial<Draft>, worktrees: Parameters<typeof workerGitTargetKey>[1] = onDisk) =>
	workerGitTargetFromKey(workerGitTargetKey(draft(over), worktrees));

describe('workerGitTargetKey', () => {
	it('gives equal keys for equal targets, so a replaced tab does not reload Git', () => {
		expect(workerGitTargetKey(draft({ deviceIntent: { ...PEER } }))).toBe(workerGitTargetKey(draft({ deviceIntent: { ...PEER } })));
		expect(target({ deviceIntent: PEER })).toEqual({ workerId: 'dev-b', branch: null });
	});

	it('reads the worktree the chat will work in, and only one that is there', () => {
		expect(target({ worktreeBranch: 'feat/x' })).toEqual({ workerId: 'local', branch: 'feat/x' });
		// Not on that worker, not known, or made by the first send (#803, #949).
		expect(target({ worktreeBranch: 'feat/x', deviceIntent: PEER })).toEqual({ workerId: 'dev-b', branch: null });
		expect(target({ worktreeBranch: 'feat/x' }, {})).toEqual({ workerId: 'local', branch: null });
		expect(target({ worktreeBranch: 'feat/y' })).toEqual({ workerId: 'local', branch: null });
		expect(target({ worktreeBranch: 'feat/x', worktreeCreateNewBranch: true })).toEqual({ workerId: 'local', branch: null });
		expect(target({})).toEqual({ workerId: 'local', branch: null });
	});

	it('never reads a worktree for a draft with Worktree off', () => {
		expect(target({ worktreeIntent: 'local', worktreeBranch: 'feat/x' })).toEqual({ workerId: 'local', branch: null });
	});

	it('has no worker target for a started chat, an older project or a worktree picked by its row', () => {
		expect(target({ sessionId: 's1' })).toBeNull();
		expect(target({ projectV2Id: null, worktreeBranch: 'feat/new', worktreeCreateNewBranch: true })).toBeNull();
		expect(target({ worktreeId: 'wt-1', worktreeMode: 'existing' })).toBeNull();
		expect(workerGitTargetKey(null)).toBeNull();
		expect(workerGitTargetFromKey(null)).toBeNull();
	});
});

describe('draftSetupPending (#1342)', () => {
	it('holds Git for a new chat until its setup run has ended', () => {
		expect(draftSetupPending({ sessionId: null, setupNeeded: true, setupRunning: true })).toBe(true);
		// The worker reports the project, but the held message has not gone out yet.
		expect(draftSetupPending({ sessionId: null, setupNeeded: false, setupRunning: true })).toBe(true);
		expect(draftSetupPending({ sessionId: null, setupNeeded: false, setupRunning: false })).toBe(false);
	});

	it("does not blank an open chat's Git state while another new chat is set up", () => {
		expect(draftSetupPending({ sessionId: 's1', setupNeeded: false, setupRunning: true })).toBe(false);
	});
});
