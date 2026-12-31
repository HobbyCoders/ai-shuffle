import { describe, expect, it } from 'vitest';
import type { Session } from '$lib/api/client';
import type { ChatMessage } from '$lib/stores/types';
import {
	gitProgressWord,
	cardActions,
	isSnoozed,
	isSnoozeDue,
	parseCustomSnooze,
	snoozePresets,
	snoozeUntilMs,
	swipeActions,
	toLocalInputValue,
	sessionNeedsYou,
	needsYouCount,
	openSessionNeeds,
	NO_OPEN_NEEDS,
	REMEMBERED_PROSE_NEEDS,
	sessionNeedsInput,
	attentionTitle,
	deriveGitStage,
	deriveStatus,
	projectIdentity,
	lastWorkFailed,
	isAttentionStatus,
	sidebarGroup,
	isLiveStatus,
	isWorkCountingStatus,
	isRemovedDeviceSession,
	isRemovedProjectSession,
	isVisibleSidebarSession,
	liveProjectKeys,
	foldedProjectKeys,
	groupedProjectKey,
	projectKey,
	sessionPrState,
	sessionPullRequests,
	summarizePullRequests,
	sessionDeviceId,
	sessionModeOf,
	sessionStartedAt,
	sessionTimestamp,
	UNKNOWN_REMOTE_DEVICE,
	sessionWorkMs,
	RUNTIME_STATUS_WORDS,
	runtimeStatusWord,
	STATUS_LABELS,
	formatAgo,
	parkedWord,
	rowState,
	sessionSegmentMs,
	shortBranch,
	workloadCounts,
	workloadKey,
	workloadSummary,
	type SessionCardStatus,
} from './session-card-data';
import { needsYouTurnIds } from '$lib/utils/transcript-navigation';

function session(over: Partial<Session> = {}): Session {
	return {
		id: 's1',
		profile_id: 'default',
		project_id: 'proj-1',
		title: 'Chat',
		status: 'idle',
		is_active: false,
		total_cost_usd: 0,
		total_tokens_in: 0,
		total_tokens_out: 0,
		cache_creation_tokens: 0,
		cache_read_tokens: 0,
		context_tokens: 0,
		turn_count: 1,
		tags: [],
		parent_session_id: null,
		fork_point_message_index: null,
		has_forks: false,
		created_at: '2026-08-20T12:00:00Z',
		updated_at: '2026-08-20T12:00:00Z',
		...over,
	};
}

describe('owner runtime state', () => {
	it.each([
		['working', 'working'], ['parked', 'parked'], ['permission', 'needs_permission'],
		['question', 'has_question'], ['idle', 'done'], ['offline', 'offline'], ['unknown', 'unknown'],
	] as const)('%s is authoritative over stale viewer state', (remoteRuntimeState, expected) => {
		expect(deriveStatus({ remoteRuntimeState, streaming: true, backgroundWork: true,
			parked: true, attention: { count: 1, kind: 'permission' }, isActive: true })).toBe(expected);
	});
	it('a turn held for database room is queued, not working (#583)', () => {
		expect(deriveStatus({ streaming: true, startQueued: true, attention: null, isActive: true })).toBe('queued');
		expect(deriveStatus({ streaming: true, startQueued: false, attention: null, isActive: true })).toBe('working');
		expect(STATUS_LABELS.queued).toBe('Queued (database busy)');
		expect(RUNTIME_STATUS_WORDS.queued).toBe('Queued');
	});
	it('a send from this tab wins over a stale remote idle', () => {
		// The owner republishes "working" only after it claims the turn; until
		// then the card must not fall back to Idle/Done right after sending.
		expect(deriveStatus({ remoteRuntimeState: 'idle', streaming: true, optimisticStreaming: true,
			attention: null, isActive: true })).toBe('working');
	});
	// #1807: a pending Vault request outranks the owner's run state,
	// which reads `working` while the RequestChatAccess call waits.
	it.each(['working', 'idle', 'unknown', null] as const)('a waiting Vault request reads as needing the owner over %s', (remoteRuntimeState) => {
		expect(deriveStatus({ remoteRuntimeState, streaming: true, vault: true,
			attention: null, isActive: true })).toBe('needs_permission');
	});
});

describe('liveProjectKeys', () => {
	it('keeps chats on a duplicate folded into a project by a repository change', () => {
		const keys = liveProjectKeys(
			[],
			[{ origin: 'git:kept', project_v2_id: 'pv2-kept', local_project_id: null, aliases: ['git:dup', 'pv2-dup'] }]
		);
		const chat = session({ project_id: null, origin: 'git:dup', project_v2_id: 'pv2-dup', link_group_id: null });
		expect(isRemovedProjectSession(chat, keys)).toBe(false);
	});

	it('groups and filters a folded duplicate\'s chats under the kept project', () => {
		const folded = foldedProjectKeys([
			{ origin: 'git:kept', project_v2_id: 'pv2-kept', local_project_id: null, aliases: ['git:dup', 'pv2-dup'] }
		]);
		const old = session({ project_id: null, origin: 'git:dup', project_v2_id: 'pv2-dup', link_group_id: null });
		const kept = session({ project_id: null, origin: 'git:kept', project_v2_id: 'pv2-kept', link_group_id: null });
		expect(groupedProjectKey(old, folded)).toBe('git:kept');
		expect(groupedProjectKey(kept, folded)).toBe('git:kept');
		expect(groupedProjectKey(session({ origin: 'git:other' }), folded)).toBe('git:other');
	});
});

describe('projectKey', () => {
	it('groups a chat from before the project was linked with the same project on another worker', () => {
		const here = session({ project_id: 'dev-other', origin: 'local:dev-other', link_group_id: 'git:ee50' });
		const there = session({ project_id: null, origin: 'git:ee50', link_group_id: null, is_remote: true });
		expect(projectKey(here)).toBe('git:ee50');
		expect(projectKey(there)).toBe('git:ee50');
	});

	it('falls back to origin, then the local origin of the project id, then ungrouped', () => {
		expect(projectKey(session({ origin: 'local:p', project_id: 'p' }))).toBe('local:p');
		expect(projectKey(session({ project_id: 'p' }))).toBe('local:p');
		expect(projectKey(session({ project_id: null }))).toBe('__ungrouped__');
	});
});

describe('projectIdentity, the one rule the Filter and the picker share', () => {
	it('lets the link group win over an old local origin', () => {
		expect(projectIdentity({ link_group_id: 'git:abc', origin: 'local:p1', id: 'p1' })).toBe('git:abc');
	});
});

