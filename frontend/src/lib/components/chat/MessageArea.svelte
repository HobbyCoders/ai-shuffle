<script lang="ts" module>
	// Reading position per session, kept OUTSIDE the component instance so it
	// survives MessageArea being destroyed and remounted (opening Settings or a
	// full-page panel and coming back). Inside the instance these maps were
	// recreated empty on every mount, so the remount saw "no prior state" and
	// dropped a reader who had scrolled up back at the bottom.
	// Non-reactive so saving a position never triggers effects; capped at 100
	// entries to prevent unbounded growth over long sessions.
	const SCROLL_CACHE_MAX = 100;
	const scrollPositionCache = new Map<string, number>();
	// Whether each session was following the bottom (true) or the reader had
	// scrolled up (false) when it was last on screen.
	const autoScrollCache = new Map<string, boolean>();
	const mountedRangeCache = new Map<string, { start: number; end: number; leadingGap?: number }>();
	// The key of the first mounted row, which names that range when its indices moved.
	const firstRowCache = new Map<string, string>();
	// Rewind can make a real reading offset depend on trailing room. Keep the
	// layout identity, not a pixel height, so a remount computes its own reserve.
	const rewindReadingCache = new Map<string, {
		start: number; end: number; first: string; last: string; width: number; top: number;
	}>();
</script>

