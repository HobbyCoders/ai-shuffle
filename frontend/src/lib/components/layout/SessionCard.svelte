<script lang="ts">
	/**
	 * SessionCard — one ledger row in the sidebar.
	 *
	 * Every row reads at a glance, without hovering, and every row is two lines,
	 * so a row never changes height when it starts or stops working.
	 *
	 * A fixed state column runs down the left of every row in every lane. Runtime
	 * state wins the column, and each state has its own shape, so none of them
	 * leans on hue or on motion alone: a pulsing dot while working, a flat bar
	 * squeezing slowly while compacting, a hollow ring while parked on background
	 * work, a clock while queued, an amber diamond when it waits on someone, a red
	 * cross when it failed, a small square when it was stopped, an unplugged glyph
	 * when its worker is offline. Otherwise it shows where the branch sits between
	 * edit and merge (see `deriveGitStage`), and an idle row leaves it empty but
	 * keeps its width.
	 *
	 * Line one is the title and a clock in one neutral tone. A chat that is
	 * running shows how long this turn has run (only a row working right now ticks
	 * seconds); a chat at rest shows how long ago it last did anything. The total
	 * working time is in the clock's hover title. Line two starts with the state in
	 * words (see `rowState`), so no state needs a hover, then one calm line of
	 * facts: PR state, diffstat, then branch, the only segment that gives way. A
	 * result that arrived while the chat was not on screen reads "New reply", with
	 * a bar down the row's left edge and a heavier title, until the chat is opened.
	 * The Settled lane is the same row, quieter: no word for how it ended, and
	 * colour only on the PR.
	 *
	 * The phone app draws the same facts without the column, so no idle row
	 * starts with a hole: line one is the title alone, and line two holds the
	 * state mark, the state word, the facts, the clock and the provider.
	 *
	 * The state word and line two are hidden from screen readers; `.details` says
	 * them once, in order, with the several-PR chip speaking for itself. The row's
	 * hover tip sits on `.body`, not on the button, so it is not read out again as
	 * the button's description.
	 *
	 * Inbox gestures. A touch or pen swipe LEFT settles an active row (moves a
	 * settled or snoozed one back to Active). Past 40% of the row, and never
	 * more than 160px in (so a row as wide as a foldable's inner screen asks no
	 * longer a drag than a phone's), the lane goes solid and letting go
	 * commits; a fast flick commits too. The row then
	 * slides out and folds away. A swipe RIGHT snoozes: a snooze needs a time, so
	 * it opens the sidebar's time picker for this row and springs back; the row
	 * moves to Snoozed only once a time is picked. A press-and-hold starts
	 * selection, where a tap toggles the row's checkmark. On touch, a row that
	 * can be moved lifts at the hold first: dragged from there it moves among
	 * its project's chats, let go in place it starts selection. A mouse moves a
	 * row by dragging it up or down, with no hold. Either way the sidebar
	 * follows the pointer from then on (see sidebar/row-move). A mouse never
	 * swipes: on a pointer that hovers, the same actions sit at the row's right
	 * edge on hover, as 32px targets inside the row. From the keyboard, Right
	 * and Left move from the row into those actions (the sidebar's list is one
	 * Tab stop), and they show while one holds focus. Settle has no Undo, since
	 * a settled session is one tap from Active. Snooze sits beside Settle on an active row and beside Move to
	 * Active on a settled one; a snoozed row offers Unsnooze, Snooze (a new wake
	 * time) and Settle, and its line two says when it wakes. Rename, Fork, Copy
	 * session ID and Delete live on the header session-title menu; on a desktop
	 * a right-click on the row opens the same menu for that chat.
	 */
	import { onDestroy, untrack } from 'svelte';
	import {
		AlarmClock,
		AlarmClockOff,
		ArrowUpFromLine,
		Check,
		Clock,
		Diff,
		GitCommitHorizontal,
		GitMerge,
		GitPullRequest,
		GitPullRequestClosed,
		Undo2,
		Unplug
	} from 'lucide-svelte';
	import type { Session } from '$lib/api/client';
	import { decodeProviderModel, getClaudeDisplay, getProviderDisplay, getProviders, NATIVE_PROVIDER_KEY } from '$lib/constants/models';
	import ProviderGlyph, { providerGlyphKind } from '$lib/components/settings/ProviderGlyph.svelte';
	import { classifyRow } from '$lib/components/settings/providers/providers-model';

	/** Every status mark on a row is drawn at this one size and weight. */
	const MARK_SIZE = 14;
	const MARK_STROKE = 1.5;

	import { appData } from '$lib/stores/app-data.svelte';
	import { git } from '$lib/stores/git.svelte';
	import { sessionGitState } from '$lib/stores/session-git-state.svelte';
	import { notify } from '$lib/stores/notifications';
	import { platform } from '$lib/stores/platform.svelte';
	import { swipeArmDistance } from '$lib/utils/swipe-arm';
	import {
		GIT_STAGE_TONES,
		GIT_STAGE_TIPS,
		runtimeStatusWord,
		rowState,
		deriveGitStage,
		diffCounts,
		isAttentionStatus,
		isWorkCountingStatus,
		gitProgressWord,
		sessionWorkMs,
		sessionSegmentMs,
		formatExactElapsed,
		formatRowTime,
		formatAge,
		formatAgo,
		deviceLabel,
		branchLabel,
		shortBranch,
		sessionModeOf,
		sessionPullRequests,
		summarizePullRequests,
		sessionTimestamp,
		cardActions,
		snoozeLabel,
		snoozeUntilMs,
		swipeActions,
		withinTapTarget,
		type CardAction,
		type SessionCardStatus,
		type SessionGitFacts
	} from './session-card-data';
	import SessionPrList from './SessionPrList.svelte';
	import { moveChat } from './session-actions';

	interface Props {
		session: Session;
		status: SessionCardStatus;
		/** Branch PR lookup, independent of the runtime status. */
		openPr?: boolean;
		/** Display name of the session's project. */
		projectLabel: string;
		/** True when this session is the one open in the main panel. */
		active?: boolean;
		/** Its conversation is being compacted right now (known for the open
		 *  session only): the state mark and its word say so. */
		compacting?: boolean;
		/** Its result arrived while the chat was not on screen (see
		 *  stores/session/unread-results): the row says "New reply" and stands out
		 *  until the chat is opened. */
		unread?: boolean;
		/** Current clock (ms) supplied by the sidebar's shared ticker. */
		now: number;
		/** Last-activity time (ms) precomputed by the sidebar's row builder, so a
		 *  ticking card never re-parses its date (R15). Falls back to parsing the
		 *  row when the card is used standalone. */
		timestamp?: number;
		/** The quieter, tighter row of the settled/archived groups. */
		compact?: boolean;
		/** The row is not under a project header in a list that spans several
		 *  projects, so it has to name its own. */
		showProject?: boolean;
		/** The list is in selection mode: the lead glyph becomes a checkmark and
		 *  a tap toggles it instead of opening the session. */
		selecting?: boolean;
		selected?: boolean;
		onSelectToggle?: (sessionId: string) => void;
		/** Press-and-hold without moving. The sidebar starts selection with it. */
		onLongPress?: (sessionId: string) => void;
		/** The row can be dragged to another place in its group. */
		movable?: boolean;
		/** A press on this row became a move: the caller follows the pointer from
		 *  here. `startY` is where the press began. */
		onMoveStart?: (sessionId: string, event: PointerEvent, startY: number) => void;
		/** This row is the one being moved. */
		moving?: boolean;
		/** How far to draw the row from its own place while one is being moved. */
		shift?: number | null;
		onOpen: (sessionId: string) => void;
		/** Desktop only: after settling the session that was open when the settle
		 *  began. The caller checks it is STILL the open one: the card may already
		 *  be gone (its row moved lanes), so its own `active` prop is stale. */
		onSettled?: (sessionId: string) => void;
		/** Opens the snooze picker for this row. Without it the row offers no Snooze. */
		onSnooze?: (sessionId: string) => void;
		/** Right-click (or the keyboard's menu key) on the row: open the chat
		 *  actions menu at this viewport point. A touch long press keeps
		 *  starting selection instead. */
		onContextMenu?: (sessionId: string, x: number, y: number) => void;
		/** Set by a list that gives its rows one Tab stop (a roving tab stop):
		 *  true on the row that holds it. The row's own controls then leave the
		 *  Tab order too; the list moves focus to them with the arrow keys.
		 *  Unset, the row and each of its controls are Tab stops. */
		tabStop?: boolean;
	}

	let {
		session,
		status,
		openPr = false,
		projectLabel,
		active = false,
		compacting = false,
		unread = false,
		now,
		timestamp,
		compact = false,
		showProject = false,
		selecting = false,
		selected = false,
		onSelectToggle,
		onLongPress,
		movable = false,
		onMoveStart,
		moving = false,
		shift = null,
		onOpen,
		onSettled,
		onSnooze,
		onContextMenu,
		tabStop
	}: Props = $props();

	const phone = $derived(platform.isMobile);
	const roving = $derived(tabStop !== undefined);
	/** The row's inner control holding focus in a roving list ('pr' or an
	 *  action). While it does, it is the list's one Tab stop, so Shift+Tab
	 *  leaves the list instead of stopping on this row first. */
	let focusedControl = $state<string | null>(null);
	/** The row's inner controls: out of the Tab order in a roving list,
	 *  except the one holding focus. */
	const controlTabIndex = (key: string) => (roving ? (focusedControl === key ? 0 : -1) : undefined);
	const innerTabIndex = $derived(controlTabIndex('pr'));
	const controlFocus = (key: string) => ({
		onfocus: () => (focusedControl = key),
		onblur: () => {
			if (focusedControl === key) focusedControl = null;
		}
	});

	// Seconds tick only while the agent is working right now. A row waiting on
	// someone or parked keeps counting toward its total, but nothing on it is
	// happening by the second, and the title needs the room more.
	const ticking = $derived(status === 'working');
	// A parked session is still working on its background work, and a blocked
	// turn still holds the live slot, so both totals keep counting.
	const counting = $derived(isWorkCountingStatus(status));
	const lastActivity = $derived(timestamp ?? sessionTimestamp(session));
	// The session's total working time survives Done and settling. It is the
	// hover title's, and line two's on a row with nothing else to say.
	const workMs = $derived(sessionWorkMs(session, now, counting, lastActivity));
	// The clock answers the question the row's state raises. A chat that is
	// running says how long this stretch of work (or this park on background
	// work) has run. Every other chat says how long ago it last did anything,
	// with "ago", so no one reads a duration as an age: a chat at rest, one
	// that asked in prose and so ended its turn, and one blocked on a prompt,
	// which has no stretch open and no recorded start for its wait. The
	// lifetime total never stands in a turn's place.
	const clockRuns = $derived(counting && status !== 'await');
	const segmentMs = $derived(clockRuns ? sessionSegmentMs(session, now) : null);
	const restMs = $derived(Math.max(0, now - lastActivity));
	const timer = $derived(segmentMs === null ? formatAgo(restMs) : formatRowTime(segmentMs, ticking));
	const timerTitle = $derived.by(() => {
		const total = `total working time ${formatExactElapsed(workMs)}`;
		if (segmentMs !== null) return `Running for ${formatExactElapsed(segmentMs)} · ${total}`;
		const age = formatAge(restMs);
		return `Last activity ${age === 'now' ? 'just now' : `${age} ago`} · ${total}`;
	});
	const title = $derived(session.title?.trim() || 'Untitled');
	const device = $derived(deviceLabel(session));
	const providerBadge = $derived.by(() => {
		const id = session.provider_id || decodeProviderModel(session.model)?.providerId;
		if (id === NATIVE_PROVIDER_KEY || (!id && session.provider_id === null)) {
			return { name: getClaudeDisplay().name, kind: providerGlyphKind(NATIVE_PROVIDER_KEY) };
		}
		// Older session rows may omit the binding entirely; that's not native Claude.
		if (!id) return null;
		const entry = getProviders().find((provider) => provider.id === id);
		if (!entry) return { name: 'Unknown provider', kind: providerGlyphKind(undefined) };
		// Legacy ChatGPT/Grok sign-ins can have provider_type 'custom'.
		const rowClass = classifyRow({ provider_type: entry.provider_type, auth_mode: entry.auth_mode ?? null });
		const type = rowClass === 'custom' ? entry.provider_type : rowClass;
		return { name: getProviderDisplay({ ...entry, provider_type: type }).name, kind: providerGlyphKind(type) };
	});
	const branch = $derived(branchLabel(session));
	const statusWord = $derived(runtimeStatusWord(status, compacting));
	// The word line two starts with. A settled or snoozed row is history: it
	// speaks only for a state still in force.
	const said = $derived(
		rowState(status, {
			compacting,
			parkedKind: session.parked_task_kind,
			unread,
			worked: (session.turn_count ?? 0) > 0 || workMs >= 1000,
			settled: compact
		})
	);
	const fresh = $derived(said?.tone === 'fresh');
	const attention = $derived(isAttentionStatus(status));
	const failed = $derived(status === 'failed');
	const parked = $derived(status === 'parked');
	const queued = $derived(status === 'queued');
	const offline = $derived(status === 'offline');
	// A stop is how the last turn ended, so the column says so until the next
	// one; a settled row keeps its branch's glyph instead.
	const stopped = $derived(status === 'stopped' && !compact);
	// Only these rows speak up: the open one, and any that is running or waiting
	// on someone.
	const running = $derived(status === 'working' || parked || queued);
	const emphasized = $derived(active || running || attention || failed || fresh);

	// ── Git state ───────────────────────────────────────────────────────
	// The session open in the main panel already has its checkout loaded by the
	// real git store; reading that costs nothing and stays in step with the
	// header. Every OTHER active card leases a slow poll from the sidebar's own
	// store. Settled rows lease nothing at all: they read `pr_state`, plus the
	// last answer this tab already holds for the checkout, if any.
	const openGit = $derived.by(() => {
		const current = git.current;
		// Unhydrated values belong to the previous checkout, not this session.
		if (!current?.hydrated) return null;
		if (current.sessionId === session.id &&
			current.projectId === session.project_id &&
			(current.worktreeId ?? null) === (session.worktree_id ?? null)) return current;
		if (
			active &&
			!current.sessionId &&
			current.projectId &&
			current.projectId === session.project_id &&
			(current.worktreeId ?? null) === (session.worktree_id ?? null)
		) {
			return current;
		}
		return null;
	});

	// A boolean, not `openGit` itself: the git store hands back a fresh object on
	// every one of its own updates, and depending on that object would tear the
	// lease down and re-fetch each time it blinked.
	const usesOpenGit = $derived(openGit !== null);

	$effect(() => {
		if (!openGit?.status || !session.project_id) return;
		sessionGitState.remember(session.id, session.project_id, session.worktree_id ?? null, {
			status: openGit.status, diffStats: openGit.diffStats, loaded: true
		});
	});

	// Lease on the checkout's identity, not on the row object: every session-list
	// reload (visibility return, reconnect, `resources_changed`) hands the card a
	// fresh `session`, and re-running the lease on that would release it — aborting
	// the in-flight poll — and immediately re-request the same checkout (#1282).
	// Primitive deriveds only notify when the value actually changes.
	const leaseSessionId = $derived(session.id);
	const leaseProjectId = $derived(session.project_id ?? null);
	const leaseWorktreeId = $derived(session.worktree_id ?? null);
	// Chats without a branch of their own work in the project's folder on this
	// worker, so their cards share one read of it. A chat on another worker, or
	// with its own checkout, is read by itself.
	const leaseWorker = $derived(session.is_remote ? (session.owner_device_id ?? session.device_name ?? 'other') : null);
	const leaseShared = $derived(
		session.is_remote || session.worktree_id || session.worktree_path || session.branch || session.worktree_branch
			? null
			: `project:${session.project_v2_id ?? ''}`
	);
	const leasing = $derived(!compact && !usesOpenGit);

	$effect(() => {
		if (!leasing) return;
		const id = leaseSessionId;
		const projectId = leaseProjectId;
		const worktreeId = leaseWorktreeId;
		const place = { shared: leaseShared, worker: leaseWorker };
		return untrack(() => sessionGitState.watch(id, projectId, worktreeId, place));
	});

	const gitStatus = $derived.by(() => {
		if (openGit) return openGit.status;
		return sessionGitState.get(session.id, session.project_id ?? null, session.worktree_id ?? null)?.status ?? null;
	});
	const gitDiffStats = $derived.by(() => {
		if (openGit) return openGit.diffStats;
		return sessionGitState.get(session.id, session.project_id ?? null, session.worktree_id ?? null)?.diffStats ?? null;
	});
	const gitFacts = $derived.by<SessionGitFacts | null>(() => {
		const s = gitStatus;
		if (!s) return null;
		return {
			isRepo: s.is_git_repo,
			hasChanges: s.has_changes,
			ahead: s.ahead,
			unpushed: s.unpushed,
			matchesBaseTree: s.matches_base_tree,
			defaultBranch: s.default_branch
		};
	});

	// The sidebar can call a row `pr` from an open pull request it matched by
	// head branch, before the lifecycle is persisted on the row — trust that
	// rather than drawing a session with a live PR as a bare dot.
	const prState = $derived(
		session.pr_state ?? (openPr || status === 'pr' ? 'open' : status === 'pr_merged' ? 'merged' : null)
	);
	const stage = $derived(
		deriveGitStage({
			mode: sessionModeOf(session),
			hasProject: Boolean(session.project_id),
			prState,
			branch,
			git: gitFacts
		})
	);
	const stageTone = $derived(GIT_STAGE_TONES[stage]);
	const stageTip = $derived(GIT_STAGE_TIPS[stage]);
	// Every PR the chat (and its sub-agents) opened. One reads exactly like
	// the old single-PR chip; several collapse into counts by state.
	const prs = $derived(sessionPullRequests(session));
	const prSummary = $derived(
		summarizePullRequests(prs) ??
			(prState ? summarizePullRequests([{ number: 0, url: null, state: prState, title: null, branch: null, source: 'session' }]) : null)
	);
	const prText = $derived(prSummary?.text ?? null);
	const prTone = $derived(prSummary?.state ?? prState);
	const multiPr = $derived(prs.length > 1);
	// Follow-up edits do not erase the PR history. Show both facts.
	const showPr = $derived(Boolean(prText));
	let prListOpen = $state(false);
	// The chip is the one control for the list: a button, so the keyboard
	// and screen readers reach it too, and focus returns to it on close.
	let prChipRef = $state<HTMLButtonElement | null>(null);
	const prListLabel = $derived(
		prSummary ? `Pull requests: ${prSummary.text.replace(/ · /g, ', ')}` : 'Pull requests'
	);

	function togglePrList(event: MouseEvent) {
		event.stopPropagation();
		event.preventDefault();
		prListOpen = !prListOpen;
	}
	$effect(() => {
		if (!multiPr) prListOpen = false;
	});
	// Diff counts belong to uncommitted work only — a merged branch's totals
	// would read as "still to review". A settled row says the word instead.
	const diff = $derived(!compact && gitStatus?.has_changes ? diffCounts(gitDiffStats) : null);
	const diffText = $derived(diff ? `${diff.plus} ${diff.minus}` : null);
	// Numbers already say "uncommitted", so the word only stands in without them.
	const progressWord = $derived(diff ? null : gitProgressWord(stage, !!gitStatus?.has_changes));

	// "until Fri 9:00 AM": the wake time takes the place of the row's age.
	const snoozeText = $derived.by(() => {
		const until = snoozeUntilMs(session);
		return until === null || until <= now ? null : snoozeLabel(until, now);
	});
	const remote = $derived(!!session.is_remote);
	// The branch drops the prefix every branch carries; the hover tip keeps it whole.
	const whereText = $derived(
		[showProject ? projectLabel : null, branch ? shortBranch(branch) : null].filter(Boolean).join(' · ') || null
	);
	// Nothing to report, not even a state: the line holds the chat's working
	// total, which the clock no longer shows. A chat that never worked has none.
	const factless = $derived(!said && !showPr && !diff && !progressWord && !whereText && !snoozeText);
	const workedText = $derived(factless && workMs >= 60_000 ? `Worked ${formatRowTime(workMs, false)}` : null);

	// The row's whole story, for the hover tip. The clock speaks for itself.
	const rowFacts = $derived([said?.word ?? statusWord, prText, progressWord, diffText, device, projectLabel, branch, workedText, snoozeText ? `Snoozed ${snoozeText}` : null]);
	const rowDetails = $derived(rowFacts.filter(Boolean).join(' · '));
	const rowTip = $derived(`${title}\n${rowDetails}`);
	// The same for a screen reader, which already hears the several-PR chip by name.
	const rowSpeech = $derived(rowFacts.filter((fact, i) => fact && !(multiPr && i === 1)).join(' · '));
	// What the state column is showing, for whoever hovers it.
	const runtimeMark = $derived(running || attention || failed || offline || stopped);
	// A row whose checkout was never read has an empty column, not a clean tree:
	// "no data" must not hover as "No changes".
	const leadTip = $derived(runtimeMark ? (said?.word ?? statusWord) : stage === 'clean' && !gitFacts ? null : stageTip);
	/** The state column has something to draw. */
	const marked = $derived(runtimeMark || (stage !== 'clean' && stage !== 'none'));
	// A runtime mark says nothing about the branch, so it takes no git colour.
	const leadTone = $derived(queued ? 'live' : offline || stopped ? 'muted' : stageTone);
	// A running chat always has a clock. One at rest has an age once the row
	// carries a time at all.
	const showTimer = $derived(clockRuns || lastActivity > 0);

	const hasRest = $derived(!!(diff || progressWord || snoozeText || whereText || workedText));

	// Read with the sidebar's clock, so a row whose snooze has run out already
	// offers the Active actions.
	const actions = $derived(cardActions(session, now, !!onSnooze));
	/** Every swipe action is also a button, for assistive technology. */
	const hoverActions = $derived(actions);
	/** Left swipe toggles membership; right swipe opens the snooze picker. */
	const swipe = $derived(swipeActions(actions));
	const leftAction = $derived<CardAction>(swipe.left);

	const ACTION_META: Record<CardAction, { title: string; aria: string; label: string }> = {
		settle: { title: 'Settle chat', aria: 'Settle chat', label: 'Settle' },
		activate: { title: 'Move to Active', aria: 'Move chat to Active', label: 'Move to Active' },
		snooze: { title: 'Snooze chat', aria: 'Snooze chat', label: 'Snooze' },
		unsnooze: { title: 'Unsnooze: move to Active', aria: 'Unsnooze chat and move it to Active', label: 'Move to Active' }
	};

	function reportFailure(err: unknown) {
		// The server says why (owner offline, owner still syncing); pass that
		// on so the toast tells the user what to do instead of a bare failure.
		const detail = (err as { detail?: unknown } | null)?.detail;
		const reason = typeof detail === 'string' ? detail.trim() : '';
		notify(reason ? `Failed to update session: ${reason}` : 'Failed to update session', {
			severity: 'error'
		});
	}

	async function commitAction(action: CardAction) {
		const id = session.id;
		try {
			switch (action) {
				case 'settle': {
					// The phone's swipe says so and offers Undo, like the title sheet's Settle.
					// The chat and the drawer stay as they are: settling never navigates there.
					if (platform.isMobile) {
						await moveChat(session, false, null);
						break;
					}
					// Read before the wait: the row leaves Active at once and this card
					// unmounts, so `active` read afterwards is its last value, not the
					// chat the user may have opened in the meantime.
					const wasOpen = active;
					await appData.setSessionActive(id, false);
					// Move on to a fresh composer.
					if (wasOpen) onSettled?.(id);
					break;
				}
				case 'activate':
				case 'unsnooze':
					await appData.setSessionActive(id, true);
					break;
				case 'snooze':
					onSnooze?.(id);
					break;
			}
		} catch (err) {
			reportFailure(err);
		}
	}

	// ── Gestures ────────────────────────────────────────────────────────
	/** Movement before a press picks an axis; less than this is still a tap. */
	const AXIS_LOCK = 8;
	/** Past this share of the row, capped at SWIPE_ARM_MAX_PX, the lane arms
	 *  and release commits. */
	const ARM_RATIO = 0.4;
	/** The row follows the finger 1:1 to this multiple of the arm distance,
	 *  then with drag (62% of a phone row). */
	const EASE_PAST_ARM = 1.55;
	/** A flick this fast (px/ms) over FLICK_MIN_DX commits short of the arm point. */
	const FLICK_VELOCITY = 0.9;
	const FLICK_MIN_DX = 60;
	/** Endpoint-only fallback when a busy page cannot sample the flick speed.
	 *  A brisk short drag also commits; a pause counts toward these 350ms.
	 *  Keep the sampled route for later flicks on an unstarved page. */
	const QUICK_SWIPE_MS = 350;
	const LONG_PRESS_MS = 480;
	/** Slide-out, then fold: the row height collapses at FOLD_AT and the
	 *  action runs at COMMIT_AT, once the row is gone. */
	const FOLD_AT = 170;
	const COMMIT_AT = 420;
	/** How long the lanes stay painted while a cancelled row springs back. */
	const LANE_LINGER = 280;
	/** jsdom has no layout; a 320px row stands in for the measured one. */
	const FALLBACK_WIDTH = 320;

	let frameRef = $state<HTMLElement | null>(null);
	let dragX = $state<number | null>(null);
	let lane = $state<'l' | 'r' | null>(null);
	let armed = $state(false);
	let pressing = $state(false);
	/** A finger held long enough to lift a movable row, and has not moved yet. */
	let held = $state(false);
	/** Set while the row slides out and folds: the inner offset, then the fold. */
	let slideX = $state<number | null>(null);
	let foldHeight = $state<number | null>(null);
	let folded = $state(false);

	let pointerId: number | null = null;
	let pointerType = '';
	let startX = 0;
	let startY = 0;
	let startT = 0;
	let axis: 'x' | null = null;
	let rowWidth = FALLBACK_WIDTH;
	let armDistance = swipeArmDistance(FALLBACK_WIDTH, ARM_RATIO);
	let lastX = 0;
	let lastT = 0;
	let velocity = 0;
	let longTimer: ReturnType<typeof setTimeout> | null = null;
	let laneTimer: ReturnType<typeof setTimeout> | null = null;
	let suppressNextClick = false;

	const dragging = $derived(dragX !== null);

	function clearLongPress() {
		if (longTimer) clearTimeout(longTimer);
		longTimer = null;
	}

	/** Set while a mouse button is down on the row. */
	let mousePress: AbortController | null = null;

	/** A finger stays with the row it pressed; a mouse does not, and a quick
	 *  drag can be over another row at its first move. Follow it out there too,
	 *  but only for as long as the press lasts. */
	function followMouse() {
		mousePress = new AbortController();
		const { signal } = mousePress;
		const outside = (handle: (event: PointerEvent) => void) => (event: PointerEvent) => {
			if (!(event.target instanceof Node && frameRef?.contains(event.target))) handle(event);
			if (pointerId === null) mousePress?.abort();
		};
		window.addEventListener('pointermove', outside(handlePointerMove), { signal });
		window.addEventListener('pointerup', outside(finishPointer), { signal });
		window.addEventListener('pointercancel', outside(cancelPointer), { signal });
	}
	onDestroy(() => mousePress?.abort());

	function isControlTarget(target: EventTarget | null): boolean {
		return target instanceof Element && !!target.closest('.hover-acts, .pr-pop, .pr-chip.multi, button, input, a');
	}

	function handlePointerDown(event: PointerEvent) {
		lastPressType = event.pointerType;
		// Any fresh press clears the click guard the last gesture left behind.
		suppressNextClick = false;
		mousePress?.abort();
		if (event.isPrimary === false || event.button !== 0 || isControlTarget(event.target)) return;
		if (slideX !== null) return;
		pointerId = event.pointerId;
		pointerType = event.pointerType;
		startX = lastX = event.clientX;
		startY = event.clientY;
		startT = event.timeStamp;
		lastT = performance.now();
		velocity = 0;
		axis = null;
		rowWidth = frameRef?.offsetWidth || FALLBACK_WIDTH;
		armDistance = swipeArmDistance(rowWidth, ARM_RATIO);
		if (pointerType !== 'mouse') pressing = true;
		else followMouse();
		clearLongPress();
		if (onLongPress) {
			longTimer = setTimeout(reachHold, LONG_PRESS_MS);
		}
	}

	function reachHold() {
		longTimer = null;
		if (pointerId === null || axis) return;
		pressing = false;
		suppressNextClick = true;
		// A finger may go on to move the row, so selection waits for the lift.
		if (movable && pointerType !== 'mouse') {
			held = true;
			navigator.vibrate?.(10);
			return;
		}
		pointerId = null;
		onLongPress?.(session.id);
	}

	/** Hand the pointer to the sidebar, which moves the row from here on. */
	function beginMove(event: PointerEvent) {
		pointerId = null;
		// The click this drag leaves behind must not open the session.
		suppressNextClick = true;
		onMoveStart?.(session.id, event, startY);
		held = false;
	}

	// While a finger holds or moves the row the list must not scroll. Only a
	// listener that was there when the touch began, and is not passive, can say
	// so; rows that never move carry none, and scroll without waiting for it.
	$effect(() => {
		const frame = frameRef;
		if (!frame || !movable) return;
		const hold = (event: TouchEvent) => {
			if ((held || moving) && event.cancelable) event.preventDefault();
		};
		frame.addEventListener('touchmove', hold, { passive: false });
		return () => frame.removeEventListener('touchmove', hold);
	});

	function handlePointerMove(event: PointerEvent) {
		if (pointerId !== event.pointerId) return;
		let dx = event.clientX - startX;
		const dy = event.clientY - startY;
		if (held) {
			if (Math.max(Math.abs(dx), Math.abs(dy)) >= AXIS_LOCK) beginMove(event);
			return;
		}
		if (!axis) {
			if (Math.max(Math.abs(dx), Math.abs(dy)) < AXIS_LOCK) return;
			clearLongPress();
			pressing = false;
			const horizontal = Math.abs(dx) > Math.abs(dy);
			if (!horizontal && pointerType === 'mouse' && movable) {
				beginMove(event);
				return;
			}
			const allowed = dx < 0 || swipe.right !== null;
			if (!horizontal || pointerType === 'mouse' || selecting || !allowed) {
				if (horizontal && pointerType !== 'mouse' && !selecting && !allowed) suppressNextClick = true;
				pointerId = null;
				return;
			}
			axis = 'x';
			if (laneTimer) clearTimeout(laneTimer);
			frameRef?.setPointerCapture?.(event.pointerId);
		}
		event.preventDefault();
		const t = performance.now();
		const elapsed = t - lastT;
		if (elapsed > 0) velocity = (event.clientX - lastX) / elapsed;
		lastX = event.clientX;
		lastT = t;
		// A row with no right-swipe action does not move that way.
		if (swipe.right === null) dx = Math.min(0, dx);
		const lim = armDistance * EASE_PAST_ARM;
		dragX = Math.abs(dx) <= lim ? dx : Math.sign(dx) * (lim + (Math.abs(dx) - lim) * 0.35);
		lane = dx > 0 ? 'l' : dx < 0 ? 'r' : null;
		armed = Math.abs(dx) > armDistance;
	}

	function springBack() {
		dragX = null;
		if (laneTimer) clearTimeout(laneTimer);
		laneTimer = setTimeout(() => {
			laneTimer = null;
			if (dragX === null) {
				lane = null;
				armed = false;
			}
		}, LANE_LINGER);
	}

	function finishPointer(event: PointerEvent) {
		if (pointerId !== event.pointerId) return;
		// A busy page can deliver the lift before the hold's own timer runs. The
		// events carry their real times, so a long hold is never taken for a tap.
		if (
			longTimer && event.timeStamp - startT >= LONG_PRESS_MS &&
			Math.max(Math.abs(event.clientX - startX), Math.abs(event.clientY - startY)) < AXIS_LOCK
		) {
			clearLongPress();
			reachHold();
			if (pointerId === null) return;
		}
		clearLongPress();
		pressing = false;
		pointerId = null;
		if (held) {
			held = false;
			onLongPress?.(session.id);
			return;
		}
		// The lift can differ from the last delivered move (including a reversal).
		// Neither easing the painted row nor missing moves changes these endpoints.
		const dx = event.clientX - startX;
		const dy = event.clientY - startY;
		if (axis === null) {
			// With no decisive move delivered, apply the usual axis/eligibility
			// checks at lift. Never reconsider an axis already locked by a move.
			const horizontal = Math.abs(dx) >= AXIS_LOCK && Math.abs(dx) > Math.abs(dy);
			const allowed = dx < 0 || swipe.right !== null;
			if (!horizontal || pointerType === 'mouse' || selecting || !allowed) return;
			axis = 'x';
		}
		if (axis !== 'x') return;
		axis = null;
		// The click this gesture leaves behind must not open the session.
		suppressNextClick = true;
		const elapsed = event.timeStamp - startT;
		const quick = Math.abs(dx) >= FLICK_MIN_DX && elapsed >= 0 && elapsed <= QUICK_SWIPE_MS;
		const flick = Math.abs(velocity) > FLICK_VELOCITY && Math.abs(dx) > FLICK_MIN_DX;
		if (dx !== 0 && (Math.abs(dx) > armDistance || quick || flick)) {
			if (dx < 0) slideOut(-1, leftAction);
			else {
				// Snooze waits for a time: the row stays put, and the picker opens.
				springBack();
				if (swipe.right) void commitAction(swipe.right);
			}
		} else {
			springBack();
		}
	}

	function cancelPointer(event: PointerEvent) {
		if (pointerId !== event.pointerId) return;
		clearLongPress();
		pressing = false;
		held = false;
		pointerId = null;
		if (axis === 'x') springBack();
		axis = null;
	}

	/** Slide the row off in the swipe direction, fold it shut, then act. The
	 *  timers are NOT cleared on destroy: the action must still run when the
	 *  list re-renders mid-fold. */
	function slideOut(dir: number, action: CardAction) {
		armed = true;
		lane = dir < 0 ? 'r' : 'l';
		dragX = null;
		slideX = dir * rowWidth;
		foldHeight = frameRef?.offsetHeight ?? null;
		setTimeout(() => (folded = true), FOLD_AT);
		setTimeout(async () => {
			await commitAction(action);
			// Still mounted (a failed update rolled back, or this row stays in its
			// group): put it back the way it was.
			slideX = null;
			foldHeight = null;
			folded = false;
			lane = null;
			armed = false;
		}, COMMIT_AT);
	}

	function openCard(event?: MouseEvent) {
		// Only a pointer's own click (detail > 0) can be the one a swipe or
		// long press leaves behind. Pointer capture can send that click to the
		// frame instead, leaving the guard set; keyboard activation (no event)
		// and an assistive-tech click (detail 0) still open the row, and clear it.
		const gestureClick = suppressNextClick && !!event && event.detail > 0;
		suppressNextClick = false;
		if (gestureClick) return;
		// A finger that lands just off the 16 px PR chip still means the chip:
		// touch taps within 44×44 px of it open the list, not the chat.
		if (
			event && !selecting && multiPr && prChipRef &&
			pointerType !== '' && pointerType !== 'mouse' &&
			withinTapTarget(prChipRef.getBoundingClientRect(), event.clientX, event.clientY)
		) {
			togglePrList(event);
			return;
		}
		if (selecting) {
			onSelectToggle?.(session.id);
			return;
		}
		onOpen(session.id);
	}

	/** The pointer of the last press on the row, any button: a browser that
	 *  sends `contextmenu` without a pointer type still says what made it. */
	let lastPressType = '';

	function handleContextMenu(event: MouseEvent) {
		// A browser's own long-press menu would take the touch away.
		if (held) event.preventDefault();
		if (!onContextMenu || selecting || platform.isMobile || slideX !== null) return;
		// A touch or pen long press is the row's own gesture (it starts selection).
		const type = (event as PointerEvent).pointerType || lastPressType;
		if (type === 'touch' || type === 'pen') return;
		event.preventDefault();
		let x = event.clientX;
		let y = event.clientY;
		// The keyboard's menu key carries no cursor point: open under the row.
		if (x === 0 && y === 0 && frameRef) {
			const rect = frameRef.getBoundingClientRect();
			x = rect.left + 16;
			y = rect.bottom;
		}
		onContextMenu(session.id, x, y);
	}

	function handleCardKeydown(event: KeyboardEvent) {
		if (event.target !== event.currentTarget) return;
		if (event.key === 'Enter' || event.key === ' ') {
			event.preventDefault();
			openCard();
		}
	}

	function handleActionClick(event: MouseEvent, action: CardAction) {
		event.stopPropagation();
		void commitAction(action);
	}

	const innerTransform = $derived(
		slideX !== null ? `translateX(${slideX}px)` : dragX !== null ? `translateX(${dragX}px)` : undefined
	);