describe('isRemovedProjectSession', () => {
	const live = liveProjectKeys(
		[{ id: 'local-1' }],
		[{ origin: 'git:other.git', project_v2_id: 'pv2-remote', local_project_id: null }]
	);

	it('keeps ungrouped chats', () => {
		expect(isRemovedProjectSession(session({ project_id: null }), live)).toBe(false);
	});

	it('proves nothing removed before the catalog has answered (#804)', () => {
		expect(isRemovedProjectSession(session({ project_id: 'gone' }), null)).toBe(false);
		expect(isRemovedProjectSession(session({ project_id: 'gone' }), live)).toBe(true);
	});

	it('keeps a chat whose local project still exists', () => {
		expect(isRemovedProjectSession(session({ project_id: 'local-1' }), live)).toBe(false);
	});

	it('keeps a chat whose origin is still in the cluster catalog', () => {
		expect(isRemovedProjectSession(session({
			project_id: 'foreign-1',
			origin: 'git:other.git',
			project_v2_id: 'pv2-remote',
		}), live)).toBe(false);
	});

	it('keeps a named remote project without a checkout on the viewer', () => {
		expect(isRemovedProjectSession(session({ is_remote: true, project_id: null,
			project_v2_id: 'pv2-remote', origin: 'git:remote.git', project_name: 'Remote' }), new Set())).toBe(false);
	});

	// Review round 3 S6: removal keeps a chat bound only by the shared id; the
	// owning worker must still list it once neither catalog has its project.
	it('keeps a local chat bound only by a shared id when both loaded catalogs lack it', () => {
		const empty = liveProjectKeys([], []);
		const kept = session({ is_remote: false, project_id: null, project_v2_id: 'pv2-gone',
			origin: 'git:gone.git', project_name: 'Gone' });
		expect(isRemovedProjectSession(kept, empty)).toBe(false);
		expect(isVisibleSidebarSession(kept, empty)).toBe(true);
		// Unnamed too (enrichment found no catalog row for its identity).
		expect(isVisibleSidebarSession({ ...kept, project_name: null }, empty)).toBe(true);
	});

	it('still hides a remote chat whose project is gone from both catalogs', () => {
		expect(isRemovedProjectSession(session({ is_remote: true, project_id: null,
			project_v2_id: 'pv2-gone', origin: 'git:gone.git' }), liveProjectKeys([], []))).toBe(true);
	});

	// A catalog that left out a slow worker cannot prove a peer's project gone;
	// this worker's own chats still follow its complete local list.
	it('keeps a remote chat but not a local one while the cluster catalog is incomplete', () => {
		const empty = liveProjectKeys([], []);
		const remote = session({ is_remote: true, project_id: 'peer-1', project_v2_id: 'pv2-peer', origin: 'git:peer.git' });
		expect(isRemovedProjectSession(remote, empty, true)).toBe(false);
		expect(isRemovedProjectSession(remote, empty, false)).toBe(true);
		expect(isRemovedProjectSession(session({ project_id: 'deleted-1', origin: 'git:gone.git' }), empty, true)).toBe(true);
		expect(isVisibleSidebarSession({ ...remote, device_name: '' }, empty, true)).toBe(false);
		expect(isVisibleSidebarSession({ ...remote, hidden: true }, empty, true)).toBe(false);
	});

	it('hides a chat whose project is gone from both catalogs', () => {
		expect(isRemovedProjectSession(session({
			project_id: 'deleted-1',
			origin: 'git:gone.git',
			project_v2_id: 'pv2-gone',
			project_name: 'Deleted',
		}), live)).toBe(true);
	});
});

describe('isRemovedDeviceSession', () => {
	it('keeps this-device chats', () => {
		expect(isRemovedDeviceSession(session({ is_remote: false, instance_id: 'self' }))).toBe(false);
	});

	it('keeps a remote chat whose install still has a name', () => {
		expect(isRemovedDeviceSession(session({
			is_remote: true,
			instance_id: 'peer',
			device_name: 'Laptop',
		}))).toBe(false);
	});

	it('hides a remote chat whose install was deleted', () => {
		expect(isRemovedDeviceSession(session({
			is_remote: true,
			instance_id: 'gone',
			device_name: null,
		}))).toBe(true);
	});
});

describe('sessionDeviceId', () => {
	const owner = 'dev_example_worker';

	it('keys a remote session with no instance id by its owner device, not as local', () => {
		expect(sessionDeviceId(session({ is_remote: true, instance_id: null,
			owner_device_id: owner, device_name: 'ServerWorker' }))).toBe(owner);
	});

	it('falls back to the instance id when no owner device is known', () => {
		expect(sessionDeviceId(session({ is_remote: true, instance_id: 'peer', owner_device_id: null }))).toBe('peer');
	});

	it('keys a local session as __local__', () => {
		expect(sessionDeviceId(session({ is_remote: false, instance_id: 'self', owner_device_id: owner }))).toBe('__local__');
	});

	it('keys a remote session with neither id as an unknown remote device', () => {
		expect(sessionDeviceId(session({ is_remote: true, instance_id: null, owner_device_id: null })))
			.toBe(UNKNOWN_REMOTE_DEVICE);
	});
});

describe('a turn that failed', () => {
	const base = { streaming: false, attention: null as { count: number; kind: 'permission' | 'question' } | null, isActive: true };

	it('says Failed, not Done, in red', () => {
		expect(deriveStatus({ ...base })).toBe('done');
		expect(deriveStatus({ ...base, failed: true })).toBe('failed');
		expect(STATUS_LABELS.failed).toBe('Failed');
		expect(runtimeStatusWord('failed')).toBe('Failed');
	});

	it('gives way to whatever is happening now', () => {
		expect(deriveStatus({ ...base, failed: true, streaming: true })).toBe('working');
		expect(deriveStatus({ ...base, failed: true, parked: true })).toBe('parked');
		expect(deriveStatus({ ...base, failed: true, backgroundWork: true })).toBe('parked');
		expect(deriveStatus({ ...base, failed: true, attention: { count: 1, kind: 'permission' } })).toBe('needs_permission');
	});

	it('is what happened last, so an older question or PR does not speak over it', () => {
		expect(deriveStatus({ ...base, failed: true, open: REMEMBERED_PROSE_NEEDS })).toBe('failed');
		expect(deriveStatus({ ...base, failed: true, prState: 'open' })).toBe('failed');
		expect(deriveStatus({ ...base, failed: true, prState: 'merged' })).toBe('failed');
	});

	it('holds on a chat that runs elsewhere, while the owner is at rest', () => {
		expect(deriveStatus({ ...base, remoteRuntimeState: 'idle', failed: true })).toBe('failed');
		expect(deriveStatus({ ...base, remoteRuntimeState: 'working', failed: true })).toBe('working');
		expect(deriveStatus({ ...base, remoteRuntimeState: 'offline', failed: true })).toBe('offline');
	});

	it('goes to Needs you while active, and stays with Settled once settled', () => {
		expect(sidebarGroup('failed', true)).toBe('needs');
		expect(sidebarGroup('failed', false)).toBe('settled');
		expect(sidebarGroup('done', true)).toBe('active');
	});

	it('is read from the turn or from a chat that could not start', () => {
		expect(lastWorkFailed({ status: 'active', last_turn_failed: true })).toBe(true);
		expect(lastWorkFailed({ status: 'failed' })).toBe(true);
		expect(lastWorkFailed({ status: 'active', last_turn_failed: false })).toBe(false);
		expect(lastWorkFailed({ status: 'active' })).toBe(false);
	});
});