<script lang="ts">
	/**
	 * MessageArea - Scrollable message container with smart auto-scroll behavior
	 *
	 * Auto-scroll behavior:
	 * - Scrolls to bottom when user is at/near the bottom and new content arrives
	 * - Pauses when user scrolls up to read older messages
	 * - Resumes when user manually scrolls back to the bottom
	 * - Does NOT force scroll when user is reading older messages, even on new messages
	 *
	 * Scroll persistence:
	 * - Uses a non-reactive Map to avoid triggering effects when storing scroll position
	 * - Scroll position is restored on component mount (not on every tab prop change)
	 * - This prevents scroll jumping when switching between cards
	 */
	import { arrive } from './send-flight';
	import { tick, untrack, onMount, onDestroy, getContext } from 'svelte';
	import { X } from 'lucide-svelte';
	import { derived as derivedStore, get } from 'svelte/store';
	import { landedFromQueue, type QueueHandoffMark } from '$lib/utils/queue-handoff';
	import { activeSession as liveActiveSession, backgroundPermissions } from '$lib/stores/active-session';
	import { notify } from '$lib/stores/notifications';
	import { TRANSCRIPT_PRESENTATION, TRANSCRIPT_ACTIONS, type TranscriptPresentation, type TranscriptActions } from './TranscriptHydrationBoundary.svelte';
	import TranscriptLoadingSkeleton from './TranscriptLoadingSkeleton.svelte';
	import { sessionEphemeralCache } from '$lib/stores/session-cache';
	import { DISCLOSURE_CLOSED, disclosureControl, disclosureEdge, disclosureOpen, disclosureToggle } from './reader-disclosure';
	import { createScrollTopPersist, readLeavingScrollTop } from './scroll-top-persist';
	import { vaultPending } from '$lib/stores/vault';
	import { proseQuestionDismissals, proseQuestionSessions } from '$lib/stores/session/prose-questions';
	import { openProseSetAside, waitingProseSessions } from '$lib/stores/session/prose-waits';
	import { needsYouCount, openSessionNeeds } from '$lib/components/layout/session-card-data';
	import { swarms } from '$lib/stores/swarms';
	import type { SwarmSnapshot } from '$lib/utils/swarm';
	import { forkOfferedSessionHere } from './fork-here';
	import { questionAnswersAt, questionAnswersFor } from './question-answer';
	import { profiles, sessions } from '$lib/stores/app-data.svelte';
	import type { ChatMessage, TodoItem } from '$lib/stores/types';
	import { chatPreferences } from '$lib/stores/chatPreferences.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { STREAM_DEBUG } from '$lib/utils/debug-log';
	import UserMessage from './UserMessage.svelte';
	import { agentDelivery, agentSender, agentSenderNames } from '$lib/utils/agent-delivery';
	import { launchRows } from '$lib/utils/background-work';
	import { createAgentMessageProjection } from '$lib/utils/agent-message-projection';
	import { createNotSentHold, createNotSentRowsArrival, createStopBubbleHold, restingOnNotSentRows, restingOnNotSentTurn, stopPressedOn, stopRecoveryAppliesToTurn, withHeldBubbles } from '$lib/utils/not-sent-hold';
	import AgentMessage from './AgentMessage.svelte';
	import { clearOfActions } from './clear-of-actions';
	import AssistantMessage from './AssistantMessage.svelte';
	import TurnActivity, { compactionVisible, THINKING_FRESH_MS } from './TurnActivity.svelte';
	import { createThoughts } from './thoughts.svelte';
	import { createTurnClock } from './turn-clock';
	import TurnNavigator from './TurnNavigator.svelte';
	import { liveThought, streamingAnchorId, workingLineShown, shouldRenderAssistantText } from '$lib/stores/session/gap-indicator';
	import { visibleTurnError } from '$lib/stores/session/turn-error-banner';
	import {
		JUMP_TO_LATEST_DELAY_MS,
		MIN_TRANSCRIPT_TAIL_RESERVE,
		distanceFromBottom,
		isNearBottom,
		isFindKey,
		isReaderScrollUp,
		isScrollUpKey,
		isUserScrollUpGesture,
		nextStickToBottom,
		promptRestOffset,
		readingAnchorOf,
		resolveAnchoredRevealDelta,
		resolveAnchoredTailReserve,
		resolveCurrentTurnAnchorScrollTop,
		resolveDisclosureScrollTop,
		resolveReadingAnchorDelta,
		type ReadingAnchor,
		shouldAutoScrollOnChange,
		shouldFollowLatestTurnOnSettle,
		shouldShowJumpToLatest,
		type ScrollMetrics,
		createQueuedPromptTracker,
	} from '$lib/stores/session/auto-scroll';
	import ToolUseMessage from './ToolUseMessage.svelte';
	import HandoffCard from './HandoffCard.svelte';
	import GenerationChoiceCard from './GenerationChoiceCard.svelte';
	import GenerationSavedChoice from './GenerationSavedChoice.svelte';
	import { chooseResult, rememberedResult } from '$lib/utils/generation-choice';
	import { shownPage } from '$lib/utils/shown-page';
	import HtmlPreview from './HtmlPreview.svelte';
	import { EMPTY_HANDOFFS, settleByOwner } from '$lib/utils/handoff-episodes';
	import { handoffPending, pollHandoffPending, refreshHandoffPending } from '$lib/stores/handoff-pending';
	import { HANDOFF_PROGRESS_POLL_MS, progressForEpisode } from '$lib/utils/handoff-progress';
	import WorkLogGroup from './WorkLogGroup.svelte';
	import TurnSpeaker from './TurnSpeaker.svelte';
	import ChatHead from '$lib/components/layout/ChatHead.svelte';
	import { CHAT_FRAME, type ChatFrame } from '$lib/components/layout/chat-frame.svelte';
	import {
		createTranscriptModelBuilder,
		createLatestTurnKeyTracker,
		hasLinkedSubagent as hasLinkedSubagentIn,
		latestTurnKey,
		type DisplayItem,
		type TranscriptModel
	} from '$lib/utils/work-log';
	import { createSettleHold, createTurnHandoffHold } from '$lib/utils/settle-hold';
	import {
		createTranscriptWindow,
		selectedRowRange,
		dominantReadingIndex,
		jumpTargetMounted,
		transcriptItemCost,
		TRANSCRIPT_CONTENT_BUDGET,
		pagingLead,
		rowsAround,
		classifyTurnEntry,
		settleSkippedTurns,
		turnTopsFromVisibility,
		type TranscriptRange,
		type TurnVisibility
	} from './transcript-window';
	import { beforeTranscriptCovered, exposedReadingViewport } from './transcript-reading-area';
	import { classifyTranscriptRender } from '$lib/components/layout/chat-empty-state';
	import { pendingDeepLink, deepLinkLoading } from '$lib/stores/pending-deep-link';
	import { READER_JUMP_UP } from '$lib/utils/transcript-reveal';
	import { pendingFocus, agentPostCard, focusAgentPost, type PendingFocus } from '$lib/stores/deep-link-focus';
	import { applyPerformanceProfile } from '$lib/utils/perf-profile';
	import {
		createTurnNavigationSignature,
		deriveUserTurnNavigationItems,
		isNavigableUserTurn,
		resolveCurrentTurnIndex,
		turnAnchorId,
		needsYouTurnIds
	} from '$lib/utils/transcript-navigation';
	import { getModelLabel } from '$lib/constants/models.svelte';
	import SystemMessageGroup from './SystemMessageGroup.svelte';
	import ThinkingBlock from './ThinkingBlock.svelte';
	import CommandMessage from './CommandMessage.svelte';
	// tool_result messages are always merged into tool_use messages to prevent
	// flickering during streaming, so they have no component of their own.
	import SystemMessage from '$lib/components/SystemMessage.svelte';
	import AgentPostCard from './AgentPostCard.svelte';
	import { isAgentPost } from '$lib/utils/agent-post';
	import SubagentMessage from '$lib/components/SubagentMessage.svelte';
	import TeamMemberMessage from '$lib/components/TeamMemberMessage.svelte';
	import TodoList from '$lib/components/TodoList.svelte';
	import PlanDisplay from '$lib/components/PlanDisplay.svelte';
	import NotesList from '$lib/components/NotesList.svelte';
	import { notesFromToolMessage } from '$lib/utils/note-tool';
	import { UI_MOUNT } from '$lib/utils/ui-signature';
	import { callStatus, runningToolName } from '$lib/utils/tool-preview';
	import { steerOutcome } from '$lib/utils/steer-outcome';
	import MediaLightbox from './MediaLightbox.svelte';
	import PendingMessages from './PendingMessages.svelte';
	import PendingStatusAnnouncer from './PendingStatusAnnouncer.svelte';
	import RunningTasksList from './RunningTasksList.svelte';
	import {
		approvalCardData,
		currentAssistantQuestion,
		isApprovalCard,
		isApprovalOutcome
	} from '$lib/utils/assistant-confirm';
	import ApprovalRequestCard from './ApprovalRequestCard.svelte';
	import ApprovalOutcome from './ApprovalOutcome.svelte';

	// Only this subtree can read a frozen outgoing transcript. Mutations and
	// persistence still address the real incoming session below.
	const activeSession = getContext<TranscriptPresentation>(TRANSCRIPT_PRESENTATION) ?? liveActiveSession;
	const transcriptActions = getContext<TranscriptActions>(TRANSCRIPT_ACTIONS);
	/** The desktop chat has no bar: its title starts the transcript, and small
	 *  things lie over the transcript's top edge (chat-frame.svelte.ts). */
	const chatFrame = getContext<ChatFrame | undefined>(CHAT_FRAME);
	const framed = $derived(!!chatFrame?.active);

	/** Exhaustive keyed identity for every presentation-model variant. */
	function displayItemKey(item: DisplayItem): string {
		switch (item.kind) {
			case 'message':
				return `message-${item.message.id || item.index}`;
			case 'system_group':
				return `system-group-${item.messages[0]?.id || item.indices[0] || 0}`;
			case 'work_log':
				return item.key;
		}
	}

	function evictOldest(map: Map<string, unknown>, max: number) {
		if (map.size <= max) return;
		const it = map.keys();
		let excess = map.size - max;
		while (excess-- > 0) {
			const { value, done } = it.next();
			if (done) break;
			map.delete(value);
		}
	}

	/**
	 * Finish a rewind the server has done. The transcript is the feed's: it folds
	 * the appended `transcript.rewound` like any other event, so this only hands
	 * back what the event log does not carry.
	 * @param warning - Optional warning message for partial success (e.g., file restore failed)
	 */
	function handleRewindComplete(warning?: string, rewoundPrompt?: string, uploadPaths?: string[], unsentRestored = false, uploadReferences?: import('$lib/api/rewind').UploadReference[]) {
		// A partial success says so only in this answer, and the feed's next fold
		// replaces the store's rows, so it cannot be a transcript row.
		if (warning) {
			notify.banner(warning, { severity: 'warning', persist: true, duration_ms: 12000 });
		}

		// A rewind to a user message removed that very message — queue its text
		// so ChatInput refills the composer, letting the user edit or resend what
		// they rewound away.
		if (rewoundPrompt || uploadPaths?.length) {
			liveActiveSession.setPendingRestorePrompt(rewoundPrompt ?? '', uploadPaths, uploadReferences);
		}

		// Giving back a not-sent row changes no other message: its own feed event
		// removes the row, so the transcript stays on screen.
		if (unsentRestored) return;

		// The event was appended before this answer. Usually the feed already
		// folded it; a half-open feed would not until its stall watchdog fires.
		liveActiveSession.catchUpTranscript();
	}

	// Capture the originating session when the callback is handed to a row, not
	// when an async rewind later completes against a possibly different target.
	function rewindCompleteFor(sessionId: string | null | undefined) {
		return (warning?: string, prompt?: string, uploads?: string[], unsentRestored?: boolean, references?: import('$lib/api/rewind').UploadReference[]) => {
			if (!sessionId || get(liveActiveSession).sessionId !== sessionId) return;
			handleRewindComplete(warning, prompt, uploads, unsentRestored, references);
		};
	}

	let containerRef = $state<HTMLDivElement | null>(null);
	let shouldAutoScroll = $state(true); // Start with auto-scroll enabled
	// Counter (not boolean) to handle overlapping programmatic scrolls correctly.
	// Multiple concurrent scrollToBottom() calls (ResizeObserver + content effect +
	// scrollToBottomUntilStable) each increment on entry and decrement after double-RAF.
	// handleScroll ignores events while any programmatic scroll is in-flight.
	let programmaticScrollDepth = 0;
	let pendingReadingRestore: { container: HTMLElement; version: number; top: number } | null = null;
	let isMounted = $state(false);
	let scrollRafPending = false; // Throttle scroll handler to one per frame
	let lastKnownScrollTop = 0; // For scroll-direction detection
	// Full metrics from the previous handled scroll event — fed to the pure
	// nextStickToBottom() so it can measure scroll direction against the same
	// geometry the user actually saw.
	let lastScrollMetrics: ScrollMetrics | null = null;
	/** A clamp whose place the anchor's maintenance is about to restore. */
	let clampToRestore: ScrollMetrics | null = null;
	// Set on session switch — ensures scroll-to-bottom fires after messages load,
	// even if intermediate DOM changes set shouldAutoScroll to false.
	let pendingScrollToBottom = false;
	// Content-driven scroll settle (replaces the old 50 ms polling loop, S11).
	let settleObserver: ResizeObserver | null = null;
	let settleIdleTimer: ReturnType<typeof setTimeout> | null = null;
	let settleDeadline = 0;
	/** Quiet period after the last height change before the settle gives up. */
	const SETTLE_IDLE_MS = 400;
	/** Hard ceiling — a transcript that never stops growing must not pin forever. */
	const SETTLE_MAX_MS = 3000;
	/** The message column: what actually changes height while content renders. */
	let chatColumnRef = $state<HTMLDivElement | null>(null);

	// Reader recovery affordance. Away-from-end waits briefly before appearing so
	// session switches and layout settles never flash a transient button.
	let showJumpToLatest = $state(false);
	let jumpRevealTimer: ReturnType<typeof setTimeout> | null = null;

	// Non-virtualized current-turn anchoring. The spacer grows only for the latest
	// sent turn, then shrinks one-for-one beneath the response as it fills the view.
	let tailSpacerRef = $state<HTMLDivElement | null>(null);
	let tailControlsRef = $state<HTMLDivElement | null>(null);
	let tailErrorRef = $state<HTMLDivElement | null>(null);
	let tailErrorOffsetPx = $state(0);
	// The offset the error took the slot over with (kept while it leaves the
	// banner readable; see queueSlotExtent), and the slot width the current
	// offset was measured at.
	let tailErrorBaselinePx = 0, tailErrorWidthPx = 0;
	let tailQueueSlotPx = $state(0);
	// The slot a queue handoff is holding (0: none); see the effect after pendingMessages.
	let handoffSlotPx = $state(0);
	// The held slot's blank above its bubbles that no reserve counts (queueSlotExtent).
	let handoffPainted = false, heldBlankPx = 0, handoffHold = 0;
	let presentedTailError: string | null = null;
	// The banner a failed turn raised steps aside while its own transcript error
	// row says the same words (#1341); one with an action (Fork here) stays.
	const bannerError = $derived(visibleTurnError($activeSession));
	let followedViewportEnd = 0;
	// The prose end the floor was captured over (see readingFloorReserve).
	let followedProseEnd = 0;
	let followedFloorContext: { sessionId: string | null } | null = null;
	let currentTurnAnchorId: string | null = null;
	let tailReservePx = $state(MIN_TRANSCRIPT_TAIL_RESERVE);
	let anchorMaintenanceRaf: number | null = null;
	// The prompt whose first placement the pending frame still owes (#1321).
	let anchorPlacementOwedFor: string | null = null;
	// Passive reserve for the LATEST user turn once the sent-turn anchor has
	// released. Without it the deepest possible scroll bottoms out right after
	// the last response, so a short final response can never bring its prompt to
	// the viewport top — scroll-to-bottom AND timeline navigation to the newest
	// tick both fall short. Mirrors the anchored-turn reserve; recomputed from
	// live geometry so it shrinks back as content grows.
	let latestTurnTailPx = $state(MIN_TRANSCRIPT_TAIL_RESERVE);

	/**
	 * Scroll to the bottom and KEEP it there until the transcript stops growing.
	 *
	 * Large messages (tables, code blocks, images) take several frames to lay
	 * out, so one scrollToBottom() lands short. This used to be a 50 ms interval
	 * running for up to 3 s, reading `scrollHeight` and writing `scrollTop` on
	 * every tick — a forced layout 20×/s, fired twice per session switch (once
	 * against an EMPTY container, before history had even arrived). See
	 * PERFORMANCE_REVIEW §3.1 S11.
	 *
	 * Now it is event-driven: a ResizeObserver on the message column re-pins
	 * exactly when the content actually changes height, and the settle ends
	 * after a quiet period (or the 3 s ceiling). No polling, no speculative
	 * layout reads.
	 */
	function scrollToBottomUntilStable() {
		if (!containerRef || (!shouldAutoScroll && !pendingScrollToBottom)) return;
		stopScrollSettle();
		scrollToBottom();

		const content = chatColumnRef;
		if (!content || typeof ResizeObserver === 'undefined') {
			// No column mounted yet (or no ResizeObserver): one deferred re-pin.
			requestAnimationFrame(() => requestAnimationFrame(() => {
				if (shouldAutoScroll || pendingScrollToBottom) scrollToBottom();
			}));
			return;
		}

		settleDeadline = Date.now() + SETTLE_MAX_MS;
		// eslint-disable-next-line no-console
		if (STREAM_DEBUG) console.log(`[AS] settle START SH=${containerRef.scrollHeight} ST=${containerRef.scrollTop} msgLen=${$activeSession.messages.length}`);
		settleObserver = new ResizeObserver(() => {
			if (!containerRef || Date.now() > settleDeadline) {
				stopScrollSettle();
				return;
			}
			// The reader took over (wheel/touch/scrollbar): stop fighting them.
			if (!shouldAutoScroll && !pendingScrollToBottom) {
				stopScrollSettle();
				return;
			}
			scrollToBottom();
			armSettleIdleTimer();
		});
		// border-box: the reserve is the column's padding, and the opening scroll
		// owes its room as much as it does a late row.
		settleObserver.observe(content, { box: 'border-box' });
		armSettleIdleTimer();
	}

	/** End the settle once the column has been quiet for SETTLE_IDLE_MS. */
	function armSettleIdleTimer() {
		if (settleIdleTimer) clearTimeout(settleIdleTimer);
		settleIdleTimer = setTimeout(() => {
			settleIdleTimer = null;
			// eslint-disable-next-line no-console
			if (STREAM_DEBUG) console.log(`[AS] settle DONE SH=${containerRef?.scrollHeight} ST=${containerRef?.scrollTop}`);
			stopScrollSettle();
		}, SETTLE_IDLE_MS);
	}

	function stopScrollSettle() {
		if (settleObserver) {
			settleObserver.disconnect();
			settleObserver = null;
		}
		if (settleIdleTimer) {
			clearTimeout(settleIdleTimer);
			settleIdleTimer = null;
		}
	}

	// Row props read this, never the store directly (#1282). Every streaming fold
	// publishes a new `$activeSession` object; a row prop written as
	// `$activeSession.sessionId` re-runs that prop's consumers in EVERY mounted row
	// on every fold (each AssistantMessage re-routes its rendered HTML, each user
	// row re-evaluates its actions). A store derived from it emits only when the id
	// itself changes, so a fold does not even mark the rows for a recheck.
	const activeSessionIdStore = derivedStore(activeSession, ($session) => $session.sessionId);
	const activeSessionId = $derived($activeSessionIdStore);
	const presentedRewindComplete = $derived(rewindCompleteFor(activeSessionId));

	// Current profile for message settings (uses current UI selection)
	const currentProfile = $derived($profiles.find(p => p.id === $activeSession.profile));
	const hasPartialMessages = $derived(currentProfile?.config?.include_partial_messages !== false);

	// Session profile for fallback display (legacy messages without profileId)
	// Falls back to current profile for new sessions before first message is sent
	const sessionProfile = $derived($profiles.find(p => p.id === ($activeSession.sessionProfileId || $activeSession.profile)));

	/**
	 * Get the profile name for a specific message.
	 * Prioritizes the message's own profileId, then falls back to session profile.
	 * This enables per-query profile tracking while supporting legacy messages.
	 */
	function getProfileName(message: ChatMessage): string {
		// First check if the message has its own profileId
		if (message.profileId) {
			const profile = $profiles.find(p => p.id === message.profileId);
			if (profile) return profile.name;
		}
		// Fallback to session profile for legacy messages
		return sessionProfile?.name ?? 'Assistant';
	}

	/**
	 * Display name for the model that produced a message.
	 *
	 * The reducer stamps `metadata.model` on a closed assistant message when the
	 * turn's event carried one; that is the only per-message model attribution
	 * that exists, so messages without it fall back to the profile name (which
	 * IS per-message, via profileId).
	 */
	function getModelDisplayName(message: ChatMessage): string | null {
		const model = (message.metadata as Record<string, unknown> | undefined)?.model;
		if (typeof model !== 'string' || !model) return null;
		return getModelLabel(model);
	}

	// Chat preferences (reactive via .current getter)
	const chatPrefs = $derived(chatPreferences.current);

	// Find the message that owns the single streaming indicator/cursor — only
	// that one shows the bouncing dots, otherwise a row of them appears after
	// every tool call. Trailing EMPTY streaming assistant-text (the turn-start
	// synthetic phantom, re-appended by the WS-merge) is skipped so it can't
	// steal the anchor from a real streaming message; with no real streaming
	// message it returns -1, letting the phantom render invisibly and the bottom
	// working line say it. See gap-indicator.ts, and streamingAnchor below.

	// Show the streaming indicator at the bottom of the conversation whenever the
	// turn is still active (isStreaming) but nothing else is currently signaling
	// activity — the dead air after a completed tool call and before the next
	// assistant message, where the model is thinking/generating the next tool_use
	// and the chat otherwise looks frozen for many seconds. A trailing empty
	// streaming synthetic is treated as transparent so it can't suppress this.
	// Background tasks do NOT gate the dots — the main turn streams concurrently
	// with running tasks, which have their own "Running N task" panel. See
	// gap-indicator.ts for the full contract + tests.
	// The oldest approval an older version asked in words and is still waiting
	// (assistant_confirm). Its card sits in the
	// transcript where it was raised, keyed by request id (#483); this only
	// marks which card is the one being asked.
	// Rows Stop just wrote stay bubbles until the stopped turn settles.
	const notSentRows = createNotSentHold();
	// Stop's confirmation timeout ends the wait without a turn id change, for good:
	// a later event raises isStreaming again, and the words must not go back to a
	// bubble with no restore controls.
	const stopRecovery = $derived(
		stopRecoveryAppliesToTurn(
			$activeSession.stopTimedOutTurnId,
			$activeSession.liveTurnId
		)
	);
	const holdingTurnId = $derived(
		$activeSession.isStreaming && !stopRecovery
			? $activeSession.liveTurnId
			: null
	);
	let notSentRecoveryClock = $state(0);
	const notSentHold = $derived(notSentRows(
		$activeSession.messages,
		holdingTurnId,
		stopRecovery ? [] : $activeSession.queuedMessages ?? [],
		!stopRecovery && ($activeSession.activeTasks ?? []).some(task => task.status === 'running'),
		Math.max(notSentRecoveryClock, Date.now())
	));
	$effect(() => {
		const deadline = notSentHold.recoverAt;
		if (deadline === undefined) return;
		const timer = setTimeout(() => { notSentRecoveryClock = deadline; }, Math.max(0, deadline - Date.now()));
		return () => clearTimeout(timer);
	});

	const assistantQuestion = $derived(currentAssistantQuestion($activeSession.pendingPermissions ?? []));
	const activeApprovalId = $derived(assistantQuestion?.request.request_id ?? null);

	/** The inline tasks list is on screen: its rule is the line under the turn. */
	let tasksListShown = $state(false);
	const showWorkingLine = $derived(
		workingLineShown(notSentHold.messages, $activeSession.isStreaming, !!assistantQuestion)
	);

	// Launch tool_use ids of background tasks the registry reports as currently
	// running (from the /live `activeTasks`). Passed to <SubagentMessage> so a
	// card whose `toolId` matches a running task is forced to the spinner even
	// when the server-supplied agentStatus is stale (e.g. fresh loads of parked
	// sessions). See utils/subagent-status.ts.
	const runningToolIds = $derived(
		new Set(
			($activeSession.activeTasks ?? [])
				.filter(t => t.status === 'running' && t.toolUseId)
				.map(t => t.toolUseId as string)
		)
	);

	// Worker task names for attributed agent messages, keyed by session id.
	const agentNames = $derived(agentSenderNames(launchRows($activeSession), $activeSession.activeTasks ?? []));

	// --- Transcript grouping ---
	// The turn-aware work-log builder lives in $lib/utils/work-log so it can be
	// reasoned about (and tested) without a DOM. This component only decides
	// which component each surviving message becomes.

	const rawLatestTurnUnsettled = $derived(
		$activeSession.isStreaming ||
		Boolean($activeSession.liveTurnId) ||
		($activeSession.activeTasks ?? []).some((task) => task.status === 'running') ||
		($activeSession.pendingPermissions ?? []).length > 0 ||
		($activeSession.pendingQuestions ?? []).some(question => !question.nonblocking)
	);
	// The raw signals drop for a moment between turn.completed and turn.parked,
	// and between a parked turn's last task finishing and its wake turn starting.
	// Folding on that blip collapsed the whole turn and popped it back open; the
	// hold keeps the turn as shown unless it stays settled (see settle-hold.ts).
	let settleHoldTick = $state(0);
	const settleHold = createSettleHold(() => settleHoldTick++);
	onDestroy(() => settleHold.dispose());
	const latestTurnUnsettled = $derived.by(() => {
		void settleHoldTick;
		return settleHold.update({
			sessionId: $activeSession.sessionId,
			unsettled: rawLatestTurnUnsettled,
			parked: $activeSession.turnParked === true
		});
	});
	// That hold covers only the latest turn. A send during it opens a newer turn;
	// the turn it interrupted keeps the rest of its hold rather than folding at once.
	let handoffTick = $state(0);
	const turnHandoff = createTurnHandoffHold(() => handoffTick++);
	onDestroy(() => turnHandoff.dispose());
	// The store emits on every stream delta; the tracker answers a repeated
	// array at once and a streaming fold from the rows near the tail (#1282).
	const latestTurnKeyOf = createLatestTurnKeyTracker();
	const heldTurnKeys = $derived.by(() => {
		void handoffTick;
		return turnHandoff.update({
			sessionId: $activeSession.sessionId,
			latestTurnKey: latestTurnKeyOf($activeSession.messages),
			unsettled: latestTurnUnsettled,
			parked: $activeSession.turnParked === true,
			// The stopped turn keeps its steps while its "Not sent" rows wait below, until
			// a newer turn opens under them, an agent's wake included (#1147).
			pinned: restingOnNotSentTurn(notSentHold.messages)
		});
	});

	// Memoize the grouped display list by message and lifecycle identity.
	// The active-session store emits a fresh state object on every SSE stream
	// delta (the reducer coalesces deltas into `messages` via rAF). Many of
	// those emissions do NOT change the `messages` array reference — yet without
	// this guard the derived rebuilt the entire O(N) grouped list and returned a
	// new array each time, forcing the {#each} to re-diff every message. That
	// made streaming get progressively choppier as a session grew. A plain
	// object (not $state) avoids Svelte 5 compiling these into reactive signals
	// inside the derived.
	const _displayCache: { messages: ChatMessage[] | null; sessionId?: string | null; swarms?: Record<string, SwarmSnapshot>; isStreaming: boolean; latestTurnUnsettled: boolean; runningToolKey: string; heldTurnKeys: ReadonlySet<string> | null; groupingEnabled: boolean; thinkingShown: boolean; model: TranscriptModel } =
		{
			messages: null,
			isStreaming: false,
			latestTurnUnsettled: false,
			runningToolKey: '',
			heldTurnKeys: null,
			groupingEnabled: true,
			thinkingShown: true,
			model: {
				items: [],
				rewindEligible: [],
				subagentToolIds: new Set<string>(),
				itemIndexByTurnId: new Map<string, number>(),
				lastAssistantMetadata: null,
				latestUserTurnId: null,
				midTurnUserIds: new Set<string>(),
				handoffs: EMPTY_HANDOFFS
			}
		};

	const buildTranscript = createTranscriptModelBuilder();
	const agentMessageProjection = createAgentMessageProjection();
	const projectedMessages = $derived(agentMessageProjection.update({
		sessionId: $activeSession.sessionId,
		messages: notSentHold.messages,
		pendingPeerMessages: $activeSession.pendingPeerMessages ?? [],
		cancelledTurnIds: $activeSession.cancelledPeerTurnIds,
		sessionActive: rawLatestTurnUnsettled && $activeSession.turnParked !== true
	}));
	// Found in the array the transcript renders: rows Stop holds back shift the store's indexes.
	const streamingAnchor = $derived(streamingAnchorId(projectedMessages));

	const transcript: TranscriptModel = $derived.by(() => {
		const messages = projectedMessages;
		const sessionId = $activeSession.sessionId;
		const sessionSwarms = $swarms.bySession[sessionId ?? ''];
		const isStreamingNow = $activeSession.isStreaming;
		const latestIsUnsettled = latestTurnUnsettled;
		// A turn whose background work is still running stays unsettled even once
		// a later turn opened (a send or a wake must not fold it). Keyed by value:
		// every /live poll hands over a fresh task list.
		const runningIds = runningToolIds;
		const runningToolKey = [...runningIds].sort().join('\0');
		// Same instance until a hand-off starts or ends (see settle-hold.ts).
		const heldKeys = heldTurnKeys;
		// When grouping is off, groupable tools fall through to the plain
		// single-message path (system grouping is unaffected by this toggle).
		const groupingEnabled = chatPrefs?.groupToolCalls !== false;
		const thinkingShown = chatPrefs?.showThinkingBlocks !== false;
		if (
			messages === _displayCache.messages
			&& sessionId === _displayCache.sessionId
			&& sessionSwarms === _displayCache.swarms
			&& isStreamingNow === _displayCache.isStreaming
			&& latestIsUnsettled === _displayCache.latestTurnUnsettled
			&& runningToolKey === _displayCache.runningToolKey
			&& heldKeys === _displayCache.heldTurnKeys
			&& groupingEnabled === _displayCache.groupingEnabled
			&& thinkingShown === _displayCache.thinkingShown
		) {
			// Same message identities (e.g. a WS-delta-only update) — reuse the
			// cached model so downstream {#each} skips re-diffing.
			return _displayCache.model;
		}
		// Diagnostic: log when displayItems re-evaluates after streaming ends
		if (STREAM_DEBUG && !isStreamingNow && messages.length > 0) {
			const aTexts = messages.filter((m: ChatMessage) => m.role === 'assistant' && m.type === 'text');
			const hasStrmMsg = messages.some((m: ChatMessage) => m.streaming);
			console.debug(`[displayItems] re-eval: ${messages.length} msgs, streaming=${isStreamingNow}, hasStreamingMsg=${hasStrmMsg}, aTexts=${aTexts.length} [${aTexts.map((m: ChatMessage) => `len=${(m.content||'').length}`).join(',')}]`);
		}

		const model = buildTranscript(messages, {
			isStreaming: isStreamingNow,
			latestTurnUnsettled: latestIsUnsettled,
			runningToolIds: runningIds,
			heldTurnKeys: heldKeys,
			sessionId,
			swarms: Object.values(sessionSwarms ?? {}),
			groupingEnabled,
			thinkingShown
		});

		_displayCache.messages = messages;
		_displayCache.sessionId = sessionId;
		_displayCache.swarms = sessionSwarms;
		_displayCache.isStreaming = isStreamingNow;
		_displayCache.latestTurnUnsettled = latestIsUnsettled;
		_displayCache.runningToolKey = runningToolKey;
		_displayCache.heldTurnKeys = heldKeys;
		_displayCache.groupingEnabled = groupingEnabled;
		_displayCache.thinkingShown = thinkingShown;
		_displayCache.model = model;
		return model;
	});

	// One presentation model for every chat, the assistant's home included
	// (transcript-organization spec §10.5): no second fold path.
	const displayItems: DisplayItem[] = $derived(transcript.items);
	const itemIndexByTurnId: ReadonlyMap<string, number> = $derived(transcript.itemIndexByTurnId);
	// Per-row reads go through these rather than `transcript` (#1282). The
	// streaming fast path in createTranscriptModelBuilder keeps both arrays by
	// identity while only the tail text grows, so these deriveds do not notify and
	// historic user rows are not re-evaluated on every streaming fold.
	const rewindEligible = $derived(transcript.rewindEligible);
	const midTurnUserIds = $derived(transcript.midTurnUserIds);
	// Question steps whose question is still open in the tray.
	const awaitingQuestionToolIds = $derived(new Set(
		($activeSession.pendingQuestions ?? []).map((q) => q.tool_use_id).filter((id): id is string => !!id)
	));

	// What this column should DRAW right now (PERFORMANCE_REVIEW §3.1 S3).
	// ChatView already suppresses its own hero while history loads, but the
	// message column it renders instead contains this component — whose empty
	// branch keyed purely on `messages.length === 0` and so flashed the full
	// "Start a Conversation" hero on EVERY session switch, indistinguishable
	// from a brand-new chat, before the incoming transcript popped in. The
	// loading window now draws a transcript-shaped skeleton; a genuinely empty
	// session still gets the real hero.
	const transcriptRender = $derived(
		classifyTranscriptRender({
			sessionId: $activeSession.sessionId,
			// An empty recipient can still have a peer waiting for its first turn.
			messageCount: $activeSession.messages.length + ($activeSession.pendingPeerMessages?.length ?? 0),
			isRestoringSession: $activeSession.isRestoringSession,
			isLoadingSession: $activeSession.isLoadingSession || deepLinkLoading($pendingDeepLink, $activeSession.sessionId),
			historyStalled: !!$activeSession.historyStall
		})
	);

	/** True when a Task/Agent tool row already has a SubagentMessage rendering it. */
	function hasLinkedSubagent(toolId: string | undefined | null): boolean {
		return hasLinkedSubagentIn(transcript, toolId);
	}

	// Transcript-local navigation: one stable anchor per turn (its opening prompt). The left
	// timeline is only mounted when it can move somewhere (two or more turns).
	//
	// deriveUserTurnNavigationItems() normalises and previews every prompt
	// (several regexes per turn) and returns a fresh array. Running that on each
	// streaming fold re-rendered the whole rail 60×/s for a list that only
	// changes when a prompt is added. So a cheap identity signature — turn ids
	// plus prompt lengths, no regex — gates the real derivation AND keeps the
	// array reference stable, which is what stops TurnNavigator re-rendering.
	const _navCache: { signature: string; items: ReturnType<typeof deriveUserTurnNavigationItems> } = {
		signature: '\u0000uninitialised',
		items: []
	};

	// The turn id in it decides whether a prompt opens a turn or was steered
	// into one, and it changes when the server reconciles a send. Incremental:
	// a streaming fold re-reads only the rows near the tail (#1282).
	const navigationSignatureOf = createTurnNavigationSignature();
	const turnNavigationSignature = $derived(navigationSignatureOf($activeSession.messages));

	const turnNavigationItems = $derived.by(() => {
		const signature = turnNavigationSignature;
		if (signature === _navCache.signature) return _navCache.items;
		_navCache.signature = signature;
		_navCache.items = deriveUserTurnNavigationItems($activeSession.messages);
		return _navCache.items;
	});

	/** Stable id vector for the observer-driven rail index (no per-call allocation). */
	const turnNavigationIds = $derived(turnNavigationItems.map((item) => item.id));

	// The open session's "Needs you" count (spec §5), through the same
	// derivation and signals as its sidebar row and the tab title: the real
	// row (a mirror's owner state counts before its queues load), the
	// background attention entry a reconnect can restore, Vault and
	// the session's own queues and prose question.
	const openSessionId = $derived($activeSession.sessionId);
	const openRow = $derived(openSessionId ? $sessions.find((s) => s.id === openSessionId) ?? null : null);
	/** The moment the status line speaks for, once a second while it is up. It
	 *  also ends what the line shows only for a while. */
	let clock = $state(Date.now());
	/** The compaction that has the line. One that failed gives it back after a few seconds. */
	const shownCompaction = $derived(
		$activeSession.liveCompaction && compactionVisible($activeSession.liveCompaction, clock) ? $activeSession.liveCompaction : null
	);
	const turnHeld = $derived(!!openRow?.start_queued);
	/** The turn's status line has something to say: working, queued or compacting. */
	const turnStatusShown = $derived(!!shownCompaction || showWorkingLine || turnHeld);
	$effect.pre(() => {
		if (!turnStatusShown) return;
		clock = Date.now();
		const timer = setInterval(() => { clock = Date.now(); }, 1000);
		return () => clearInterval(timer);
	});

	// ── The thought the pill speaks for ───────────────────────────────────
	// While the model thinks, the pill says so and the thought has no row. The
	// reader opens it there: its row is then drawn just above the pill, and stays
	// open in that place when the thought ends, so the text being read never goes
	// away under them. It folds with the rest of the turn once they close it.
	const streamingThought = $derived(liveThought(projectedMessages, $activeSession.liveThoughtId));
	const shownThought = $derived(chatPrefs?.showThinkingBlocks !== false ? streamingThought : null);
	const thoughtReadable = $derived(!!shownThought?.content?.trim());
	/** Null when the pill says something else: the thought then has a row as usual. */
	const pillThoughtId = $derived(showWorkingLine && !shownCompaction && !turnHeld ? shownThought?.id ?? null : null);
	/** An estimate outlives its thought by seconds: not once the answer is being written. */
	const thinkingEstimate = $derived.by(() => {
		const live = $activeSession.liveThinking;
		return live && live.sessionId === $activeSession.sessionId && clock - live.at < THINKING_FRESH_MS &&
			(streamingThought || !streamingAnchor) ? live : null;
	});
	const thinkingNow = $derived(!!shownThought || !!thinkingEstimate);
	const liveTurnId = $derived($activeSession.liveTurnId);
	const thoughts = createThoughts({
		get chat() { return activeSessionId; },
		get loaded() { return transcriptRender === 'transcript'; },
		get turn() { return liveTurnId; },
		get thinking() { return thinkingNow; },
		get readable() { return thoughtReadable; },
		get pillThought() { return pillThoughtId; },
		get expand() { return !!chatPrefs?.thinkingStartExpanded; }
	});
	const quietThoughtId = $derived(thoughts.liveOpen ? null : pillThoughtId);

	function thoughtTextId(id: string): string {
		return `thought-${id}`;
	}
	function toggleThoughtRow(id: string, event: MouseEvent) {
		const open = !thoughts.isOpen(id);
		const control = disclosureControl(event.currentTarget as HTMLElement);
		const rows = projectedMessages.map((message) => message.id);
		thoughts.toggleRow(id, open, rows.indexOf(id) >= rows.indexOf(latestTurnKey(projectedMessages) ?? ''));
		// Its row can go behind a fold as it closes, and focus with it.
		if (!open) void tick().then(() => control()?.focus({ preventScroll: true }));
	}
	// Each hand-off renders as one row on its first record (handoff-episodes.ts);
	// later records patch the episode, so only the anchor rows re-read this.
	// The source worker never sees `moved`: the session row CHANGING to the
	// target settles a move that is sending (settleByOwner keeps identity).
	const handoffOwnerId = $derived(openRow?.owner_device_id ?? null);
	const handoffOwnerName = $derived(openRow?.device_name ?? null);
	const handoffPendingView = $derived(openSessionId ? $handoffPending[openSessionId] ?? null : null);
	const handoffAnchors = $derived(
		settleByOwner(transcript.handoffs, { deviceId: handoffOwnerId, deviceName: handoffOwnerName }, openSessionId, handoffPendingView).byAnchor
	);
	// The owning worker's pending move: read again whenever the open identified
	// move, its phase or the session's owner changes (a finished move then
	// reads null from its new owner, also after a reload).
	const openHandoff = $derived(transcript.handoffs.open);
	const handoffWatchKey = $derived(
		openSessionId && openHandoff?.id && openHandoff.phase === 'sending'
			? `${openHandoff.id}\0${handoffOwnerId ?? ''}`
			: null
	);
	$effect(() => {
		const sid = openSessionId;
		const key = handoffWatchKey;
		if (sid && key) untrack(() => void refreshHandoffPending(sid, key));
	});
	// While it sends, keep reading it: the answer carries the receiver's step
	// and elapsed time for the card (pending.progress).
	$effect(() => {
		const sid = openSessionId;
		const key = handoffWatchKey;
		if (!sid || !key) return;
		return pollHandoffPending(sid, key, HANDOFF_PROGRESS_POLL_MS);
	});
	const openIsRemote = $derived(!!$activeSession.isRemote);
	const openNeeds = $derived(openSessionNeeds(
		$activeSession,
		chatPrefs?.groupToolCalls !== false,
		!!openSessionId && waitingProseSessions($proseQuestionSessions).has(openSessionId),
		openProseSetAside($proseQuestionDismissals, openSessionId, $activeSession.messages)
	));
	const openNeedsYou = $derived(
		openSessionId
			? needsYouCount(
				openRow ?? { status: 'active', is_remote: openIsRemote, remote_runtime_state: null },
				$backgroundPermissions.get(openSessionId),
				$vaultPending.get(openSessionId) ?? 0,
				openNeeds
			)
			: 0
	);
	// Reference-stable between folds that leave them alone, so the tick
	// lookup below reruns only when the transcript or the questions change.
	const openMessages = $derived($activeSession.messages);
	const openPendingQuestions = $derived($activeSession.pendingQuestions);
	const pendingQuestionToolIds = $derived((openPendingQuestions ?? []).map((q) => q.tool_use_id).filter(Boolean));
	const newestTurnId = $derived(turnNavigationItems.at(-1)?.id ?? null);
	// The ticks carrying the amber dot: a pending question on the turn that
	// asked it, everything else on the newest turn.
	const needsYouTurns = $derived(needsYouTurnIds(openNeedsYou, openMessages, pendingQuestionToolIds, newestTurnId));

	// A bounded slice, not an idle queue that eventually mounts all history.
	// Explicit navigation remains available while streaming; hidden views do no
	// optional mounting. A keyed DOM anchor survives eviction at either edge.
	function transcriptIndexOfRow(row: HTMLElement): number {
		const key = row.dataset.transcriptKey;
		const index = Number(row.dataset.transcriptIndex);
		return displayItems[index] && displayItemKey(displayItems[index]) === key ? index
			: displayItems.findIndex(item => displayItemKey(item) === key);
	}
	function pinnedTranscriptRange(): TranscriptRange | null {
		return selectedRowRange(chatColumnRef, ':scope > [data-transcript-key]', transcriptIndexOfRow);
	}
	let readingTranscriptKey: string | null = null;
	function readingTranscriptIndex(): number | null {
		if (!containerRef || !chatColumnRef) return null;
		const viewport = exposedReadingViewport(containerRef.getBoundingClientRect());
		if (viewport.bottom <= viewport.top) {
			const previous = displayItems.findIndex(item => displayItemKey(item) === readingTranscriptKey);
			return previous < 0 ? null : previous;
		}
		const reading = dominantReadingIndex(
			chatColumnRef.querySelectorAll<HTMLElement>(':scope > [data-transcript-key]'),
			viewport, transcriptIndexOfRow
		);
		if (reading !== null) readingTranscriptKey = displayItemKey(displayItems[reading]);
		return reading;
	}
	/** The rows on screen and close to it, which paging must not take away. */
	function visibleTranscriptRange(): TranscriptRange | null {
		if (!containerRef || !chatColumnRef) return null;
		return rowsAround(chatColumnRef.querySelectorAll<HTMLElement>(':scope > [data-transcript-key]'),
			containerRef.getBoundingClientRect(), transcriptIndexOfRow);
	}
	// One lazy capture when a sheet opens, before its coverage is registered.
	// Full-screen covers reuse this stable key; no scroll/token observer is added.
	onMount(() => beforeTranscriptCovered(() => {
		if (!document.hidden) untrack(readingTranscriptIndex);
	}));
	const transcriptWindow = createTranscriptWindow({
		// Real row geometry is kept: no estimated-height placeholders that move
		// the reader after anchor restoration. Dense code/table replies consume
		// more of the bounded range than a short prompt or a collapsed tool.
		cost: import.meta.env.VITE_PERF_TRANSCRIPT_CONTENT_WINDOW !== '0'
			? (index) => transcriptItemCost(displayItems[index]) : undefined,
		budget: TRANSCRIPT_CONTENT_BUDGET,
		getPinnedRange: pinnedTranscriptRange,
		getReadingIndex: readingTranscriptIndex,
		getVisibleRange: visibleTranscriptRange
	});
	let selectionBlocksNavigation = $state(false);
	$effect(() => {
		if (!selectionBlocksNavigation) return;
		const changed = () => { if (!pinnedTranscriptRange()) selectionBlocksNavigation = false; };
		document.addEventListener('selectionchange', changed);
		return () => document.removeEventListener('selectionchange', changed);
	});
	function clearTranscriptSelection() {
		document.getSelection()?.removeAllRanges();
		selectionBlocksNavigation = false;
		void tick().then(() => chatColumnRef?.querySelector<HTMLButtonElement>('.earlier-button')?.focus({ preventScroll: true }));
	}
	let mountedRange = $state<TranscriptRange>({ start: 0, end: 0 });
	const mountedStart = $derived(mountedRange.start);
	const mountedEnd = $derived(mountedRange.end);
	const visibleItems = $derived(displayItems.slice(mountedStart, mountedEnd));
	/** Something is above the first mounted row: a row not mounted, or turns a
	 *  long chat left out when it opened (`olderHistory`). */
	const earlierShown = $derived(mountedStart > 0 || !!$activeSession.olderHistory);
	/** The turn that ends the transcript, when it is on screen and drawn as
	 *  runs. It keeps its height while it is last, and the turn's status line
	 *  ("Working for 12s") is drawn in its action slot, under its newest row. */
	const tailWorkLogKey = $derived.by(() => {
		if (mountedEnd < displayItems.length) return null;
		const last = displayItems[displayItems.length - 1];
		return last?.kind === 'work_log' && last.sequence.length > 0 ? displayItemKey(last) : null;
	});
	let windowSessionKey: string | undefined;
	let windowShiftVersion = 0;
	let windowShifting = false;
	let revealedTurnId = $state<string | null>(null);
	let anchorRounding: { scrollTop: number; error: number } | null = null;
	// Exact leading space keeps automatic evictions in the same coordinate
	// system, and prevents a reader's negative-scrollTop clamp (#889). Explicit
	// paging re-anchors and releases it; range caches retain its measured value.
	let leadingGap = $state(0);
	let earlierRowRef = $state<HTMLDivElement | null>(null);

	/** The large title's box. Its height never changes with what it says, and it
	 *  keeps its room while there are turns above the first mounted row, so
	 *  neither a new title nor a page of older turns moves the reader. */
	let headRef = $state<HTMLElement | null>(null);
	const headHeight = () => headRef?.offsetHeight ?? 0;
	/** Where a prompt at this place in the transcript rests below the view's top. */
	function restOffset(anchorTop: number): number {
		if (!framed) return promptRestOffset(anchorTop);
		const head = earlierShown ? 0 : headHeight();
		// The first row follows it after the column's gap.
		return promptRestOffset(anchorTop, chatFrame!.topRoom, head && head + 32);
	}

	/** Bring in the page of turns before the ones this chat holds. True once they
	 *  are in and the same chat is still on screen. */
	async function bringOlderTurns(automatic = false): Promise<boolean> {
		const sessionId = $activeSession.sessionId;
		if (!sessionId || sessionId !== $liveActiveSession.sessionId) return false;
		if (!(await liveActiveSession.loadOlderPage({ automatic }))) return false;
		await tick();
		return !!containerRef && sessionId === $activeSession.sessionId;
	}
	/** Mount them once they are in, if the reader still waits at the top. A page
	 *  that shows nothing (all of it folded away) goes on to the one before. */
	function pageOlderOnceLoaded(automatic: boolean) {
		if ($activeSession.olderHistory === 'loading') return;
		void bringOlderTurns(automatic).then((loaded) => {
			if (loaded && earlierShown && !windowShifting && !shouldAutoScroll &&
				olderEdgeDistance(containerRef!.scrollTop) < pagingLead(containerRef!.clientHeight)) loadOlderItems(automatic);
		});
	}
	/** With fewer rows than this left above, a reader on the way up will want the
	 *  page of turns before them: read it now, so they never wait for it. */
	const OLDER_TURNS_LEAD = 24;
	function bringOlderTurnsAhead() {
		if ($activeSession.olderHistory && mountedStart <= OLDER_TURNS_LEAD) pageOlderOnceLoaded(true);
	}

	/** The saved range, where its rows are now: older turns may have come in
	 *  above them while this view was away. */
	function savedMountedRange(sessionKey: string) {
		const saved = mountedRangeCache.get(sessionKey), first = firstRowCache.get(sessionKey);
		const at = displayItems[saved?.start ?? -1];
		if (!saved || !first || !at || displayItemKey(at) === first) return saved;
		const start = displayItems.findIndex((item) => displayItemKey(item) === first);
		return start < 0 ? saved : { ...saved, start, end: start + saved.end - saved.start };
	}

	function applyMountedRange(next: TranscriptRange, preserveAnchor = true, keepLeadingSpace = false, allowFollowerAppend = false) {
		// Once the budget was reached, keep the clear affordance stable until
		// the native selection ends, even if this reprice itself fits the window.
		selectionBlocksNavigation = transcriptWindow.selectionLimited ||
			(selectionBlocksNavigation && !!pinnedTranscriptRange());
		if (selectionBlocksNavigation) shouldAutoScroll = false;
		if (!preserveAnchor) anchorRounding = null;
		if (next.start === mountedStart && next.end === mountedEnd) return;
		// An automatic append retains this session's coordinate origin. Let the
		// same-task tail follow consume its reserve instead of treating it as an
		// eviction and blocking follow until a later ResizeObserver frame.
		if (allowFollowerAppend && shouldAutoScroll && !preserveAnchor && !windowShifting &&
			next.start === mountedStart && next.end > mountedEnd && mountedEnd > mountedStart &&
			chatColumnRef?.querySelector<HTMLElement>(':scope > [data-transcript-key]')?.dataset.transcriptKey === displayItemKey(displayItems[next.start])) {
			mountedRange = next;
			if (windowSessionKey) {
				mountedRangeCache.set(windowSessionKey, leadingGap ? { ...next, leadingGap } : next);
				evictOldest(mountedRangeCache, SCROLL_CACHE_MAX);
			}
			return;
		}
		// Removing leading DOM must not change an automatic follower's origin.
		// Restoring scrollTop after tick is too late: measuring the shortened DOM
		// has already laid out/scored a clamp, and can expose old prose at the tail.
		// Retain the exact measured distance in the existing leading space instead.
		// All reserve/observer writers then keep valid coordinates, even when a
		// terminal row and a multi-thousand-pixel WORKLOG eviction commit together.
		if (allowFollowerAppend && shouldAutoScroll && !preserveAnchor && !windowShifting &&
			next.start > mountedStart && chatColumnRef && earlierRowRef) {
			const rows = Array.from(chatColumnRef.querySelectorAll<HTMLElement>(':scope > [data-transcript-key]'));
			const retained = rows.find(node => node.dataset.transcriptKey === displayItemKey(displayItems[next.start]));
			const first = rows[0];
			if (retained && first) {
				// The control starts in flow only on the first eviction. Its measured
				// height (including responsive text) is not an estimated row height.
				const control = !earlierShown ? earlierRowRef.getBoundingClientRect().height
					+ (parseFloat(getComputedStyle(chatColumnRef).rowGap) || 0) : 0;
				const gap = leadingGap + retained.getBoundingClientRect().top - first.getBoundingClientRect().top - control;
				if (gap >= 0) {
					leadingGap = gap;
					mountedRange = next;
					if (windowSessionKey) {
						mountedRangeCache.set(windowSessionKey, { ...next, leadingGap: gap });
						evictOldest(mountedRangeCache, SCROLL_CACHE_MAX);
					}
					return;
				}
			}
		}
		const container = containerRef;
		const top = container?.getBoundingClientRect().top ?? 0;
		const candidates = preserveAnchor && container
			? Array.from(container.querySelectorAll<HTMLElement>('[data-transcript-index]'))
				.filter(node => {
					const index = Number(node.dataset.transcriptIndex);
					return index >= next.start && index < next.end;
				})
			: [];
		const anchor = candidates.find(node => node.getBoundingClientRect().bottom > top) ?? candidates.at(-1);
		const anchorBox = anchor?.getBoundingClientRect();
		const anchorTop = anchorBox?.top;
		const holdVisibleTailCut = container && anchorBox && anchorBox.bottom > top &&
			anchorBox.top < top + container.clientHeight && next.start === mountedStart &&
			next.end < mountedEnd && next.end === displayItems.length;
		// Browsers quantize scrollTop. Separate evictions must not accumulate
		// three <0.5px errors into a >1px reading jump. Carry one subpixel debt
		// only while the scroll position is untouched; user movement resets it.
		const roundingError = anchor && anchorRounding && container?.scrollTop === anchorRounding.scrollTop
			? anchorRounding.error : 0;
		// Oversize adjacent bodies may genuinely have no overlap. In that case
		// absolute scrollTop belongs to the evicted DOM, not the incoming reply.
		const boundaryAtStart = next.start >= mountedEnd;
		const boundaryIndex = preserveAnchor && !anchor
			? boundaryAtStart ? next.start : next.end <= mountedStart ? next.end - 1 : null
			: null;
		const evictsLeading = next.start > mountedStart;
		const shiftSessionKey = windowSessionKey;
		const version = ++windowShiftVersion;
		windowShifting = true;
		// A floor measured in the previous bounded slice is not a scroll target
		// in this one. Retained-row anchoring owns coordinate compensation.
		followedViewportEnd = followedProseEnd = 0;
		mountedRange = next;
		leadingGap = 0;
		if (windowSessionKey) {
			mountedRangeCache.set(windowSessionKey, next);
			evictOldest(mountedRangeCache, SCROLL_CACHE_MAX);
		}
		void tick().then(async () => {
			if (version !== windowShiftVersion) return;
			if (container && container === containerRef) {
				if (preserveAnchor) {
					// Evicting a covered tail can shorten the scroll extent. Publish
					// the EXISTING latest-turn reserve before restoring the key, not
					// in the column ResizeObserver's next animation frame: otherwise
					// scrollTop clamps for a painted frame and the reader jumps back.
					refreshLatestTurnTailReserve();
					await tick();
					if (version !== windowShiftVersion || container !== containerRef) return;
				}
				let delta: number | undefined;
				if (anchor?.isConnected && anchorTop !== undefined) {
					delta = anchor.getBoundingClientRect().top - anchorTop;
				} else if (boundaryIndex !== null) {
					const boundary = container.querySelector<HTMLElement>(`[data-transcript-index="${boundaryIndex}"]`);
					if (boundary) {
						const row = boundary.getBoundingClientRect();
						const top = container.getBoundingClientRect().top + container.clientTop;
						delta = boundaryAtStart ? row.top - top : row.bottom - top - container.clientHeight;
					}
				}
				if (delta !== undefined) {
					// Reading preservation (not explicit paging) keeps a dropped
					// leading row's space instead of clamping at scroll origin.
					const shortfall = -(container.scrollTop + delta + roundingError);
					if (keepLeadingSpace && evictsLeading && anchor && shortfall >= 0.5 && shiftSessionKey === windowSessionKey) {
						leadingGap = shortfall;
						// Saved with the range so a chat switch-back restores the same
						// geometry its cached scrollTop was measured against.
						if (shiftSessionKey) mountedRangeCache.set(shiftSessionKey, { ...next, leadingGap: shortfall });
						await tick();
						if (version !== windowShiftVersion || container !== containerRef) return;
						delta = -container.scrollTop - roundingError;
					}
					const scrollDelta = delta + roundingError;
					const targetTop = container.scrollTop + scrollDelta;
					let needsRewindRoom = false;
					if (holdVisibleTailCut && anchor?.isConnected && scrollDelta > 0 && tailSpacerRef) {
						// Rewind can cut the history below the visible anchor so short that
						// its old position is no longer reachable. Publish enough room
						// before restoring it; the reading floor takes over afterward.
						const { reserveStart } = floorGeometry();
						const reserve = Math.ceil(targetTop + container.clientHeight - reserveStart);
						if (reserve > latestTurnTailPx) {
							needsRewindRoom = true;
							latestTurnTailPx = reserve;
							await tick();
							if (version !== windowShiftVersion || container !== containerRef) return;
						}
					}
					markProgrammaticScrollSettling();
					container.scrollTop = targetTop;
					const error = targetTop - container.scrollTop;
					if (needsRewindRoom && shiftSessionKey && Math.abs(error) < 1) {
						const first = displayItems[next.start];
						const last = displayItems[next.end - 1];
						if (first && last) {
							rewindReadingCache.set(shiftSessionKey, {
								start: next.start, end: next.end, first: displayItemKey(first), last: displayItemKey(last),
								width: container.clientWidth, top: container.scrollTop
							});
							evictOldest(rewindReadingCache, SCROLL_CACHE_MAX);
							scrollPositionCache.set(shiftSessionKey, container.scrollTop);
						}
					}
					// Never carry a real clamp/navigation boundary into a later shift.
					anchorRounding = anchor?.isConnected && Math.abs(error) < 1
						? { scrollTop: container.scrollTop, error } : null;
				}
				if (!preserveAnchor && shouldAutoScroll && currentTurnAnchorId) {
					// A rebased origin must consume newly mounted error/activity height
					// before paint, not in a later observer frame. Maintenance may size
					// the reserve while locked, but its post-tick scroll is fenced.
					await maintainCurrentTurnAnchor();
					if (version !== windowShiftVersion || container !== containerRef) return;
				}
				// Followers have no preservation delta, but their origin still changed.
				lastKnownScrollTop = container.scrollTop;
				lastScrollMetrics = readScrollMetrics();
			}
			windowShifting = false;
		});
	}

	/** Rows above the first mounted one, with the reader's own staying where they
	 *  are. Scrolling and "Show earlier messages" do the same thing. */
	function loadOlderItems(automatic = false) {
		disengageAutoScroll();
		if (mountedStart === 0) return pageOlderOnceLoaded(automatic);
		applyMountedRange(transcriptWindow.loadOlder());
		bringOlderTurnsAhead();
	}
	function loadNewerItems() {
		applyMountedRange(transcriptWindow.extendNewer());
	}

	async function ensureItemMounted(itemIndex: number): Promise<void> {
		if (itemIndex < 0 || jumpTargetMounted({ start: mountedStart, end: mountedEnd }, itemIndex, displayItems.length)) return;
		applyMountedRange(transcriptWindow.windowAround(itemIndex), false);
		await tick();
	}

	$effect(() => {
		const first = displayItems[mountedStart];
		if (!first || !windowSessionKey) return;
		firstRowCache.set(windowSessionKey, displayItemKey(first));
		evictOldest(firstRowCache, SCROLL_CACHE_MAX);
	});

	/** What the last run of the effect below saw, to tell when turns were added
	 *  in FRONT of the ones on screen. */
	let seenItems: DisplayItem[] = [];
	let seenStart: number | null = null;
	/** Set with that: the added rows are not new messages to follow. */
	let olderTurnsArrived = false;

	/** How many items now stand in front of the first mounted row. */
	function itemsAddedInFront(before: DisplayItem[]): number {
		for (let i = mountedStart; i < Math.min(mountedEnd, before.length); i++) {
			const key = displayItemKey(before[i]);
			const now = displayItems.findLastIndex((item) => displayItemKey(item) === key);
			if (now >= 0) return now - i;
		}
		return 0;
	}

	$effect.pre(() => {
		const sessionKey = $activeSession.sessionId ?? 'new';
		const items = displayItems;
		const count = items.length;
		const streaming = $activeSession.isStreaming;
		const historyStart = $activeSession.historyStart ?? null;
		untrack(() => {
			const isNewSession = sessionKey !== windowSessionKey;
			const added = !isNewSession && seenStart !== null && (historyStart ?? 0) < seenStart ? itemsAddedInFront(seenItems) : 0;
			seenItems = items;
			seenStart = historyStart;
			if (added > 0) {
				// The older turns of a long chat came in above. The mounted rows are
				// the same keyed DOM under new indices, so nothing on screen moves.
				olderTurnsArrived = true;
				mountedRange = transcriptWindow.prepend(added, count);
				mountedRangeCache.set(sessionKey, leadingGap ? { ...mountedRange, leadingGap } : mountedRange);
				const held = rewindReadingCache.get(sessionKey);
				if (held) rewindReadingCache.set(sessionKey, { ...held, start: held.start + added, end: held.end + added });
				if (!shouldAutoScroll || mountedRange.end === count) return;
			}
			if (isNewSession) { readingTranscriptKey = null; leadingGap = 0; }
			const saved = isNewSession ? savedMountedRange(sessionKey) : undefined;
			windowSessionKey = sessionKey;
			transcriptWindow.onStreamingChange(streaming);
			let next = transcriptWindow.setItemCount(count, {
				newSession: isNewSession,
				followTail: isNewSession || shouldAutoScroll,
				hidden: typeof document !== 'undefined' && document.hidden
			});
			// Restoring a remount uses the same bounded coordinate system as the
			// saved scrollTop, never a full-history mount.
			if (isNewSession && saved && autoScrollCache.get(sessionKey) === false && count > 0) {
				next = transcriptWindow.restoreRange(saved);
			}
			const reading = !isNewSession && !shouldAutoScroll;
			applyMountedRange(next, reading, reading, !isNewSession);
			if (isNewSession && saved?.leadingGap && next.start === saved.start && next.end === saved.end) leadingGap = saved.leadingGap;
		});
	});
	let currentTurnIndex = $state(0);
	let manualNavigationReleaseUntil = 0;
	let settleSessionId: string | null | undefined = undefined;
	let wasLatestTurnUnsettled = false;

	// Working time since the owner's last message: neither a wake nor a message
	// steered into the running turn restarts it (turn-clock.ts).
	const turnClock = createTurnClock();
	const turnElapsedAt = $derived.by(() => {
		if (!$activeSession.isStreaming) return null;
		return turnClock($activeSession.messages, openRow, $activeSession.liveTurnId);
	});

	// ── Turn tracking (PERFORMANCE_REVIEW §3.2 R12) ────────────────────────
	// The rail's current tick used to be resolved by reading a
	// getBoundingClientRect() for EVERY turn anchor — from the rAF scroll
	// handler, from the ResizeObserver, and after every programmatic scroll.
	// That is O(turns) forced layout per scroll frame, and reading the rect of a
	// `content-visibility: auto` row can force the browser to size it.
	//
	// An IntersectionObserver reports crossings instead: its root is clipped to
	// the band between the container top and the reading line, so an anchor is
	// "inside" exactly while it sits in that band, and the callback's own rects
	// classify the rest. Scrolling then costs O(1) amortised, with zero layout
	// reads on the scroll path. The rect-scan below is kept as the fallback for
	// environments without IntersectionObserver.
	const turnVisibility = new Map<string, TurnVisibility>();
	let turnObserver: IntersectionObserver | null = null;
	let observedReadingLine = 0;
	/** Bumped by the container ResizeObserver: the reading line is height-derived. */
	let viewportHeight = $state(0);

	function readingLineFor(height: number): number {
		return Math.min(140, height * 0.3);
	}

	function handleTurnIntersect(entries: IntersectionObserverEntry[]) {
		const reported = new Set<string>();
		for (const entry of entries) {
			const id = (entry.target as HTMLElement).dataset.userTurnId;
			if (!id) continue;
			const next = classifyTurnEntry(
				entry.isIntersecting,
				entry.boundingClientRect.top,
				entry.rootBounds?.top,
				turnVisibility.get(id)
			);
			if (next) turnVisibility.set(id, next);
			reported.add(id);
		}
		settleSkippedTurns(turnNavigationIds, turnVisibility, reported);
		updateCurrentTurnIndex();
	}

	// Work-log disclosures remount their retained rows on open/close and settle.
	// Register those anchors without rebuilding the observer on every stream delta.
	function observeTurnAnchor(anchor: HTMLElement) {
		if (anchor.dataset.userTurnId) turnObserver?.observe(anchor);
		return { destroy() {
			turnObserver?.unobserve(anchor);
			if (anchor.dataset.userTurnId) turnVisibility.delete(anchor.dataset.userTurnId);
		} };
	}

	/** (Re)build the observer for the mounted anchors and the current geometry. */
	function syncTurnObserver() {
		if (!containerRef || typeof IntersectionObserver === 'undefined') return;
		const container = containerRef;
		const height = container.clientHeight;
		observedReadingLine = readingLineFor(height);
		const bottomInset = Math.max(0, Math.round(height - observedReadingLine));
		turnObserver?.disconnect();
		turnObserver = new IntersectionObserver(handleTurnIntersect, {
			root: container,
			rootMargin: `0px 0px -${bottomInset}px 0px`,
			threshold: 0
		});
		for (const anchor of container.querySelectorAll<HTMLElement>('[data-user-turn-id]')) {
			turnObserver.observe(anchor);
		}
	}

	// Re-observe when the mounted anchor set changes (a new turn, a window
	// expansion) or when the container is resized (the reading line moves).
	// NOT on every fold: streaming deltas change neither.
	$effect(() => {
		if (!containerRef || !isMounted) return;
		if (typeof IntersectionObserver === 'undefined') return;
		const key = `${mountedStart}:${mountedEnd}:${turnNavigationSignature}:${viewportHeight}`;
		void key;
		void tick().then(() => untrack(() => syncTurnObserver()));
	});

	function updateCurrentTurnIndex() {
		if (Date.now() < manualNavigationReleaseUntil) return;
		if (!containerRef || turnNavigationItems.length === 0) {
			currentTurnIndex = 0;
			return;
		}
		if (turnObserver) {
			const readingLine = observedReadingLine || readingLineFor(containerRef.clientHeight);
			const tops = turnTopsFromVisibility(
				turnNavigationIds,
				turnVisibility,
				readingLine,
				(turnId) => {
					const itemIndex = itemIndexByTurnId.get(turnId);
					return itemIndex === undefined || itemIndex >= mountedStart;
				}
			);
			currentTurnIndex = resolveCurrentTurnIndex(tops, readingLine);
			return;
		}
		const containerTop = containerRef.getBoundingClientRect().top;
		const readingLine = readingLineFor(containerRef.clientHeight);
		const tops = turnNavigationItems.map((item) => {
			const anchor = document.getElementById(turnAnchorId(item.id));
			return anchor && containerRef?.contains(anchor)
				? anchor.getBoundingClientRect().top - containerTop
				: Number.POSITIVE_INFINITY;
		});
		currentTurnIndex = resolveCurrentTurnIndex(tops, readingLine);
	}

	async function navigateToTurn(index: number) {
		if (!containerRef) return;
		const item = turnNavigationItems[index];
		if (!item) return;
		// Stop follow mode before mounting: concurrent deltas must not undo the
		// jump. Nested work logs reveal their own bounded row slice as well.
		disengageAutoScroll();
		revealedTurnId = null;
		await tick();
		revealedTurnId = item.id;
		const itemIndex = itemIndexByTurnId.get(item.id);
		if (itemIndex !== undefined) await ensureItemMounted(itemIndex);
		await tick();
		if (!containerRef) return;
		const anchor = document.getElementById(turnAnchorId(item.id));
		if (!anchor || !containerRef.contains(anchor)) return;

		disengageAutoScroll();
		manualNavigationReleaseUntil = Date.now() + 600;
		currentTurnIndex = index;
		const containerBox = containerRef.getBoundingClientRect();
		const anchorBox = anchor.getBoundingClientRect();
		// Navigating to the newest tick: grow the trailing reserve first so the
		// prompt can actually reach the viewport top instead of the browser
		// clamping the scroll at the current content end. The spacer sits BELOW
		// the content, so the pre-growth target offset stays valid; the scroll
		// itself must wait one tick for the taller DOM or it clamps anyway.
		let needsNewestTickRoom = false;
		if (!currentTurnAnchorId && turnNavigationItems[index + 1] === undefined && tailSpacerRef) {
			const anchorTop = containerRef.scrollTop + anchorBox.top - containerBox.top;
			const contentEnd = transcriptContentEnd();
			const desired = resolveAnchoredTailReserve({
				clientHeight: containerRef.clientHeight - roomUnderReserve(),
				contentAfterAnchor: Math.max(0, contentEnd - anchorTop),
				anchorOffset: restOffset(anchorTop)
			}) + tailControlsExtent();
			if (desired > Math.max(tailReservePx, latestTurnTailPx)) {
				latestTurnTailPx = desired;
				needsNewestTickRoom = true;
			}
		}
		const turnTop = containerRef.scrollTop + anchorBox.top - containerBox.top;
		const top = turnTop - (framed ? restOffset(turnTop) : 24);
		const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
		const applyScroll = () => {
			containerRef?.scrollTo({ top: Math.max(0, top), behavior: reduceMotion ? 'auto' : 'smooth' });
		};
		if (needsNewestTickRoom) void tick().then(applyScroll);
		else applyScroll();
	}

	/** The rail asked for a turn before the first one it shows. */
	async function navigateToOlderTurn(first: boolean) {
		const from = turnNavigationItems[0]?.id;
		if (first ? !(await liveActiveSession.loadFullHistory()) : !(await bringOlderTurns())) return;
		await tick();
		const index = turnNavigationItems.findIndex((item) => item.id === from);
		await navigateToTurn(first ? 0 : Math.max(0, index - 1));
	}

	$effect(() => {
		// Key the effect to turn identities rather than the whole message array so
		// token-by-token assistant deltas do not scan every historical anchor.
		const navigationVersion = `${$activeSession.sessionId ?? 'new'}:${turnNavigationSignature}`;
		tick().then(() => {
			void navigationVersion;
			updateCurrentTurnIndex();
		});
	});

	/**
	 * Extract todos from a TodoWrite message, handling both complete and partial input.
	 * During streaming, the toolInput might not be fully parsed yet, so we also try
	 * to extract from partialToolInput.
	 */
	function extractTodosFromMessage(message: ChatMessage): TodoItem[] | null {
		// Helper to validate and cast status
		const isValidStatus = (s: string): s is TodoItem['status'] =>
			s === 'pending' || s === 'in_progress' || s === 'completed';

		// First, try the complete toolInput
		if (message.toolInput?.todos && Array.isArray(message.toolInput.todos)) {
			return message.toolInput.todos as TodoItem[];
		}

		// During streaming, try to extract from partialToolInput
		if (message.streaming && message.partialToolInput) {
			try {
				// Try to parse the partial JSON
				const parsed = JSON.parse(message.partialToolInput);
				if (parsed?.todos && Array.isArray(parsed.todos)) {
					return parsed.todos as TodoItem[];
				}
			} catch {
				// Partial JSON not yet complete - try to extract todos array using regex
				// Look for "todos": [ followed by todo objects
				const todosMatch = message.partialToolInput.match(/"todos"\s*:\s*\[/);
				if (todosMatch) {
					// Find the start of the array
					const arrayStart = message.partialToolInput.indexOf('[', todosMatch.index);
					if (arrayStart !== -1) {
						// Try to extract any complete todo objects
						// This regex finds complete todo objects with content, status, and activeForm
						const todoRegex = /\{\s*"content"\s*:\s*"([^"]*)"[^}]*"status"\s*:\s*"([^"]*)"[^}]*"activeForm"\s*:\s*"([^"]*)"\s*\}/g;
						const todos: TodoItem[] = [];
						let match;
						const searchStr = message.partialToolInput.slice(arrayStart);
						while ((match = todoRegex.exec(searchStr)) !== null) {
							const status = match[2];
							todos.push({
								content: match[1],
								status: isValidStatus(status) ? status : 'pending',
								activeForm: match[3]
							});
						}
						if (todos.length > 0) {
							return todos;
						}
					}
				}
			}
		}

		return null;
	}


	/** Bumped when the transcript may have folded or grown: every change to its DOM
	 *  while a turn runs, and each new row, start and end of one. */
	let transcriptRevision = 0;
	// Read the current scroll geometry as plain metrics for the pure decision
	// helpers in auto-scroll.ts.
	function readScrollMetrics(): ScrollMetrics | null {
		if (!containerRef) return null;
		return {
			scrollTop: containerRef.scrollTop,
			scrollHeight: containerRef.scrollHeight,
			clientHeight: containerRef.clientHeight,
			revision: transcriptRevision
		};
	}

	function clearJumpRevealTimer() {
		if (jumpRevealTimer) {
			clearTimeout(jumpRevealTimer);
			jumpRevealTimer = null;
		}
	}

	function updateJumpToLatestVisibility(metrics: ScrollMetrics | null = readScrollMetrics()) {
		if (!metrics || !shouldShowJumpToLatest(metrics, programmaticScrollDepth > 0, currentTurnAnchorId !== null)) {
			clearJumpRevealTimer();
			showJumpToLatest = false;
			return;
		}
		if (showJumpToLatest || jumpRevealTimer) return;
		jumpRevealTimer = setTimeout(() => {
			jumpRevealTimer = null;
			const latest = readScrollMetrics();
			if (latest && shouldShowJumpToLatest(latest, programmaticScrollDepth > 0, currentTurnAnchorId !== null)) {
				showJumpToLatest = true;
			}
		}, JUMP_TO_LATEST_DELAY_MS);
	}

	function markProgrammaticScrollSettling() {
		programmaticScrollDepth++;
		requestAnimationFrame(() => {
			requestAnimationFrame(() => {
				programmaticScrollDepth = Math.max(0, programmaticScrollDepth - 1);
				updateJumpToLatestVisibility();
				updateCurrentTurnIndex();
			});
		});
	}

	function setProgrammaticScrollTop(top: number) {
		if (!containerRef) return;
		markProgrammaticScrollSettling();
		containerRef.scrollTop = Math.max(0, top);
		lastKnownScrollTop = containerRef.scrollTop;
		lastScrollMetrics = readScrollMetrics();
	}

	function cancelCurrentTurnAnchor(resetTail = true) {
		if (!currentTurnAnchorId && tailReservePx === MIN_TRANSCRIPT_TAIL_RESERVE) return;
		currentTurnAnchorId = null;
		anchorPlacementOwedFor = null;
		if (anchorMaintenanceRaf !== null) {
			cancelAnimationFrame(anchorMaintenanceRaf);
			anchorMaintenanceRaf = null;
		}
		if (resetTail) {
			markProgrammaticScrollSettling();
			// Hand the anchored reserve to the passive latest-turn reserve in the
			// same frame: collapsing straight to the minimum would clamp scrollTop
			// downward for a frame before the refresh recomputes the height.
			if (tailReservePx > latestTurnTailPx) latestTurnTailPx = tailReservePx;
			tailReservePx = MIN_TRANSCRIPT_TAIL_RESERVE;
		}
	}

	// Queue/error controls share the existing trailing reserve. Their bottom
	// stays docked while prose consumes that reserve, instead of trading flow
	// height with blank space on queue removal, handoff, error, and Stop.
	function tailControlsExtent(): number {
		const pendingHeight = queueSlotExtent();
		const errorHeight = tailErrorRef?.getBoundingClientRect().height ?? 0;
		const height = Math.max(pendingHeight, errorHeight > 0 ? tailErrorOffsetPx + errorHeight : 0);
		return height > 0 ? height + MIN_TRANSCRIPT_TAIL_RESERVE + rowGapPx() : 0;
	}

	/**
	 * The queue's share of the trailing reserve. A queue handoff holds the slot's
	 * painted height (#1052) until no bubble is docked in it, but only its first
	 * paint reserves the held blank. After that, each pass that measures the queue
	 * (reply growth, resize, the pass after the handoff paints) stops counting the
	 * blank above the docked bubbles, and the followed floor gives up the same
	 * newly freed space once. The reply flows up under the slot's empty top.
	 * Shrinking the slot itself while bubbles show moves its top on screen, which a
	 * follow scroll in the same paint scores as a big shift (#1623); shrinking only
	 * the reserve under a followed reader clamps the scroll and moves nothing.
	 */
	function queueSlotExtent(): number {
		const box = tailControlsRef?.getBoundingClientRect();
		if (!box) return 0;
		const row = tailControlsRef?.querySelector('.pending-messages')?.firstElementChild;
		const blank = row ? row.getBoundingClientRect().top - box.top : box.height;
		// An error owns the slot's painted height, not its blank: it reserves only
		// what is docked now (none of an empty slot); placeErrorBanner lifts it.
		if (tailQueueSlotPx && !handoffSlotPx) {
			const docked = box.height - blank;
			if (presentedTailError) placeErrorBanner(box, docked);
			return docked;
		}
		// A bubble sent into the hold docks in its blank; an unheld slot has none.
		if (blank < heldBlankPx) heldBlankPx = blank;
		// Stop and its not-sent rows keep where they left the reader (#1066); a
		// reader who scrolled up is not following the edge the clamp moves.
		if (row && blank > heldBlankPx && handoffSlotPx && handoffPainted && tailQueueSlotPx === handoffSlotPx
			&& !presentedTailError && shouldAutoScroll && !windowShifting && !$activeSession.stopRequestedTurnId
			&& !restingOnNotSentRows(notSentHold.messages)) {
			freeFollowedFloor(blank - heldBlankPx);
			heldBlankPx = blank;
		}
		return box.height - (tailQueueSlotPx ? heldBlankPx : 0);
	}

	/**
	 * The error banner's lift over its slot (tailErrorOffsetPx). A docked bubble
	 * that grows (a narrower column wraps it) lifts the banner above it: clearance
	 * for docked bubbles is always enforced. Lift nothing docked needs (where the
	 * error put it, or what a leaving bubble left at this width) is kept only while
	 * the banner stays readable, wholly inside the viewport at the followed bottom:
	 * moving a readable banner is a shift nothing asked for, but an offscreen one is
	 * lost. A new width keeps only the takeover offset.
	 *
	 * Rule: excess error-banner lift is given back only while the reader is
	 * following. It is given back as a single amount that leaves the banner's lift,
	 * the reserve and the followed floor all in the same pass. It is computed only
	 * from usable (non-zero) geometry. Nothing else changes the lift downward
	 * (clearing the error resets it with its slot).
	 *
	 * This is the one place that lowers the lift. Every reserve pass measures the
	 * controls (transcriptContentEnd) before it reads the floor, so the reserve it
	 * sets already leaves the amount released here. A reader who scrolled away keeps
	 * the lift until following resumes (the effect after the pending-bubble
	 * observer re-measures then): a give-back shrinks the reserve, and the browser's
	 * clamp would move a reader who is not following the edge.
	 */
	function placeErrorBanner(box: DOMRect, docked: number) {
		// A zero-height pane or hidden column measures nothing worth remembering.
		if (!containerRef?.clientHeight || !chatColumnRef || box.width <= 0) return;
		const clear = docked > 0 ? docked + rowGapPx() : 0;
		const kept = Math.max(tailErrorBaselinePx, box.width === tailErrorWidthPx ? tailErrorOffsetPx : 0);
		const lift = Math.max(clear, Math.min(kept, readableErrorOffset(box)));
		const excess = tailErrorOffsetPx - lift;
		if (excess > 0) {
			if (!shouldAutoScroll || windowShifting) return;
			// The floor captured the old lift. Release only that amount: the floor that
			// protects a dequeue still waiting for its transcript row stays.
			freeFollowedFloor(excess);
		}
		tailErrorOffsetPx = lift;
		tailErrorWidthPx = box.width;
	}

	/** Stop reserving px the followed floor captured: it gives them up once. */
	function freeFollowedFloor(px: number) {
		if (followedViewportEnd > 0) followedViewportEnd = Math.max(0, followedViewportEnd - px);
		// The browser clamps scrollTop as the reserve shrinks; that is not the reader.
		markProgrammaticScrollSettling();
	}

	/** The highest banner offset over a slot that keeps the banner wholly on screen at the followed bottom. */
	function readableErrorOffset(slot: DOMRect): number {
		if (!containerRef || !chatColumnRef) return Infinity;
		// The slot sits a fixed distance above the column's end (the scroll end),
		// whatever the reserve; the followed bottom puts that end at the viewport's.
		const floor = chatColumnRef.getBoundingClientRect().bottom - slot.bottom;
		const errorHeight = tailErrorRef?.getBoundingClientRect().height ?? 0;
		return Math.max(0, containerRef.clientHeight - floor - errorHeight);
	}

	/** What the column's padding adds under the reserve: the safe-area inset and call room. */
	function roomUnderReserve(): number {
		return tailSpacerRef ? parseFloat(getComputedStyle(tailSpacerRef).scrollMarginBottom) || 0 : 0;
	}

	function rowGapPx(): number {
		return chatColumnRef ? parseFloat(getComputedStyle(chatColumnRef).rowGap) || 0 : 0;
	}

	function transcriptContentEnd(): number {
		if (!containerRef || !tailSpacerRef) return 0;
		return containerRef.scrollTop + tailSpacerRef.getBoundingClientRect().top
			- containerRef.getBoundingClientRect().top + tailControlsExtent();
	}

	function renderedFollowEnd(): number {
		if (!containerRef) return 0;
		// Call room stays held after hangup so the transcript does not move.
		// Use that same room for both control placement and the followed edge.
		const callRoom = callRoomPx();
		// An error-owned slot with no bubble left is not a visible control.
		const emptySlot = !!tailQueueSlotPx && !handoffSlotPx && !tailControlsRef?.querySelector('.pending-messages')?.firstElementChild;
		const controls = [tailControlsRef, tailErrorRef].filter((el): el is HTMLDivElement =>
			!!el && el.getBoundingClientRect().height > 0 && !(el === tailControlsRef && emptySlot));
		if (controls.length) {
			// The error was read above the queue. Keep that trailing slot in the
			// followed edge after Stop removes its bubbles; following only the
			// remaining banner bottom lets it move within the viewport (#1113).
			const end = Math.max(...controls.map(el => el.getBoundingClientRect().bottom
				+ (el === tailErrorRef ? tailErrorOffsetPx : 0))) + MIN_TRANSCRIPT_TAIL_RESERVE + callRoom;
			return containerRef.scrollTop + end - containerRef.getBoundingClientRect().top;
		}
		return proseFollowEnd();
	}

	/** Keep prose (and the working line in its existing 24px tail) above the
	 * held call room, without changing the zero-room follow coordinates. */
	function proseFollowEnd(): number {
		const callRoom = callRoomPx();
		return transcriptContentEnd() + (callRoom > 0 ? callRoom + MIN_TRANSCRIPT_TAIL_RESERVE : 0);
	}

	function callRoomPx(): number {
		return chatColumnRef ? parseFloat(getComputedStyle(chatColumnRef).getPropertyValue('--call-dock-reserve')) || 0 : 0;
	}

	/**
	 * The least reserve either reserve pass may apply: room below the prose up to
	 * the viewport end the reader is owed. Every reserve pass takes the max of this
	 * and what it computes, after the controls, gaps and breathing room are added:
	 * the anchored pass, the passive one, and the passive one's no-prompt fallback
	 * for a reader who is not following. Other writers only grow the reserve or
	 * hand it between the two (cancelCurrentTurnAnchor), never below this.
	 *
	 * A followed reader is owed the viewport end the boundary effect captured:
	 * dequeue and its delivered user row are separate commits, so the read viewport
	 * stays available between them and later content consumes it. That floor holds
	 * only the room that sat below the prose when it was captured: prose that
	 * shrinks under a follower (a live work run folding into one label as new prose
	 * starts) is not held. Holding it kept scrollTop on the old end and, once the
	 * shrink outgrew the view, left a whole blank viewport above the stream.
	 *
	 * Rule: a reader who is not following is owed their own viewport end, so the
	 * applied reserve drops by at most the room below their view and never clamps
	 * scrollTop. It may grow freely. The floor is read from painted geometry, not
	 * from any remembered share, so repeated passes over one layout cannot give the
	 * same room up twice. Once following resumes, the plain followed value applies.
	 * Both floors leave out the safe-area inset and call room, which the padding
	 * adds under the reserve. Counting that room as reserve let a follower scroll
	 * into it and be owed it again, one inset further down on every pass.
	 * A zero-height pane has no view to measure, so it holds the applied reserve.
	 */
	function readingFloorReserve(): number {
		if (!containerRef || !tailSpacerRef || windowShifting) return 0;
		if (!shouldAutoScroll && !containerRef.clientHeight) return Math.max(tailReservePx, latestTurnTailPx);
		const { proseEnd, reserveStart } = floorGeometry();
		// A remount refresh can run after publishing the reserve but before
		// applying the saved scrollTop. Honor the destination until it is set.
		const restoring = pendingReadingRestore?.container === containerRef &&
			pendingReadingRestore.version === windowShiftVersion ? pendingReadingRestore.top : 0;
		const owedEnd = shouldAutoScroll
			? followedViewportEnd - Math.max(0, followedProseEnd - proseEnd)
			: Math.max(containerRef.scrollTop, restoring) + containerRef.clientHeight;
		return Math.max(0, owedEnd - reserveStart - roomUnderReserve());
	}

	/**
	 * Pre-render, while following: owe the painted viewport end over the painted
	 * prose end, both read from this one layout (lastKnownScrollTop can still be
	 * the end before a clamp). The floor already owed carries over less the prose
	 * that collapsed under it since its capture: a later queue bubble's room is
	 * owed in full, and a fold's collapsed prose is not held again.
	 */
	function captureFollowedFloor() {
		if (!containerRef) return;
		const { proseEnd } = floorGeometry();
		const carried = followedViewportEnd - Math.max(0, followedProseEnd - proseEnd);
		followedViewportEnd = Math.max(carried, containerRef.scrollTop + containerRef.clientHeight);
		followedProseEnd = proseEnd;
	}

	/** The in-flow task row is a control, not prose: when Stop removes it, keep
	 * its room just like a departing queued bubble. Only shrinkage above that
	 * row (e.g. a folding tool list) should shorten the followed viewport. */
	function floorGeometry() {
		if (!containerRef || !tailSpacerRef) return { proseEnd: 0, reserveStart: 0 };
		const origin = containerRef.scrollTop - containerRef.getBoundingClientRect().top;
		const reserveStart = origin + tailSpacerRef.getBoundingClientRect().top;
		const previous = tailSpacerRef.previousElementSibling;
		const proseEnd = previous?.hasAttribute('data-transcript-task-row')
			? origin + previous.getBoundingClientRect().top : reserveStart;
		return { proseEnd, reserveStart };
	}

	async function maintainCurrentTurnAnchor(initial = false, beforeShrink?: number) {
		if (!containerRef || !tailSpacerRef || !currentTurnAnchorId) return;
		const maintainedTurnId = currentTurnAnchorId;
		const maintainedWindowVersion = windowShiftVersion;
		const anchor = document.getElementById(turnAnchorId(maintainedTurnId));
		if (!anchor || !containerRef.contains(anchor)) {
			// A hidden page mounts no new rows (transcriptWindow.pauseWhenHidden):
			// a queued prompt delivered while the device is closed has no row yet.
			// It keeps its anchor until the window mounts it on visibility.
			if (document.hidden) return;
			cancelCurrentTurnAnchor();
			return;
		}

		const containerBox = containerRef.getBoundingClientRect();
		const anchorTop = containerRef.scrollTop + anchor.getBoundingClientRect().top - containerBox.top;
		const contentEnd = transcriptContentEnd();
		const contentAfterAnchor = Math.max(0, contentEnd - anchorTop);
		// As in refreshLatestTurnTailReserve: a clamp that the reserve is about to
		// grow back under must not read as the reader moving up (followGrowthNow).
		// lastKnownScrollTop stays: it is the place to restore (beforeShrink).
		const clamped = followerClamp();
		if (clamped) lastScrollMetrics = clampToRestore = clamped;
		tailReservePx = Math.max(readingFloorReserve(), resolveAnchoredTailReserve({
			clientHeight: containerRef.clientHeight - roomUnderReserve(),
			contentAfterAnchor,
			anchorOffset: restOffset(anchorTop)
		}) + tailControlsExtent());
		// Once this anchor has measured, a passive reserve measured before it (a
		// taller queue, say) has no owner left to shrink it.
		if (latestTurnTailPx > tailReservePx) latestTurnTailPx = tailReservePx;
		await tick();
		if (clampToRestore === clamped) clampToRestore = null;
		if (!containerRef || currentTurnAnchorId !== maintainedTurnId
			|| maintainedWindowVersion !== windowShiftVersion || windowShifting) return;

		if (initial) {
			setProgrammaticScrollTop(resolveCurrentTurnAnchorScrollTop(anchorTop, restOffset(anchorTop)));
		} else {
			// A tail control can leave before its replacement arrives (queue,
			// error, Stop). Give back its room and undo any browser clamp in this
			// same microtask, before it can paint a bounce. Window eviction owns
			// its own coordinates and must not restore an old absolute scrollTop.
			if (beforeShrink !== undefined && !windowShifting && shouldAutoScroll && beforeShrink > containerRef.scrollTop) {
				setProgrammaticScrollTop(beforeShrink);
			}
			const delta = resolveAnchoredRevealDelta(
				containerRef.scrollTop,
				containerRef.clientHeight,
				renderedFollowEnd()
			);
			if (delta > 0) setProgrammaticScrollTop(containerRef.scrollTop + delta);
		}
		updateJumpToLatestVisibility();
		updateCurrentTurnIndex();
	}

	/**
	 * Follow growth in the task that caused it. Anything later lets the browser
	 * paint or score everything below the growth, queued bubbles included, as
	 * moved. Reveal overflow only: the blank reserve under the content is about to
	 * be given back, and scrolling into it would come straight back. Scroll only:
	 * changing the reserve here would mutate what is observed.
	 */
	function followGrowthNow() {
		if (!containerRef || !tailSpacerRef || selectionBlocksNavigation) return;
		// Not-sent rows preserve the stopped reader (#1066), unless an error
		// below them is already the visible tail being followed. Keyed on the
		// failure, like its held slot: a banner that stepped aside for its turn's
		// Error row (#1341) still leaves that slot docked at the bottom.
		if (restingOnNotSentRows(notSentHold.messages) && !$activeSession.error) return;
		if (!currentTurnAnchorId && !shouldAutoScroll) return;
		// The reader is moving the transcript up (Tab to a button above, find in
		// page) and its scroll event is still to come. Following now would undo the
		// move before anything saw it. While a turn runs only their input says so,
		// never the position: a run that folds and the next words filling its room
		// leave the view just as far up at the same height. At rest nothing folds,
		// and a move without input (voice control, a screen reader) is theirs too.
		const metrics = readScrollMetrics();
		if (metrics && !windowShifting && !pendingScrollToBottom &&
			((readerIsScrolling() && isReaderScrollUp(clampToRestore?.scrollTop ?? lastKnownScrollTop, metrics)) ||
				(!$activeSession.isStreaming && lastScrollMetrics && !nextStickToBottom(true, lastScrollMetrics, metrics)))) {
			readerMoved = true; // handleScroll saves the place and pages for it.
			return disengageAutoScroll();
		}
		const contentEnd = renderedFollowEnd();
		const delta = resolveAnchoredRevealDelta(containerRef.scrollTop, containerRef.clientHeight, contentEnd);
		if (delta > 0) setProgrammaticScrollTop(containerRef.scrollTop + delta);
		// Nothing moved, so no scroll event will take this layout as the baseline.
		// A shorter pane stays unseen: followPaneHeight still has to act on it.
		else if (metrics?.scrollTop === lastKnownScrollTop && metrics.clientHeight >= (lastScrollMetrics?.clientHeight ?? 0)) lastScrollMetrics = metrics;
	}

	/** Refresh the reserve first: at the bottom of a stale one, the next refresh scrolls the reader straight back. */
	async function pinBelowCurrentReserve() {
		if (!shouldAutoScroll) return;
		refreshLatestTurnTailReserve();
		await tick();
		if (shouldAutoScroll) scrollToBottom();
	}

	function scheduleCurrentTurnAnchorMaintenance(initial = false) {
		if (!currentTurnAnchorId) return;
		if (anchorMaintenanceRaf !== null) cancelAnimationFrame(anchorMaintenanceRaf);
		// A later request replaces the frame, not a new prompt's first placement.
		// Sending after Stop turns following back on, and the effects that read it
		// ask for maintenance in the same tick as the send; dropping the placement
		// left the prompt low with its reserve below, for the reply to jump (#1321).
		if (initial) anchorPlacementOwedFor = currentTurnAnchorId;
		anchorMaintenanceRaf = requestAnimationFrame(() => {
			anchorMaintenanceRaf = null;
			const place = anchorPlacementOwedFor !== null && anchorPlacementOwedFor === currentTurnAnchorId;
			anchorPlacementOwedFor = null;
			void maintainCurrentTurnAnchor(place);
		});
	}

	/**
	 * Keep enough trailing room below the transcript for the LATEST user turn to
	 * sit at the viewport top when scrolled fully down. The anchored-turn reserve
	 * only covers a freshly-sent prompt; once it releases (or on session load),
	 * this recomputes the same geometry from the last navigable user message so
	 * scroll-to-bottom and timeline navigation can both reach "prompt first on
	 * screen". Shrinks one-for-one as the response grows, bottoming out at the
	 * normal breathing-room reserve.
	 */
	function latestTurnTailNow(pendingRemoval?: HTMLElement): number | null {
		if (!containerRef || !tailSpacerRef || currentTurnAnchorId) return null;
		const latestTurnId = transcript.latestUserTurnId;
		const anchor = latestTurnId ? document.getElementById(turnAnchorId(latestTurnId)) : null;
		if (!anchor || !containerRef.contains(anchor)) {
			// No prompt is mounted: none yet, or the window paged it out. Without
			// its anchor there is no prompt-first room to calculate, but queued and
			// error controls dock in this reserve and still need it; without them
			// the queue grows up over the rows above it. A follower gets just that
			// (#1747); a reader who is not following keeps their place, as below.
			const room = MIN_TRANSCRIPT_TAIL_RESERVE + tailControlsExtent();
			return shouldAutoScroll ? room : Math.max(readingFloorReserve(), room);
		}
		const containerBox = containerRef.getBoundingClientRect();
		const anchorTop = containerRef.scrollTop + anchor.getBoundingClientRect().top - containerBox.top;
		const contentEnd = transcriptContentEnd();
		// A disclosure after this anchor consumes its reserve. Restore that room in
		// the SAME DOM commit as removal, before native layout can clamp scrollTop.
		// Earlier-turn removal moves both anchor and content end, so has no delta.
		let removedHeight = 0;
		if (pendingRemoval && (anchor.compareDocumentPosition(pendingRemoval) & Node.DOCUMENT_POSITION_FOLLOWING)) {
			const style = getComputedStyle(pendingRemoval);
			removedHeight = pendingRemoval.getBoundingClientRect().height
				+ (Number.parseFloat(style.marginTop) || 0) + (Number.parseFloat(style.marginBottom) || 0);
		}
		return Math.max(readingFloorReserve(), resolveAnchoredTailReserve({
			clientHeight: containerRef.clientHeight - roomUnderReserve(),
			contentAfterAnchor: Math.max(0, contentEnd - anchorTop - removedHeight),
			anchorOffset: restOffset(anchorTop)
		}) + tailControlsExtent());
	}

	function refreshLatestTurnTailReserve() {
		// Content that shrank may have clamped a follower to the new bottom. Take
		// that as the baseline before the reserve grows back under it, or the
		// clamp's own scroll event would read as the reader moving up.
		const clamped = followerClamp();
		if (clamped) {
			lastKnownScrollTop = clamped.scrollTop;
			lastScrollMetrics = clamped;
		}
		const tail = latestTurnTailNow();
		if (tail !== null && tail !== latestTurnTailPx) latestTurnTailPx = tail;
	}

	/** Where shrinking content left a follower: at the new bottom, above their place. */
	function followerClamp(): ScrollMetrics | null {
		const metrics = shouldAutoScroll ? readScrollMetrics() : null;
		return metrics && metrics.scrollTop < lastKnownScrollTop && distanceFromBottom(metrics) <= 1 ? metrics : null;
	}

	function scheduleLatestTurnTailRefresh() {
		if (currentTurnAnchorId) return;
		requestAnimationFrame(() => { void tick().then(refreshLatestTurnTailReserve); });
	}

	function startCurrentTurnAnchor(messageId: string, fromQueue = false) {
		if (!fromQueue) {
			followedViewportEnd = followedProseEnd = 0;
			presentedTailError = null;
			tailErrorOffsetPx = 0;
			tailQueueSlotPx = 0;
			handoffSlotPx = 0;
		}
		currentTurnAnchorId = messageId;
		shouldAutoScroll = true;
		clearJumpRevealTimer();
		showJumpToLatest = false;
	}

	function dismissTailError() {
		presentedTailError = null;
		tailErrorOffsetPx = 0;
		tailQueueSlotPx = 0;
		handoffSlotPx = 0;
		liveActiveSession.clearError();
	}

	/**
	 * Where a stopped turn leaves the reader: where they are. The rows are the end
	 * of the turn, so nothing more is coming to follow. Rows that fit keep a reader
	 * at the bottom; rows past the fold release following, and Jump to latest shows
	 * the way to them. Without this any later height change would follow them down.
	 */
	async function stayWhereNotSentRowsLeftTheReader() {
		cancelCurrentTurnAnchor(true);
		await tick();
		refreshLatestTurnTailReserve();
		await tick();
		// An already-visible error is the followed reading surface, after the
		// queued rows. Keep that banner in place as Stop returns their words;
		// ordinary Stop still preserves the transcript exactly as in #1066.
		// The failure, not its banner, owns that surface (#1341).
		if ($activeSession.error && shouldAutoScroll && !pendingScrollToBottom) {
			followGrowthNow();
			updateJumpToLatestVisibility();
			updateCurrentTurnIndex();
			return;
		}
		const metrics = readScrollMetrics();
		if (!metrics || !shouldAutoScroll || pendingScrollToBottom) return;
		if (metrics.scrollHeight - metrics.clientHeight - metrics.scrollTop > 1) {
			shouldAutoScroll = false;
			scheduleReadingAnchorCapture();
		}
		updateJumpToLatestVisibility(metrics);
		updateCurrentTurnIndex();
	}

	const notSentRowsArrival = createNotSentRowsArrival();
	$effect(() => {
		if (!notSentRowsArrival($activeSession.sessionId, notSentHold.messages)) return;
		if (untrack(() => shouldAutoScroll && !pendingScrollToBottom)) void stayWhereNotSentRowsLeftTheReader();
	});

	function jumpToLatest() {
		applyMountedRange(transcriptWindow.toTail(), false);
		if (transcriptWindow.selectionLimited) return;
		revealedTurnId = null;
		clearJumpRevealTimer();
		showJumpToLatest = false;
		manualNavigationReleaseUntil = 0;
		pendingScrollToBottom = false;
		shouldAutoScroll = true;
		cancelCurrentTurnAnchor();
		tick().then(() => requestAnimationFrame(() => {
			scrollToBottom();
			scheduleLatestTurnTailRefresh();
		}));
	}

	/** The end of the transcript as laid out. A row drawn below its place (a
	 *  glide's transform) stretches scrollHeight for as long as it plays; going
	 *  to the bottom then left the reader on blank space, which the floors kept. */
	function transcriptEnd(): number {
		if (!containerRef) return 0;
		if (!chatColumnRef) return containerRef.scrollHeight;
		const end = containerRef.scrollTop + chatColumnRef.getBoundingClientRect().bottom - containerRef.getBoundingClientRect().top;
		return Math.min(containerRef.scrollHeight, Math.ceil(end));
	}

	function scrollToBottom() {
		// Deferred mount/resize/settle callbacks may outlive the user's release.
		if (selectionBlocksNavigation || (!shouldAutoScroll && !pendingScrollToBottom)) return;
		if (containerRef) {
			clearJumpRevealTimer();
			showJumpToLatest = false;
			programmaticScrollDepth++;
			const preSH = containerRef.scrollHeight;
			const preST = containerRef.scrollTop;
			const preCH = containerRef.clientHeight;
			// Content that grew has not shrunk the reserve below it yet. The bottom of
			// that stale reserve is too far: the next refresh would pull the reader
			// straight back, a one-frame bounce of everything on screen.
			const tailNow = latestTurnTailNow();
			const staleTail = tailNow === null
				? 0
				: Math.max(0, Math.max(tailReservePx, latestTurnTailPx) - Math.max(tailReservePx, tailNow));
			containerRef.scrollTop = transcriptEnd() - containerRef.clientHeight - staleTail;
			lastKnownScrollTop = containerRef.scrollTop;
			// Refresh the scroll-direction baseline so a later genuine user scroll
			// is measured against where WE left the viewport (the bottom), not a
			// stale pre-scroll position that would read as a false scroll-up.
			lastScrollMetrics = readScrollMetrics();
			// eslint-disable-next-line no-console
			if (STREAM_DEBUG) console.log(`[AS] scrollToBottom preSH=${preSH} preST=${preST} preCH=${preCH} postST=${containerRef.scrollTop} postSH=${containerRef.scrollHeight} depth=${programmaticScrollDepth}`);
			// Use double RAF to ensure scroll events from this programmatic scroll are ignored
			// Single RAF isn't enough - browser may fire scroll events across multiple frames
			requestAnimationFrame(() => {
				requestAnimationFrame(() => {
					programmaticScrollDepth = Math.max(0, programmaticScrollDepth - 1);
					updateJumpToLatestVisibility();
					updateCurrentTurnIndex();
				});
			});
		}
	}

	// Trailing write of the reading position into the session store once
	// scrolling pauses (#1282). A switch writes the leaving session's position
	// into its own saved snapshot, never into the store of the one entered.
	const scrollTopPersist = createScrollTopPersist({
		delayMs: 250,
		currentKey: () => $liveActiveSession.sessionId ?? 'new',
		writeCurrent: (position) => liveActiveSession.setScrollTop(position),
		writeLeft: (key, position) => sessionEphemeralCache.patchScrollTop(key, position)
	});

	// #865: a width change (phone rotation, window resize) reflows every row
	// above the reader at the same scrollTop. The browser's own scroll anchoring
	// does not cover it: the column's padding/gap change at the phone breakpoint
	// suppresses it in Chromium, and iOS WebKit has none. So the row under the
	// top edge is remembered per scroll frame, at the width it was measured at,
	// and put back where it was when the container observer sees a new width.
	let readingAnchor: (ReadingAnchor & { width: number }) | null = null;
	let observedWidth = 0;
	let readingAnchorRaf: number | null = null;

	function captureReadingAnchor() {
		if (!containerRef || !chatColumnRef) return;
		// Not reading mid-transcript (following the bottom or the live turn):
		// forget the old row so a later width change can't jump back to it.
		if (shouldAutoScroll || currentTurnAnchorId) { readingAnchor = null; return; }
		const width = containerRef.clientWidth;
		// A width the observer has not handled yet: this layout is already
		// reflowed, so it no longer says where the reader was. Keep the old one.
		if (width !== observedWidth) return;
		const viewTop = containerRef.getBoundingClientRect().top;
		const rows = chatColumnRef.querySelectorAll<HTMLElement>(':scope > [data-transcript-key]');
		let low = 0, high = rows.length - 1, found = -1;
		while (low <= high) {
			const mid = (low + high) >> 1;
			if (rows[mid].getBoundingClientRect().bottom > viewTop + 1) { found = mid; high = mid - 1; } else low = mid + 1;
		}
		const row = rows[found];
		if (!row?.dataset.transcriptKey) { readingAnchor = null; return; }
		const box = row.getBoundingClientRect();
		readingAnchor = { ...readingAnchorOf(row.dataset.transcriptKey, box.top, box.height, viewTop), width };
	}

	function scheduleReadingAnchorCapture() {
		if (readingAnchorRaf !== null) return;
		readingAnchorRaf = requestAnimationFrame(() => {
			readingAnchorRaf = null;
			captureReadingAnchor();
		});
	}

	/** Container observer: after a width change, put the reader back on their row. */
	function restoreReadingAnchorOnWidthChange() {
		if (!containerRef) return;
		const width = containerRef.clientWidth;
		const changed = observedWidth > 0 && width !== observedWidth;
		observedWidth = width;
		const anchor = readingAnchor;
		if (changed && anchor && anchor.width !== width && !shouldAutoScroll && !currentTurnAnchorId && chatColumnRef) {
			const row = chatColumnRef.querySelector<HTMLElement>(`:scope > [data-transcript-key="${CSS.escape(anchor.key)}"]`);
			if (row) {
				const box = row.getBoundingClientRect();
				const delta = resolveReadingAnchorDelta(anchor, box.top, box.height, containerRef.getBoundingClientRect().top);
				if (Math.abs(delta) >= 1) {
					setProgrammaticScrollTop(containerRef.scrollTop + delta);
					lastScrollMetrics = readScrollMetrics();
				}
			}
		}
		scheduleReadingAnchorCapture();
	}

	/**
	 * Phone: a prompt card above the composer opened, folded or went, so the pane
	 * is shorter or taller by the card's height. A follower keeps the end in view:
	 * the floor taken in the taller pane is cut to the view that is left, or the
	 * bottom would lie past the last message in room nobody reads. A reader who is
	 * not following can be moved when the taller pane reaches the end; the place
	 * they had is given back when the pane shrinks again, unless they moved since.
	 */
	let placeBeforeTaller: { sessionId: string | null; version: number; top: number; movedTo: number } | null = null;
	/** The taller pane ran out of transcript and the browser moved the reader: runs before the new position is recorded. */
	function notePlaceBeforeTaller() {
		const before = lastScrollMetrics;
		if (!platform.isMobile || !containerRef || !before || shouldAutoScroll || currentTurnAnchorId) return;
		const { scrollTop, clientHeight, scrollHeight } = containerRef;
		if (clientHeight - before.clientHeight < 1 || before.scrollTop - scrollTop <= 1 || scrollHeight - clientHeight - scrollTop > 1) return;
		placeBeforeTaller = { sessionId: $activeSession.sessionId, version: windowShiftVersion, top: before.scrollTop, movedTo: scrollTop };
	}
	function keepPlaceAcrossPaneHeight(from: number, to: number) {
		if (!platform.isMobile || !containerRef || !from || !to) return;
		if (to > from) return notePlaceBeforeTaller();
		const place = placeBeforeTaller;
		placeBeforeTaller = null;
		if (place && place.sessionId === $activeSession.sessionId && place.version === windowShiftVersion && Math.abs(containerRef.scrollTop - place.movedTo) <= 1) {
			disengageAutoScroll();
			setProgrammaticScrollTop(place.top);
			return;
		}
		if (shouldAutoScroll) followedViewportEnd = Math.min(followedViewportEnd, containerRef.scrollTop + containerRef.clientHeight);
	}

	/**
	 * Desktop: an approval or a question took room under the transcript, or gave
	 * it back. A follower keeps their view in this same frame, so the glide that
	 * plays it (layout/prompt-motion.ts) starts from where the rows end up.
	 */
	function followPaneHeight(): boolean {
		const before = lastScrollMetrics;
		if (platform.isMobile || !containerRef || !before?.clientHeight || !shouldAutoScroll) return false;
		const height = containerRef.clientHeight;
		if (height && height < before.clientHeight) {
			followGrowthNow();
			// The room below was owed to the taller view: cut it to this one.
			followedViewportEnd = Math.min(followedViewportEnd, containerRef.scrollTop + height);
			lastScrollMetrics = readScrollMetrics();
			return false;
		}
		// The taller pane needs a larger reserve; without it the browser moved the
		// reader up. That scroll event comes before the pane's own resize.
		if (height <= before.clientHeight || before.scrollTop - containerRef.scrollTop <= 1) return false;
		lastScrollMetrics = { ...before, clientHeight: height };
		if (currentTurnAnchorId) void maintainCurrentTurnAnchor(false, before.scrollTop);
		else {
			refreshLatestTurnTailReserve();
			void tick().then(() => { if (shouldAutoScroll) setProgrammaticScrollTop(before.scrollTop); });
		}
		return true;
	}

	// Retained space is outside the mounted history. Reader paging approaches
	// that content edge, not document zero; use it for scroll and intent fallbacks.
	function olderEdgeDistance(scrollTop: number) {
		return scrollTop - leadingGap - headHeight();
	}

	// Scrollbar drags, scroll keys and middle-click autoscroll emit no wheel or
	// touch event, and one over an open thought may only scroll its box. Note that
	// one is in progress, so handleScroll can tell the upward move it makes from
	// our own scrolling and layout.
	let pointerScrolling = false;
	let keyScrollingUntil = 0;
	/** The browser's find bar has the keyboard: until the page gets it back. */
	let finding = false;
	/** An upward move by the reader that the next scroll frame still has to handle. */
	let readerMoved = false;
	/** Outlasts a smooth key scroll; a held key repeats and extends it. */
	const KEY_SCROLL_MS = 1000;
	function readerIsScrolling(): boolean {
		return pointerScrolling || finding || performance.now() < keyScrollingUntil;
	}
	/**
	 * An open thought scrolls inside its own box, and scrolling up in there is not
	 * leaving the end of the chat. Past its top the browser moves the chat instead,
	 * at once or with the next gesture: handleScroll sees that move, as for a key.
	 */
	function overOpenThought(target: EventTarget | null): boolean {
		if (!(target instanceof Element) || !target.closest('.thinking-content.boxed')) return false;
		keyScrollingUntil = performance.now() + KEY_SCROLL_MS;
		return true;
	}
	$effect(() => {
		if (!isMounted) return;
		let autoscrolling = false;
		const pointerdown = (e: PointerEvent) => {
			// Any press counts: an overlay scrollbar has no gutter to test for, and
			// selecting text past the top edge scrolls too.
			pointerScrolling = e.pointerType !== 'touch' && e.button <= 1 &&
				e.target instanceof Node && !!containerRef?.contains(e.target);
			finding = false;
			// Autoscroll goes on after its button is released, until the next press.
			autoscrolling = pointerScrolling && e.button === 1;
		};
		// Chrome sends no pointerup for a scrollbar; the next plain move says it ended.
		const released = (e: PointerEvent) => { if (!autoscrolling && !(e.buttons & 1)) pointerScrolling = false; };
		const keydown = (e: KeyboardEvent) => {
			const editing = e.target instanceof HTMLElement &&
				(e.target.isContentEditable || !!e.target.closest('input, textarea, select'));
			// Tab scrolls to what it focuses, from a text field too.
			if (e.key === 'Tab' || isScrollUpKey(e, editing)) keyScrollingUntil = performance.now() + KEY_SCROLL_MS;
			// A later key or press that reaches the page says the find bar is not in use.
			finding = isFindKey(e);
		};
		const focused = () => { finding = false; };
		// A click takes the reader up in the chat (revealInTranscript). Its scroll may
		// be one event, so it counts as theirs like a key's: saved, and paged for.
		const jumpUp = (e: Event) => {
			if (!containerRef?.scrollTop || !(e.target instanceof Node) || !containerRef.contains(e.target)) return;
			readerMoved = true;
			disengageAutoScroll();
		};
		const passive = { capture: true, passive: true };
		document.addEventListener('pointerdown', pointerdown, passive);
		document.addEventListener('pointermove', released, passive);
		document.addEventListener('pointerup', released, passive);
		document.addEventListener('keydown', keydown, passive);
		document.addEventListener(READER_JUMP_UP, jumpUp);
		window.addEventListener('focus', focused);
		return () => {
			document.removeEventListener('pointerdown', pointerdown, passive);
			document.removeEventListener('pointermove', released, passive);
			document.removeEventListener('pointerup', released, passive);
			document.removeEventListener('keydown', keydown, passive);
			document.removeEventListener(READER_JUMP_UP, jumpUp);
			window.removeEventListener('focus', focused);
		};
	});

	function handleScroll() {
		if (!containerRef) return;
		if (anchorRounding && containerRef.scrollTop !== anchorRounding.scrollTop) anchorRounding = null;
		notePlaceBeforeTaller();
		scheduleReadingAnchorCapture();
		if (followPaneHeight()) return;
		// A fast reply keeps the guard below up on every frame, and the next delta
		// would take the reader back down. Their own move passes it: it may be the
		// only scroll event of a jump, so it must also save the place and page.
		if (!windowShifting && readerIsScrolling()) {
			const metrics = readScrollMetrics();
			if (metrics && isReaderScrollUp(lastKnownScrollTop, metrics)) {
				readerMoved = true;
				if (shouldAutoScroll) disengageAutoScroll();
			}
		}
		if (programmaticScrollDepth > 0 && !readerMoved) {
			// Scroll event triggered by (or racing with) a programmatic scroll or a
			// resize-induced scrollTop clamp. Make no auto-scroll decision, but keep
			// the baseline current — otherwise a later genuine user scroll is measured
			// against a stale pre-scroll position and falsely flagged as a scroll-up,
			// disabling auto-scroll mid-stream (the "chat scrolls up after send" bug).
			lastKnownScrollTop = containerRef.scrollTop;
			lastScrollMetrics = readScrollMetrics();
			return;
		}

		// Throttle to one handler per animation frame to prevent main thread blocking
		if (scrollRafPending) return;
		scrollRafPending = true;
		requestAnimationFrame(() => {
			scrollRafPending = false;
			const byReader = readerMoved;
			readerMoved = false;
			if (!containerRef) return;
			if (programmaticScrollDepth > 0 && !byReader) {
				lastKnownScrollTop = containerRef.scrollTop;
				lastScrollMetrics = readScrollMetrics();
				return;
			}

			const cacheKey = $activeSession.sessionId ?? 'new';
			const currentScrollTop = containerRef.scrollTop;
			const currentMetrics = readScrollMetrics();

			// Shift only in the reader's direction, never in response to our own
			// anchor restoration or a rail jump. Loading older rows ends following,
			// so a follower the layout moved up a little must not ask for them.
			if (!windowShifting && Date.now() >= manualNavigationReleaseUntil) {
				const previousTop = lastScrollMetrics?.scrollTop ?? currentScrollTop;
				const lead = pagingLead(containerRef.clientHeight);
				const readingUp = currentScrollTop < previousTop && (!shouldAutoScroll ||
					(!!lastScrollMetrics && !!currentMetrics && !nextStickToBottom(true, lastScrollMetrics, currentMetrics)));
				if (readingUp && earlierShown && olderEdgeDistance(currentScrollTop) < lead) {
					loadOlderItems(true);
				} else if (currentScrollTop > previousTop && mountedEnd < displayItems.length &&
					containerRef.scrollHeight - currentScrollTop - containerRef.clientHeight < lead) {
					loadNewerItems();
				}
			}

			// Save scroll position to non-reactive cache (doesn't trigger effects)
			scrollPositionCache.set(cacheKey, currentScrollTop);
			// Also save to session store for cross-session persistence — but not
			// per frame: every write publishes a new active-session object to all
			// of its subscribers (#1282). Restores read the cache above first.
			scrollTopPersist.schedule(cacheKey, currentScrollTop);
			// The reader has moved on from where the pill took them.
			if (pillReveal?.sessionId === $activeSession.sessionId) pillReveal = null;

			// Decide the next stick-to-bottom flag via the pure, unit-tested helper.
			// It enables when the user is at/near the bottom, disables on a
			// deliberate scroll-up, and ignores sub-threshold layout jitter and
			// content-growth-below-the-fold (which would otherwise falsely toggle
			// the flag). On the very first event we have no prior baseline, so just
			// trust the near-bottom geometry.
			if (currentMetrics) {
				const prev = lastScrollMetrics ?? currentMetrics;
				const next = nextStickToBottom(shouldAutoScroll, prev, currentMetrics);
				// Smooth turn navigation must not accidentally re-arm follow mode merely
				// because its destination happens to be near the live edge.
				// Reaching the live edge while text is selected must not re-arm
				// follow mode and re-fill the pinned reading window underneath it.
				const resolvedNext = Date.now() < manualNavigationReleaseUntil || mountedEnd < displayItems.length || pinnedTranscriptRange() !== null ? false : next;
				// eslint-disable-next-line no-console
				if (STREAM_DEBUG && resolvedNext !== shouldAutoScroll) console.log(`[AS] handleScroll ${resolvedNext ? 'ENABLE' : 'DISABLE'} currST=${currentScrollTop} prevST=${prev.scrollTop} SH=${currentMetrics.scrollHeight} CH=${currentMetrics.clientHeight}`);
				const leftBottom = shouldAutoScroll && !resolvedNext;
				shouldAutoScroll = resolvedNext;
				lastScrollMetrics = currentMetrics;
				if (leftBottom) {
					// The followed floor holds the live edge the reader just left. As for
					// wheel/touch (disengageAutoScroll), they own their place now, and a
					// later return to the bottom re-measures rather than restore it.
					followedViewportEnd = followedProseEnd = 0;
					// #865: the capture queued by this scroll ran while still following
					// the bottom; take the reading row now that the reader has left it.
					scheduleReadingAnchorCapture();
				}
				// Scrollbar, keyboard, and accessibility scrolling do not emit our
				// wheel/touch intent hooks. Release the controlled prompt anchor as
				// soon as ordinary scroll geometry says the reader left the live edge.
				if (!resolvedNext && currentTurnAnchorId) cancelCurrentTurnAnchor();
				updateJumpToLatestVisibility(currentMetrics);
			}

			lastKnownScrollTop = currentScrollTop;
			updateCurrentTurnIndex();
		});
	}

	/**
	 * Release stick-to-bottom in response to a genuine user scroll-up gesture.
	 *
	 * This is THE fix for "streaming yanks me back to the bottom even though I
	 * scrolled up to read". While streaming, scrollToBottom() fires on every
	 * delta, so programmaticScrollDepth is elevated almost continuously and
	 * handleScroll keeps swallowing the user's scroll-up (the programmatic-scroll
	 * guard) — shouldAutoScroll never flips false and the next message/tool call
	 * drags them back down. Wheel/touch events are emitted ONLY for real user
	 * input (never by a programmatic scrollTop assignment), so they let us
	 * disengage immediately, regardless of the guard.
	 *
	 * Re-engagement is left to handleScroll: once disengaged, no programmatic
	 * scroll fires, so the guard clears and a normal scroll back to the bottom
	 * re-sticks via nextStickToBottom().
	 */
	function disengageAutoScroll() {
		queuedPrompts.releaseStopFollow();
		followedViewportEnd = followedProseEnd = 0;
		cancelCurrentTurnAnchor();
		if (!shouldAutoScroll && !pendingScrollToBottom) return;
		// Stop any in-flight scroll settle so it can't keep fighting the user
		// after they've expressed intent to read earlier content.
		stopScrollSettle();
		pendingScrollToBottom = false;
		shouldAutoScroll = false;
		// eslint-disable-next-line no-console
		if (STREAM_DEBUG) console.log(`[AS] disengageAutoScroll (user gesture) ST=${containerRef?.scrollTop} SH=${containerRef?.scrollHeight} CH=${containerRef?.clientHeight}`);
	}

	// A reader-controlled disclosure is reading intent, not arriving content.
	// Use the same release as wheel/touch BEFORE its DOM height changes so queued
	// follow/settle callbacks cannot hide the focused header. No second scroll writer.
	function handleReaderDisclosure(event: MouseEvent): boolean {
		const sessionId = $activeSession.sessionId;
		if (sessionId !== $liveActiveSession.sessionId ||
			(transcriptActions && !transcriptActions.isCurrent(sessionId)) ||
			!(event.currentTarget instanceof HTMLElement) || !containerRef?.contains(event.currentTarget)) return false;
		disengageAutoScroll();
		const details = document.getElementById(event.currentTarget.getAttribute('aria-controls') ?? '');
		if (details && containerRef.contains(details)) {
			const tail = latestTurnTailNow(details);
			if (tail !== null) latestTurnTailPx = Math.max(latestTurnTailPx, tail);
		}
		return true;
	}

	// Wheel/trackpad: an upward wheel is an unambiguous intent to read earlier
	// content. Passive — we never preventDefault, just observe direction.
	function handleWheel(e: WheelEvent) {
		if (overOpenThought(e.target)) return;
		if (isUserScrollUpGesture(e.deltaY, 0)) disengageAutoScroll();
		// At the boundary the browser cannot emit another scroll event. This
		// also covers a gesture arriving during the last programmatic frame.
		if (e.deltaY < 0 && containerRef && olderEdgeDistance(containerRef.scrollTop) <= 1 && earlierShown && !windowShifting) loadOlderItems(true);
	}

	// Touch: accumulate downward travel from the gesture's lowest clientY.
	// Comparing only adjacent events misses slow drags made of many <8px steps.
	// Reset the baseline when direction reverses so a later scroll-up also releases.
	let touchLastY = 0;
	function handleTouchStart(e: TouchEvent) {
		touchLastY = e.touches[0]?.clientY ?? 0;
	}
	function handleTouchMove(e: TouchEvent) {
		const y = e.touches[0]?.clientY ?? touchLastY;
		const touchDeltaY = y - touchLastY; // finger moved down (>0) ⇒ scrolling up
		touchLastY = Math.min(touchLastY, y);
		if (overOpenThought(e.target)) return;
		if (isUserScrollUpGesture(0, touchDeltaY)) {
			disengageAutoScroll();
			if (containerRef && olderEdgeDistance(containerRef.scrollTop) <= 1 && earlierShown && !windowShifting) loadOlderItems(true);
			touchLastY = y;
		}
	}

	/**
	 * Put a reader who had scrolled up back at their saved offset. The range
	 * effect has already restored the same bounded slice the offset was measured
	 * in. Never mount all history to restore a reading position.
	 */
	function restoreReadingPosition(position: number) {
		shouldAutoScroll = false;
		const sessionId = get(activeSession).sessionId;
		const version = windowShiftVersion;
		programmaticScrollDepth++;
		void tick().then(async () => {
			const container = containerRef;
			const stillRestoring = () => container && container === containerRef &&
				version === windowShiftVersion && sessionId === get(activeSession).sessionId;
			if (!container || !stillRestoring()) {
				programmaticScrollDepth = Math.max(0, programmaticScrollDepth - 1);
				return;
			}
			const held = sessionId ? rewindReadingCache.get(sessionId) : undefined;
			if (held && position <= held.top && container.clientWidth === held.width && tailSpacerRef &&
				mountedStart === held.start && mountedEnd === held.end &&
				visibleItems[0] && displayItemKey(visibleItems[0]) === held.first &&
				visibleItems.at(-1) && displayItemKey(visibleItems[visibleItems.length - 1]) === held.last) {
				// Set the reserve before the browser can clamp the saved offset of
				// the short transcript to its new unpadded bottom.
				const { reserveStart } = floorGeometry();
				const reserve = Math.ceil(position + container.clientHeight - reserveStart);
				if (reserve > latestTurnTailPx) {
					const pending = { container, version, top: position };
					pendingReadingRestore = pending;
					latestTurnTailPx = reserve;
					await tick();
					if (pendingReadingRestore === pending) pendingReadingRestore = null;
					if (!stillRestoring()) {
						programmaticScrollDepth = Math.max(0, programmaticScrollDepth - 1);
						return;
					}
				}
			}
			container.scrollTop = position;
			lastKnownScrollTop = container.scrollTop;
			lastScrollMetrics = readScrollMetrics();
			requestAnimationFrame(() => {
				programmaticScrollDepth = Math.max(0, programmaticScrollDepth - 1);
				updateJumpToLatestVisibility();
				updateCurrentTurnIndex();
			});
		});
	}

	// Any row the reader opens or closes (reader-disclosure.ts). Opening one
	// releases following, like a fold, and the row stays where it was pressed.
	// Closing one gives its room back: without this the reading floor owed the
	// closed row's height to a reader who had scrolled into it, and left the
	// chat resting on blank space with the latest prompt out of place.
	let readerDisclosure: {
		toggle: HTMLElement; log: HTMLElement | null; edge: () => number | null; edgeAt: number; wasOpen: boolean;
		pastPrompt: boolean; sessionId: string | null; version: number;
	} | null = null;
	/** The chat was following when a disclosure released it; closing back at the end resumes. */
	let followedBeforeDisclosure: { sessionId: string | null } | null = null;

	function latestPromptTop(): number | null {
		const id = transcript.latestUserTurnId;
		const prompt = id ? document.getElementById(turnAnchorId(id)) : null;
		if (!prompt || !containerRef?.contains(prompt)) return null;
		return containerRef.scrollTop + prompt.getBoundingClientRect().top - containerRef.getBoundingClientRect().top;
	}

	/** Before the row changes: where the toggle is, and whether the reader was following. */
	function noteReaderDisclosure(event: MouseEvent) {
		const toggle = containerRef && disclosureToggle(event.target, containerRef);
		const sessionId = $activeSession.sessionId;
		if (!containerRef || !toggle || sessionId !== $liveActiveSession.sessionId ||
			(transcriptActions && !transcriptActions.isCurrent(sessionId))) return;
		const promptTop = latestPromptTop();
		// A pill off the screen whose thought is below the view, too: nothing the
		// reader sees moves as it closes, so there is no edge to hold.
		const thought = toggle.matches('.open-thought') && document.getElementById(toggle.getAttribute('aria-controls') ?? '');
		const below = thought && thought.getBoundingClientRect().top >= containerRef.getBoundingClientRect().bottom;
		const edge = below ? () => null : disclosureEdge(toggle);
		const noted = readerDisclosure = {
			toggle, log: toggle.closest<HTMLElement>('.worklog'), wasOpen: disclosureOpen(toggle),
			edge, edgeAt: edge() ?? 0,
			pastPrompt: promptTop !== null && containerRef.scrollTop >= resolveCurrentTurnAnchorScrollTop(promptTop, restOffset(promptTop)) - 1,
			sessionId, version: windowShiftVersion
		};
		// The running-tasks row below the transcript is a control: opening it
		// keeps the follower, whose view shows the list as it grows. So is the
		// pill, which opens a thought that is still growing.
		if (toggle.closest('[data-transcript-key]') && !toggle.closest('.action-slot')) {
			if (shouldAutoScroll) followedBeforeDisclosure = { sessionId };
			disengageAutoScroll();
		}
		// The change lands before the next paint; a click that changed nothing expires.
		requestAnimationFrame(() => requestAnimationFrame(() => { if (readerDisclosure === noted) readerDisclosure = null; }));
	}

	/** In the commit that opened or closed the row. True once it has taken the pass over. */
	function settleReaderDisclosure(): boolean {
		const noted = readerDisclosure;
		if (!noted || !containerRef || (noted.toggle.isConnected && disclosureOpen(noted.toggle) === noted.wasOpen)) return false;
		readerDisclosure = null;
		if (noted.sessionId !== $activeSession.sessionId || noted.version !== windowShiftVersion) return false;
		if (noted.wasOpen) {
			followedViewportEnd = followedProseEnd = 0;
			noted.log?.dispatchEvent(new CustomEvent(DISCLOSURE_CLOSED));
		}
		// A follower (the running-tasks row) is placed by the ordinary pass.
		if (shouldAutoScroll || currentTurnAnchorId) return false;
		void placeAfterDisclosure(noted);
		return true;
	}

	/**
	 * Following again would show the reader nothing new. Docked bubbles and an
	 * error end their own margin past the reveal, so with them the test is that
	 * they are in view where they are drawn, not where the reply leaves room: a
	 * reader who moved up has them below the fold and stays put.
	 */
	function nothingLeftToReveal(): boolean {
		const metrics = readScrollMetrics();
		if (!metrics) return false;
		return distanceFromBottom(metrics) <= 1 ||
			resolveAnchoredRevealDelta(metrics.scrollTop, metrics.clientHeight, renderedFollowEnd()) <= 1 ||
			(tailControlsExtent() > 0 &&
				renderedFollowEnd() - MIN_TRANSCRIPT_TAIL_RESERVE <= metrics.scrollTop + metrics.clientHeight + 1);
	}

	async function placeAfterDisclosure(noted: NonNullable<typeof readerDisclosure>) {
		if (!containerRef) return;
		const promptTop = latestPromptTop();
		const top = resolveDisclosureScrollTop({
			scrollTop: containerRef.scrollTop,
			edgeShift: (noted.edge() ?? noted.edgeAt) - noted.edgeAt,
			closed: noted.wasOpen,
			clientHeight: containerRef.clientHeight,
			contentEnd: proseFollowEnd(),
			promptTop,
			pastPrompt: noted.pastPrompt,
			anchorOffset: promptTop === null ? undefined : restOffset(promptTop)
		});
		// The reserve owes a reader their view, so move them off the closed row's
		// room before it is measured.
		if (top < containerRef.scrollTop) setProgrammaticScrollTop(top);
		const tail = latestTurnTailNow();
		if (tail !== null) latestTurnTailPx = tail;
		await tick();
		if (!containerRef || noted.sessionId !== $activeSession.sessionId || noted.version !== windowShiftVersion || windowShifting) return;
		setProgrammaticScrollTop(top);
		if (noted.wasOpen && followedBeforeDisclosure?.sessionId === noted.sessionId && nothingLeftToReveal() &&
			mountedEnd >= displayItems.length && pinnedTranscriptRange() === null) {
			followedBeforeDisclosure = null;
			shouldAutoScroll = true;
		}
		saveOwnMove();
		updateJumpToLatestVisibility();
		updateCurrentTurnIndex();
	}

	/** Our own move: handleScroll does not save it, and the old place belongs to another view. */
	function saveOwnMove() {
		if (!containerRef) return;
		const cacheKey = $activeSession.sessionId ?? 'new';
		scrollPositionCache.set(cacheKey, containerRef.scrollTop);
		scrollTopPersist.schedule(cacheKey, containerRef.scrollTop);
		scheduleReadingAnchorCapture();
	}

	/** How much of an element the reader can see. */
	function heightInView(element: Element | null | undefined): number {
		if (!element || !containerRef) return 0;
		const view = containerRef.getBoundingClientRect(), box = element.getBoundingClientRect();
		return Math.max(0, Math.min(box.bottom, view.bottom) - Math.max(box.top, view.top));
	}

	/** Where the pill took the reader, until they scroll by hand; `followed`: away from the live edge. */
	let pillReveal: { sessionId: string | null; id: string; followed: boolean } | null = null;

	/**
	 * The pill opens the thought where it ran. Rows that landed behind it since (a
	 * long post of another agent) can have pushed that off the screen: opening it
	 * then goes to the text, and closing it from there comes back to the pill, and
	 * to following if that is what the reader did.
	 */
	async function toggleLiveThought(event: MouseEvent) {
		const id = pillThoughtId;
		if (!id) return;
		const pill = event.currentTarget as HTMLElement;
		const sessionId = $activeSession.sessionId;
		thoughts.toggleLive();
		const opened = thoughts.liveOpen;
		await tick();
		if (opened && !document.getElementById(thoughtTextId(id))) {
			// Outside the slice of a long run the reader has paged: mount it there.
			// Only once, or the run would open again when this thought folds.
			revealedTurnId = id;
			await tick();
			revealedTurnId = null;
		}
		// Once the passes this set off have placed the rows, before the next paint.
		requestAnimationFrame(() => {
			if (!containerRef || sessionId !== $activeSession.sessionId) return;
			if (!opened) {
				const from = pillReveal;
				pillReveal = null;
				if (from?.sessionId === sessionId && from.id === id && (from.followed || !heightInView(pill))) jumpToLatest();
				return;
			}
			const text = document.getElementById(thoughtTextId(id));
			if (!text) return;
			const view = containerRef.getBoundingClientRect(), box = text.getBoundingClientRect();
			if (heightInView(text) >= Math.min(box.height, view.height) / 2) return;
			pillReveal = { sessionId, id, followed: shouldAutoScroll };
			if (shouldAutoScroll) followedBeforeDisclosure = { sessionId };
			disengageAutoScroll();
			setProgrammaticScrollTop(containerRef.scrollTop + box.top - view.top - 16 - (framed ? chatFrame!.topRoom : 0));
			saveOwnMove();
		});
	}

	// A thought opened from the pill is being read. When it ends it becomes a row
	// the reader opened, so it releases following as any other does. And while
	// they do not follow, the text in view stays where it is as headers arrive and
	// rows around it fold.
	const streamingThoughtId = $derived(streamingThought?.id ?? null);
	/** The thought of the last pass and its chat: ending is a change within one chat, whatever the pill says. */
	let lastThought: { chat: string | null | undefined; id: string } | null = null;
	let thoughtPlace: { text: HTMLElement; top: number } | null = null;
	$effect.pre(() => {
		void displayItems;
		const chat = activeSessionId;
		const id = streamingThoughtId;
		untrack(() => {
			const was = lastThought;
			lastThought = id ? { chat, id } : null;
			thoughtPlace = null;
			// A dropped connection takes its thought back: that one did not end.
			const ended = was && was.chat === chat && was.id !== id && thoughts.isRead(was.id) &&
				!!liveThought(projectedMessages, was.id);
			const container = containerRef;
			if (!container || (shouldAutoScroll && !ended)) return;
			const inView = (text: HTMLElement | null) => heightInView(text) > 0;
			const endedText = ended ? document.getElementById(thoughtTextId(was.id)) : null;
			const reading = inView(endedText) ? endedText : null;
			if (reading) {
				if (shouldAutoScroll) followedBeforeDisclosure = { sessionId: $activeSession.sessionId };
				disengageAutoScroll();
			}
			if (shouldAutoScroll) return;
			const text = reading ?? [...container.querySelectorAll<HTMLElement>('.thinking-content.boxed')].find(inView);
			if (text) thoughtPlace = { text, top: text.getBoundingClientRect().top };
		});
	});
	$effect(() => {
		void displayItems;
		void streamingThoughtId;
		untrack(() => {
			const place = thoughtPlace;
			thoughtPlace = null;
			if (!place) return;
			// A dropped connection took back a thought that had ended: nothing is left to hold.
			if (!place.text.isConnected && followedBeforeDisclosure?.sessionId === $activeSession.sessionId &&
				!projectedMessages.some((message) => thoughtTextId(message.id) === place.text.id)) {
				followedBeforeDisclosure = null;
				shouldAutoScroll = true;
				return;
			}
			const hold = () => {
				if (!place.text.isConnected || !containerRef || shouldAutoScroll || currentTurnAnchorId) return;
				const shift = place.text.getBoundingClientRect().top - place.top;
				if (Math.abs(shift) >= 1) setProgrammaticScrollTop(containerRef.scrollTop + shift);
			};
			hold();
			// Again once the height a work log holds has settled, before the next paint.
			void tick().then(hold);
		});
	});

	$effect(() => {
		const el = containerRef;
		if (!el) return;
		// Capture: before the row's own handler, wherever Svelte delegates it.
		el.addEventListener('click', noteReaderDisclosure, true);
		return () => el.removeEventListener('click', noteReaderDisclosure, true);
	});

	// Restore scroll position only on mount - not on every reactive update
	onMount(() => {
		isMounted = true;
		// Stamps data-fx="low" on <html> for the compositing-budget switch in
		// app.css (R13). Idempotent — the first component to mount wins.
		applyPerformanceProfile();
		// eslint-disable-next-line no-console
		if (STREAM_DEBUG) console.log(`[AS] onMount sid=${$activeSession.sessionId} msgLen=${$activeSession.messages.length}`);
		// Wait for DOM to be ready
		requestAnimationFrame(() => {
			if (!containerRef) return;

			const cacheKey = $activeSession.sessionId ?? 'new';
			// eslint-disable-next-line no-console
			if (STREAM_DEBUG) console.log(`[AS] onMount-raf cacheKey=${cacheKey} cachedPos=${scrollPositionCache.get(cacheKey)} cachedAutoS=${autoScrollCache.get(cacheKey)} sessionScrollTop=${$activeSession.scrollTop} SH=${containerRef.scrollHeight} ST=${containerRef.scrollTop} CH=${containerRef.clientHeight}`);

			// Check if user had explicitly scrolled up before this component
			// was destroyed. autoScrollCache tracks shouldAutoScroll state:
			//   true      = was at/near bottom (auto-scroll active)
			//   false     = user had scrolled up (auto-scroll paused)
			//   undefined = no prior state (first mount)
			// Default to scrolling to bottom for true and undefined.
			const wasAutoScrolling = autoScrollCache.get(cacheKey);
			const userScrolledUp = wasAutoScrolling === false;

			if (userScrolledUp) {
				// User intentionally scrolled up - restore their position
				const cachedPosition = scrollPositionCache.get(cacheKey);
				const storedPosition = cachedPosition ?? $activeSession.scrollTop;

				if (storedPosition > 0) {
					restoreReadingPosition(storedPosition);
				} else {
					// No saved position even though they scrolled up - scroll to bottom
					shouldAutoScroll = true;
					scrollToBottom();
				}
			} else if ($activeSession.messages.length > 0) {
				// Auto-scroll was on, or first visit - always show latest content.
				// Use scrollToBottomUntilStable so late-rendering content (tables,
				// code blocks) doesn't leave the viewport pinned above the bottom.
				// Covers the session-switch SKIP (no prevId) path where the switch
				// effect returns early and only this onMount scroll runs.
				shouldAutoScroll = true;
				pendingScrollToBottom = true;
				scrollToBottomUntilStable();
			}
			if (!currentTurnAnchorId) scheduleLatestTurnTailRefresh();
		});
	});

	// Save scroll position when component is destroyed (critical for card switching)
	let resizeObserver: ResizeObserver | null = null;

	// Handle visibility change (mobile: minimize Chrome and return)
	// When the page becomes visible again, if auto-scroll was enabled, re-scroll to bottom.
	// Mobile browsers often restore a stale scroll position from their history state,
	// causing the chat to appear scrolled to the middle instead of the bottom.
	function handleVisibilityChange() {
		applyMountedRange(transcriptWindow.pauseWhenHidden(document.hidden), !shouldAutoScroll);
		// eslint-disable-next-line no-console
		if (STREAM_DEBUG) console.log(`[AS] visibility=${document.visibilityState} autoS=${shouldAutoScroll} SH=${containerRef?.scrollHeight} ST=${containerRef?.scrollTop} CH=${containerRef?.clientHeight}`);
		if (document.visibilityState === 'visible' && shouldAutoScroll && containerRef) {
			// Use double RAF to ensure browser has finished any scroll restoration
			requestAnimationFrame(() => {
				requestAnimationFrame(() => {
					// An anchored prompt keeps its place, as on a resize: the bottom of
					// its reserve is blank room owed to the reply, not more transcript.
					if (currentTurnAnchorId) scheduleCurrentTurnAnchorMaintenance();
					else scrollToBottom();
				});
			});
		}
	}

	// Track visibility listener for cleanup
	let visibilityListenerAdded = false;

	$effect(() => {
		if (!isMounted) return;

		if (!visibilityListenerAdded) {
			document.addEventListener('visibilitychange', handleVisibilityChange);
			visibilityListenerAdded = true;
		}

		return () => {
			if (visibilityListenerAdded) {
				document.removeEventListener('visibilitychange', handleVisibilityChange);
				visibilityListenerAdded = false;
			}
		};
	});

	onDestroy(() => {
		stopScrollSettle();
		windowShiftVersion++;
		turnObserver?.disconnect();
		turnObserver = null;
		clearJumpRevealTimer();
		if (anchorMaintenanceRaf !== null) cancelAnimationFrame(anchorMaintenanceRaf);
		if (readingAnchorRaf !== null) cancelAnimationFrame(readingAnchorRaf);
		const cacheKey = $activeSession.sessionId ?? 'new';
		scrollTopPersist.cancel();

		if (containerRef) {
			// eslint-disable-next-line no-console
			if (STREAM_DEBUG) console.log(`[AS] onDestroy saving cacheKey=${cacheKey} ST=${containerRef.scrollTop} autoS=${shouldAutoScroll} SH=${containerRef.scrollHeight} CH=${containerRef.clientHeight}`);
			// A container already out of the layout reads 0: keep the reader's
			// last captured position then (readLeavingScrollTop).
			const leftAt = readLeavingScrollTop(containerRef, scrollPositionCache.get(cacheKey));
			if (leftAt !== undefined) {
				scrollPositionCache.set(cacheKey, leftAt);
				scrollTopPersist.destroy(cacheKey, leftAt);
			}
			// Persist auto-scroll state so remounting this component
			// (e.g. returning from settings) resumes at the right position
			autoScrollCache.set(cacheKey, shouldAutoScroll);
		}
		// Clean up resize observer
		if (resizeObserver) {
			resizeObserver.disconnect();
			resizeObserver = null;
		}
	});

	// ── Session-switch scroll save/restore ─────────────────────────────
	// Replaces the old {#key $activeSession.sessionId} pattern in ChatView
	// that destroyed/recreated this component on every sessionId change.
	// That pattern caused a Svelte 5 reactivity edge case where the
	// recreated component lost reactive store updates during new session
	// creation (sessionId: undefined → new ID).
	let prevTrackedSessionId = $state<string | null | undefined>(undefined);

	$effect(() => {
		const currentId = $activeSession.sessionId;
		const prevId = untrack(() => prevTrackedSessionId);

		if (currentId === prevId) return;
		if (prevId) {
			cancelCurrentTurnAnchor();
			clearJumpRevealTimer();
			showJumpToLatest = false;
			// Anchors from the old transcript are gone; their cached visibility
			// must not decide the new session's rail position.
			turnVisibility.clear();
		}

		// eslint-disable-next-line no-console
		if (STREAM_DEBUG) console.log(`[AS] session-switch effect from=${prevId} to=${currentId} msgLen=${$activeSession.messages.length} lastId=${$activeSession.messages[$activeSession.messages.length - 1]?.id} lastRole=${$activeSession.messages[$activeSession.messages.length - 1]?.role} SH=${containerRef?.scrollHeight} ST=${containerRef?.scrollTop} CH=${containerRef?.clientHeight}`);

		// Save scroll state for the old session (if any). This effect runs after
		// the DOM already shows the session entered, so the container's
		// scrollTop is NOT the leaving session's: a short or still-loading
		// transcript has clamped it, often to 0. Save the position captured from
		// the reader's last scroll frame instead (the per-frame cache holds the
		// same value when no deferred write is pending).
		if (prevId) {
			// The store already holds the session being entered: the position goes
			// into the snapshot the switcher saved for the leaving session.
			const leftAt = scrollTopPersist.leave(prevId, scrollPositionCache.get(prevId));
			if (leftAt !== undefined) scrollPositionCache.set(prevId, leftAt);
			// "Scrolled up" only when the reader's last scroll frame was away from
			// the bottom too, so a flag a loading layout shift flipped by mistake
			// cannot strand the chat above its bottom on the way back (#805).
			autoScrollCache.set(prevId, shouldAutoScroll || (lastScrollMetrics !== null && isNearBottom(lastScrollMetrics)));
			// Prevent unbounded growth over long usage
			evictOldest(scrollPositionCache, SCROLL_CACHE_MAX);
			evictOldest(autoScrollCache, SCROLL_CACHE_MAX);
		} else {
			scrollTopPersist.cancel();
		}

		prevTrackedSessionId = currentId;

		// Skip scroll restore for initial sessionId assignment on new sessions
		// (undefined → new ID). The component is already at the correct position
		// (bottom) from onMount, and restoring would fight the initial render.
		if (!prevId) {
			// eslint-disable-next-line no-console
			if (STREAM_DEBUG) console.log(`[AS] session-switch SKIP (no prevId) to=${currentId}`);
			return;
		}

		// A chat the reader left scrolled up comes back at the same spot (#805),
		// when its transcript is already here: the range effect restored the
		// slice that offset was measured in. Anything else opens at the bottom.
		// The message tracking takes the current tail as seen, so the change
		// effect does not read the shown transcript as a new prompt to follow.
		const switchedState = $activeSession;
		const returnTo = autoScrollCache.get(currentId ?? 'new') === false && currentId
			? scrollPositionCache.get(currentId) ?? switchedState.scrollTop
			: 0;
		if (returnTo > 0 && switchedState.messages.length > 0 && !switchedState.isLoadingSession && !switchedState.isRestoringSession) {
			pendingScrollToBottom = false;
			prevMessagesLength = switchedState.messages.length;
			prevLastContent = untrack(() => lastMessageContent);
			prevLastMetadata = untrack(() => lastMessageMetadata);
			restoreReadingPosition(returnTo);
			return;
		}

		// Otherwise scroll to bottom on session switch.
		pendingScrollToBottom = true;
		shouldAutoScroll = true;
		// Reset message tracking so the message-change effect fires even if
		// the new session has the same message count as the previous one.
		prevMessagesLength = -1;
		prevLastContent = '';
		prevLastMetadata = null;

		// While the new session's history is still in flight the column is EMPTY:
		// settling it is layout work against nothing, and pendingScrollToBottom
		// already guarantees a settle once the transcript lands (S11). Sessions
		// whose transcript is already in the store still settle immediately.
		tick().then(async () => {
			if (!containerRef) return;
			const state = $activeSession;
			if (state.isLoadingSession || state.isRestoringSession || state.messages.length === 0) {
				return;
			}
			// The reserve still fits the chat just left. Size it for this one first,
			// or the chat opens above its bottom and hops down a frame later.
			refreshLatestTurnTailReserve();
			await tick();
			if (!containerRef || $activeSession.sessionId !== currentId) return;
			scrollToBottomUntilStable();
			scheduleLatestTurnTailRefresh();
		});
	});

	// A tapped agent notification (#2261) names a post card: once the linked
	// chat has opened and loaded, release the bottom pin and bring that card
	// into view. A card not drawn within FOCUS_WAIT_MS (older than the mounted
	// window, or gone) leaves the chat at the bottom, where the newest post is.
	const FOCUS_WAIT_MS = 15_000;
	let focusDeadline: { focus: PendingFocus; at: number } | null = null;
	$effect(() => {
		// Checked first: with no focus waiting (every ordinary chat) the effect
		// reads nothing else, so streaming updates never re-run it.
		const focus = $pendingFocus;
		if (!focus) return;
		const sessionId = $activeSession.sessionId;
		const settled = $pendingDeepLink === null && !$activeSession.isLoadingSession;
		const container = containerRef;
		if (!settled || !container) return;
		if (sessionId !== focus.sessionId) {
			if (sessionId) pendingFocus.set(null); // The reader went elsewhere.
			return;
		}
		if (focusDeadline?.focus !== focus) focusDeadline = { focus, at: Date.now() + FOCUS_WAIT_MS };
		const deadline = focusDeadline.at;
		let timer: ReturnType<typeof setTimeout> | undefined;
		const attempt = () => {
			if (agentPostCard(container, focus.postId)) {
				disengageAutoScroll();
				focusAgentPost(focus.postId, container);
				pendingFocus.set(null);
			} else if (Date.now() >= deadline) {
				pendingFocus.set(null);
			} else {
				timer = setTimeout(attempt, 250);
			}
		};
		// After the frame that settles the opened chat at the bottom.
		timer = setTimeout(attempt, 50);
		return () => clearTimeout(timer);
	});

	// Observe container size changes (e.g., when input area expands/contracts)
	// This maintains auto-scroll when the chat input island grows, which would
	// otherwise change the scrollbar and break the "near bottom" detection
	$effect(() => {
		if (!containerRef || !isMounted) return;

		// Clean up previous observer
		if (resizeObserver) {
			resizeObserver.disconnect();
		}

		resizeObserver = new ResizeObserver((entries) => {
			restoreReadingAnchorOnWidthChange();
			// The reading line is a fraction of the viewport height, so the turn
			// observer's root margin has to be rebuilt when the container resizes.
			const height = entries[0]?.contentRect.height;
			if (typeof height === 'number' && Math.abs(height - viewportHeight) >= 1) {
				keepPlaceAcrossPaneHeight(viewportHeight, height);
				followPaneHeight();
				viewportHeight = height;
			}
			updateCurrentTurnIndex();
			if (currentTurnAnchorId) {
				scheduleCurrentTurnAnchorMaintenance();
				return;
			}
			scheduleLatestTurnTailRefresh();
			// If auto-scroll is enabled and we're supposed to be at bottom,
			// ensure we stay at bottom after resize
			if (shouldAutoScroll && containerRef) {
				// eslint-disable-next-line no-console
				if (STREAM_DEBUG) console.log(`[AS] resizeObserver → scrollToBottom SH=${containerRef.scrollHeight} ST=${containerRef.scrollTop} CH=${containerRef.clientHeight}`);
				// Use requestAnimationFrame to ensure layout is complete
				requestAnimationFrame(() => {
					scrollToBottom();
				});
			}
		});

		resizeObserver.observe(containerRef);

		return () => {
			if (resizeObserver) {
				resizeObserver.disconnect();
			}
		};
	});

	// Follow rendered height, not just the last message's data. Tool results,
	// work-log folds and asynchronous Markdown can lay out after the content
	// effect's scroll, without changing the viewport or last-message signal.
	$effect(() => {
		if (!chatColumnRef || !containerRef || !isMounted) return;
		let raf: number | null = null;
		const observer = new ResizeObserver(() => {
			if (raf !== null) return;
			raf = requestAnimationFrame(async () => {
				raf = null;
				if (!containerRef) return;
				// A row the reader expanded or folded changes how far into it they are.
				captureReadingAnchor();
				if (currentTurnAnchorId) {
					scheduleCurrentTurnAnchorMaintenance();
					return;
				}
				refreshLatestTurnTailReserve();
				await tick();
				// Upward input can release following while the layout work is queued.
				if (shouldAutoScroll) followGrowthNow();
				updateJumpToLatestVisibility();
			});
		});
		observer.observe(chatColumnRef);
		return () => {
			observer.disconnect();
			if (raf !== null) cancelAnimationFrame(raf);
		};
	});

	// A docked bubble that grows under a shown banner (a narrower column wraps
	// it) lifts the banner before that paint, in a reserve pass that sizes the
	// reserve with it (placeErrorBanner).
	$effect(() => {
		const list = pendingMessages.length && bannerError ? tailControlsRef?.querySelector('.pending-messages') : null;
		if (!list) return;
		const observer = new ResizeObserver(() => {
			if (!presentedTailError || handoffSlotPx) return;
			if (currentTurnAnchorId) void maintainCurrentTurnAnchor();
			else refreshLatestTurnTailReserve();
		});
		observer.observe(list);
		return () => observer.disconnect();
	});

	// What a reader who was away kept (the floor that held their place, and a
	// banner lift; see readingFloorReserve and placeErrorBanner) is given back once
	// they follow again: re-measure in a reserve pass. A dismissed banner or a
	// drained queue leaves no tail control to ask for it. A handoff hold gives
	// its blank back itself, after its paint.
	$effect(() => {
		if (!shouldAutoScroll) return;
		// Following again on its own ends what an open row had put on hold.
		followedBeforeDisclosure = null;
		untrack(() => {
			if (handoffSlotPx) return;
			if (currentTurnAnchorId) scheduleCurrentTurnAnchorMaintenance();
			else scheduleLatestTurnTailRefresh();
		});
	});

	// A browser clamp belongs to the render that caused it, not to the reader.
	// Protect terminal/queue/row-boundary commits before the DOM can shrink.
	// Otherwise handleScroll can release following before a post-render observer
	// gets a chance to restore the reserve. Real wheel/touch intent still cancels
	// immediately through disengageAutoScroll, even inside this transaction.
	let layoutBoundary = '';
	let tailSendContext = '';
	let tailSendRevision = 0;
	let handoffMark: QueueHandoffMark | null = null;
	$effect.pre(() => {
		const s = $activeSession;
		let takeoverBlank = 0;
		const sendContext = s.sessionId ?? '';
		if (sendContext !== tailSendContext) {
			tailSendContext = sendContext;
			tailSendRevision = 0;
		}
		// A fresh local send may only append a queued echo (or no echo). Consume
		// its explicit intent before error capture; automatic dequeue and Stop do
		// not publish one. Ignore late sends belonging to a different view.
		const intent = s.localSendIntent;
		if (sendContext && intent && intent.sessionId === s.sessionId && intent.revision > tailSendRevision) {
			tailSendRevision = intent.revision;
			presentedTailError = null;
			tailErrorOffsetPx = 0;
			// A queued send docks one more bubble under a live handoff hold; only
			// an error's slot is the send's to give back.
			if (!untrack(() => handoffSlotPx)) tailQueueSlotPx = 0;
		}
		if (s.sessionId !== followedFloorContext?.sessionId || (!s.messages.length && !s.isStreaming)) {
			presentedTailError = null;
			tailErrorOffsetPx = 0;
			tailQueueSlotPx = 0;
			handoffSlotPx = 0;
		}
		// The slot belongs to the failure, not to its banner: when the banner
		// steps aside for the turn's own Error row (#1341), dequeue must still
		// leave the queue slot's geometry alone.
		if (s.error && !presentedTailError) {
			const box = tailControlsRef?.getBoundingClientRect();
			const row = tailControlsRef?.querySelector('.pending-messages')?.firstElementChild;
			// Queue auto-handoff may clear/enrich the same failure before Stop.
			// Its already-painted slot belongs to this reading context, not to the
			// next error string or the queue's now-empty height. The banner goes
			// above the bubbles docked now; a handoff hold's blank is not theirs.
			const docked = box && row ? box.bottom - row.getBoundingClientRect().top : 0;
			tailErrorOffsetPx = tailErrorBaselinePx = docked > 0 ? docked + rowGapPx() : 0;
			tailErrorWidthPx = box?.width ?? 0;
			// A live hold's blank is no longer reserved (freed after the floor capture below).
			if (untrack(() => handoffSlotPx) && shouldAutoScroll && !windowShifting) takeoverBlank = Math.max(0, (box?.height ?? 0) - docked - heldBlankPx);
			// The queue and error are one already-presented slot. Keep its outer
			// geometry too: dequeue can coincide with transcript growth/follow,
			// otherwise the bottom-docked wrapper shrinks in that same paint.
			// The error takes the slot over: the handoff hold ends here.
			tailQueueSlotPx = box?.height ?? 0;
			handoffSlotPx = 0;
			handoffHold++;
			heldBlankPx = 0;
			presentedTailError = s.error;
		}
		// A queued prompt's row can land in the same commit its bubble leaves
		// (#1052). The row's follow scroll and the slot's shrink in one paint
		// read as a shift, so hold the painted slot. After that paint the reserve
		// passes give its blank back (queueSlotExtent).
		const mark = { sessionId: s.sessionId, messages: s.messages.length, queued: s.queuedMessages.length };
		const handoff = landedFromQueue(handoffMark, mark) && s.isStreaming && !s.stopRequestedTurnId && !presentedTailError;
		handoffMark = mark;
		if (handoff) {
			const pendingHeight = tailControlsRef?.getBoundingClientRect().height ?? 0;
			if (pendingHeight > untrack(() => tailQueueSlotPx)) {
				tailQueueSlotPx = pendingHeight;
				handoffSlotPx = pendingHeight;
				handoffPainted = false;
				heldBlankPx = 0;
				// A later hold (even at the same height) or an error owns readiness now.
				const hold = ++handoffHold;
				requestAnimationFrame(() => requestAnimationFrame(() => {
					if (hold !== handoffHold || !handoffSlotPx) return;
					handoffPainted = true;
					// A turn can end with the handoff; give back what fits now.
					if (!shouldAutoScroll) return;
					if (currentTurnAnchorId) void maintainCurrentTurnAnchor();
					else refreshLatestTurnTailReserve();
				}));
			}
		}
		const resetFloor = s.sessionId !== followedFloorContext?.sessionId || (!s.messages.length && !s.isStreaming) || untrack(() => windowShifting);
		if (resetFloor) {
			followedViewportEnd = followedProseEnd = 0;
			followedFloorContext = { sessionId: s.sessionId };
		}
		const boundary = `${s.sessionId}:${s.messages.length}:${s.isStreaming}:${s.liveTurnId}:${bannerError}:${tailSendRevision}:${s.queuedMessages.map(m => `${m.id}:${m.status ?? ''}`).join(',')}`;
		const unchanged = boundary === layoutBoundary;
		if (!unchanged) transcriptRevision++;
		layoutBoundary = boundary;
		// lastKnownScrollTop still belongs to the outgoing/cleared slice here.
		const follow = !unchanged && !resetFloor && untrack(() => isMounted && shouldAutoScroll) && !!containerRef;
		const beforeTop = untrack(() => lastKnownScrollTop);
		if (follow && containerRef) captureFollowedFloor();
		if (takeoverBlank) freeFollowedFloor(takeoverBlank);
		if (!follow) return;
		const sessionId = s.sessionId;
		const version = untrack(() => windowShiftVersion);
		const context = followedFloorContext;
		programmaticScrollDepth++;
		void tick().then(() => {
			if (context === followedFloorContext && version === windowShiftVersion && get(activeSession).sessionId === sessionId && !windowShifting && untrack(() => shouldAutoScroll)) {
				if (currentTurnAnchorId) void maintainCurrentTurnAnchor(false, beforeTop);
				followGrowthNow();
			}
			requestAnimationFrame(() => { programmaticScrollDepth = Math.max(0, programmaticScrollDepth - 1); });
		});
		// Same-context boundaries still need their follow work. The owner identity
		// changes on switch/clear; the existing window version handles eviction.
	});

	// Rendered geometry has one lifecycle, including the terminal error, queue
	// handoff and Stop frames. Disconnecting on streaming=false discarded those
	// mutations and left the slower ResizeObserver/rAF to correct visible rows.
	$effect(() => {
		if (!chatColumnRef) return;
		const observer = new MutationObserver(() => {
			if ($activeSession.isStreaming) transcriptRevision++;
			if (windowShifting || settleReaderDisclosure()) return;
			// Size controls for scrolled-up readers too, without moving them.
			if (!currentTurnAnchorId) refreshLatestTurnTailReserve();
			if (!shouldAutoScroll) return;
			if (currentTurnAnchorId) void maintainCurrentTurnAnchor(false, lastKnownScrollTop);
			followGrowthNow();
		});
		observer.observe(chatColumnRef, { subtree: true, childList: true, characterData: true, attributes: true });
		return () => observer.disconnect();
	});

	// Re-pin to the bottom once a late-loading image/video actually decodes.
	//
	// Screenshots (tool results) and generated media render via {@html} with no
	// intrinsic size until the browser decodes them. The content effect's
	// scrollToBottom() fires against the PRE-decode layout — zero-height media —
	// so the new image lands below the fold. `load`/`loadeddata` don't bubble,
	// but they DO fire during the capture phase on ancestors, so a single
	// capture-phase listener on the container catches every child <img>/<video>
	// the instant it finishes loading. We only re-pin while stick-to-bottom is
	// still engaged, so a user who scrolled up to read isn't yanked back down.
	$effect(() => {
		if (!containerRef || !isMounted) return;
		const el = containerRef;
		const onMediaLoad = (e: Event) => {
			const t = e.target as HTMLElement | null;
			if (!t || (t.tagName !== 'IMG' && t.tagName !== 'VIDEO')) return;
			if (!shouldAutoScroll) return;
			if (currentTurnAnchorId) {
				scheduleCurrentTurnAnchorMaintenance();
				return;
			}
			scheduleLatestTurnTailRefresh();
			// eslint-disable-next-line no-console
			if (STREAM_DEBUG) console.log(`[AS] media load → scrollToBottom tag=${t.tagName} SH=${el.scrollHeight} ST=${el.scrollTop} CH=${el.clientHeight}`);
			requestAnimationFrame(() => { if (shouldAutoScroll) scrollToBottom(); });
		};
		// capture: load/loadeddata do not bubble, so a delegated listener must
		// observe the capture phase to receive them from descendant media.
		el.addEventListener('load', onMediaLoad, true);
		el.addEventListener('loadeddata', onMediaLoad, true);
		return () => {
			el.removeEventListener('load', onMediaLoad, true);
			el.removeEventListener('loadeddata', onMediaLoad, true);
		};
	});

	// Keep the working line in view when it appears. It stands below the last
	// message and is no content change, so the content-scroll effect does not
	// follow it and it would land just past the viewport's end. While following,
	// pin across two frames: the pill can lay out a frame late. A reader who
	// scrolled up is left where they are.
	$effect(() => {
		if (!showWorkingLine || !containerRef || !isMounted) return;
		if (!shouldAutoScroll) return;
		if (currentTurnAnchorId) {
			tick().then(() => scheduleCurrentTurnAnchorMaintenance());
			return;
		}
		tick().then(async () => {
			await pinBelowCurrentReserve();
			requestAnimationFrame(() => {
				if (shouldAutoScroll) scrollToBottom();
			});
		});
	});

	// Prompts sent but not yet handed to the model — rendered as bubbles below the
	// transcript (see PendingMessages).
	const stopBubbles = createStopBubbleHold();
	const pendingMessages = $derived(stopBubbles(
		$activeSession.sessionId,
		withHeldBubbles(notSentHold.bubbles, $activeSession.queuedMessages ?? []),
		stopPressedOn($activeSession.stopRequestedTurnId, $activeSession.liveTurnId),
		$activeSession.messages
	));
	const pendingPeerMessages = $derived($activeSession.pendingPeerMessages ?? []);
	const pendingRunningTool = $derived(
		pendingMessages.length && $activeSession.isStreaming ? runningToolName($activeSession.messages) : null
	);

	// Give a queue handoff's held slot back. Shrinking it above a docked bubble
	// moves the slot's top edge. In a paint that also grows the reply and
	// follows it, the browser scores that as a shift of the controls
	// (queue-while-busy, #1623). An empty slot paints nothing, so once no bubble
	// is docked under it the slot goes straight back.
	$effect.pre(() => {
		if (pendingMessages.length || !handoffSlotPx) return;
		if (!presentedTailError && untrack(() => tailQueueSlotPx) === handoffSlotPx) tailQueueSlotPx = 0;
		handoffSlotPx = 0;
		heldBlankPx = 0;
	});

	// Keep a freshly-sent pending bubble in view. The content effect below tracks
	// `messages` only, so appending to `queuedMessages` grows the column without
	// scheduling any scroll. Mirrors the gap-indicator effect: respect the current
	// turn anchor when one is live, and never yank a user who scrolled up to read.
	$effect(() => {
		if (pendingMessages.length + pendingPeerMessages.length === 0 || !containerRef || !isMounted) return;
		if (!shouldAutoScroll) return;
		if (currentTurnAnchorId) {
			tick().then(() => scheduleCurrentTurnAnchorMaintenance());
			return;
		}
		tick().then(async () => {
			await pinBelowCurrentReserve();
			requestAnimationFrame(() => {
				if (shouldAutoScroll) scrollToBottom();
			});
		});
	});

	// Track previous values to detect actual content changes (not just re-renders)
	let prevMessagesLength = $state(0);
	let prevNewestId: string | undefined;
	let prevLastContent = $state('');
	let prevLastMetadata = $state<string | null>(null);

	// Get last message content for streaming detection (includes toolInput for TodoWrite)
	// Also tracks thinking block content — thinking blocks are inserted before the
	// streaming assistant message, so only watching the last message misses them.
	const lastMessageContent = $derived.by(() => {
		const msgs = $activeSession.messages;
		if (msgs.length === 0) return '';

		const lastMsg = msgs[msgs.length - 1];
		let content = '';

		// For tool_use messages, track toolInput changes (especially TodoWrite)
		if (lastMsg.type === 'tool_use') {
			if (lastMsg.toolInput) content = JSON.stringify(lastMsg.toolInput);
			// During streaming, toolInput is not yet parsed — track partialToolInput
			// so auto-scroll triggers as content streams in (e.g. TodoWrite).
			else if (lastMsg.partialToolInput) content = lastMsg.partialToolInput;
			// A screenshot (e.g. browser automation) landing on the last tool call
			// grows the layout but never touches toolInput — fold its presence in
			// so the scroll effect re-fires when it arrives. The image-load listener
			// then re-pins once the browser has actually decoded it.
			if (lastMsg.toolScreenshot) content += `|s:${lastMsg.toolScreenshot.length}`;
		} else {
			content = lastMsg.content || '';
		}

		// Track thinking block content length so growing thinking triggers scroll.
		// Thinking blocks sit before the streaming assistant message, so their
		// content changes are invisible if we only watch the last message.
		// Scan backwards (max 3 messages) to find the nearest thinking block.
		for (let i = msgs.length - 1; i >= Math.max(0, msgs.length - 3); i--) {
			if (msgs[i].type === 'thinking') {
				content += `|t:${(msgs[i].content || '').length}`;
				break;
			}
		}

		return content;
	});

	// Get metadata for the last assistant message that has metadata (cost/duration
	// rendered there). This message may not be the absolute last in the array
	// (e.g. a TodoWrite tool_use could follow it).
	// Resolved by the single transcript walk rather than its own findLast over
	// the whole array per fold (R3).
	const lastMessageMetadata = $derived.by(() => {
		const m = transcript.lastAssistantMetadata;
		if (!m) return null;
		return JSON.stringify({
			cost: m.cost_usd ?? m.total_cost_usd,
			duration: m.duration_ms
		});
	});

	// Prompts seen waiting in this session's queue, until their row lands in the
	// transcript (#863). Cleared on a session switch.
	const queuedPrompts = createQueuedPromptTracker();
	let queuedPromptsSession: string | null | undefined;
	$effect.pre(() => {
		const sessionId = $activeSession.sessionId;
		const queued = $activeSession.queuedMessages;
		const sameSession = sessionId === queuedPromptsSession;
		if (!sameSession) {
			queuedPrompts.reset();
			queuedPromptsSession = sessionId;
		}
		queuedPrompts.observe(queued, sameSession && !!$activeSession.stopRequestedTurnId);
	});

	// Watch for message changes and streaming content updates
	$effect(() => {
		// Only run after mount and when there's actual content change
		if (!isMounted) return;

		// Get current values
		const currentLength = $activeSession.messages.length;
		const currentContent = lastMessageContent;
		const currentMetadata = lastMessageMetadata;

		// Older turns loaded above the ones on screen are not new messages.
		const newestId = $activeSession.messages[currentLength - 1]?.id;
		if (olderTurnsArrived && newestId === prevNewestId) prevMessagesLength = currentLength;
		olderTurnsArrived = false;
		prevNewestId = newestId;

		// Only scroll if there's an actual change (new message, content update, or metadata added)
		const hasNewMessage = currentLength !== prevMessagesLength;
		const hasContentChange = currentContent !== prevLastContent;
		const hasMetadataChange = currentMetadata !== prevLastMetadata;

		// Bug fix: when user sends a message, the ChatInput shrinks (clears text),
		// causing the scroll container to grow. The browser adjusts scrollTop downward,
		// which handleScroll misinterprets as a user scroll-up and disables autoscroll.
		// A new user message ALWAYS re-engages stick-to-bottom — they always want to
		// see the response to what they just sent, regardless of where they'd scrolled
		// (see shouldAutoScrollOnChange in auto-scroll.ts).
		const newestMessage = currentLength > 0
			? $activeSession.messages[currentLength - 1]
			: null;
		// A prompt queued earlier lands here when its turn starts, long after the
		// send (#863): it follows only a reader already at the bottom.
		const { fromQueue, followsStop } = hasNewMessage && newestMessage?.role === 'user'
			? queuedPrompts.classify(newestMessage)
			: { fromQueue: false, followsStop: false };
		const newUserMessage = hasNewMessage && !!newestMessage && isNavigableUserTurn(newestMessage) && (!fromQueue || followsStop || shouldAutoScroll);
		const newUserCommand = hasNewMessage && newestMessage?.role === 'user' && newestMessage.type === 'command';
		if (newUserMessage) {
			shouldAutoScroll = true;
			if (newestMessage.id) startCurrentTurnAnchor(newestMessage.id, fromQueue);
		} else if (newUserCommand) {
			// Command rows are user-authored but intentionally have no turn-navigation
			// anchor. Preserve the previous bottom-pinning behavior for them.
			shouldAutoScroll = true;
		}

		if (hasNewMessage || hasContentChange) {
			const newest = $activeSession.messages[currentLength - 1];
			// eslint-disable-next-line no-console
			if (STREAM_DEBUG) console.log(`[AS] effect len=${currentLength} prevLen=${prevMessagesLength} newMsg=${hasNewMessage} contentChg=${hasContentChange} autoS=${shouldAutoScroll} pend=${pendingScrollToBottom} newestId=${newest?.id} newestRole=${newest?.role} newestType=${newest?.type} newestStreaming=${newest?.streaming} cLen=${(newest?.content || '').length} SH=${containerRef?.scrollHeight} ST=${containerRef?.scrollTop} CH=${containerRef?.clientHeight}`);
		}

		// Scroll to bottom on content changes when the pure decision says so
		// (stuck to bottom, or a new user message), OR if a session switch is
		// pending scroll-to-bottom (messages just loaded).
		const shouldScroll =
			shouldAutoScrollOnChange(shouldAutoScroll, newUserMessage) || pendingScrollToBottom;
		if ((hasNewMessage || hasContentChange || hasMetadataChange) && shouldScroll && containerRef) {
			const wasPending = pendingScrollToBottom;
			if (pendingScrollToBottom) {
				pendingScrollToBottom = false;
				shouldAutoScroll = true;
			}
			if (wasPending) {
				// Session switch: use aggressive scroll that retries until DOM is stable.
				// Large content (tables, code blocks) may take multiple frames to render.
				tick().then(async () => {
					// A desktop prompt can shrink the pane before this row lands and
					// before the pane's own resize is seen. The room below is still the
					// taller pane's then, and its bottom is blank: fit it first.
					if (!platform.isMobile && containerRef) {
						followPaneHeight();
						// It misses a shrink that a scroll event measured before it.
						followedViewportEnd = Math.min(followedViewportEnd, containerRef.scrollTop + containerRef.clientHeight);
						if (currentTurnAnchorId) await maintainCurrentTurnAnchor();
						else refreshLatestTurnTailReserve();
						await tick();
					}
					scrollToBottomUntilStable();
				});
			} else if (newUserMessage) {
				// The newly-sent prompt owns a stable top anchor. Its responsive tail
				// reserve leaves the response room to grow beneath it.
				tick().then(() => scheduleCurrentTurnAnchorMaintenance(!fromQueue));
			} else if (currentTurnAnchorId) {
				// While the reserve remains, growth consumes blank room without moving
				// the prompt. Once it is exhausted, reveal only the new overflow.
				tick().then(() => scheduleCurrentTurnAnchorMaintenance());
			} else {
				// Normal streaming: single scroll is enough. Re-check shouldAutoScroll
				// in the deferred callback — the user may have scrolled up (wheel/touch
				// disengage) in the frames between scheduling this and it running, and
				// we must not yank them back down after they've released.
				tick().then(() => requestAnimationFrame(pinBelowCurrentReserve));
			}
		}
		if (!currentTurnAnchorId && (hasNewMessage || hasContentChange)) {
			scheduleLatestTurnTailRefresh();
		}

		// Update previous values
		prevMessagesLength = currentLength;
		prevLastContent = currentContent;
		prevLastMetadata = currentMetadata;
	});

	// Settlement changes presentation, not the reader's destination. Followers
	// keep the live edge; readers who left it keep their place. Prompt-first
	// navigation belongs to an explicit send/rail/jump, never turn completion.
	$effect(() => {
		const sessionId = $activeSession.sessionId;
		const unsettled = latestTurnUnsettled;
		if (sessionId !== settleSessionId) {
			settleSessionId = sessionId;
			readingAnchor = null; // #865: never restore another chat's row
			wasLatestTurnUnsettled = unsettled;
			return;
		}
		const wasUnsettled = wasLatestTurnUnsettled;
		wasLatestTurnUnsettled = unsettled;
		if (!isMounted || !wasUnsettled || unsettled) return;
		const following = untrack(() => shouldAutoScroll);
		if (!shouldFollowLatestTurnOnSettle(wasUnsettled, unsettled, following)) {
			scheduleLatestTurnTailRefresh();
			void tick().then(() => updateCurrentTurnIndex());
			return;
		}
		// Settling can still change the reply's height; the rows' rule holds through it.
		if (untrack(() => restingOnNotSentRows(notSentHold.messages))) {
			void stayWhereNotSentRowsLeftTheReader();
			return;
		}
		cancelCurrentTurnAnchor(true);
		void tick().then(async () => {
			if (!containerRef || !untrack(() => shouldAutoScroll)) return;
			refreshLatestTurnTailReserve();
			await tick();
			if (!containerRef || !untrack(() => shouldAutoScroll)) return;
			followGrowthNow();
			updateCurrentTurnIndex();
		});
	});