</script>

<!-- No <svelte:window> here on purpose: with 60+ cards rendered, per-card
     global listeners ran 60+ times per document event (R15). -->
<div
	bind:this={frameRef}
	data-session-card={session.id}
	data-status={status}
	class="scard-frame"
	class:phone
	class:compact
	class:active
	class:selected={selecting && selected}
	class:dragging
	class:armed
	class:pressing
	class:held
	class:moving
	class:aside={shift !== null && !moving}
	class:sliding={slideX !== null}
	class:folded
	style:height={foldHeight === null ? undefined : folded ? '0px' : `${foldHeight}px`}
	style:transform={shift ? `translateY(${shift}px)` : undefined}
	role="group"
	aria-label={`${title} session`}
	onpointerdown={handlePointerDown}
	onpointermove={handlePointerMove}
	onpointerup={finishPointer}
	onpointercancel={cancelPointer}
	oncontextmenu={handleContextMenu}
>
	{#if lane}
		<!-- Lane `l` is uncovered by a right swipe, lane `r` by a left one. -->
		{#if swipe.right === 'snooze'}
			<div class="lane l snooze" aria-hidden="true" class:on={lane === 'l'}>
				<AlarmClock size={20} strokeWidth={2} /><span>Snooze</span>
			</div>
		{/if}
		<div class="lane r toggle" aria-hidden="true" class:on={lane === 'r'}>
			{#if leftAction === 'settle'}
				<span>Settle</span><Check size={20} strokeWidth={2} />
			{:else if leftAction === 'activate' || leftAction === 'unsnooze'}
				<span>Move to Active</span><Undo2 size={20} strokeWidth={2} />
			{/if}
		</div>
	{/if}
	<div
		class="scard"
		class:active
		class:emphasized
		class:compact
		class:fresh
		role="button"
		tabindex={tabStop === false || (roving && focusedControl) ? -1 : 0}
		aria-current={active ? 'true' : undefined}
		aria-pressed={selecting ? selected : undefined}
		aria-keyshortcuts={movable ? 'Alt+ArrowUp Alt+ArrowDown' : undefined}
		onclick={openCard}
		onkeydown={handleCardKeydown}
		style:transform={innerTransform}
	>
		{#snippet stateMark()}
			<span class="lead {leadTone}" aria-hidden="true" title={leadTip}>
				{#if status === 'working'}
					<span class="pip" class:compacting></span>
				{:else if parked}
					<span class="pip held"></span>
				{:else if queued}
					<Clock size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{:else if failed}
					<span class="pip warn failed"></span>
				{:else if attention}
					<span class="pip warn"></span>
				{:else if offline}
					<Unplug size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{:else if stopped}
					<span class="pip stop"></span>
				{:else if stage === 'pr'}
					<GitPullRequest size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{:else if stage === 'merged'}
					<GitMerge size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{:else if stage === 'closed'}
					<GitPullRequestClosed size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{:else if stage === 'dirty'}
					<Diff size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{:else if stage === 'committed'}
					<GitCommitHorizontal size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{:else if stage === 'pushed'}
					<ArrowUpFromLine size={MARK_SIZE} strokeWidth={MARK_STROKE} />
				{/if}
				<!-- An idle row draws nothing but keeps the column. -->
			</span>
		{/snippet}

		{#snippet multiPrChip()}
			<!-- The one control for the PR list: pointer, keyboard and
			     screen readers all use the chip itself. -->
			<button
				bind:this={prChipRef}
				type="button"
				class="st pr pr-chip multi"
				class:open={prListOpen}
				title={`${prText} — show the list`}
				aria-label={prListLabel}
				aria-haspopup="dialog"
				aria-expanded={prListOpen}
				tabindex={innerTabIndex}
				{...controlFocus('pr')}
				onclick={togglePrList}
			>{#each prSummary?.parts ?? [] as part, i (part.state)}{#if i > 0}<span class="sep">{' · '}</span>{/if}<span class:green={part.state === 'open'} class:purple={part.state === 'merged'} class:muted={part.state === 'closed'}>{part.text}</span>{/each}</button>
		{/snippet}

		<!-- The state column. Every row has one, the same width in every lane, so
		     the eye runs straight down it. `.details` says all of this in words. -->
		{#if selecting}
			<span class="check" aria-hidden="true">
				{#if selected}<Check size={12} strokeWidth={3} />{/if}
			</span>
		{:else if !phone}
			{@render stateMark()}
		{/if}

		<span class="body" title={rowTip}>
			<span class="l1">
				<span class="title">{title}</span>
				{#if showTimer && !phone}<span class="timer" title={timerTitle}>{timer}</span>{/if}
			</span>

			<!-- Always here, so a row keeps its height through every state. -->
			<span class="l2">
				{#if phone && marked}{@render stateMark()}{/if}
				<!-- First, and never dropped: what the chat is doing or how it ended. -->
				{#if said}
					<span class="st state {said.tone}" aria-hidden="true">{said.word}</span>
				{/if}
				{#if showPr}
					{#if multiPr}
						{@render multiPrChip()}
					{:else}
						<span class="st pr" aria-hidden="true" class:green={prTone === 'open'} class:purple={prTone === 'merged'} class:muted={prTone === 'closed'}>{prText}</span>
					{/if}
				{/if}
				<!-- Whatever no longer fits drops whole, last first (see .rest). -->
				{#if !phone || hasRest}
					<span class="rest">
						{#if diff}
							<span class="diff" aria-hidden="true"><span class="p">{diff.plus}</span> <span class="m">{diff.minus}</span></span>
						{:else if progressWord}
							<span class="st progress" class:uncommitted={!compact && stage === 'dirty'} aria-hidden="true">{progressWord}</span>
						{/if}
						{#if snoozeText}
							<span class="snooze-until" aria-hidden="true"><AlarmClock size={11} strokeWidth={MARK_STROKE} />{snoozeText}</span>
						{/if}
						{#if whereText}
							<span class="where" aria-hidden="true" style:--where-w={phone ? `${whereText.length}ch` : undefined}>{whereText}</span>
						{:else if workedText}
							<span class="where" aria-hidden="true">{workedText}</span>
						{/if}
						<!-- The clock's dot: last here, so it drops with the fact before it. -->
						{#if phone && showTimer && !snoozeText}<span class="dot" aria-hidden="true">·</span>{/if}
					</span>
				{/if}
				<!-- A snoozed row's wake time takes the clock's place. -->
				{#if phone && showTimer && !snoozeText}<span class="timer" title={timerTitle}>{timer}</span>{/if}
				{#if providerBadge || remote}
					<span class="row-marks">
						<!-- Another worker's chat names it: with several machines, which
						     one is half of what is going on. `.details` reads it out. -->
						{#if remote}
							<span class="worker" aria-hidden="true" title={`On ${device}`}>{device}</span>
						{/if}
						{#if providerBadge}
							<span role="img" aria-label={`Provider: ${providerBadge.name}`} title={providerBadge.name}><ProviderGlyph kind={providerBadge.kind} size={phone ? 14 : 12} /></span>
						{/if}
					</span>
				{/if}
			</span>

			<span class="details sr-only">{rowSpeech}</span>
		</span>
	</div>

	{#if !selecting}
		<!-- Hover actions on a pointer that hovers. On touch they stay in the
		     DOM for assistive tech, visually hidden: the swipe is the gesture. -->
		<span class="hover-acts" aria-label="Session actions">
			{#each hoverActions as action (action)}
				<button
					type="button"
					class="row-action"
					tabindex={controlTabIndex(action)}
					{...controlFocus(action)}
					title={ACTION_META[action].title}
					aria-label={ACTION_META[action].aria}
					onclick={(e) => handleActionClick(e, action)}
				>
					{#if action === 'settle'}
						<Check size={14} strokeWidth={1.75} />
					{:else if action === 'activate'}
						<Undo2 size={14} strokeWidth={1.75} />
					{:else if action === 'snooze'}
						<AlarmClock size={14} strokeWidth={1.75} />
					{:else if action === 'unsnooze'}
						<AlarmClockOff size={14} strokeWidth={1.75} />
					{/if}
				</button>
			{/each}
		</span>
	{/if}
	{#if prListOpen && prSummary && multiPr}
		<SessionPrList
			{prs}
			summary={prSummary}
			anchor={prChipRef}
			returnFocus={prChipRef}
			onClose={() => (prListOpen = false)}
		/>
	{/if}
</div>

<style>
	.scard-frame {
		position: relative;
		width: 100%;
		border-radius: var(--radius-control);
		overflow: hidden;
		/* Vertical scroll stays native; a horizontal drag is the row's own. */
		touch-action: pan-y;
		/* A press here opens, swipes, selects or moves the row, never its text. */
		user-select: none;
		-webkit-user-select: none;
		-webkit-touch-callout: none;
		transition:
			height 260ms cubic-bezier(0.16, 1, 0.3, 1),
			opacity 200ms ease;
	}
	.scard-frame.folded {
		opacity: 0;
	}

	/* ── Moving a row: it floats under the pointer (below the sticky lane
	   header) and the rows it passes step aside ─────────────────────────── */
	.scard-frame.held,
	.scard-frame.moving {
		z-index: 5;
		box-shadow: var(--shadow-m);
	}
	.scard-frame.moving { cursor: grabbing; }
	.scard-frame.moving .scard { cursor: inherit; }
	.scard-frame.held .scard,
	.scard-frame.moving .scard,
	.scard-frame.moving:hover .scard { background: var(--row-selected); }
	.scard-frame.aside { transition: transform 160ms cubic-bezier(0.16, 1, 0.3, 1); }

	/* ── Swipe lanes, painted behind the row while it is dragged ───────── */
	.lane {
		position: absolute;
		inset: 0;
		display: flex;
		align-items: center;
		gap: 9px;
		padding: 0 18px;
		font-size: 13px;
		font-weight: 600;
		opacity: 0;
		transition: background-color 150ms ease, color 150ms ease;
	}
	.lane.on { opacity: 1; }
	/* Position follows the swipe; colour follows the action it commits. */
	.lane.l { justify-content: flex-start; }
	.lane.r { justify-content: flex-end; }
	.lane.toggle {
		background: color-mix(in oklab, var(--primary) 28%, var(--sidebar));
		color: var(--primary);
	}
	.lane.snooze {
		background: color-mix(in oklab, var(--warning) 28%, var(--sidebar));
		color: var(--warning);
	}
	.lane span { opacity: 0.55; transition: opacity 150ms ease; }
	.lane :global(svg) { flex: none; transition: transform 180ms cubic-bezier(0.16, 1, 0.3, 1); }
	.scard-frame.armed .lane.toggle { background: var(--primary); color: var(--primary-foreground); }
	.scard-frame.armed .lane.snooze { background: var(--warning); color: var(--warning-foreground); }
	.scard-frame.armed .lane span { opacity: 1; }
	.scard-frame.armed .lane :global(svg) { transform: scale(1.18); }

	/* ── The row itself ─────────────────────────────────────────────────
	   Opaque, so the lanes never bleed through. Both lines have a fixed height and
	   line two is always rendered, so no status change can move the rows below.
	   Active: 6 + 20 + 17 + 6 = 49, plus the list's 2px gap, a 51px pitch.
	   Settled: 4 + 19 + 16 + 3 = 42, a 44px pitch. */
	.scard {
		position: relative;
		z-index: 1;
		display: grid;
		grid-template-columns: var(--state-col) minmax(0, 1fr);
		column-gap: 6px;
		align-items: start;
		width: 100%;
		padding: 6px 8px;
		border: none;
		border-radius: var(--radius-control);
		background: var(--sidebar);
		color: inherit;
		text-align: left;
		cursor: pointer;
		transition: transform 300ms cubic-bezier(0.16, 1, 0.3, 1), background-color 120ms ease;
		--state-col: 16px;
		--line-1: 20px;
		--line-2: 17px;
	}
	.scard.compact {
		padding: 4px 8px 3px;
		--line-1: 19px;
		--line-2: 16px;
	}
	.scard-frame.dragging .scard { transition: background-color 120ms ease; }
	.scard-frame:hover .scard { background: var(--row-hover); }
	.scard.active,
	.scard-frame:hover .scard.active,
	.scard-frame.pressing .scard { background: var(--row-selected); }
	.scard-frame.pressing .scard { transform: scale(0.985); }
	.scard-frame.selected .scard,
	.scard-frame.selected:hover .scard { background: color-mix(in oklab, var(--primary) 9%, var(--sidebar)); }
	.scard:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	/* Selection checkmark, in the state column, so titles never move. */
	.check {
		display: grid;
		place-items: center;
		width: 16px;
		height: 16px;
		margin-top: calc((var(--line-1) - 16px) / 2);
		border: 1.5px solid var(--border-strong);
		border-radius: 50%;
		color: var(--primary-foreground);
	}
	.scard-frame.selected .check { background: var(--primary); border-color: var(--primary); }

	/* ── State column ─────────────────────────────────────────────────── */
	.lead {
		display: grid;
		place-items: center;
		width: var(--state-col);
		height: var(--line-1);
		color: var(--subtle-foreground);
	}
	.lead :global(svg) { flex: none; }
	.lead.green { color: var(--success); }
	.lead.purple { color: var(--status-merged); }
	.lead.amber { color: var(--warning); }
	.lead.muted { color: var(--subtle-foreground); }
	.lead.live { color: var(--primary); }
	/* A settled row's glyph steps back, leaving the colour to the PR word. Runtime
	   marks do not: a settled row that is somehow running still has to be seen. */
	.scard.compact .lead :global(svg) { opacity: 0.7; }
	/* The runtime marks are solid shapes, so they outweigh the thinner git glyphs.
	   This column is the only place a row says its state, so every mark has its
	   own shape: with motion reduced, or colour hard to tell, they still differ.
	   The pulses move by size rather than fading, so a mark stays at 3:1 against
	   the panel through its whole cycle in both themes.
	   Working: a dot that pulses. */
	.pip {
		width: 8px;
		height: 8px;
		border-radius: 50%;
		background: var(--primary);
		forced-color-adjust: none;
		animation: card-ping 1.8s ease-in-out infinite;
	}
	/* Compacting is working too, so it keeps the colour, but as a flat bar being
	   squeezed, at half the pace. */
	.pip.compacting {
		width: 12px;
		height: 5px;
		border-radius: 3px;
		animation: card-squeeze 3.6s ease-in-out infinite;
	}
	/* Parked: its background work still runs, but no turn is live. Same colour,
	   hollow and still. */
	.pip.held {
		background: transparent;
		box-shadow: inset 0 0 0 1.5px var(--primary);
		animation: none;
	}
	/* Needs you: an amber diamond, calling gently. Permission and question share
	   it; the Needs you lane and the hover title say which. */
	.pip.warn {
		border-radius: 1.5px;
		background: var(--warning);
		transform: rotate(45deg);
		animation: card-pulse 2.4s ease-in-out infinite;
	}
	/* What happened, not something still calling: a cross in the danger colour,
	   held still. */
	.pip.warn.failed {
		width: 10px;
		height: 10px;
		border-radius: 0;
		background: var(--destructive);
		transform: none;
		clip-path: polygon(20% 0, 50% 30%, 80% 0, 100% 20%, 70% 50%, 100% 80%, 80% 100%, 50% 70%, 20% 100%, 0 80%, 30% 50%, 0 20%);
		animation: none;
	}

	/* Stopped: how the last turn ended, with nothing running and nothing asked.
	   A small still square, in the quiet tone. */
	.pip.stop {
		width: 7px;
		height: 7px;
		border-radius: 1.5px;
		background: var(--subtle-foreground);
		animation: none;
	}

	@keyframes card-ping {
		0%, 100% { opacity: 1; transform: scale(1); }
		50% { opacity: 0.8; transform: scale(0.72); }
	}
	@keyframes card-squeeze {
		0%, 100% { opacity: 1; transform: scaleX(1); }
		50% { opacity: 0.8; transform: scaleX(0.62); }
	}
	@keyframes card-pulse {
		0%, 100% { transform: rotate(45deg) scale(1); }
		50% { transform: rotate(45deg) scale(0.82); }
	}

	.body { display: block; min-width: 0; }

	.l1 {
		display: flex;
		align-items: baseline;
		gap: 8px;
		min-width: 0;
		height: var(--line-1);
		line-height: var(--line-1);
	}
	.title {
		flex: 1 1 auto;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 13.5px;
		font-weight: 450;
		color: var(--sidebar-foreground);
	}
	.scard.emphasized .title { font-weight: 500; }
	/* A result nobody has opened yet: a bar down the row's left edge, a heavier
	   title and the "New reply" word, so it never rests on colour alone. */
	.scard.fresh .title { font-weight: 600; }
	.scard.fresh::before {
		content: '';
		position: absolute;
		top: 7px;
		bottom: 7px;
		left: 0;
		width: 2px;
		border-radius: 1px;
		background: var(--primary);
		forced-color-adjust: none;
	}
	/* Settled answers "how did this end", in secondary text. */
	.scard.compact .title {
		font-size: 13px;
		color: var(--sidebar-muted);
		transition: color 120ms ease;
	}
	.scard-frame:hover .scard.compact .title,
	.scard.compact.emphasized .title { color: var(--sidebar-foreground); }

	/* Pinned to the right end of the line; the title gives way first. One tone on
	   every row in every lane: state belongs to the state column, not the clock. */
	.timer {
		flex: none;
		margin-left: auto;
		font-variant-numeric: tabular-nums;
		font-size: var(--fs-label);
		color: var(--subtle-foreground);
		white-space: nowrap;
	}

	/* Line two: one calm line of facts, in the order PR, diff, branch. It never
	   wraps visibly and never shows half a number: the PR always stays, and `.rest` wraps onto a second line its fixed height hides, so a fact
	   that no longer fits disappears whole. */
	.l2 {
		display: flex;
		align-items: flex-start;
		gap: 8px;
		min-width: 0;
		height: var(--line-2);
		font-size: var(--fs-label);
		line-height: var(--line-2);
		white-space: nowrap;
		color: var(--subtle-foreground);
	}
	.rest {
		display: flex;
		flex: 1 1 0;
		flex-wrap: wrap;
		align-content: flex-start;
		align-items: flex-start;
		column-gap: 8px;
		min-width: 0;
		height: var(--line-2);
		overflow: hidden;
	}
	/* Holds the first line, so even the first fact wraps out of sight whole when
	   it does not fit, instead of being cut mid-number. The margin cancels its gap. */
	.rest::before {
		content: '';
		flex: none;
		width: 0;
		height: var(--line-2);
		margin-right: -8px;
	}
	.st {
		flex: none;
		white-space: nowrap;
	}
	/* Always stays, but on a very narrow panel it ends in an ellipsis, not past
	   the row. */
	.st.pr {
		flex: 0 1 auto;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	/* The state word takes its state's tone; a finished or stopped one stays in
	   the line's own quiet tone. */
	.st.state.live { color: var(--primary); }
	.st.state.warn { color: var(--warning); }
	.st.state.danger { color: var(--destructive); }
	.st.state.fresh { color: var(--primary); font-weight: 600; }
	.st.pr.green { color: var(--success); }
	.st.pr.purple { color: var(--status-merged); }
	.st.pr.muted { color: var(--subtle-foreground); }
	.st.progress.uncommitted { color: var(--warning); }
	.diff {
		flex: none;
		font-variant-numeric: tabular-nums;
	}
	.diff .p { color: var(--success); }
	.diff .m { color: var(--destructive); }
	/* The only fact that truncates, and not into a stump. */
	.snooze-until {
		display: inline-flex;
		flex: none;
		align-items: center;
		gap: 3px;
		font-variant-numeric: tabular-nums;
	}
	.where {
		flex: 1 1 0;
		min-width: 56px;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	/* Keep the provider and remote worker marks together under the timer. */
	.row-marks {
		display: inline-flex;
		flex: none;
		align-self: center;
		gap: 4px;
	}
	.row-marks > span { display: inline-flex; }
	.row-marks > .worker {
		display: block;
		max-width: 76px;
		overflow: hidden;
		text-overflow: ellipsis;
	}

	/* Several PRs: each count keeps its state's tone; the chip opens the list.
	   A button that reads as inline text: no box, no font or line-height of its
	   own, so the row keeps its height. */
	.pr-chip.multi {
		cursor: pointer;
		position: relative;
		flex: 0 1 auto;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		margin: 0;
		padding: 0;
		border: 0;
		border-radius: 3px;
		background: none;
		font: inherit;
		line-height: inherit;
		color: inherit;
		text-align: inherit;
		text-transform: none;
		white-space: nowrap;
		appearance: none;
	}
	.pr-chip.multi .green { color: var(--success); }
	.pr-chip.multi .purple { color: var(--status-merged); }
	.pr-chip.multi .muted { color: var(--subtle-foreground); }
	.pr-chip.multi:focus-visible { outline: 2px solid var(--ring); outline-offset: -1px; }
	.pr-chip.multi .sep { color: var(--subtle-foreground); }
	.pr-chip.multi:hover > span:not(.sep),
	.pr-chip.multi.open > span:not(.sep) { text-decoration: underline dotted; text-underline-offset: 2px; }

	/* Phone: no state column, larger type. One height in every lane:
	   7 + 21 + 18 + 6 = 52. */
	.scard-frame.phone .scard,
	.scard-frame.phone .scard.compact {
		grid-template-columns: minmax(0, 1fr);
		column-gap: 10px;
		padding: 7px 12px 6px;
		--line-1: 21px;
		--line-2: 18px;
	}
	.scard-frame.phone .scard:has(> .check) { grid-template-columns: 22px minmax(0, 1fr); }
	.scard-frame.phone .check { width: 22px; height: 22px; margin-top: 8px; }
	.scard-frame.phone .title,
	.scard-frame.phone .scard.compact .title { font-size: 15px; }
	/* The chat on screen: a tone that reads in light too, where the list's own
	   selected tone is only a shade off the panel. */
	.scard-frame.phone .scard.active,
	.scard-frame.phone:hover .scard.active,
	.scard-frame.phone.pressing .scard { background: var(--rail-selected); }
	.scard-frame.phone.selected .scard,
	.scard-frame.phone.selected:hover .scard { background: color-mix(in oklab, var(--primary) 14%, var(--sidebar)); }

	.scard-frame.phone :is(.l2, .rest) { column-gap: 5px; }
	.scard-frame.phone .l2 { font-size: 13px; }
	.scard-frame.phone .l2 > .lead { flex: none; width: 14px; height: var(--line-2); }
	.scard-frame.phone .rest { flex: 0 1 auto; }
	.scard-frame.phone .rest::before { margin-right: -5px; }
	/* As wide as its text, down to a stump that still reads. */
	.scard-frame.phone .where { min-width: min(40px, var(--where-w, 40px)); }
	.scard-frame.phone .timer { margin-left: 0; font-size: inherit; }
	.scard-frame.phone .row-marks { margin-left: auto; padding-left: 4px; }
	/* A dot between facts, drawn by the later one so a dropped fact takes it along. */
	.scard-frame.phone .dot { flex: none; color: var(--subtle-foreground); }
	.scard-frame.phone .st + .st.pr::before,
	.scard-frame.phone .st + .rest > :global(:first-child)::before,
	.scard-frame.phone .rest > :global(* + *:not(.dot))::before,
	.scard-frame.phone .st + .timer::before {
		content: '·';
		margin-right: 5px;
		color: var(--subtle-foreground);
		font-weight: 400;
	}
	/* --warning is a mark's colour; as 13px words it needs more ink. */
	.scard-frame.phone .st.state.warn,
	.scard-frame.phone .st.progress.uncommitted { color: color-mix(in oklab, var(--warning) 62%, var(--foreground)); }
	/* Line two over the open or selected row's tone needs more ink too. */
	.scard-frame.phone:is(.selected, :has(.scard.active)) :is(.l2, .timer, .dot, .row-marks) { color: color-mix(in oklab, var(--subtle-foreground) 60%, var(--foreground)); }
	.scard-frame.phone:is(.selected, :has(.scard.active)) .st.state.danger { color: color-mix(in oklab, var(--destructive) 65%, var(--foreground)); }

	/* ── Hover actions (pointer that hovers) ───────────────────────────── */
	.hover-acts {
		position: absolute;
		top: 0;
		right: 0;
		bottom: 0;
		z-index: 2;
		display: flex;
		align-items: center;
		gap: 0;
		padding: 0 4px 0 18px;
		background: linear-gradient(90deg, transparent, var(--row-hover) 18px);
		opacity: 0;
		transition: opacity 120ms ease;
	}
	.scard-frame:hover .hover-acts,
	.hover-acts:focus-within { opacity: 1; }
	.scard-frame.active .hover-acts {
		background: linear-gradient(90deg, transparent, var(--row-selected) 18px);
	}
	/* A 32px target that never gives way to the row's width. */
	.row-action {
		display: grid;
		flex: none;
		place-items: center;
		width: 32px;
		height: 32px;
		padding: 0;
		border: 0;
		border-radius: 6px;
		background: transparent;
		color: var(--muted-foreground);
		cursor: pointer;
		transition: color 120ms ease, background-color 120ms ease;
	}
	.row-action:hover { background: var(--sidebar-accent-active); color: var(--foreground); }
	.row-action:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	/* Touch: the swipe is the gesture, so the buttons leave the screen but
	   stay for screen readers — and come back while one holds keyboard focus,
	   so focus is never on something unseen. */
	.scard-frame.phone .hover-acts:not(:focus-within),
	.scard-frame.dragging .hover-acts,
	.scard-frame.moving .hover-acts,
	.scard-frame.sliding .hover-acts {
		position: absolute;
		width: 1px;
		height: 1px;
		padding: 0;
		margin: -1px;
		overflow: hidden;
		clip: rect(0 0 0 0);
		white-space: nowrap;
		border: 0;
	}
	@media (hover: none) {
		.hover-acts:not(:focus-within) {
			position: absolute;
			width: 1px;
			height: 1px;
			padding: 0;
			margin: -1px;
			overflow: hidden;
			clip: rect(0 0 0 0);
			white-space: nowrap;
			border: 0;
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.pip,
		.pip.compacting,
		.pip.warn { animation: none; }
		.scard-frame,
		.scard-frame.aside,
		.scard,
		.lane,
		.lane :global(svg),
		.hover-acts { transition: none; }
	}
</style>