// #1340: a Stop before any reply text read Done; so did a Stop after it.
describe('a turn that was stopped', () => {
	const base = { streaming: false, attention: null as { count: number; kind: 'permission' | 'question' } | null, isActive: true };

	it('says Stopped, not Done', () => {
		expect(deriveStatus({ ...base, stopped: true })).toBe('stopped');
		expect(STATUS_LABELS.stopped).toBe('Stopped');
		expect(runtimeStatusWord('stopped')).toBe('Stopped');
	});

	it('gives way to whatever is happening now, and to a failure', () => {
		expect(deriveStatus({ ...base, stopped: true, streaming: true })).toBe('working');
		expect(deriveStatus({ ...base, stopped: true, optimisticStreaming: true, remoteRuntimeState: 'idle' })).toBe('working');
		expect(deriveStatus({ ...base, stopped: true, parked: true })).toBe('parked');
		expect(deriveStatus({ ...base, stopped: true, startQueued: true })).toBe('queued');
		expect(deriveStatus({ ...base, stopped: true, attention: { count: 1, kind: 'question' } })).toBe('has_question');
		expect(deriveStatus({ ...base, stopped: true, failed: true })).toBe('failed');
	});
});

describe('deriveStatus', () => {
	const base = { streaming: false, attention: null as { count: number; kind: 'permission' | 'question' } | null, isActive: true };

	it('keeps background work ahead of PR and done fallbacks', () => {
		for (const prState of [null, 'open', 'merged', 'closed'] as const) {
			expect(deriveStatus({ ...base, backgroundWork: true, prState, openPr: true })).toBe('parked');
		}
		expect(deriveStatus({ ...base, backgroundWork: false })).toBe('done');
		expect(deriveStatus({ ...base, backgroundWork: false, prState: 'open' })).toBe('pr');
		expect(deriveStatus({ ...base, backgroundWork: false, prState: 'merged' })).toBe('pr_merged');
		expect(deriveStatus({ ...base, backgroundWork: true, isActive: false })).toBe('parked');
	});

	it('shows a turn that ended on a running shell as Parked, not Working, without a marker', () => {
		// The owner's report: a chat parked on a background shell (Monitor) read
		// "Working". Some park paths never write the marker, so the running-task
		// summary alone must read as Parked; only a running turn is Working.
		expect(deriveStatus({ ...base, backgroundWork: true, parked: false })).toBe('parked');
		expect(deriveStatus({ ...base, backgroundWork: true, streaming: true })).toBe('working');
	});

	it('keeps a chat that waits only on its own wake-up apart from running work', () => {
		const waiting = { ...base, backgroundWork: true, nextWakeAt: '2026-08-20T22:54:00Z' };
		expect(deriveStatus(waiting)).toBe('scheduled');
		expect(deriveStatus({ ...base, remoteRuntimeState: 'parked', nextWakeAt: waiting.nextWakeAt })).toBe('scheduled');
		// Work that runs now, a turn or a prompt still speaks first.
		expect(deriveStatus({ ...waiting, parked: true })).toBe('parked');
		expect(deriveStatus({ ...waiting, streaming: true })).toBe('working');
		expect(deriveStatus({ ...waiting, attention: { count: 1, kind: 'permission' } })).toBe('needs_permission');
		// It is at rest: no count, no running clock.
		expect(workloadKey('scheduled')).toBeNull();
		expect(isLiveStatus('scheduled')).toBe(false);
		expect(isWorkCountingStatus('scheduled')).toBe(false);
	});

	it('says when a waiting chat wakes, with the day once it is not today', () => {
		const now = new Date(2026, 7, 20, 22, 0).getTime();
		const say = (at: Date) => rowState('scheduled', { nextWakeAt: at.toISOString(), now });
		const time = (at: Date) => at.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
		const tonight = new Date(2026, 7, 20, 22, 54);
		expect(say(tonight)).toEqual({ word: `Wakes ${time(tonight)}`, tone: 'muted' });
		const morning = new Date(2026, 7, 21, 9, 0);
		expect(say(morning)?.word).toBe(`Wakes ${morning.toLocaleDateString(undefined, { weekday: 'short' })} ${time(morning)}`);
		expect(rowState('scheduled')?.word).toBe('Scheduled');
	});

	it.each(['permission', 'question'] as const)('keeps %s ahead of background work', (kind) => {
		expect(deriveStatus({ ...base, backgroundWork: true, attention: { count: 1, kind } }))
			.toBe(kind === 'question' ? 'has_question' : 'needs_permission');
	});

	it('shows PR Opened when an open PR exists for a settled session', () => {
		expect(deriveStatus({ ...base, openPr: true })).toBe('pr');
	});

	it('shows PR Merged while the session is still Active', () => {
		expect(deriveStatus({ ...base, prState: 'merged', isActive: true })).toBe('pr_merged');
	});

	it('does not let the GitHub fallback override a persisted merged state', () => {
		expect(deriveStatus({ ...base, prState: 'merged', openPr: true })).toBe('pr_merged');
	});

	it('keeps Working over PR while the turn is still in flight', () => {
		expect(deriveStatus({ ...base, streaming: true, openPr: true })).toBe('working');
		expect(deriveStatus({ ...base, streaming: true, prState: 'merged' })).toBe('working');
	});
});

describe('isVisibleSidebarSession', () => {
	const live = liveProjectKeys([{ id: 'local-1' }], []);

	it('hides a live-project chat that belongs to a removed device', () => {
		expect(isVisibleSidebarSession(session({
			project_id: 'local-1',
			is_remote: true,
			device_name: null,
		}), live)).toBe(false);
	});

	it('keeps a local chat on a live project', () => {
		expect(isVisibleSidebarSession(session({ project_id: 'local-1' }), live)).toBe(true);
	});
});

describe('sessionTimestamp', () => {
	it('parses a naive stamp as UTC and prefers updated_at', () => {
		expect(sessionTimestamp(session({ updated_at: '2026-08-20T12:00:00' }))).toBe(
			Date.parse('2026-08-20T12:00:00Z')
		);
		expect(sessionTimestamp(session({ updated_at: null as never, created_at: '2026-08-19T12:00:00Z' })))
			.toBe(Date.parse('2026-08-19T12:00:00Z'));
		expect(sessionTimestamp(session({ updated_at: null as never, created_at: null as never }))).toBe(0);
	});
});