</script>

<div class="transcript-shell" class:has-turn-nav={turnNavigationItems.length >= 2} data-ui-mount={UI_MOUNT.messageArea}>
<!-- Unsend verdicts are announced here, outside the busy log region below. -->
<PendingStatusAnnouncer messages={pendingMessages} sessionId={$activeSession.sessionId} stale={!!$activeSession.queueStale} />
<!-- role="log" is a polite live region. aria-busy while a reply streams keeps
     screen readers from announcing every streamed token; the settled turn is
     read once the stream ends. -->
<div
	bind:this={containerRef}
	onscroll={handleScroll}
	onwheel={handleWheel}
	ontouchstart={handleTouchStart}
	ontouchmove={handleTouchMove}
	role="log"
	aria-label="Conversation messages"
	aria-busy={$activeSession.isStreaming}
	class="msg-scroll flex-1 overflow-y-auto overscroll-contain"
	class:framed
	style:overflow-anchor={shouldAutoScroll ? 'none' : 'auto'}
>
	{#if transcriptRender === 'skeleton'}
		<!-- Hydration skeleton. NOT the empty hero: this session has a transcript,
		     it just has not arrived yet. The blocks mirror the transcript's own
		     rhythm (prompt, then a taller response), so the switch to real
		     content is a fill rather than a jump. -->
			<TranscriptLoadingSkeleton stall={$activeSession.historyStall} onRetry={() => liveActiveSession.reloadSession()} />
	{:else if transcriptRender === 'empty' && !openRow?.start_queued}
		<!-- Empty State -->
		<div class="h-full flex flex-col">
			<!-- Error display for empty state -->
			{#if bannerError}
				<div class="max-w-5xl mx-auto w-full px-4 sm:px-8 pt-4">
					{@render errorBanner(bannerError, $activeSession.forkOfferSessionId)}
				</div>
			{/if}
			<div class="flex-1 flex items-center justify-center">
				<div class="text-center max-w-md px-6">
					<div class="w-16 h-16 mx-auto mb-6 rounded-2xl bg-primary/10 flex items-center justify-center shadow-s">
						<svg class="w-8 h-8 text-primary" fill="none" stroke="currentColor" viewBox="0 0 24 24">
							<path
								stroke-linecap="round"
								stroke-linejoin="round"
								stroke-width="1.5"
								d="M8 12h.01M12 12h.01M16 12h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z"
							/>
						</svg>
					</div>
					<h2 class="text-xl font-semibold text-foreground mb-2">Start a Conversation</h2>
					<p class="text-muted-foreground mb-4">Ask anything - code, questions, ideas, or just chat.</p>
					{#if currentProfile}
						<div class="text-sm text-muted-foreground">
							<span>Agent:</span>
							<span class="text-foreground ml-1">{currentProfile.name}</span>
						</div>
					{/if}
				</div>
			</div>
		</div>
	{:else}
		<!-- Messages -->
		<div
			class="chat-column"
			bind:this={chatColumnRef}
			style:--transcript-tail-reserve={`calc(${Math.max(tailReservePx, latestTurnTailPx)}px + env(safe-area-inset-bottom, 0px) + var(--call-dock-reserve, 0px))`}
			style:padding-bottom="var(--transcript-tail-reserve)"
		>
			{#if framed}
				<ChatHead frame={chatFrame!} sessionId={$activeSession.sessionId ?? null} title={$activeSession.title}
					atStart={!earlierShown} bind:element={headRef} />
			{/if}
			<!-- Measure out of flow before the first eviction; expose the same paging
			     control once older rows exist, without changing the retained origin. -->
			<div class="earlier-row" class:earlier-measure={!earlierShown} bind:this={earlierRowRef}
				inert={!earlierShown} aria-hidden={!earlierShown}
				style:margin-top={leadingGap ? `${leadingGap}px` : undefined}>
				<button type="button" class="earlier-button" onclick={() => loadOlderItems()}>
					<span aria-live="polite">{mountedStart > 0 ? 'Show earlier messages'
						: $activeSession.olderHistory === 'loading' ? 'Loading earlier messages…'
						: $activeSession.olderHistory === 'failed' ? 'Could not load earlier messages. Try again'
						: 'Show earlier messages'}</span>
				</button>
			</div>
			{#each visibleItems as item, i (displayItemKey(item))}
				<!-- Bounded mounting, with real row geometry for scroll anchoring. -->
				<div
					class="msg-virtualized"
					data-transcript-index={mountedStart + i}
					data-transcript-key={displayItemKey(item)}
					data-ui-row={item.kind === 'message' ? item.message.id || undefined : displayItemKey(item)}
					hidden={item.kind === 'message' && !!quietThoughtId && item.message.id === quietThoughtId}
					use:observeTurnAnchor
					use:arrive={item.kind === 'message' && item.message.role === 'user' ? item.message.content : null}
					id={item.kind === 'message' && item.message.id && isNavigableUserTurn(item.message) ? turnAnchorId(item.message.id) : undefined}
					data-user-turn-id={item.kind === 'message' && item.message.id && isNavigableUserTurn(item.message) ? item.message.id : undefined}
				>
				{#if item.kind === 'work_log'}
					<!-- Routine steps of one turn, folded (see $lib/utils/work-log).
					     Live and settled share the item key: settling only flips `mode`. -->
					<WorkLogGroup
						mode={item.mode}
						folded={item.folded}
						tail={item.tail}
						sequence={item.sequence}
						runs={item.runs}
						foldKey={item.foldKey}
						foldAlias={item.foldAlias}
						gallery={item.gallery}
						durationLabel={item.durationLabel}
						summary={item.summary}
						compactSummary={item.compactSummary}
						onBeforeToggle={handleReaderDisclosure}
						row={messageBody}
						speaker={turnSpeaker}
						revealMessageId={revealedTurnId}
						pagingEnabled={!shouldAutoScroll}
						holdHeight={displayItemKey(item) === tailWorkLogKey}
						activity={turnStatus}
						activityShown={displayItemKey(item) === tailWorkLogKey && turnStatusShown}
						quietRowId={quietThoughtId}
						keepsThought={thoughts.keeps}
						{observeTurnAnchor}
					/>
				{:else if item.kind === 'system_group'}
					<!-- Grouped system/hook messages (2+ consecutive low-signal events) -->
					<SystemMessageGroup messages={item.messages} pagingEnabled={!shouldAutoScroll} />
				{:else}
					{@render messageBody(item.message, item.index, undefined, item.hiddenMedia)}
				{/if}
			</div>
			{/each}

			{#if mountedEnd < displayItems.length}
				<div class="earlier-row">
					<button type="button" class="earlier-button" onclick={loadNewerItems}>Show newer messages</button>
					<button type="button" class="earlier-button" onclick={jumpToLatest}>Jump to latest</button>
				</div>
			{/if}

			<!-- The turn's status line. It has one place at a time, and none of them
			     comes and goes as a row of its own:
			     - in the last turn's action slot, under its newest row;
			     - with no such turn on screen, above the tasks list's rule, in room
			       the list keeps whether or not the line shows;
			     - with neither, in the trailing breathing room, out of flow. -->
			{#snippet turnStatus()}
				{#if turnStatusShown}
					<TurnActivity
						now={clock}
						elapsedAt={turnElapsedAt}
						compaction={shownCompaction}
						queued={turnHeld}
						thinking={thoughts.thinking}
						tokens={shownThought ? null : thinkingEstimate?.tokens}
						opens={thoughts.opens}
						thought={pillThoughtId && thoughtReadable ? {
							open: thoughts.liveOpen,
							summary: shownThought?.thinkingSubtype === 'reasoning_summary',
							textId: thoughtTextId(pillThoughtId)
						} : null}
						onToggleThought={toggleLiveThought}
					/>
				{/if}
			{/snippet}

			{#if shownCompaction && !tailWorkLogKey}{@render turnStatus()}{/if}

			<!-- In-flight background work pinned to the history tail: agents (swarms
			     as one expandable row) and shell tasks, grouped, each with stop and,
			     for agents, its transcript. The phone shows the same collapsible row.
			     Renders nothing when nothing runs. Chats this one started
			     (StartSession) are rows in the Agents group with a chat icon. -->
			<RunningTasksList
				sessionId={$activeSession.sessionId}
				presentation={$activeSession}
				variant="inline"
				lead={!tailWorkLogKey && !shownCompaction ? turnStatus : undefined}
				bind:listed={tasksListShown}
			/>

			<!-- Responsive room belongs only to the live edge, never historical turns. -->
			<div
				bind:this={tailSpacerRef}
				class="transcript-tail-spacer"
			>
				{#if turnStatusShown && !shownCompaction && !tasksListShown && !tailWorkLogKey}
					<!-- Working occupies existing trailing breathing room, not a
					     new 30px row + 18px gap that disappears at completion. -->
					<div class="tail-activity">{@render turnStatus()}</div>
				{/if}
				<div class="tail-controls" bind:this={tailControlsRef} style:min-height={`${tailQueueSlotPx}px`}>
					{#if pendingMessages.length > 0}
						<PendingMessages
							messages={pendingMessages}
							stale={!!$activeSession.queueStale}
							ownerName={$activeSession.isRemote ? $activeSession.ownerDeviceName : null}
							onRemove={(id) => liveActiveSession.unsendQueuedMessage(id)}
							onSendNow={(id) => liveActiveSession.sendQueuedMessageNow(id)}
							runningTool={pendingRunningTool}
							questionAnswersFor={(content) => questionAnswersFor(content, projectedMessages)}
						/>
					{/if}
				</div>
				{#if bannerError}
					<div class="tail-error" bind:this={tailErrorRef} style:--error-tail-offset={`${tailErrorOffsetPx}px`}>
						{@render errorBanner(bannerError, $activeSession.forkOfferSessionId)}
					</div>
				{/if}
			</div>
		</div>
	{/if}
</div>

	{#if selectionBlocksNavigation}
		<div class="selection-limit-layer">
			<div class="selection-limit-note" role="status">
				<span>Text selection is keeping these messages on screen.</span>
				<!-- Preserve selection until click; native focus can otherwise remove this control on pointerdown. -->
				<button type="button" class="earlier-button" onpointerdown={(event) => event.preventDefault()} onclick={clearTranscriptSelection} aria-label="Clear selection in transcript">Clear selection</button>
			</div>
		</div>
	{:else if showJumpToLatest}
		<div class="jump-latest-layer" use:clearOfActions={containerRef}>
			<button
				type="button"
				class="jump-latest"
				onclick={jumpToLatest}
				aria-label="Jump to latest message"
				title="Jump to latest message"
			>
				<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
					<path d="m6 9 6 6 6-6" />
				</svg>
				<span class="sr-only">Jump to latest message</span>
			</button>
		</div>
	{/if}

	{#if turnNavigationItems.length >= 2 || (turnNavigationItems.length && $activeSession.olderHistory)}
		<TurnNavigator
			items={turnNavigationItems}
			currentIndex={currentTurnIndex}
			onSelect={navigateToTurn}
			olderTurns={$activeSession.olderHistory ?? null}
			onOlder={navigateToOlderTurn}
			needsYouIds={needsYouTurns}
		/>
	{/if}
</div>

<!-- The one dispatch table: message → component. Shared with WorkLogGroup so a
     folded row renders exactly as it would inline. -->
<!-- The chat's error (a failed turn, a refused send). Announced as an alert;
     the dismiss control is named and has a full-size hit area, so a phone can
     clear it as easily as a mouse. -->
{#snippet errorBanner(message: string, forkOfferSessionId: string | null | undefined)}
	<div role="alert" class="chat-error-banner bg-destructive/10 border border-destructive/30 text-destructive pl-4 pr-1.5 py-1.5 rounded-lg flex items-center justify-between gap-2 shadow-s">
		<span class="text-sm py-1.5">{message}</span>
		<span class="flex items-center gap-1 shrink-0">
			{#if forkOfferSessionId}
				<button type="button" onclick={() => forkOfferedSessionHere(forkOfferSessionId)} class="text-sm font-medium underline underline-offset-2 hover:opacity-80 px-1.5">Fork here</button>
			{/if}
			<button type="button" onclick={dismissTailError} class="chat-error-dismiss" aria-label="Dismiss error" title="Dismiss">
				<X size={16} strokeWidth={2} aria-hidden="true" />
			</button>
		</span>
	</div>
{/snippet}

{#snippet turnSpeaker(message: ChatMessage)}
	<TurnSpeaker
		name={getModelDisplayName(message) || getProfileName(message)}
		timestamp={message.timestamp}
		tight
	/>
{/snippet}

{#snippet messageBody(message: ChatMessage, messageIndex: number, gallerySources?: ReadonlySet<string>, hiddenMedia?: ReadonlySet<string>, nameAbove = false)}
	{@const delivery = agentDelivery(message)}
	{@const handoff = handoffAnchors.get(message)}
	{#if handoff}
		<!-- One hand-off, one row: starting → sending → settled (the later records update it). -->
		<HandoffCard episode={handoff} progress={progressForEpisode(handoff, handoffPendingView)} />
	{:else if delivery}
		{@const sender = agentSender(delivery, agentNames)}
		<AgentMessage
			sender={sender.name}
			senderId={sender.id}
			content={delivery.content}
			queued={message.systemData?.delivery === 'queued'}
		/>
	{:else if message.type === 'command'}
		<!-- Slash command invocation (e.g., /commit, /ralph-loop) -->
		<CommandMessage
			commandName={message.commandName || message.content}
			commandArgs={message.commandArgs}
		/>
	{:else if message.role === 'user'}
		<UserMessage
			content={message.content}
			timestamp={message.timestamp}
			sessionId={activeSessionId}
			rowId={message.serverId ?? message.id}
			messageUuid={message.jsonlUuid}
			rewindEligible={rewindEligible[messageIndex]}
			notSent={!!message.metadata?.not_sent}
			notSentMessageId={typeof message.metadata?.not_sent_id === 'string' ? message.metadata.not_sent_id : null}
			uploadPaths={Array.isArray(message.metadata?.upload_paths) ? message.metadata.upload_paths as string[] : []}
            uploadReferences={Array.isArray(message.metadata?.upload_references) ? message.metadata.upload_references as import('$lib/api/rewind').UploadReference[] : []}
			midTurn={!!message.id && midTurnUserIds.has(message.id)}
			questionAnswers={questionAnswersAt(projectedMessages, messageIndex)}
			onRewindComplete={presentedRewindComplete}
		/>
	{:else if message.type === 'thinking' && chatPrefs?.showThinkingBlocks !== false}
		<!-- Thinking block - shown based on user preference -->
		<ThinkingBlock
			content={message.content}
			streaming={message.streaming}
			live={message.id === pillThoughtId}
			expanded={thoughts.isOpen(message.id)}
			boxed={thoughts.isBoxed(message.id)}
			textId={thoughtTextId(message.id)}
			onToggle={(event) => toggleThoughtRow(message.id, event)}
			profileName={getProfileName(message)}
			subtype={message.thinkingSubtype}
		/>
	{:else if message.type === 'text' || !message.type}
		{@const isStreamAnchor = !!(message.streaming && message.id === streamingAnchor)}
		<!-- Suppress empty phantom assistant-text bubbles. The turn-start
		     synthetic (empty streaming text) is re-appended to the tail during
		     post-tool think-gaps and while parked on a subagent; when it is not
		     the streaming anchor it renders only a bare "Name • time" header —
		     no body, no indicator — the confusing empty "Principal Engineer …"
		     bubble. The activity signal is the working line or the
		     real streaming message's own inline cursor. -->
		{#if shouldRenderAssistantText(message.content, isStreamAnchor)}
			<AssistantMessage
				content={message.content}
				{gallerySources}
				timestamp={message.timestamp}
				messageUuid={message.jsonlUuid}
				sessionId={activeSessionId}
				rowId={message.serverId ?? message.id}
				streaming={isStreamAnchor}
				{hasPartialMessages}
				metadata={message.metadata}
				onRewindComplete={presentedRewindComplete}
				profileName={getProfileName(message)}
				modelLabel={getModelDisplayName(message)}
				{nameAbove}
			/>
		{/if}
	{:else if message.type === 'tool_use' && message.toolName === 'TodoWrite'}
		<!-- TodoWrite - Render as TodoList component (also handles streaming partial input) -->
		{@const todos = extractTodosFromMessage(message)}
		{#if todos && todos.length > 0}
			<div class="w-full">
				<div class="min-w-0">
					<TodoList {todos} />
				</div>
			</div>
		{/if}
	{:else if message.type === 'tool_use' && message.toolName === 'Note'}
		<!-- Fluid Note tool — scratchpad of current thoughts, not a todo bar. -->
		{@const notes = notesFromToolMessage(message)}
		{#if notes && notes.length > 0}
			<div class="w-full">
				<div class="min-w-0">
					<NotesList {notes} />
				</div>
			</div>
		{/if}
	{:else if message.type === 'tool_use' && (message.toolName === 'Task' || message.toolName === 'Agent')}
		<!-- Subagent tool_use (SDK "Task" or "Agent") - Skip if a linked SubagentMessage exists -->
		<!-- The SubagentMessage component handles displaying the agent's work -->
		<!-- The linked-subagent set is precomputed once per transcript build
		     (work-log.ts); this used to be a full `messages.some(...)` scan per
		     Task row per streaming fold. -->
		{#if !hasLinkedSubagent(message.toolId)}
			<ToolUseMessage
				name={message.toolName || 'Tool'}
				input={message.toolInput}
				partialInput={message.partialToolInput}
				result={message.toolResult}
				status={message.toolStatus || 'running'}
				streaming={message.streaming}
			/>
		{/if}
	{:else if message.type === 'tool_use' && message.toolName === 'run_python' && message.streaming}
		<!-- A cell that is still STREAMING is the visible work surface: while the
		     model writes it, nothing else has happened yet, and hiding it made the
		     transcript go silent for the whole write. Once it executes, its inner
		     tool cards take over and the finished/succeeded cell hides again. -->
		<ToolUseMessage
			name="Python"
			input={message.toolInput}
			partialInput={message.partialToolInput}
			result={message.toolResult}
			status={message.toolStatus || 'running'}
			streaming={message.streaming}
		/>
	{:else if message.type === 'tool_use' && message.toolName === 'run_python' && (message.toolStatus !== 'error' || steerOutcome(message.toolResult))}
		<!-- Code mode: a run_python cell is plumbing, not work. The tool calls it
		     makes are reported by their own cards as they fire, so the cell itself
		     adds a wall of Python and nothing else - while it runs as much as once
		     it succeeds. Only a failed cell keeps its card: that one is a problem
		     worth reading. -->
	{:else if shownPage(message)}
		<!-- ShowPage: the page itself, where the agent showed it. -->
		{@const page = shownPage(message)}
		{#if page}<HtmlPreview href={page.href} filename={page.filename} sessionId={activeSessionId} />{/if}
	{:else if message.type === 'tool_use'}
		<!-- A generation tool that asks which source to use renders as its choice card (#379). -->
		{@const choose = chooseResult(message)}
		{#if choose}
			<GenerationChoiceCard
				kind={choose.kind}
				options={choose.options}
				tool={choose.tool}
				prompt={choose.prompt}
				toolId={message.toolId}
				rememberedUnavailable={choose.rememberedUnavailable}
				rememberedUnpriced={choose.rememberedUnpriced}
				operation={choose.operation}
			/>
		{:else}
			{@const saved = rememberedResult(message)}
			<ToolUseMessage
				name={message.toolName || 'Tool'}
				input={message.toolInput}
				partialInput={message.partialToolInput}
				result={message.toolResult}
				status={callStatus(message)}
				streaming={message.streaming}
				sessionId={activeSessionId}
				serverSide={message.serverSide ?? message.server_side ?? false}
				screenshot={message.toolScreenshot}
				{hiddenMedia}
				awaitingAnswer={!!message.toolId && awaitingQuestionToolIds.has(message.toolId)}
			/>
			{#if saved}<GenerationSavedChoice {saved} />{/if}
		{/if}
	{:else if message.type === 'tool_result'}
		<!-- Skip standalone tool_result messages - they should be merged into tool_use -->
		<!-- This prevents flickering where result briefly appears separately -->
	{:else if isApprovalCard(message)}
		<!-- An approval asked in words: one card per request id, where it was
		     raised, settled in place (#483). Answered by typing yes or no. -->
		{@const approval = approvalCardData(message)}
		{#if approval}
			<ApprovalRequestCard data={approval} active={approval.request_id === activeApprovalId} />
		{/if}
	{:else if isApprovalOutcome(message)}
		<!-- What the owner's answer did, right after that answer (#484). -->
		<ApprovalOutcome data={message.systemData} content={message.content} />
	{:else if isAgentPost(message)}
		<!-- The owner agent's post, delivered without a model turn (#2261). -->
		<AgentPostCard {message} />
	{:else if message.type === 'system' && message.systemSubtype === 'session_plan'}
		<PlanDisplay plan={message.systemData?.plan} onBeforeToggle={handleReaderDisclosure} />
	{:else if message.type === 'system'}
		<div class="w-full">
			<div class="min-w-0">
				<SystemMessage {message} />
			</div>
		</div>
	{:else if message.type === 'subagent'}
		<div class="w-full">
			<div class="min-w-0">
				<SubagentMessage {message} {runningToolIds} />
			</div>
		</div>
	{:else if message.type === 'team_member'}
		<div class="w-full">
			<div class="min-w-0">
				<TeamMemberMessage {message} />
			</div>
		</div>
	{/if}
{/snippet}

<!-- Fullscreen media preview overlay (driven by the lightbox store) -->
<MediaLightbox />

<style>
	/* The error banner's dismiss: a 32px square (44px on touch) around a 16px X. */
	.chat-error-dismiss {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		width: 2rem;
		height: 2rem;
		border-radius: 0.375rem;
		color: var(--destructive);
		transition: background-color 150ms ease-out;
	}
	.chat-error-dismiss:hover { background: color-mix(in oklch, var(--destructive) 12%, transparent); }
	.chat-error-dismiss:active { background: color-mix(in oklch, var(--destructive) 18%, transparent); }
	.chat-error-dismiss:focus-visible { outline: 2px solid var(--ring); outline-offset: 1px; }
	@media (pointer: coarse) {
		.chat-error-dismiss { width: 2.75rem; height: 2.75rem; }
	}
	@media (prefers-reduced-motion: reduce) {
		.chat-error-dismiss { transition: none; }
	}

	/* Native anchoring protects scrolled-up readers from off-screen resizes.
	   Followers are positioned by the app instead (inline override): otherwise
	   a temporary composer clamp can be remembered and restored by the browser
	   when Stop adds rows, moving the already-followed reading surface. */
	.transcript-shell {
		position: relative;
		flex: 1 1 0%;
		min-width: 0;
		min-height: 0;
	}

	.msg-scroll {
		height: 100%;
		overflow-anchor: auto;
		scroll-padding-block: 24px;
	}
	/* What takes the focus must not stop under the chat's top edge. */
	.msg-scroll.framed { scroll-padding-top: calc(var(--chat-top-room, 0px) + 16px); }

	/* The reading column, shared with the composer. A fixed measure keeps prose
	   at a comfortable line length no matter how wide the window gets, and every
	   transcript element (bubbles, work-log rows, subagent cards) aligns to it.
	   The cap includes the 24px gutters, so the content is the column's width.
	   The composer has the same ones, so the two share their edges at every
	   width; the turn rail stands in the left one (TurnNavigator). */
	.chat-column {
		max-width: calc(var(--column-width) + 48px);
		margin: 0 auto;
		padding: 26px 24px 0;
		display: flex;
		flex-direction: column;
		gap: 24px;
	}

	@media (max-width: 640px) {
		.chat-column {
			padding: 18px 16px 0;
			gap: 24px;
		}
	}
	/* The large title brings its own room above it. */
	.framed > .chat-column { padding-top: 0; }

	/* A touch tablet keeps the text clear of TurnNavigator's narrower rail, and
	   reserves that lane from the first turn so prose never reflows when the
	   rail appears. On a phone the margin stays 16px either side and the rail
	   fits inside it. */
	@media (min-width: 641px) and (pointer: coarse) {
		.chat-column { padding-left: 28px; }
	}



	/* Explicit, keyboard-accessible paging mirrors the bounded scroll edges. */
	.earlier-row {
		display: flex;
		justify-content: center;
	}

	.earlier-measure { position: absolute; visibility: hidden; pointer-events: none; }

	.earlier-button {
		min-height: 44px;
		padding: 5px 12px;
		border: 1px solid color-mix(in oklch, var(--border) 84%, transparent);
		border-radius: 999px;
		background: color-mix(in oklch, var(--background) 88%, transparent);
		color: var(--muted-foreground);
		font-size: 12px;
		cursor: pointer;
		transition: color 150ms ease, border-color 150ms ease;
	}

	.earlier-button:hover {
		color: var(--foreground);
		border-color: var(--border-strong, var(--border));
	}

	.earlier-button:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}

	/* The mounted slice is already bounded. Its rows need real geometry before
	   anchor compensation: content-visibility's 80px estimates otherwise expand
	   after the tick and move the preserved reading row a second time. */
	.msg-virtualized {
		content-visibility: visible;
	}

	/* The reserve is column padding, not a giant moving blank row. Its zero-
	   height origin marks the prose end; controls occupy its trailing room. */
	.transcript-tail-spacer {
		position: relative;
		flex: 0 0 0;
		height: 0;
		pointer-events: none;
		/* No layout: the room under the reserve, in px for roomUnderReserve(). */
		scroll-margin-bottom: calc(env(safe-area-inset-bottom, 0px) + var(--call-dock-reserve, 0px));
	}

	/* Restore call room after subtracting the full reserve. It stays held on
	   hangup, so removing the floating dock cannot move the reading surface. */
	.tail-controls, .tail-error {
		position: absolute;
		inset-inline: 0;
		bottom: calc(24px + env(safe-area-inset-bottom, 0px) + var(--call-dock-reserve, 0px) - var(--transcript-tail-reserve));
		display: flex;
		flex-direction: column;
		flex: 0 0 auto;
		gap: var(--chat-item-gap);
		pointer-events: auto;
	}

	/* Dequeued children leave from the top of the held error/queue slot; the
	   remaining bubble and the slot keep their bottom-docked geometry. */
	.tail-controls {
		justify-content: flex-end;
		/* A held slot's blank top can lie over the reply (queueSlotExtent); only
		   the bubbles take input. */
		pointer-events: none;
	}

	/* PendingMessages owns a second flex box. It must share the held slot,
	   rather than shrinking inside a stable parent during the same handoff. */
	.tail-controls :global(.pending-messages) {
		min-height: inherit;
		justify-content: flex-end;
	}

	.tail-controls :global(.userrow) {
		pointer-events: auto;
	}

	.tail-error {
		bottom: calc(24px + env(safe-area-inset-bottom, 0px) + var(--call-dock-reserve, 0px) - var(--transcript-tail-reserve) + var(--error-tail-offset, 0px));
	}

	/* The 30px working line fits the 24px tail plus 6px of its preceding gap.
	   It stays next to the content even when the prompt's reserve is tall.
	   Compaction (which may have a multiline reason) keeps its normal flow row. */
	.tail-activity {
		position: absolute;
		top: -6px;
		inset-inline: 0;
	}

	.jump-latest-layer, .selection-limit-layer {
		position: absolute;
		z-index: 20;
		left: 50%;
		/* A phone call dock floats over the transcript's foot (ChatView, #816). */
		bottom: calc(12px + var(--call-dock-lift, 0px));
		transform: translateX(-50%);
		pointer-events: none;
	}

	.selection-limit-layer { width: max-content; max-width: calc(100% - 32px); }
	.selection-limit-note {
		display: flex; align-items: center; gap: 12px;
		padding: 6px 6px 6px 12px;
		border: 1px solid var(--border); border-radius: 12px;
		background: color-mix(in oklch, var(--background) 94%, transparent);
		color: var(--muted-foreground); font-size: 12px; line-height: 1.4;
		box-shadow: var(--shadow-m); pointer-events: auto;
	}
	.selection-limit-note .earlier-button { flex-shrink: 0; }
	.earlier-button:active { background: var(--muted); }
	.earlier-button:disabled { opacity: 0.45; pointer-events: none; }

	.jump-latest {
		width: 40px;
		height: 40px;
		display: grid;
		place-items: center;
		padding: 0;
		border: 1px solid color-mix(in oklch, var(--border) 84%, transparent);
		border-radius: 999px;
		background: color-mix(in oklch, var(--background) 86%, transparent);
		color: var(--muted-foreground);
		box-shadow: var(--shadow-m);
		backdrop-filter: var(--fx-rail-backdrop);
		-webkit-backdrop-filter: var(--fx-rail-backdrop);
		pointer-events: auto;
		cursor: pointer;
		animation: jump-latest-in 160ms ease-out both;
		transition: color 150ms ease, border-color 150ms ease, background-color 150ms ease, transform 150ms ease;
	}

	/* Over an approval card's buttons (clear-of-actions.ts). */
	.jump-latest-layer:global([data-aside]) { visibility: hidden; }

	.jump-latest svg {
		width: 17px;
		height: 17px;
	}

	.jump-latest:hover {
		color: var(--foreground);
		border-color: var(--border-strong, var(--border));
		background: color-mix(in oklch, var(--background) 94%, var(--scrim));
		transform: translateY(-2px);
	}

	.jump-latest:active { transform: translateY(0) scale(0.94); }
	.jump-latest:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}
	.jump-latest:disabled { opacity: 0.45; pointer-events: none; }

	@keyframes jump-latest-in {
		from { opacity: 0; transform: translateY(5px) scale(0.94); }
		to { opacity: 1; transform: translateY(0) scale(1); }
	}

	@media (max-width: 639px), (pointer: coarse) {
		.jump-latest-layer { bottom: calc(8px + var(--call-dock-lift, 0px)); }
		.jump-latest { width: 44px; height: 44px; }
	}

	@media (prefers-reduced-motion: reduce) {
		.jump-latest { animation: none; transition: none; }
	}

</style>
