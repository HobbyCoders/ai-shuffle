<script lang="ts">
	/**
	 * ContextUsageBar — the chat-toolbar usage ring and the readings behind it.
	 * They show in one panel (`UsagePanel.svelte`): the desktop popover under the
	 * ring, or, with `inline`, a page of the phone's sheet.
	 *
	 * The pill is a single circular progress ring (context-window fraction),
	 * coloured by the current chat's context severity. No inline text — the
	 * percentage rides on the button's aria-label. It is ALWAYS visible.
	 *
	 * The readings, built here once (`UsageAccount`):
	 *   1. Context window — the total against the window, one bar segment per
	 *      category (the bare track tail is the free space), a row per category
	 *      and a trailing Model row. The breakdown is fetched from the SDK
	 *      (`/context-usage`) on session load and refreshed at turn end (never
	 *      polled mid-stream) so the pill ring can prefer it; `source: "persisted"`
	 *      (final snapshot from the session's last turn end) is treated as a valid
	 *      rich breakdown. The poller estimate is the fallback before the first
	 *      fetch lands — a fresh session shows em-dash rows.
	 *   2. Usage sections — Claude's plan limits (the resolved install's windows
	 *      from the `rateLimit` store, via `usage-target.ts`) and each provider's
	 *      usage, in one order (subscriptions first, then API accounts, each A–Z).
	 *      Every section has a FIXED skeleton whatever its state (fresh, stale,
	 *      refreshing, unavailable, error, nothing reported yet): its
	 *      baseline window rows (placeholders until reported), a balance for
	 *      credit-billed providers, and one meta line ("Checked 4m ago" or the
	 *      action to take, plus the dashboard link). A state change swaps text in
	 *      place; it never adds or removes a line. Figures stay those of the last
	 *      report. Numbers render directly, without replaying old readings or
	 *      animating digits, so opening and refreshing never hide the latest value.
	 *      A key kind with no usage meter (the backend's `usage_links`) gets
	 *      that meta line only: why there are no figures, plus the
	 *      vendor's usage page.
	 *
	 * Usage comes from $activeSession (contextUsed + per-type token fields), all
	 * set by the SSE-fed reducer. Rate-limit windows come from the `rateLimit`
	 * store (fed by the backend poller + live SDK events), resolved to the install
	 * that OWNS the viewed/composed session — an offloaded session shows the
	 * worker's usage.
	 *
	 * Popover interaction: a wrapper with `bind:this`, a document-level click +
	 * Escape listener that closes when the target is outside — works for desktop
	 * click and mobile tap (tap-away closes).
	 */
	import { onDestroy, onMount, tick, untrack } from 'svelte';
	import { hiddenUsageProviders } from '$lib/stores/expansion-preferences';
	import { claimSnapshot, contextReading, joinContextReading } from '$lib/stores/context-reading';
	import { creditNumber as creditsNum, creditText } from './provider-credit';
	import { FAL_USAGE_ACCOUNT, lastPaidApiCharge } from './session-api-usage';
	import { providerStatusAt } from '$lib/stores/rate-limit';
	import { activeSession } from '$lib/stores/active-session';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { modelToSend } from '$lib/stores/session/model-to-send';
	import { getContextMaxForModel } from '$lib/constants/chat';
	import { isContextWindowChoice } from '$lib/constants/model-context';
	import { selectedContextWindow } from '$lib/stores/session/context-window';
	import { contextCapRevision } from '$lib/stores/composer-preferences';
	import {
		getDefaultModel,
		getModelLabel,
		decodeProviderModel,
		isPresetModel,
		getProviders,
		getProviderDisplay,
		getClaudeDisplay,
		getClaudeAuth,
		type ProviderAuthKind,
		type ProviderDisplay
	} from '$lib/constants/models';
	import UsagePanel from './UsagePanel.svelte';
	import UsagePopover from './UsagePopover.svelte';
	import { KEY_REFUSED, nameAccounts, planLeft, planWarning, quotaGroupFor, usageFigure, type NamedAccount, type UsageAccount, type UsageMeta, type UsagePane, type UsageSlot } from './usage-account';
	import { classifyRow } from '$lib/components/settings/providers/providers-model';
	import { getContextUsage } from '$lib/api/sessions';
	import type { ComposerPlanLow } from './composer-shell';
	import {
		computeContextBreakdown,
		mapSdkContextUsage,
		decideBreakdownRefresh,
		resolveContextWindow,
		fitBreakdownToWindow,
		isWindowKnown,
		formatTokenCount,
		usageSeverity,
		type ContextBreakdown,
		type BreakdownRefreshState,
		type UsageSeverity,
	} from './context-usage';
	import {
		rateLimit,
		planDisplayWindows,
		planHasNoFiveHourLimit,
		subscriptionBaselineWindows,
		windowLabel,
		effectivePct,
		reportedRemainingPct,
		exactRemainingPct,
		remainingFromUsedPct,
		formatCountdown,
		formatAsOf,
		bucketObservedAt,
		bucketLaggingWindows,
		bucketHasUndatedWindow,
		bucketReporters,
		resolveBucket,
		resolveBucketKey,
		selfBucketKey,
		isSelfTarget,
		sharesSelfClaudeAccount,
		windowRolledOver,
		claudeUsageSource,
		usageLinks,
		type UsageBucket,
		type ProviderUsageBucket,
		type UsageLink,
		type UsageWindow,
	} from '$lib/stores/rate-limit';
	import { usageTargetInstance, usageTargetDeviceName } from '$lib/stores/usage-target';
	import { claudeAuthenticated } from '$lib/stores/auth.svelte';

	/** The user's own usage page; AI Shuffle never fetches it. */
	const CLAUDE_USAGE_URL = 'https://claude.ai/settings/usage';

	interface Props {
		onOpenChange?: (open: boolean) => void;
		/** Context used, rounded, for a caller that shows it elsewhere. */
		percent?: number;
		/** More is in context than the window holds; `percent` stops at 100. */
		overLimit?: boolean;
		/**
		 * Tokens used, formatted ("12.3k"), when the model's context window is
		 * unknown and so no percentage exists; null when the window is known.
		 */
		unknownWindowUsed?: string | null;
		/** Something was measured: without it `percent` is only a starting 0. */
		hasReading?: boolean;
		/** The account that pays for this chat, once it is nearly used up or its key was refused. */
		planLow?: ComposerPlanLow | null;
		/** What is left of that account, low or not. */
		planLeftText?: string | null;
		/** The panel alone, always open and with no ring: a page of the phone's sheet. */
		inline?: boolean;
		/** With `inline`: in a desktop's floating panel, so in its sizes and with its own way back. */
		floating?: boolean;
		/** With `inline`: the pane that is open, for the sheet's header. */
		pane?: UsagePane | null;
	}

	let {
		onOpenChange,
		percent = $bindable(0),
		overLimit = $bindable(false),
		unknownWindowUsed = $bindable(null),
		hasReading = $bindable(false),
		planLow = $bindable(null),
		planLeftText = $bindable(null),
		inline = false,
		floating = false,
		pane = $bindable(null)
	}: Props = $props();

	// ── Effective model → context window (null when unknown) ──────────────
	// The session's model pick may be a `prov:<providerId>:<modelId>` composite
	// (PA13's cross-provider switch) — decode it once and let BOTH the model id
	// and the provider id come from the pick, mirroring the backend's resolution.
	const overrideComposite = $derived(decodeProviderModel($activeSession.modelOverride));
	const defaultComposite = $derived(decodeProviderModel(getDefaultModel()));
	const effectiveModel = $derived.by(() => {
		if (overrideComposite) return overrideComposite.modelId;
		if ($activeSession.modelOverride) return $activeSession.modelOverride;
		// The default can itself be a composite (no Claude credential on the worker).
		return defaultComposite?.modelId ?? getDefaultModel();
	});
	// The label reads the RAW selection so a composite round-trips to its
	// provider-scoped label rather than a bare id.
	const effectiveModelLabel = $derived(
		getModelLabel($activeSession.modelOverride ?? effectiveModel)
	);
	// Provider id for the context-window lookup (null = native Claude), resolved
	// with the same precedence the backend uses: an explicit composite pick
	// wins; a plain native-preset pick CLEARS the binding for the turn; else
	// the session's live provider (an agent carries none to fall back to).
	const effectiveProviderId = $derived.by(() => {
		if (overrideComposite) return overrideComposite.providerId;
		if ($activeSession.modelOverride && isPresetModel($activeSession.modelOverride)) return null;
		if ($activeSession.liveProvider) return $activeSession.liveProvider;
		return !$activeSession.modelOverride && defaultComposite ? defaultComposite.providerId : null;
	});
	const modelCapacity = $derived(getContextMaxForModel(effectiveModel, effectiveProviderId));
	// The chat's picked window (its Standard cap or Extended), resolved exactly as the next send
	// resolves it, so the meter shows what that turn will run with. Null when
	// this model offers no choice: its own window applies.
	const selectedWindow = $derived.by(() => {
		const choice = $activeSession.contextWindowChoice;
		if (!isContextWindowChoice(choice)) return null;
		void $contextCapRevision;
		return selectedContextWindow($activeSession);
	});

	// Context usage from activeSession — set by onPollApplied after each poll.
	const rawContextUsed = $derived($activeSession.contextUsed ?? 0);

	// ── Popover open/close (click + tap-away) ─────────────────────────────
	let open = $state(false);
	/** The details are on screen: the popover is open, or they render inline. */
	const shown = $derived(open || inline);
	let wrapperRef = $state<HTMLDivElement | null>(null);
	let ringRef = $state<HTMLButtonElement | null>(null);
	let popoverEl = $state<HTMLDivElement | null>(null);
	let popShift = $state(0);
	let popResizeObserver: ResizeObserver | null = null;

	function measurePopoverShift() {
		const el = popoverEl;
		if (!el || !open) {
			popShift = 0;
			return;
		}
		// The browser panel reduces the clipping chat column, not the viewport.
		const column = wrapperRef?.closest(".chat-view")?.getBoundingClientRect();
		const minLeft = Math.max(0, column?.left ?? 0) + 12;
		const maxRight = Math.min(window.innerWidth, column?.right ?? window.innerWidth) - 12;
		el.style.setProperty("--usage-popover-room", `${Math.max(0, maxRight - minLeft)}px`);
		// This menu opens upward. Bound it to the actual space above the
		// trigger (including a reduced chat column), not the whole viewport.
		const triggerTop = wrapperRef?.getBoundingClientRect().top ?? window.innerHeight;
		const minTop = Math.max(0, column?.top ?? 0) + 12;
		el.style.setProperty("--usage-popover-height", `${Math.max(100, triggerTop - minTop - 6)}px`);
		// Bounds already include the current translation; solve from the unshifted
		// position. The width comes from layout: the box is scaled while it opens,
		// from its right edge.
		const right = el.getBoundingClientRect().right - popShift;
		const left = right - el.offsetWidth;
		let shift = 0;
		if (right > maxRight) shift = maxRight - right;
		if (left + shift < minLeft) shift = minLeft - left;
		popShift = Math.round(shift);
	}

	function attachPopShiftListener() {
		detachPopShiftListener();
		window.addEventListener('resize', measurePopoverShift);
		if (typeof ResizeObserver === 'undefined') return;
		popResizeObserver = new ResizeObserver(measurePopoverShift);
		const column = wrapperRef?.closest('.chat-view');
		if (column) popResizeObserver.observe(column);
		if (popoverEl) popResizeObserver.observe(popoverEl);
	}

	function detachPopShiftListener() {
		window.removeEventListener('resize', measurePopoverShift);
		popResizeObserver?.disconnect();
		popResizeObserver = null;
	}

	function setOpen(next: boolean) {
		open = next;
		onOpenChange?.(next);
		if (next) {
			void tick().then(() => {
				if (!open) return;
				measurePopoverShift();
				attachPopShiftListener();
			});
		} else {
			detachPopShiftListener();
			popShift = 0;
		}
	}

	// ── SDK/persisted breakdown = the single display source for the context section ─
	// One reading for every mounted copy (the phone's ring and its sheet): a
	// read that fails in one never leaves it on the estimate beside the other.
	const peers = joinContextReading();
	onDestroy(peers.leave);
	const sessionId = $derived($activeSession.sessionId);
	const reading = $derived(sessionId && $contextReading?.sessionId === sessionId ? $contextReading : null);
	const richBreakdown = $derived(reading?.breakdown ?? null);
	// True when `richBreakdown` was measured by the turn that is running now
	// (a pushed per-call snapshot, or a live fetch mid-turn) rather than left
	// over from the previous turn.
	const richFromRunningTurn = $derived(reading?.fromRunningTurn ?? false);
	const isStreaming = $derived($activeSession.isStreaming);

	// The denominator for the ring, header, bar, rows and severity alike.
	const contextWindow = $derived(resolveContextWindow({
		selected: selectedWindow,
		reported: richBreakdown?.contextMax ?? null,
		capacity: modelCapacity,
		reportedIsCurrentTurn: isStreaming && richFromRunningTurn,
	}));

	const breakdown = $derived(
		computeContextBreakdown({
			rawContextUsed,
			inputTokens: $activeSession.totalTokensIn ?? 0,
			outputTokens: $activeSession.totalTokensOut ?? 0,
			cacheCreationTokens: $activeSession.totalCacheCreationTokens ?? 0,
			cacheReadTokens: $activeSession.totalCacheReadTokens ?? 0,
			contextMax: contextWindow.window ?? 0,
		})
	);
	const displayBreakdown = $derived<ContextBreakdown>(
		fitBreakdownToWindow(richBreakdown ?? breakdown, contextWindow.window)
	);
	// No window from the server, the curated model entry or the built-in table:
	// show the tokens used, never a percentage of a guessed window (#2274).
	const windowKnown = $derived(isWindowKnown(displayBreakdown));
	const usedText = $derived(formatTokenCount(displayBreakdown.totalUsed));
	const usedOfMax = $derived(`${usedText} / ${formatTokenCount(displayBreakdown.contextMax)}`);
	$effect(() => { unknownWindowUsed = windowKnown ? null : usedText; });
	const nextWindowText = $derived(
		contextWindow.nextWindow != null ? `${formatTokenCount(contextWindow.nextWindow)} from the next turn` : null
	);

	// The pill ring prefers the rich breakdown when loaded (its totalPercent is
	// the same figure the popover header shows — so they can't disagree),
	// falling back to the poller estimate before the first fetch lands.
	const contextPercent = $derived(displayBreakdown.totalPercent);
	$effect(() => { percent = Math.round(contextPercent); });
	$effect(() => { overLimit = displayBreakdown.overLimit; });
	$effect(() => { hasReading = displayBreakdown.totalUsed > 0; });

	// ── Ring geometry (mirrors TodoList's progress ring) ──────────────────
	const RING_RADIUS = 6;
	const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;
	const ringDashoffset = $derived(
		RING_CIRCUMFERENCE - (Math.min(Math.max(contextPercent, 0), 100) / 100) * RING_CIRCUMFERENCE
	);

	let currentController: AbortController | null = null;
	function cancelFetch() {
		currentController?.abort();
		currentController = null;
	}
	async function fetchBreakdown(sid: string) {
		cancelFetch();
		const controller = new AbortController();
		currentController = controller;
		try {
			const res = await getContextUsage(sid, { signal: controller.signal });
			if (controller.signal.aborted) return;
			if (res.available) {
				contextReading.set({
					sessionId: sid,
					breakdown: mapSdkContextUsage(res.usage),
					fromRunningTurn: res.source === 'live' && untrack(() => isStreaming)
				});
			}
		} catch {
			// Aborted or network error → keep whatever is on screen.
		} finally {
			if (currentController === controller) currentController = null;
		}
	}

	// Refresh cadence: fetch on session load (even while closed, so the ring is
	// accurate), on popover open (if not already loaded), and at turn end; reset
	// synchronously on session change so no stale cross-session breakdown flashes.
	let prevRefresh: BreakdownRefreshState = { open: false, sessionId: null, isStreaming: false };
	let firstRefresh = true;
	$effect(() => {
		const next: BreakdownRefreshState = { open: shown, sessionId, isStreaming };
		const action = decideBreakdownRefresh(prevRefresh, next);
		// This copy mounted beside one that already holds this chat's reading.
		const sharesReading = firstRefresh && peers.hadPeer && untrack(() => $contextReading?.sessionId) === next.sessionId;
		firstRefresh = false;
		prevRefresh = next;

		// A chat that was left gives up its reading: coming back to it shows the
		// estimate until the new read lands, never the count from before.
		if (action === 'clear' || action === 'session-fetch') {
			const held = untrack(() => $contextReading?.sessionId);
			if (held && held !== next.sessionId) contextReading.set(null);
		}

		switch (action) {
			case 'clear':
				cancelFetch();
				break;
			case 'session-fetch':
				cancelFetch();
				// A copy that mounts beside one with this chat's reading shows that
				// one; a chat switched to is always read again.
				if (!sharesReading) fetchBreakdown(next.sessionId!);
				break;
			case 'open-fetch':
				// Only fetch if nothing is loaded/in-flight for this session already.
				if (untrack(() => $contextReading?.sessionId) !== next.sessionId && !currentController) {
					fetchBreakdown(next.sessionId!);
				}
				break;
			case 'refresh':
				fetchBreakdown(next.sessionId!);
				break;
			case 'idle':
				break;
		}
	});

	// ── Live per-call breakdown (pushed, not fetched) ─────────────────────
	// fluid reports a context snapshot with each model call's usage; the feed
	// carries it to `liveContextUsage`. Treat it exactly like a landed fetch so
	// the ring, header, and rows track a running turn instead of sitting stale
	// until it ends. The turn-end fetch still runs afterwards and replaces this
	// with the persisted final, which is authoritative.
	$effect(() => {
		const live = $activeSession.liveContextUsage;
		const sid = sessionId;
		if (!live || !sid) return;
		// Object identity is the change signal: the feed replaces the whole
		// snapshot per call. It is applied once across every mounted copy, so a
		// copy mounted after the turn-end read cannot put the old snapshot back.
		if (!claimSnapshot(live)) return;
		contextReading.set({ sessionId: sid, breakdown: mapSdkContextUsage(live), fromRunningTurn: true });
	});

	// ── Plan usage limits (resolved install's rate-limit windows) ─────────
	// Claude subscription bars show the remaining quota reported by its usage feed.
	// Per-second tick keeps countdowns and rolled-over windows fresh.
	// Runs only while the popover is open; refreshed once otherwise, and each
	// minute while a caller names a plan that is nearly used up: it may reset.
	let now: number = $state(Date.now());
	const planNamed = $derived(planLow !== null);
	$effect(() => {
		now = Date.now();
		if (!shown && !planNamed) return;
		const interval = setInterval(() => {
			now = Date.now();
		}, shown ? 1000 : 60_000);
		return () => clearInterval(interval);
	});

	interface PercentDisplay {
		pct: number;
		severity: UsageSeverity;
	}

	interface WindowItem extends PercentDisplay {
		/** `pct` before rounding. */
		left: number;
		type: string;
		label: string;
		resetText: string;
	}

	/**
	 * Windows a section always shows, reported or not. Claude and ChatGPT/Codex
	 * subscriptions report a 5-hour and a weekly window, minus the 5-hour one on
	 * a plan without it (Claude Ultra, ChatGPT Pro); SuperGrok a weekly one.
	 */
	function providerBaselineWindows(
		pb: { providerType: string | null },
		showsRemaining: boolean,
		noFiveHourLimit: boolean
	): readonly string[] {
		if (!showsRemaining) return [];
		if (pb.providerType === 'chatgpt') return subscriptionBaselineWindows(noFiveHourLimit);
		if (pb.providerType === 'grok') return ['seven_day'];
		if (pb.providerType === 'minimax_plan') return subscriptionBaselineWindows(false);
		return [];
	}

	/** Reported windows plus a placeholder for each missing baseline window, baseline first. */
	function withBaseline<T extends { type: string }>(
		reported: T[],
		baseline: readonly string[],
		toSlot: (w: T) => UsageSlot
	): UsageSlot[] {
		const placeholders = baseline
			.filter((type) => !reported.some((w) => w.type === type))
			.map<UsageSlot>((type) => ({
				type,
				label: windowLabel(type),
				pct: null,
				left: null,
				severity: 'neutral' as UsageSeverity,
				resetText: 'not reported yet',
			}));
		const slots = [...reported.map(toSlot), ...placeholders];
		// The 5-hour window stays first even where it is not a baseline window
		// (a live one on Claude Ultra / ChatGPT Pro).
		const order = baseline.length ? [...new Set(['five_hour', ...baseline])] : [];
		const rank = (type: string) => {
			const i = order.indexOf(type);
			return i < 0 ? order.length : i;
		};
		// Stable sort: baseline windows in their fixed order, then the rest as reported.
		return slots
			.map((slot, i) => ({ slot, i }))
			.sort((a, b) => rank(a.slot.type) - rank(b.slot.type) || a.i - b.i)
			.map(({ slot }) => slot);
	}

	function providerSlots(
		pb: { providerType: string | null },
		windows: UsageWindow[],
		showsRemaining: boolean,
		noFiveHourLimit: boolean,
		nowMs: number
	): UsageSlot[] {
		return withBaseline(windows, providerBaselineWindows(pb, showsRemaining, noFiveHourLimit), (w) => {
			const display = providerWindowPercent(w, nowMs, showsRemaining);
			return { type: w.type, label: windowLabel(w.type, w.label), pct: display.pct, left: showsRemaining ? exactRemainingPct(w, nowMs, true) : null, severity: display.severity, resetText: resetText(w, nowMs) };
		});
	}

	function resetText(usageWindow: UsageWindow, nowMs: number): string {
		const countdown = formatCountdown(usageWindow.resets_at, nowMs);
		if (countdown) return `resets in ${countdown}`;
		if (isRolledOver(usageWindow, nowMs)) return 'reset since the last report';
		if (usageWindow.resets_at != null) return 'resets soon';
		return 'no reset time';
	}

	/** Mirror the used-quota thresholds against a remaining-quota value. */
	function remainingSeverity(percentRemaining: number): UsageSeverity {
		return usageSeverity(100 - percentRemaining);
	}

	function providerWindowPercent(
		usageWindow: UsageWindow,
		nowMs: number,
		showsRemaining: boolean
	): PercentDisplay {
		const pct = showsRemaining
			? remainingFromUsedPct(usageWindow, nowMs)
			: effectivePct(usageWindow, nowMs);
		return {
			pct,
			severity: showsRemaining ? remainingSeverity(pct) : usageSeverity(pct),
		};
	}

	function isRolledOver(usageWindow: UsageWindow, nowMs: number): boolean {
		return windowRolledOver(usageWindow, nowMs);
	}

	function itemsFor(bucket: UsageBucket, noFiveHourLimit: boolean): WindowItem[] {
		return planDisplayWindows(bucket.windows, noFiveHourLimit, now).map((usageWindow) => {
			const pct = reportedRemainingPct(usageWindow, now);
			return {
				pct,
				left: exactRemainingPct(usageWindow, now, false),
				severity: remainingSeverity(pct),
				type: usageWindow.type,
				label: windowLabel(usageWindow.type),
				resetText: resetText(usageWindow, now),
			};
		});
	}

	/**
	 * Each account's details end in ONE fixed meta line: a quiet "Checked <age>"
	 * (or the one thing the user must do), plus the dashboard link. Staleness is
	 * not announced elsewhere: the figures stay those of the last report, and
	 * the line beside them says when that was. The provider dashboards are the
	 * place to confirm a figure.
	 */
	function checkedText(at: number | null, nowMs: number): string | null {
		return at != null ? `Checked ${formatAsOf(at, nowMs)}` : null;
	}

	function claudeMeta(bucket: UsageBucket | null, nowMs: number): UsageMeta {
		if (remoteUnreported) {
			const text = `Not reported from ${deviceLabel ?? 'that device'} yet`;
			return { text, guidance: false, title: `${text}. It appears after that device's next Claude turn.` };
		}
		if (!bucket || Object.keys(bucket.windows ?? {}).length === 0) {
			return { text: 'Not reported yet', guidance: false, title: 'Usage appears after the next Claude turn.' };
		}
		const observedAt = bucketObservedAt(bucket, nowMs);
		if (bucketHasUndatedWindow(bucket, nowMs) || observedAt == null) {
			return { text: 'Check time unknown', guidance: false, title: 'Check time unknown' };
		}
		const checked = checkedText(observedAt, nowMs) as string;
		// A rarely reported window (Fable, per-model weekly) does not date the
		// line (#2117): give its own age in the tooltip instead.
		const lagging = bucketLaggingWindows(bucket, nowMs)
			.filter((w) => !w.reportedBy)
			.map((w) => `${windowLabel(w.type)}: checked ${formatAsOf(w.received_at, nowMs)}`);
		// Installs on one Claude account share the freshest reading: name the
		// install(s) it came from, since it may not be the target itself.
		const reporters = bucketReporters(bucket);
		if (reporters.length === 0) return { text: checked, guidance: false, title: [checked, ...lagging].join('\n') };
		const text = `${checked}, from ${reporters.join(' and ')}`;
		const detail = Object.values(bucket.windows)
			.filter((w) => w.reportedBy)
			.map((w) => {
				const who = w.reportedBy?.deviceName || w.reportedBy?.deviceId || 'another device';
				const when = w.received_at != null ? formatAsOf(w.received_at, nowMs) : 'at an unknown time';
				return `${windowLabel(w.type)}: reported from ${who} ${when}`;
			});
		return { text, guidance: false, title: [text, ...detail, ...lagging].join('\n') };
	}

	function reportedBalanceSource(pb: ProviderUsageBucket): boolean {
		return pb.sourceInfo?.id === 'xai_management';
	}
	/** Balances read with the inference key already saved (OpenRouter, fal.ai, Kimi API). */
	function keyReadBalance(pb: { providerType: string | null }): boolean {
		const t = pb.providerType;
		return Boolean(t?.startsWith('openrouter')) || t === 'fal' || t === 'kimi_balance';
	}
	/** Sources read with the saved key (balances, the MiniMax plan): a refusal is about that key. */
	function keyReadSource(pb: { providerType: string | null }): boolean {
		return keyReadBalance(pb) || pb.providerType === 'minimax_plan';
	}
	/** The last check failed for a passing reason and no reading exists yet. */
	function transientFailure(pb: ProviderUsageBucket): boolean {
		return pb.fetchedAt == null && (pb.lastErrorKind === 'timeout' || pb.lastErrorKind === 'unavailable');
	}
	/**
	 * Why an older good reading no longer counts, or null while it does. The
	 * worker does not ask again after these answers until the credential changes
	 * (`_capability_denied`), so the figure it keeps is history.
	 */
	function refusedReading(pb: ProviderUsageBucket): string | null {
		if (pb.fetchedAt == null) return null;
		if (pb.lastErrorKind === 'billing_access_denied') {
			if (keyReadSource(pb)) return KEY_REFUSED;
			return reportedBalanceSource(pb) ? 'Balance unavailable' : 'Access refused';
		}
		if (pb.lastErrorKind === 'missing_credentials') return 'Sign-in needed';
		return pb.lastErrorKind === 'unsupported' ? 'Not supported' : null;
	}
	/**
	 * A check ran but there is no reading that counts: say how it ended (a
	 * refused key is not retried until it changes; any other failure is "Check
	 * failed"), never "Not checked yet", in the text or the tooltip. After a
	 * good reading the "Checked <age>" line stands.
	 */
	function failedCheckText(pb: ProviderUsageBucket, nowMs: number): string | null {
		if ((pb.fetchedAt != null && !refusedReading(pb)) || !pb.lastErrorKind) return null;
		const when = pb.lastAttemptAt != null ? ` ${formatAsOf(pb.lastAttemptAt, nowMs)}` : '';
		if (pb.lastErrorKind === 'billing_access_denied' && keyReadSource(pb)) return `${KEY_REFUSED}${when}`;
		return `Check failed${when}`;
	}
	/** One key's own limit has started over since it was read: the dollars left are the last period's. */
	function limitStartedOver(pb: ProviderUsageBucket, nowMs: number): boolean {
		return creditsNum(pb.credits, 'limit_remaining') != null && creditsNum(pb.credits, 'balance_remaining') == null &&
			Object.values(pb.windows).some((w) => windowRolledOver(w, nowMs));
	}
	function providerCredits(pb: ProviderUsageBucket, nowMs: number) {
		if (limitStartedOver(pb, nowMs)) return null;
		if (reportedBalanceSource(pb) && (providerStatusAt(pb, now) !== 'fresh' || pb.lastErrorKind)) {
			return null;
		}
		return pb.credits;
	}

	/** Something the user can act on for this provider row, or null. */
	function providerGuidance(pb: ProviderUsageBucket): string | null {
		if (reportedBalanceSource(pb) && pb.lastErrorKind === 'billing_access_denied') {
			if (pb.providerType === 'xai' && pb.lastErrorScope === 'inference') return 'Replace or fix the xAI API key';
			return 'Replace xAI management key';
		}
		// OpenRouter, fal.ai, Kimi and the MiniMax plan read with the key already
		// saved; no extra billing access exists to add, so a refusal is about
		// that key and the credits and meta lines already say so.
		if (pb.lastErrorKind === 'billing_access_denied') {
			return keyReadSource(pb) ? null : 'Billing access required';
		}
		if (pb.lastErrorKind === 'missing_credentials') return 'Sign in to view usage';
		if (pb.lastErrorKind === 'unsupported') return 'Not supported for this credential; polling paused';
		return null;
	}

	/**
	 * Google Antigravity's quota comes from its agent's own `/usage`, read only
	 * when this popover refreshes, so say when there is no reading or an old one.
	 */
	function antigravityGuidance(pb: ProviderUsageBucket, nowMs: number): string | null {
		if (pb.sourceInfo?.id !== 'antigravity_usage') return null;
		const state = providerStatusAt(pb, nowMs);
		if (pb.lastErrorKind === 'unavailable' || pb.lastErrorKind === 'timeout' || state === 'unavailable') {
			return pb.fetchedAt != null ? 'Usage unavailable, last reading shown' : 'Usage unavailable';
		}
		if (pb.fetchedAt == null) return 'Refresh to read usage';
		if (state === 'stale') return 'Old reading, refresh to read again';
		return null;
	}

	function providerMeta(pb: ProviderUsageBucket, nowMs: number): UsageMeta {
		const checked = failedCheckText(pb, nowMs) ?? checkedText(pb.fetchedAt, nowMs) ?? 'Not checked yet';
		const guidance = antigravityGuidance(pb, nowMs) ?? providerGuidance(pb);
		if (guidance) return { text: guidance, guidance: true, title: `${guidance} · ${checked}` };
		return { text: checked, guidance: false, title: checked };
	}

	/**
	 * Providers that bill against a credit balance always show a credits line,
	 * so a balance that cannot be read swaps text in place instead of removing
	 * the line.
	 */
	function creditsLine(pb: ProviderUsageBucket, nowMs: number): string | null {
		if (limitStartedOver(pb, nowMs)) return null;
		const text = creditText(providerCredits(pb, nowMs), pb.providerType)?.detail;
		if (!text && reportedBalanceSource(pb)) return 'Balance unavailable';
		if (text) return text;
		if (keyReadBalance(pb)) return transientFailure(pb) ? 'Balance unavailable right now' : 'Balance unavailable for this key';
		return null;
	}
	const target = $derived($usageTargetInstance);
	const resolvedBucket = $derived(resolveBucket($rateLimit, target));
	const resolvedKey = $derived(resolveBucketKey($rateLimit, target));
	/** The resolved bucket is this install's own (see the header notes below). */
	const isSelf = $derived(isSelfTarget($rateLimit, target) ||
		(resolvedKey != null && resolvedKey === selfBucketKey($rateLimit)));
	// A plan without a 5-hour window (Claude Ultra). The plan describes THIS
	// install's sign-in, so it applies to this install's bucket and to another
	// device signed in to the same Claude account (same subscription; its
	// bucket shows the merged account windows). A device on another account,
	// or one whose account is unknown, keeps every row.
	const sameClaudeAccount = $derived(isSelf || sharesSelfClaudeAccount($rateLimit, resolvedKey));
	const claudeNoFiveHour = $derived(
		sameClaudeAccount && planHasNoFiveHourLimit('claude', getClaudeAuth().plan_type)
	);
	const items = $derived.by<WindowItem[]>(() =>
		resolvedBucket ? itemsFor(resolvedBucket, claudeNoFiveHour) : []
	);
	// Claude plan rows: the 5-hour and weekly windows always hold a row, the
	// weekly one alone on a plan without a 5-hour window (an API login, a cloud
	// provider or gateway, reports none, so it gets no placeholders).
	const claudeIsApiLogin = $derived(isSelf && getClaudeAuth().auth_kind === 'api');
	const claudeSlots = $derived.by<UsageSlot[]>(() =>
		withBaseline(items, claudeIsApiLogin ? [] : subscriptionBaselineWindows(claudeNoFiveHour), (item) => ({
			type: item.type,
			label: item.label,
			pct: item.pct,
			left: item.left,
			severity: item.severity,
			resetText: item.resetText,
		}))
	);

	const ringSeverity = $derived<UsageSeverity>(usageSeverity(contextPercent));

	// ── Resolved-install header (brand + auth-kind subtext) ───────────────
	// Every section header in this popover reads BRAND NAME + a subtext saying
	// how that account authenticates, from the shared naming rules in
	// `constants/models` — so the popover, the composer's model dropdown and the
	// agents-UI picker can never drift apart.
	//
	// Claude: "Claude" + its subscription plan ("max"/"pro"), or "API" on
	// API-key auth, from the local registry's `claude` block (which reads what
	// the Claude Code CLI reports about its own sign-in). It describes this
	// install's account, so it names another device's usage only when that one
	// is signed in to the same account; the line under it says who reported.
	// "Cloud" is this install's own setting and never names another device.
	//
	// Without it the subtext falls back to the resolved install's device
	// name / "Other device" hint rather than dropping that disambiguation.
	// (`isSelf` is declared above, next to the resolved bucket.)
	const selfClaude = $derived($claudeAuthenticated || getClaudeAuth().auth_kind === 'api');
	// Empty usage buckets also exist on installs without Claude. Subscription
	// display metadata defaults to "subscription", so it is not proof of a login.
	// Once Claude is in use on any install, a session on a device whose usage
	// has not reached this one keeps the row with a "nothing reported" state:
	// hiding it read as "Claude usage is gone".
	const claudeInUse = $derived(selfClaude || Object.values($rateLimit.buckets).some((b) => b.available));
	const hasClaude = $derived(Boolean(
		resolvedBucket?.available ||
		(isSelf ? selfClaude : claudeInUse)
	));
	const deviceLabel = $derived(resolvedBucket?.deviceName ?? (isSelf ? null : $usageTargetDeviceName));
	/** Another device owns the session and none of its usage has reached this one. */
	const remoteUnreported = $derived(!isSelf && !resolvedBucket?.available && items.length === 0);
	const claudeDisplay = $derived<ProviderDisplay>(
		getClaudeDisplay({
			planType: sameClaudeAccount ? getClaudeAuth().plan_type : null,
			authKind: isSelf ? getClaudeAuth().auth_kind : null
		})
	);
	const claudeSubtext = $derived(
		planCase(claudeDisplay) ?? deviceLabel ?? (isSelf ? null : 'Other device')
	);

	// Provider sections: prefer the hydrated registry row (its `auth_kind` is
	// derived from the row's auth_mode, so a `custom` row on Codex auth is
	// classified correctly), falling back to the usage bucket's own fields when
	// the registry hasn't hydrated.
	const registryRow = (id: string | null) => getProviders().find((p) => p.id === id);

	/**
	 * The usage kind of a provider section: the registry row classified the
	 * way Settings does (`classifyRow`: `auth_mode` first, so a legacy
	 * `custom` row signed in with ChatGPT is `chatgpt`), else the bucket's type.
	 */
	function providerUsageType(pb: { providerId: string; providerType: string | null }): string {
		const entry = getProviders().find((p) => p.id === pb.providerId);
		if (!entry) return pb.providerType ?? '';
		const kind = classifyRow({ provider_type: entry.provider_type ?? null, auth_mode: entry.auth_mode ?? null });
		return kind === 'custom' ? (entry.provider_type ?? pb.providerType ?? '') : kind;
	}

	/** A ChatGPT plan without a 5-hour window (Pro), from the registry row or the usage bucket. */
	function providerNoFiveHour(pb: { providerId: string; providerType: string | null; planType: string | null }): boolean {
		const entry = getProviders().find((p) => p.id === pb.providerId);
		return planHasNoFiveHourLimit(providerUsageType(pb), entry?.plan_type ?? pb.planType);
	}

	function providerDisplayFor(pb: {
		providerId: string;
		providerName: string | null;
		providerType: string | null;
		planType: string | null;
		/** Used only when the registry has no row for this provider. */
		authKind?: ProviderAuthKind | null;
	}): ProviderDisplay {
		const entry = getProviders().find((p) => p.id === pb.providerId);
		return getProviderDisplay({
			name: entry?.name ?? pb.providerName ?? pb.providerType ?? 'Provider',
			provider_type: entry?.provider_type ?? pb.providerType,
			auth_kind: entry?.auth_kind ?? pb.authKind ?? null,
			plan_type: entry?.plan_type ?? pb.planType
		});
	}

	/** A no-meter row's header: the usage entry says whether the key is a
	 *  plan, so the label holds while the registry is missing or stale. */
	function linkDisplay(link: UsageLink): ProviderDisplay {
		return providerDisplayFor({ ...link, planType: null, authKind: link.subscription ? 'subscription' : 'api' });
	}

	// One order for every usage section, Claude included (#1845):
	// subscriptions (ChatGPT, SuperGrok, a Claude plan, an Antigravity sign-in)
	// above API accounts, so OpenAI · API never sits next to OpenAI · prolite and
	// reads as one section (#1087); within each group, alphabetical by brand
	// name (case-insensitive), then by account subtext, so two accounts of one
	// brand sit together. The group follows the header's own label: a row that
	// reads "API" is an API account, anything else (a plan name) a subscription.
	// A MiniMax M Plan key is a plan even before the registry labels it.
	function isSubscriptionSection(display: ProviderDisplay, providerType: string | null): boolean {
		return display.subtext !== 'API' || providerType === 'minimax_plan';
	}

	interface SectionDraft extends NamedAccount {
		pb: ProviderUsageBucket | null;
		link?: UsageLink;
	}
	interface SectionEntry extends SectionDraft {
		/** Another account has the same brand and kind, so only `label` names this one. */
		twin: boolean;
		/** How the hide and restore controls name it. */
		label: string;
	}

	function compareText(a: string | null, b: string | null): number {
		return (a ?? '').localeCompare(b ?? '', undefined, { sensitivity: 'base' });
	}

	function compareSections(a: SectionEntry, b: SectionEntry): number {
		return (
			Number(!a.subscription) - Number(!b.subscription) ||
			compareText(a.name, b.name) ||
			compareText(a.subtext, b.subtext) ||
			a.id.localeCompare(b.id)
		);
	}

	function sortedProviderBuckets() {
		const buckets = Object.values($rateLimit.providerBuckets ?? {});
		// OpenRouter may refuse a key its account's credits and still run it, so a
		// refused balance never stands in for the key's own reading.
		const balanceOf = (pb?: ProviderUsageBucket) => !pb || refusedReading(pb) ? null : creditsNum(pb.credits, 'balance_remaining');
		// The other way round, a management key can read the balance after the key
		// that runs the chat was refused, or has spent its own limit.
		const isRefused = (key?: ProviderUsageBucket) => key?.lastErrorKind === 'billing_access_denied';
		const spendsLess = (key: ProviderUsageBucket, balance: number) =>
			(creditsNum(key.credits, limitStartedOver(key, now) ? 'limit' : 'limit_remaining') ?? Infinity) < balance;
		return buckets.filter(pb => {
			// Also hide retired readings cached locally or sent by an older worker.
			if (pb.providerType === 'openai' || pb.providerType === 'openai_balance') return false;
			if (pb.providerType === 'openrouter') {
				const balance = balanceOf(buckets.find(account => account.providerId === `openrouter-account:${pb.providerId}`));
				return balance == null || isRefused(pb) || spendsLess(pb, balance);
			}
			if (pb.providerType === 'openrouter_account') {
				const key = buckets.find(key => key.providerId === pb.providerId.replace(/^openrouter-account:/, ''));
				return !key || balanceOf(pb) != null;
			}
			return true;
		});
	}

	/**
	 * Claude, ChatGPT and SuperGrok subscription sections present quota remaining.
	 * SuperGrok billing reports used-%, which `remainingFromUsedPct` converts — so
	 * grok rows and their collapsed summary render "% left" too. Antigravity's
	 * own quota reading reads the same way, as on Settings > Usage. The remaining
	 * provider feeds keep their used-quota convention: xAI API-key rows
	 * (`provider_type === 'xai'`), other API-key headers, and OpenRouter credit
	 * limits all expose utilization directly.
	 */
	function providerShowsRemaining(pb: {
		providerId: string;
		providerType: string | null;
	}): boolean {
		const entry = getProviders().find((p) => p.id === pb.providerId);
		const type = providerUsageType(pb);
		// MiniMax M Plan windows are subscription quota, read as remaining.
		if (type === 'grok' || type === 'openrouter' || type === 'antigravity' || pb.providerType === 'minimax_plan') return true;
		if (type !== 'chatgpt') return false;
		const kind = entry?.auth_kind ?? 'subscription';
		return kind === 'subscription';
	}

	interface AntigravitySummary extends PercentDisplay {
		label: string;
	}

	/**
	 * Antigravity reports separate model groups (e.g. Gemini Models, Claude and
	 * GPT models, Gemini 4 Argon) across weekly and 5-hour windows. Its
	 * collapsed summary shows the Gemini model weekly remaining percentage:
	 * prefer the primary "Gemini Models, weekly" bucket when present so a
	 * model-specific bucket (such as Gemini 4 Argon) does not override it,
	 * otherwise pick the most constrained Gemini weekly window.
	 */
	function antigravitySummary(
		windows: UsageWindow[],
		nowMs: number,
		showsRemaining: boolean
	): AntigravitySummary | null {
		const primary = windows.filter((w) =>
			/^gemini(?:\s+models?)?\s*,\s*weekly$/i.test((w.label ?? '').trim())
		);
		const candidates = primary.length > 0
			? primary
			: windows.filter((w) => {
				const match = /^(.+?),\s*weekly$/i.exec((w.label ?? '').trim());
				return Boolean(match && /\bgemini\b/i.test(match[1]));
			});
		let best: AntigravitySummary | null = null;
		for (const w of candidates) {
			const display = providerWindowPercent(w, nowMs, showsRemaining);
			const isMoreConstrained = !best || (showsRemaining ? display.pct < best.pct : display.pct > best.pct);
			if (isMoreConstrained) {
				best = { ...display, label: windowLabel(w.type, w.label) };
			}
		}
		return best;
	}

	/** The shared naming rules capitalize a plan ("MAX"); the popover writes "Max". */
	function planCase({ subtext }: ProviderDisplay): string | null {
		return !subtext || subtext === 'API' || subtext !== subtext.toUpperCase()
			? subtext : subtext.charAt(0) + subtext.slice(1).toLowerCase();
	}

	const sections = $derived.by<SectionEntry[]>(() => {
		const entries: SectionDraft[] = sortedProviderBuckets().map((pb) => {
			const display = providerDisplayFor(pb);
			return {
				id: `provider:${pb.providerId}`,
				kind: pb.providerType === 'openrouter_account' ? 'Account' : 'API key',
				pb,
				name: display.name,
				subtext: planCase(display),
				subscription: isSubscriptionSection(display, pb.providerType),
				rowName: registryRow(pb.providerId)?.name ?? pb.providerName,
			};
		});
		// A key kind with no usage meter: the backend names the row, the line and
		// the vendor's page. A row with a reading keeps its reading section.
		for (const link of Object.values($usageLinks)) {
			// An OpenAI key's hidden rate-limit reading does not replace its link row.
			const reading = $rateLimit.providerBuckets?.[link.providerId];
			if (reading && reading.providerType !== 'openai' && reading.providerType !== 'openai_balance') continue;
			const display = linkDisplay(link);
			entries.push({
				id: `provider:${link.providerId}`,
				kind: 'API key',
				pb: null,
				link,
				name: display.name,
				subtext: display.subtext,
				subscription: isSubscriptionSection(display, link.providerType),
				rowName: registryRow(link.providerId)?.name ?? link.providerName,
			});
		}
		if (hasClaude) {
			entries.push({
				id: 'plan',
				kind: 'Claude Code',
				rowName: null,
				pb: null,
				name: claudeDisplay.name,
				subtext: claudeSubtext,
				// A plan login is a subscription; API auth (a cloud provider or
				// gateway, shown as "Cloud") is an API account.
				subscription: !claudeIsApiLogin,
			});
		}
		return nameAccounts(entries).sort(compareSections);
	});
	const hiddenRows = $derived(sections.filter((s) => $hiddenUsageProviders[s.id]));
	const visibleSections = $derived(sections.filter((s) => !$hiddenUsageProviders[s.id]));
	/**
	 * The account the next message runs on and bills. A chat keeps the account it
	 * was pinned to; once that one is switched off, the worker runs the active
	 * account of the same slot (`resolve_model_provider`), and names the accounts
	 * each active row stands in for in `account_ids`. Anything else keeps its pin:
	 * an independent gateway has no slot.
	 */
	const activeAccount = (id: string | null) => !id || registryRow(id)
		? id : getProviders().find((p) => p.account_ids?.includes(id))?.id ?? id;
	const payerId = $derived.by(() => {
		const { modelOverride: pick, liveProvider, liveModel } = $activeSession;
		// Another worker ran it with no provider, so on Claude; this worker's default says nothing about it.
		if (!isSelf && !pick && !liveProvider && liveModel) return null;
		if (effectiveProviderId || !pick || overrideComposite) return activeAccount(effectiveProviderId);
		// A bare Claude pick stays on the chat's own account when that one lists
		// the model (`keeps_bare_pick`); the saved Claude API key never does.
		const saved = $sessions.find((s) => s.id === sessionId);
		const bound = registryRow(activeAccount(liveProvider ?? saved?.provider_id ?? decodeProviderModel(saved?.model)?.providerId ?? null));
		return bound && bound.id !== 'claude-api' && bound.models.some((m) => m.id === pick) ? bound.id : null;
	});
	/**
	 * Nothing says which model the next message runs: every model here is off,
	 * or no model is sent to another worker, which then runs its own default.
	 */
	const payerUnknown = $derived(
		!$activeSession.liveProvider && !$activeSession.liveModel &&
			modelToSend($activeSession) == null && (!isSelf || !getDefaultModel())
	);
	const unknownPayer = $derived(payerUnknown && !isSelf
		? { name: deviceLabel ?? 'Other device', why: `Depends on ${deviceLabel ?? 'that device'}’s default model` } : null);
	/** The session's own account: its provider row, or Claude when it runs natively. Null when unknown or hidden. */
	const sessionSection = $derived.by<SectionEntry | null>(() => {
		if (payerUnknown) return null;
		// The key's own row before its account's balance, and no stand-in for a hidden one.
		const ids = payerId ? [`provider:${payerId}`, `provider:openrouter-account:${payerId}`] : ['plan'];
		const own = ids.map((id) => sections.find((s) => s.id === id)).find(Boolean);
		return own && visibleSections.includes(own) ? own : null;
	});
	const sessionPlanLow = $derived(sessionSection ? planWarning(accountOf(sessionSection)) : null);
	$effect(() => { planLow = sessionPlanLow; });
	$effect(() => { planLeftText = sessionSection ? planLeft(accountOf(sessionSection)) : null; });
	// The fal row is this install's own FAL_KEY (every worker uses the id
	// `fal-ai`), so a fal charge another worker ran may be another account. A
	// result naming its worker counts only when that is this device. One that
	// names none (results from before the fal-only tools named it, or "local") cannot be
	// placed once a chat has moved between workers, so it counts only on a
	// worker that is on no network, where the chat never left this one. The
	// backend says so in `self_networked`; the ids cannot (a standalone install
	// reports its registry id as its device id, and a member's may equal its
	// instance id). Until a snapshot says, any device id counts as networked.
	const lastCharge = $derived(lastPaidApiCharge($activeSession.messages ?? []));
	// A long chat opens without its older turns, and the charge may be in one of
	// them: read them when the details, the only place that shows it, open.
	let chargeSoughtIn: string | null = null;
	$effect(() => {
		if (!shown) chargeSoughtIn = null;
		else if (!lastCharge && sessionId && chargeSoughtIn !== sessionId && $activeSession.historyPartial
			&& visibleSections.some((s) => !s.subscription)) {
			chargeSoughtIn = sessionId;
			void activeSession.loadFullHistory();
		}
	});
	const toolApiAccount = $derived.by(() => {
		const charge = lastCharge;
		if (!charge || charge.account !== FAL_USAGE_ACCOUNT) return charge?.account ?? null;
		const self = $rateLimit.selfDeviceId;
		const networked = $rateLimit.selfNetworked ?? Boolean(self);
		const ranHere = charge.worker && charge.worker !== 'local'
			? charge.worker === self
			: !networked && isSelfTarget($rateLimit, target);
		return ranHere ? charge.account : null;
	});
	/** Accounts marked "In this chat": the one it runs on, and the paid API its tools last billed unless it runs on a key itself. */
	const inUseIds = $derived(new Set([sessionSection?.id,
		sessionSection?.subscription === false ? null : visibleSections.find((s) => !s.subscription && s.id === `provider:${toolApiAccount}`)?.id]));

	// ── One account, ready to draw ────────────────────────────────────────
	/** The windows the main screen may lead with: 5-hour, then weekly. */
	function mainSlots(slots: UsageSlot[], antigravity: string | null = null): UsageSlot[] {
		if (antigravity) {
			// The Gemini weekly quota (see `antigravitySummary`), then its 5-hour one.
			const labels = [antigravity, antigravity.replace(/weekly$/i, '5-hour')];
			return labels.flatMap((label) => slots.find((slot) => slot.label === label) ?? []);
		}
		const plan = slots.filter((slot) => slot.type === 'five_hour' || slot.type === 'seven_day');
		return plan.length ? plan : slots.slice(0, 2);
	}

	/**
	 * An Antigravity Google sign-in lives in each worker's own home
	 * (`STORED_SIGN_IN`), so the reading here is of this worker's. Only a key
	 * travels with its row and is the same account everywhere.
	 */
	function signedInElsewhere(pb: ProviderUsageBucket): boolean {
		return !isSelf && providerUsageType(pb) === 'antigravity' && registryRow(pb.providerId)?.auth_mode !== 'gemini-api-key';
	}

	/** The model this chat's next message runs, on the account that runs it. */
	const chatModel = $derived.by(() => {
		const row = registryRow(payerId);
		const ran = $activeSession.liveProvider || !payerId ? $activeSession.liveRequestedModel || $activeSession.liveModel : null;
		const id = overrideComposite?.modelId ?? ($activeSession.modelOverride || ran ||
			(defaultComposite?.providerId === effectiveProviderId ? defaultComposite?.modelId
				: payerId ? row?.default_model : isSelf ? getDefaultModel() : null) || null);
		return { id, label: row?.models.find((m) => m.id === id)?.label ?? id ?? 'this model' };
	});

	/** The Antigravity windows this chat's model spends: weekly, then 5-hour. */
	function chatQuota(slots: UsageSlot[]): UsageSlot[] {
		const groupOf = (slot: UsageSlot) => slot.label.replace(/,\s*(weekly|5-hour)$/i, '');
		const group = quotaGroupFor([...new Set(slots.map(groupOf))], chatModel.id, chatModel.label);
		const isShort = (slot: UsageSlot) => Number(/5-hour$/i.test(slot.label));
		return slots.filter((slot) => groupOf(slot) === group).sort((a, b) => isShort(a) - isShort(b));
	}

	/** Claude's weekly limits for one model each, by the model's name. */
	const MODEL_WINDOWS: Record<string, RegExp> = { seven_day_opus: /opus/i, seven_day_sonnet: /sonnet/i, seven_day_overage_included: /fable/i };

	function accountOf(section: SectionEntry): UsageAccount {
		const { id, name, subtext, subscription, pb, link } = section;
		const base = {
			id, name, subtext, subscription, twin: section.twin, label: section.label,
			inChat: inUseIds.has(id),
			slots: [], main: [], suffix: ' left',
			balance: null, balanceLeads: false, credits: null, note: null, needsSignIn: false,
		};
		// A key kind with no usage meter: the vendor documents no usage or balance
		// API, so nothing is read; the line says so and links to the vendor's page.
		if (link) {
			return {
				...base,
				note: 'On dashboard',
				pending: link.note,
				meta: { text: link.note, guidance: false, title: link.note },
				link: { href: link.dashboardUrl, text: 'Dashboard', label: 'See usage on the provider dashboard' },
			};
		}
		// AI Shuffle only sees the windows the CLI reports during a run; the full
		// picture is on the user's own claude.ai usage page.
		if (!pb) {
			const meta = claudeMeta(resolvedBucket, now);
			return {
				...base,
				slots: claudeSlots,
				main: mainSlots(claudeSlots),
				modelQuota: claudeSlots.find((slot) => MODEL_WINDOWS[slot.type]?.test(`${chatModel.id} ${chatModel.label}`)),
				pending: remoteUnreported || claudeIsApiLogin ? meta.text : 'Appears after the next Claude turn',
				meta,
				link: { href: CLAUDE_USAGE_URL, text: 'claude.ai', label: 'See all usage on claude.ai' },
			};
		}
		// This account leads: its figure must be this chat's own.
		const leads = id === sessionSection?.id;
		if (leads && signedInElsewhere(pb)) {
			const device = deviceLabel ?? 'That device';
			const why = `${device} uses its own Google sign-in`;
			const text = `Not reported from ${deviceLabel ?? 'that device'}`;
			return {
				...base,
				note: 'Not reported',
				pending: why,
				meta: { text, guidance: false, title: `${text}. ${why}, which this worker cannot read.` },
				link: dashboardLink(pb),
			};
		}
		const refused = refusedReading(pb);
		if (!refused) return providerAccount(base, pb, now, leads);
		// The figure as it was read, before any reset since.
		const last = usageFigure(providerAccount(base, { ...pb, lastErrorKind: null }, pb.fetchedAt ?? now, leads));
		return {
			...providerAccount(base, { ...pb, windows: {}, credits: null }, now, leads),
			note: refused,
			credits: last.kind === 'none' ? null : `Last reading ${formatAsOf(pb.fetchedAt, now)}: ${last.text}${last.suffix}`,
		};
	}

	function dashboardLink({ sourceInfo }: ProviderUsageBucket): UsageAccount['link'] {
		if (!sourceInfo?.dashboard_url) return null;
		const label = sourceInfo.dashboard_label;
		return {
			href: sourceInfo.dashboard_url,
			text: label ?? 'Dashboard',
			label: label && label !== 'Dashboard' ? `Open the ${label}` : 'Compare on the provider dashboard',
		};
	}

	/** A provider account from its reading as of `nowMs`; `leads` when it is this chat's own. */
	function providerAccount(
		base: Omit<UsageAccount, 'pending' | 'meta' | 'link'>,
		pb: ProviderUsageBucket,
		nowMs: number,
		leads: boolean
	): UsageAccount {
		const isAntigravity = providerUsageType(pb) === 'antigravity';
		const noFiveHour = providerNoFiveHour(pb);
		const windows = isAntigravity ? Object.values(pb.windows) : planDisplayWindows(pb.windows, noFiveHour, nowMs);
		const showsRemaining = providerShowsRemaining(pb);
		const slots = providerSlots(pb, windows, showsRemaining, noFiveHour, nowMs);
		const main = isAntigravity && leads ? chatQuota(slots)
			: mainSlots(slots, isAntigravity ? antigravitySummary(windows, nowMs, showsRemaining)?.label : null);
		const uncovered = isAntigravity && leads && slots.length > 0 && main.length === 0;
		const credit = creditText(providerCredits(pb, nowMs), pb.providerType);
		const credits = creditsLine(pb, nowMs);
		const meta = providerMeta(pb, nowMs);
		const readsBalance = !limitStartedOver(pb, nowMs) && (keyReadBalance(pb) || reportedBalanceSource(pb));
		const failed = !keyReadSource(pb) || pb.fetchedAt != null ? null
			: pb.lastErrorKind === 'billing_access_denied' ? KEY_REFUSED
				: transientFailure(pb) ? 'Check failed' : null;
		return {
			...base,
			slots,
			main,
			// Not every provider reports what is left; say so where the figure stands alone.
			suffix: showsRemaining ? ' left' : ' used',
			balance: credit?.amount ? { amount: credit.amount, onKey: credit.onKey === true, danger: credit.exhausted === true } : null,
			// A key's own dollar limit says more than its percentage.
			balanceLeads: creditsNum(pb.credits, 'balance_remaining') != null || credit?.onKey === true,
			credits,
			note: uncovered ? 'Not reported' : failed ?? (credit && !credit.amount && pb.providerType !== 'chatgpt' ? credit.short : readsBalance ? 'Balance unavailable' : null),
			pending: uncovered ? `No limit reported for ${chatModel.label}` : (readsBalance ? credits : null) ?? meta.text,
			needsSignIn: pb.lastErrorKind === 'missing_credentials',
			meta,
			link: dashboardLink(pb),
		};
	}

	// The panel's list: plans, then keys, this chat's own account first in each.
	const accounts = $derived(visibleSections.map(accountOf).sort((a, b) =>
		Number(!a.subscription) - Number(!b.subscription) || Number(b.inChat) - Number(a.inChat)));
	const hiddenAccounts = $derived(hiddenRows.map((row) => ({ id: row.id, label: row.label })));

	function setProviderHidden(id: string, hidden: boolean) {
		hiddenUsageProviders.update(current => {
			const next = { ...current };
			if (hidden) next[id] = true;
			else delete next[id];
			return next;
		});
	}

	// ── Document-level click/tap-away + Escape ────────────────────────────
	function handleClickOutside(e: MouseEvent) {
		// Membership via composedPath(), NOT wrapperRef.contains(e.target): Svelte 5
		// flushes DOM updates synchronously after a click handler, so opening a pane
		// can detach the clicked node before this document-level listener runs —
		// `contains` then reads the click as outside. `composedPath()` is frozen at
		// dispatch time.
		if (open && wrapperRef && !e.composedPath().includes(wrapperRef)) {
			setOpen(false);
		}
	}
	function handleEscape(e: KeyboardEvent) {
		if (e.key !== 'Escape' || !open) return;
		e.preventDefault();
		// Focus inside goes back to the ring that opened it, not to the page.
		if (popoverEl?.contains(document.activeElement)) ringRef?.focus();
		setOpen(false);
	}

	onMount(() => {
		document.addEventListener('click', handleClickOutside);
		document.addEventListener('keydown', handleEscape);
		return () => {
			document.removeEventListener('click', handleClickOutside);
			document.removeEventListener('keydown', handleEscape);
			detachPopShiftListener();
			cancelFetch();
		};
	});