describe('sessionStartedAt', () => {
	it('is the start time, whatever the last activity was', () => {
		const row = session({ created_at: '2026-08-19T12:00:00', updated_at: '2026-08-20T12:00:00Z' });
		expect(sessionStartedAt(row)).toBe(Date.parse('2026-08-19T12:00:00Z'));

		row.updated_at = '2026-08-21T12:00:00Z';
		expect(sessionStartedAt(row)).toBe(Date.parse('2026-08-19T12:00:00Z'));
	});
});

describe('sessionModeOf', () => {
	it('falls back to code for a value it does not recognise', () => {
		// A row written by a newer install (or garbage) must stay reachable in
		// some lane instead of disappearing from all three lists.
		expect(sessionModeOf(session({ mode: 'telepathy' }))).toBe('code');
		expect(sessionModeOf(session({ mode: '' }))).toBe('code');
	});
});

describe('deriveGitStage', () => {
	const repo = { hasProject: true };
	const clean = { isRepo: true, hasChanges: false, ahead: 0, unpushed: null as number | null, defaultBranch: 'main' };
	it('preserves a squash-merged stage after remote deletion when HEAD matches base', () => {
		expect(deriveGitStage({ hasProject: true, prState: 'merged', git: {
			...clean, ahead: 2, matchesBaseTree: true
		} })).toBe('merged');
		expect(deriveGitStage({ hasProject: true, prState: 'merged', git: {
			...clean, ahead: 3, matchesBaseTree: false
		} })).toBe('committed');
	});

	it('marks a session with no repo behind it', () => {
		expect(deriveGitStage({ hasProject: false })).toBe('none');
		expect(deriveGitStage({ ...repo, mode: 'chat' })).toBe('none');
		expect(deriveGitStage({ ...repo, mode: 'voice' })).toBe('none');
		expect(deriveGitStage({ ...repo, git: { ...clean, isRepo: false } })).toBe('none');
	});

	it.each(['merged', 'closed'] as const)(
		'keeps a persisted %s PR visible when this install cannot find the checkout',
		(prState) => {
			const sharedSession = { ...repo, prState };
			expect(deriveGitStage(sharedSession)).toBe(prState);
			expect(
				deriveGitStage({ ...sharedSession, git: { ...clean, isRepo: false } })
			).toBe(prState);
		}
	);

	it('lets an open PR own the glyph over a dirty tree', () => {
		const dirty = { ...clean, hasChanges: true };
		expect(deriveGitStage({ ...repo, prState: 'open', git: dirty })).toBe('pr');
	});

	it('lets new work after merge or close restart the git lifecycle', () => {
		const dirty = { ...clean, hasChanges: true };
		expect(deriveGitStage({ ...repo, prState: 'merged', git: dirty })).toBe('dirty');
		expect(deriveGitStage({ ...repo, prState: 'closed', git: dirty })).toBe('dirty');
		expect(
			deriveGitStage({ ...repo, prState: 'merged', git: { ...clean, ahead: 2, unpushed: 1 } })
		).toBe('committed');
		// The merged commits themselves still sit ahead of main and fully on the remote.
		expect(
			deriveGitStage({ ...repo, prState: 'merged', git: { ...clean, ahead: 2, unpushed: 0 } })
		).toBe('merged');
		expect(deriveGitStage({ ...repo, prState: 'merged', git: clean })).toBe('merged');
		expect(deriveGitStage({ ...repo, prState: 'closed', git: clean })).toBe('closed');
	});

	it('calls a branch pushed only when it has commits the remote already has', () => {
		// Fully pushed feature branch waiting on a PR.
		expect(
			deriveGitStage({
				...repo,
				branch: 'feat/x',
				git: { ...clean, ahead: 2, unpushed: 0 }
			})
		).toBe('pushed');
		// Brand-new worktree: clean tree, no unique commits, never pushed.
		// Must NOT read as "Pushed, no PR yet".
		expect(deriveGitStage({ ...repo, branch: 'feat/x', git: clean })).toBe('clean');
		expect(deriveGitStage({ ...repo, branch: 'main', git: clean })).toBe('clean');
		expect(deriveGitStage({ ...repo, branch: null, git: clean })).toBe('clean');
	});

	it('never guesses a tree state it was not given', () => {
		// Settled rows cost no request, so "no git facts" must read as the quiet
		// dot rather than as "pushed and waiting on a PR".
		expect(deriveGitStage({ ...repo, branch: 'feat/x' })).toBe('clean');
		expect(deriveGitStage({ ...repo, branch: 'feat/x', prState: 'merged' })).toBe('merged');
	});
});

describe('runtime status words', () => {
	// #2324: a settled row never sits under Needs you, whatever it reports.
	it('groups active waiting rows under Needs you and every settled row under Settled', () => {
		expect(sidebarGroup('needs_permission', true)).toBe('needs');
		expect(sidebarGroup('has_question', true)).toBe('needs');
		expect(sidebarGroup('await', true)).toBe('needs');
		expect(sidebarGroup('working', true)).toBe('active');
		expect(sidebarGroup('done', true)).toBe('active');
		expect(sidebarGroup('needs_permission', false)).toBe('settled');
		expect(sidebarGroup('has_question', false)).toBe('settled');
		expect(sidebarGroup('await', false)).toBe('settled');
		expect(sidebarGroup('idle', false)).toBe('settled');
	});
});

describe('the state word a row prints', () => {
	it('names what a parked chat is running, and only what the row says', () => {
		expect(parkedWord('agent')).toBe('Agents running');
		expect(parkedWord('shell')).toBe('Command running');
		// An older worker or a mirror sends no kind, or one this build does not know.
		expect(parkedWord(null)).toBe('Background work');
		expect(parkedWord(undefined)).toBe('Background work');
		expect(parkedWord('watch')).toBe('Background work');
	});

	it('gives every state in force a word and a tone', () => {
		expect(rowState('working')).toEqual({ word: 'Working', tone: 'live' });
		expect(rowState('working', { compacting: true })).toEqual({ word: 'Compacting', tone: 'live' });
		expect(rowState('queued')).toEqual({ word: 'Queued', tone: 'live' });
		expect(rowState('parked', { parkedKind: 'shell' })).toEqual({ word: 'Command running', tone: 'live' });
		expect(rowState('needs_permission')).toEqual({ word: 'Needs permission', tone: 'warn' });
		expect(rowState('has_question')).toEqual({ word: 'Question', tone: 'warn' });
		expect(rowState('await')).toEqual({ word: 'Awaiting reply', tone: 'warn' });
		expect(rowState('failed')).toEqual({ word: 'Failed', tone: 'danger' });
		expect(rowState('offline')).toEqual({ word: 'Offline', tone: 'muted' });
		expect(rowState('stopped')).toEqual({ word: 'Stopped', tone: 'muted' });
		expect(rowState('unknown')).toEqual({ word: 'Status unknown', tone: 'muted' });
	});

	it('says Done only for a chat that worked, and New reply only for a finished one', () => {
		for (const status of ['done', 'pr', 'pr_merged'] as const) {
			expect(rowState(status)).toBeNull();
			expect(rowState(status, { worked: true })).toEqual({ word: 'Done', tone: 'muted' });
			expect(rowState(status, { worked: true, unread: true })).toEqual({ word: 'New reply', tone: 'fresh' });
		}
		// A stale mark never overrides a state still in force.
		expect(rowState('working', { unread: true })?.word).toBe('Working');
		expect(rowState('failed', { unread: true })?.word).toBe('Failed');
		expect(rowState('idle', { unread: true, worked: true })).toBeNull();
	});

	it('keeps a settled row quiet about how it ended, not about a state in force', () => {
		const settled = { settled: true, worked: true, unread: true };
		for (const status of ['done', 'pr', 'pr_merged', 'stopped', 'unknown', 'idle'] as const) {
			expect(rowState(status, settled)).toBeNull();
		}
		expect(rowState('working', settled)?.word).toBe('Working');
		expect(rowState('failed', settled)?.word).toBe('Failed');
		expect(rowState('offline', settled)?.word).toBe('Offline');
	});
});

describe('the workload summary', () => {
	const row = (id: string, status: SessionCardStatus) => ({ session: { id }, status });

	it('puts each chat under the count its own status names', () => {
		expect(workloadKey('needs_permission')).toBe('needs');
		expect(workloadKey('has_question')).toBe('needs');
		expect(workloadKey('await')).toBe('needs');
		// A failed chat waits on the user, as in the Needs you lane.
		expect(workloadKey('failed')).toBe('needs');
		expect(workloadKey('working')).toBe('working');
		expect(workloadKey('parked')).toBe('background');
		expect(workloadKey('queued')).toBe('background');
		expect(workloadKey('done', true)).toBe('fresh');
		expect(workloadKey('pr', true)).toBe('fresh');
		expect(workloadKey('pr_merged', true)).toBe('fresh');
		// At rest and read, or not finished: no count.
		expect(workloadKey('done')).toBeNull();
		expect(workloadKey('stopped', true)).toBeNull();
		expect(workloadKey('offline', true)).toBeNull();
		expect(workloadKey('idle', true)).toBeNull();
		// A running chat with a stale mark counts once, as running.
		expect(workloadKey('working', true)).toBe('working');
	});

	it('counts chats, and reads the marks from a set or a map', () => {
		const rows = [
			row('a', 'needs_permission'),
			row('b', 'failed'),
			row('c', 'working'),
			row('d', 'parked'),
			row('e', 'queued'),
			row('f', 'done'),
			row('g', 'pr'),
			row('h', 'idle'),
		];
		const expected = { needs: 2, working: 1, background: 2, fresh: 1 };
		expect(workloadCounts(rows, new Set(['g', 'h', 'c']))).toEqual(expected);
		expect(workloadCounts(rows, new Map([['g', 1], ['h', 2], ['c', 3]]))).toEqual(expected);
		expect(workloadCounts([], new Set())).toEqual({ needs: 0, working: 0, background: 0, fresh: 0 });
	});

	it('reads the counts as one sentence, skipping the zeroes', () => {
		expect(workloadSummary({ needs: 2, working: 3, background: 0, fresh: 1 })).toBe('2 need you, 3 working, 1 new');
		expect(workloadSummary({ needs: 1, working: 0, background: 1, fresh: 0 })).toBe('1 needs you, 1 waiting');
		// A queued chat runs nothing in the background: the word is true of it too.
		expect(workloadSummary(workloadCounts([row('q', 'queued')], new Set()))).toBe('1 waiting');
		expect(workloadSummary({ needs: 0, working: 0, background: 0, fresh: 0 })).toBeNull();
	});
});

describe('the row clock and branch', () => {
	const now = Date.parse('2026-10-01T12:10:00Z');

	it('measures the open segment from its start, and has none without a start', () => {
		expect(sessionSegmentMs(session({ work_ms: 600_000, work_started_at: '2026-10-01T12:08:00Z' }), now)).toBe(120_000);
		expect(sessionSegmentMs(session({ work_ms: 600_000, work_started_at: null }), now)).toBeNull();
		expect(sessionSegmentMs(session({ work_ms: 600_000 }), now)).toBeNull();
		// A start ahead of this clock reads as zero, never negative.
		expect(sessionSegmentMs(session({ work_started_at: '2026-10-01T12:11:00Z' }), now)).toBe(0);
	});

	it('says how long ago, so an age is never read as a duration', () => {
		expect(formatAgo(5_000)).toBe('now');
		expect(formatAgo(12 * 60_000)).toBe('12m ago');
		expect(formatAgo(3 * 3_600_000)).toBe('3h ago');
	});

	it('drops only the prefix every branch carries', () => {
		expect(shortBranch('feat/side-panel-states')).toBe('side-panel-states');
		expect(shortBranch('fix/row-clock')).toBe('row-clock');
		expect(shortBranch('chore/nightly')).toBe('nightly');
		expect(shortBranch('main')).toBe('main');
		expect(shortBranch('release/public-1')).toBe('release/public-1');
		expect(shortBranch('feat/')).toBe('feat/');
		expect(shortBranch('wip/feat/x')).toBe('wip/feat/x');
	});
});

describe('a row from a worker that still counts suggested tasks', () => {
	it('adds nothing to what waits on you', () => {
		const row = { status: 'active', pending_task_chips: 3 } as unknown as Session;
		expect(needsYouCount(row, null)).toBe(0);
		expect(sessionNeedsYou(row, null)).toBe(false);
		// A real prompt on the same row still counts, once.
		expect(needsYouCount(row, { count: 1 })).toBe(1);
	});
});