</script>

<div class="usage-context-wrapper" class:inline bind:this={wrapperRef}>
	{#if !inline}
	<button
		type="button"
		class="usage-indicator"
		bind:this={ringRef}
		title={windowKnown
			? `${usedOfMax} tokens${displayBreakdown.overLimit ? ', over the limit' : ''}${nextWindowText ? ` · ${nextWindowText}` : ''} — click for details`
			: `${usedText} tokens used · context window unknown — click for details`}
		aria-label="Context and usage — {!windowKnown
			? `${usedText} tokens used, context window unknown`
			: displayBreakdown.overLimit
				? `over the limit, ${usedOfMax} tokens`
				: `${Math.round(contextPercent)}% of context window used`}"
		aria-haspopup="dialog"
		aria-expanded={open}
		onclick={() => setOpen(!open)}
	>
		<svg class="usage-ring {ringSeverity}" class:unknown={!windowKnown} viewBox="0 0 16 16" aria-hidden="true">
			<circle class="ring-track" cx="8" cy="8" r={RING_RADIUS} fill="none" stroke-width="2.4" />
			{#if windowKnown}<circle
				class="ring-progress"
				cx="8"
				cy="8"
				r={RING_RADIUS}
				fill="none"
				stroke-width="2.4"
				stroke-linecap="round"
				stroke-dasharray={RING_CIRCUMFERENCE}
				stroke-dashoffset={ringDashoffset}
			/>{/if}
		</svg>
	</button>
	{/if}

	{#if shown}
		{@const panel = {
			accounts,
			current: accounts.find((account) => account.id === sessionSection?.id) ?? null,
			unknown: unknownPayer,
			hidden: hiddenAccounts,
			context: displayBreakdown,
			nextWindow: contextWindow.nextWindow,
			modelLabel: effectiveModelLabel,
			onHide: (id: string) => setProviderHidden(id, true),
			onShow: (id: string) => setProviderHidden(id, false)
		}}
		{#if inline}<UsagePanel {...panel} sheet={!floating} bind:pane />
		{:else}<UsagePopover {...panel} shift={popShift} bind:element={popoverEl} />{/if}
	{/if}
</div>

<style>
	.usage-context-wrapper {
		position: relative;
		display: inline-flex;
	}

	/* ===== USAGE INDICATOR — the mockup's bare `.ctxring` =====
	   It sits inside the composer island's glass foot row, so it carries no
	   surface of its own: just the ring, on a hit target big enough to click.
	   Rendered as a button (clickable), so reset the button chrome. */
	.usage-indicator {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		width: 26px;
		height: 26px;
		margin-left: 2px;
		padding: 0;
		background: transparent;
		border: none;
		border-radius: 50%;
		font: inherit;
		cursor: pointer;
		transition: background-color 0.13s ease;
	}
	/* Nothing used yet: the empty ring still shows, on every device. It is the
	   only way to the account's usage limits from a new chat, and a control that
	   appears only under the pointer cannot be found. */

	.usage-indicator:hover {
		background: var(--scrim);
	}
	.usage-indicator:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}

	/* ===== Circular progress ring (context-window fraction) ===== */
	.usage-ring {
		width: 16px;
		height: 16px;
		flex-shrink: 0;
		transform: rotate(-90deg);
		transform-origin: center;
	}
	/* The track alone is the whole meter on a new chat, so it has to read on the
	   composer surface: a hairline border colour does not. Same strength as the
	   phone controls sheet's ring, and neutral like the fill below. */
	.ring-track {
		stroke: color-mix(in oklch, var(--foreground) 28%, transparent);
	}
	/* Healthy usage is neutral, not the theme's primary: a usage meter only
	   changes colour when it means something (warning, then danger). It is
	   the text colour's lightness with no hue: --muted-foreground is tinted in
	   some presets, and in others the text colour itself is the accent.
	   Engines without relative colours keep the color-mix. The relative form
	   must sit behind @supports: with var() inside, an unsupported engine only
	   rejects it at computed-value time, too late to fall back to the line
	   above, and the fill would vanish. */
	.ring-progress {
		stroke: color-mix(in oklch, var(--foreground) 80%, transparent);
		transition: stroke-dashoffset 0.3s ease, stroke 0.2s ease;
	}
	@supports (color: oklch(from red l 0 h / 0.8)) {
		.ring-track { stroke: oklch(from var(--foreground) l 0 h / 0.28); }
		.ring-progress { stroke: oklch(from var(--foreground) l 0 h / 0.8); }
	}
	.usage-ring.warning .ring-progress {
		stroke: var(--warning);
	}
	.usage-ring.danger .ring-progress {
		stroke: var(--destructive);
	}
	/* Unknown window: a dashed, empty track — no fill to misread as a share. */
	.usage-ring.unknown .ring-track {
		stroke-dasharray: 2.4 2.31;
	}

	.usage-context-wrapper.inline { display: block; }
</style>