describe('sessionWorkMs (#1619)', () => {
	const now = Date.parse('2026-10-01T12:10:00Z');

	it('returns the banked total when no turn is running', () => {
		expect(sessionWorkMs(session({ work_ms: 90_000 }), now, false)).toBe(90_000);
		expect(sessionWorkMs(session({ work_ms: 90_000 }), now, true)).toBe(90_000);
		// Rows from before the field existed read as zero.
		expect(sessionWorkMs(session({ work_ms: undefined }), now, false)).toBe(0);
		expect(sessionWorkMs(session({ work_ms: null }), now, false)).toBe(0);
	});

	it('adds the live interval up to now while the turn runs', () => {
		const s = session({ work_ms: 60_000, work_started_at: '2026-10-01T12:08:00+00:00' });
		expect(sessionWorkMs(s, now, true)).toBe(60_000 + 120_000);
		// A naive stamp is UTC, like every other server timestamp.
		const naive = session({ work_ms: 0, work_started_at: '2026-10-01T12:09:30' });
		expect(sessionWorkMs(naive, now, true)).toBe(30_000);
	});

	it('closes a stale live interval at the last activity, never past it', () => {
		const s = session({ work_ms: 60_000, work_started_at: '2026-10-01T12:08:00Z' });
		const lastActivity = Date.parse('2026-10-01T12:09:00Z');
		expect(sessionWorkMs(s, now, false, lastActivity)).toBe(120_000);
		// A start after the last activity adds nothing rather than going negative.
		expect(sessionWorkMs(s, now, false, Date.parse('2026-10-01T12:00:00Z'))).toBe(60_000);
	});

	it('keeps counting while parked: a park only lasts while background work runs', () => {
		for (const s of ['working', 'parked', 'needs_permission', 'has_question', 'await'] as const) {
			expect(isWorkCountingStatus(s)).toBe(true);
		}
		for (const s of ['done', 'idle', 'pr', 'pr_merged', 'offline'] as const) {
			expect(isWorkCountingStatus(s)).toBe(false);
		}
		// The server opens the park segment at the park time; the total grows
		// from there with the clock.
		const parkedAt = session({ work_ms: 60_000, work_started_at: '2026-10-01T12:00:00Z' });
		expect(sessionWorkMs(parkedAt, Date.parse('2026-10-01T12:05:00Z'), isWorkCountingStatus('parked')))
			.toBe(60_000 + 300_000);
	});
});

describe('snooze', () => {
	// Local times throughout: the picker and the labels use the viewer's zone.
	const at = (y: number, mo: number, d: number, h = 0, mi = 0) => new Date(y, mo - 1, d, h, mi, 0, 0);
	const iso = (date: Date) => date.toISOString();
	const now = at(2026, 11, 13, 10, 0).getTime(); // a Friday morning

	it('offers Snooze on every row that is not archived, and Unsnooze + Settle on a snoozed row', () => {
		const until = iso(at(2026, 11, 13, 15));
		expect(cardActions({ is_active: true, status: 'active' }, now, true)).toEqual(['settle', 'snooze']);
		expect(cardActions({ is_active: false, status: 'active', snoozed_until: until }, now, true)).toEqual(['unsnooze', 'snooze', 'settle']);
		expect(cardActions({ is_active: false, status: 'active', snoozed_until: until }, now, false)).toEqual(['unsnooze', 'settle']);
		// Settle stays the swipe-left action of an Active row.
		expect(cardActions({ is_active: true, status: 'active' }, now, true)[0]).toBe('settle');
		// Once its time passes the row is Active again, before the server says so.
		const later = at(2026, 11, 13, 15, 1).getTime();
		expect(cardActions({ is_active: false, status: 'active', snoozed_until: until }, later, true)).toEqual(['settle', 'snooze']);
		// A settled row can be snoozed too: it comes back to Active at that time.
		expect(cardActions({ is_active: false, status: 'active', snoozed_until: null }, now, true)).toEqual(['activate', 'snooze']);
		expect(cardActions({ is_active: false, status: 'active', snoozed_until: null }, now, false)).toEqual(['activate']);
		// Legacy archived metadata only ever moves back to Active, snoozed or not.
		expect(cardActions({ is_active: false, status: 'archived' }, now, true)).toEqual(['activate']);
		expect(cardActions({ is_active: false, status: 'archived', snoozed_until: until }, now, true)).toEqual(['activate']);
	});

	it('swipes left to the first action and right to the snooze picker', () => {
		const until = iso(at(2026, 11, 13, 15));
		const swipe = (row: Parameters<typeof cardActions>[0], canSnooze = true) => swipeActions(cardActions(row, now, canSnooze));
		// Active, snoozed and settled rows all snooze on a right swipe; left keeps its meaning.
		expect(swipe({ is_active: true, status: 'active' })).toEqual({ left: 'settle', right: 'snooze' });
		expect(swipe({ is_active: false, status: 'active', snoozed_until: until })).toEqual({ left: 'unsnooze', right: 'snooze' });
		expect(swipe({ is_active: false, status: 'active' })).toEqual({ left: 'activate', right: 'snooze' });
		// A snooze that has run out swipes like an Active row.
		const later = at(2026, 11, 13, 15, 1).getTime();
		expect(swipeActions(cardActions({ is_active: false, status: 'active', snoozed_until: until }, later, true))).toEqual({ left: 'settle', right: 'snooze' });
		// No right swipe on archived metadata, or where the list has no picker to open.
		expect(swipe({ is_active: false, status: 'archived' })).toEqual({ left: 'activate', right: null });
		expect(swipe({ is_active: true, status: 'active' }, false)).toEqual({ left: 'settle', right: null });
		expect(swipe({ is_active: false, status: 'active', snoozed_until: until }, false)).toEqual({ left: 'unsnooze', right: null });
	});

	it('reads the wake time only from a settled row', () => {
		const until = iso(at(2026, 11, 13, 15));
		expect(snoozeUntilMs({ is_active: false, snoozed_until: until })).toBe(Date.parse(until));
		expect(snoozeUntilMs({ is_active: true, snoozed_until: until })).toBeNull();
		expect(snoozeUntilMs({ is_active: false, snoozed_until: 'not a time' })).toBeNull();
		expect(isSnoozed({ is_active: false, snoozed_until: until }, now)).toBe(true);
		expect(isSnoozeDue({ is_active: false, snoozed_until: until }, now)).toBe(false);
		expect(isSnoozeDue({ is_active: false, snoozed_until: until }, Date.parse(until))).toBe(true);
	});

	it('groups a snoozed row on its own, between Active and Settled', () => {
		expect(sidebarGroup('done', false, true)).toBe('snoozed');
		expect(sidebarGroup('needs_permission', false, true)).toBe('snoozed');
		expect(sidebarGroup('done', false, false)).toBe('settled');
		expect(sidebarGroup('done', true, false)).toBe('active');
	});

	it('keeps presets in the future, distinct and in time order at every half hour of a week', () => {
		for (let step = 0; step < 7 * 48; step++) {
			const now = new Date(at(2026, 11, 9, 0).getTime() + step * 1_800_000);
			const times = snoozePresets(now).map((p) => p.at.getTime());
			for (let i = 0; i < times.length; i++) {
				expect(times[i]).toBeGreaterThan(i === 0 ? now.getTime() : times[i - 1]);
			}
		}
	});

	it('takes a custom local time and refuses a past or malformed one', () => {
		expect(toLocalInputValue(at(2026, 11, 13, 9, 5))).toBe('2026-11-13T09:05');
		expect(parseCustomSnooze('2026-11-13T15:30', now)).toEqual({ at: at(2026, 11, 13, 15, 30) });
		expect(parseCustomSnooze('2026-11-13T09:59', now)).toEqual({ error: 'Pick a time in the future.' });
		expect(parseCustomSnooze('2026-11-13T10:00', now)).toEqual({ error: 'Pick a time in the future.' });
		expect(parseCustomSnooze('', now)).toEqual({ error: 'Pick a date and time.' });
		expect(parseCustomSnooze('2026-02-30T09:00', now)).toEqual({ error: 'Pick a date and time.' });
	});
});

describe('sessionNeedsYou / attentionTitle', () => {
	const local = { status: 'active', is_remote: false, remote_runtime_state: null } as const;
	it('lets the owner state decide for a remote session', () => {
		const remote = { status: 'active', is_remote: true } as const;
		expect(sessionNeedsYou({ ...remote, remote_runtime_state: 'permission' }, null)).toBe(true);
		expect(sessionNeedsYou({ ...remote, remote_runtime_state: 'idle' }, { count: 3 })).toBe(false);
	});
	it('counts a waiting Vault request for local and remote sessions (#1807)', () => {
		expect(sessionNeedsYou(local, null, 1)).toBe(true);
		expect(sessionNeedsYou({ status: 'active', is_remote: true, remote_runtime_state: 'working' }, null, 2)).toBe(true);
		expect(sessionNeedsYou(local, null, 0)).toBe(false);
		expect(sessionNeedsYou({ ...local, status: 'archived' }, null, 1)).toBe(false);
	});
});

/**
 * The single "Needs you" count (transcript-organization spec §5): five
 * sources, one number, shared by the sidebar row, the TurnNavigator dot and
 * the tab title.
 */
describe('needsYouCount (spec §5)', () => {
	const local = { status: 'active', is_remote: false, remote_runtime_state: null } as const;
	const msg = (role: ChatMessage['role'], content: string, extra: Partial<ChatMessage> = {}): ChatMessage =>
		({ id: `${role}-${content}`, role, type: 'text', content, ...extra });
	const asked = [msg('user', 'Deploy it'), msg('assistant', 'Staging too, or prod only?')];
	const open = (over: Partial<{ pendingPermissions: unknown[]; pendingQuestions: unknown[]; messages: ChatMessage[] }>, group = true) =>
		openSessionNeeds({ pendingPermissions: [], pendingQuestions: [], messages: [], ...over }, group);

	it('counts each of the five sources alone as one', () => {
		// QuestionTray question, PermissionQueue permission, an assistant confirm
		// (a permission request asked in the conversation), a Vault request,
		// and a prose question.
		expect(needsYouCount(local, null, 0, open({ pendingQuestions: [{ request_id: 'q1' }] }))).toBe(1);
		expect(needsYouCount(local, null, 0, open({ pendingPermissions: [{ request_id: 'p1' }] }))).toBe(1);
		expect(needsYouCount(local, null, 0, open({
			pendingPermissions: [{ request_id: 'c1', assistant_confirm: { question: 'Restart the worker?' } }]
		}))).toBe(1);
		expect(needsYouCount(local, null, 1, NO_OPEN_NEEDS)).toBe(1);
		expect(needsYouCount(local, null, 0, open({ messages: asked }))).toBe(1);
		// A background session's prompts arrive through the attention map.
		expect(needsYouCount(local, { count: 1 }, 0, null)).toBe(1);
	});

	it('sums distinct items across sources', () => {
		const all = open({
			pendingQuestions: [{ request_id: 'q1' }],
			pendingPermissions: [{ request_id: 'p1' }, { request_id: 'c1', assistant_confirm: { question: 'Go?' } }],
			messages: asked
		});
		expect(needsYouCount(local, null, 2, all)).toBe(6);
		// A reconnect snapshot can restore the open session's attention entry for
		// the same prompts: the two views of one queue never double-count.
		expect(needsYouCount(local, { count: 3 }, 0, all)).toBe(4);
		expect(needsYouCount(local, { count: 4 }, 0, all)).toBe(5);
		expect(needsYouCount({ ...local, status: 'archived' }, null, 2, all)).toBe(0);
	});

	it('clears a prose question on the next user message, and when answered', () => {
		expect(open({ messages: asked }).proseQuestion).toBe(true);
		expect(open({ messages: [...asked, msg('user', 'Prod only')] }).proseQuestion).toBe(false);
		// Work after the question does not answer it; new prose that asks nothing does.
		expect(open({ messages: [...asked, msg('assistant', '', { type: 'tool_use', toolName: 'Read', toolStatus: 'complete' })] }).proseQuestion).toBe(true);
		expect(open({ messages: [...asked, msg('assistant', 'Deploying to prod.')] }).proseQuestion).toBe(false);
		// Answering a surface drops it from its queue, and the count with it.
		expect(needsYouCount(local, null, 0, open({ pendingQuestions: [] }))).toBe(0);
	});

	it('gates only the prose question on the groupToolCalls preference', () => {
		const prefOff = open({ messages: asked, pendingQuestions: [{ request_id: 'q1' }] }, false);
		expect(prefOff.proseQuestion).toBe(false);
		expect(needsYouCount(local, null, 1, prefOff)).toBe(2);
	});

	it('keeps live work ahead of prose attention, but not explicit prompts', () => {
		const working = { streaming: true, attention: null, isActive: true };
		expect(deriveStatus({ ...working, open: open({ messages: asked }) })).toBe('working');
		expect(deriveStatus({ ...working, open: open({ pendingQuestions: [{}] }) })).toBe('has_question');
		expect(deriveStatus({ ...working, open: open({ pendingPermissions: [{}], messages: asked }) })).toBe('needs_permission');
		expect(deriveStatus({ ...working, remoteRuntimeState: 'working', open: open({ messages: asked }) })).toBe('working');
		expect(deriveStatus({ ...working, open: NO_OPEN_NEEDS })).toBe('working');
		expect(isAttentionStatus('await')).toBe(true);
	});

	it.each([
		{ isStreaming: true }, { optimisticStreaming: true }, { turnParked: true },
		{ activeTasks: [{ kind: 'shell' }] }, { activeTasks: [{ kind: 'agent' }] }
	])('does not count prose while work is live: %j', (runtime) => {
		const needs = openSessionNeeds({ messages: asked, ...runtime }, true);
		expect(needs.proseQuestion).toBe(false);
		expect(needsYouCount(local, null, 0, needs)).toBe(0);
		// A loading tab's remembered question cannot override its live run either.
		expect(openSessionNeeds({ isLoadingSession: true, ...runtime }, true, true).proseQuestion).toBe(false);
		expect(openSessionNeeds({ messages: asked, ...runtime, pendingQuestions: [{}] }, true).questions).toBe(1);
	});

	it('only shows idle prose questions as awaiting input, including on mirrors', () => {
		const needs = open({ messages: asked });
		const idle = { streaming: false, attention: null, isActive: true, open: needs };
		expect(deriveStatus(idle)).toBe('await');
		expect(needsYouCount({ ...local, is_remote: true, remote_runtime_state: null }, null, 0, needs)).toBe(1);
		expect(needsYouCount({ ...local, has_running_tasks: true }, null, 0, needs)).toBe(0);
		expect(needsYouCount({ ...local, parked_task_kind: 'shell' }, null, 0, needs)).toBe(0);
		for (const runtime of [{ parked: true }, { backgroundWork: true }]) {
			expect(deriveStatus({ ...idle, ...runtime })).toBe('parked');
		}
		for (const remoteRuntimeState of ['working', 'parked'] as const) {
			expect(deriveStatus({ ...idle, remoteRuntimeState })).toBe(remoteRuntimeState);
			expect(needsYouCount({ ...local, is_remote: true, remote_runtime_state: remoteRuntimeState }, null, 0, needs)).toBe(0);
		}
	});

	it('titles the tab with the summed count', () => {
		const total = [
			needsYouCount(local, null, 0, open({ messages: asked, pendingQuestions: [{}] })),
			needsYouCount(local, { count: 1 }, 0, null)
		].reduce((a, b) => a + b, 0);
		expect(attentionTitle('AI Shuffle', total)).toBe('(3) AI Shuffle');
		expect(attentionTitle('AI Shuffle', needsYouCount(local, null, 0, open({ messages: [...asked, msg('user', 'Prod')] })))).toBe('AI Shuffle');
	});
});

describe('session pull requests', () => {
	const pr = (number: number, state: 'open' | 'merged' | 'closed', extra: Record<string, unknown> = {}) => ({
		number,
		url: `https://github.com/o/r/pull/${number}`,
		state,
		...extra
	});

	it('reads a legacy single-PR row as a one-entry list', () => {
		expect(sessionPullRequests({ pr_number: 5, pr_url: 'u5', pr_state: 'open' })).toEqual([
			{ number: 5, url: 'u5', state: 'open', title: null, branch: null, source: 'session' }
		]);
		expect(sessionPullRequests({ pr_state: null })).toEqual([]);
	});

	it('keeps the stored list, drops bad entries and adds a missing primary', () => {
		const list = sessionPullRequests({
			pull_requests: [pr(1, 'merged', { source: 'subagent', title: 'T' }), { number: 'x', state: 'open' } as never],
			pr_number: 2,
			pr_url: 'https://github.com/o/r/pull/2',
			pr_state: 'open'
		});
		expect(list.map((p) => [p.number, p.state, p.source])).toEqual([
			[1, 'merged', 'subagent'],
			[2, 'open', 'session']
		]);
	});

	it('counts several PRs by state with the noun on the first part', () => {
		const list = (states: ('open' | 'merged' | 'closed')[]) =>
			summarizePullRequests(sessionPullRequests({ pull_requests: states.map((st, i) => pr(i + 1, st)) }));
		expect(list(['open', 'open'])?.text).toBe('2 PRs open');
		expect(list(['merged', 'open', 'merged'])?.text).toBe('1 PR open · 2 merged');
		expect(list(['merged', 'merged', 'merged'])?.text).toBe('3 PRs merged');
		expect(list(['closed', 'merged'])?.text).toBe('1 PR merged · 1 closed');
		expect(list(['closed', 'merged'])?.state).toBe('merged');
		expect(list(['merged', 'open'])?.parts.map((p) => p.state)).toEqual(['open', 'merged']);
	});

	it('keeps a chat on an open PR while any PR is still open', () => {
		expect(
			sessionPrState({ pull_requests: [pr(1, 'open'), pr(2, 'merged')], pr_number: 2, pr_state: 'merged' })
		).toBe('open');
		expect(sessionPrState({ pr_state: 'closed' })).toBe('closed');
		expect(sessionPrState({})).toBeNull();
	});
});

describe('openSessionNeeds scan cost (spec §5)', () => {
	const asked: ChatMessage[] = [
		{ id: 'u1', role: 'user', content: 'Deploy it' },
		...Array.from({ length: 50 }, (_, i): ChatMessage => ({ id: `t${i}`, role: 'assistant', type: 'tool_use', toolName: 'Bash', toolId: `b${i}`, content: '' })),
		{ id: 'a1', role: 'assistant', type: 'text', content: 'Staging too, or prod only?' }
	];
	it('uses the remembered question while the history loads', () => {
		expect(openSessionNeeds({ messages: [], isLoadingSession: true }, true, true).proseQuestion).toBe(true);
		expect(openSessionNeeds({ messages: [], isLoadingSession: true }, false, true).proseQuestion).toBe(false);
		expect(sessionNeedsInput(false, NO_OPEN_NEEDS, true)).toBe(REMEMBERED_PROSE_NEEDS);
		expect(sessionNeedsInput(false, NO_OPEN_NEEDS, false)).toBeNull();
	});
});

describe('the three Needs-you consumers agree (spec §5)', () => {
	const messages: ChatMessage[] = [{ id: 'u1', role: 'user', content: 'Ship it' }];
	const noQueues = openSessionNeeds({ messages, pendingPermissions: [], pendingQuestions: [] }, true);
	// What each consumer computes for the open session: the sidebar row's
	// status, the tab title's count and the rail's dotted ticks.
	function consumers(row: { status: string; is_remote: boolean; remote_runtime_state: Session['remote_runtime_state'] }, attention: { count: number; kind: 'permission' | 'question' } | null) {
		const status = deriveStatus({
			remoteRuntimeState: row.is_remote ? row.remote_runtime_state ?? 'unknown' : null,
			streaming: true, attention, isActive: true, open: noQueues
		});
		const title = needsYouCount(row, attention, 0, noQueues);
		const rail = needsYouTurnIds(needsYouCount(row, attention, 0, noQueues), messages, [], 'u1');
		return { sidebar: isAttentionStatus(status), title, rail };
	}

	it('a remote session asking a question before its queue loads', () => {
		expect(consumers({ status: 'active', is_remote: true, remote_runtime_state: 'question' }, null))
			.toEqual({ sidebar: true, title: 1, rail: ['u1'] });
		expect(consumers({ status: 'active', is_remote: true, remote_runtime_state: 'working' }, null))
			.toEqual({ sidebar: false, title: 0, rail: [] });
	});
});

describe('gitProgressWord', () => {
	it('speaks up for stray edits on top of a PR', () => {
		expect(gitProgressWord('merged', true)).toBe('Uncommitted');
	});
});
