<script lang="ts">
	import { untrack } from 'svelte';
	import type { PermissionWorkerTag } from '$lib/api/client';
	import {
		availableScopes,
		decisionLabels,
		rememberFor,
		scopeHint,
		scopeLabel,
		type RememberScope
	} from './permission-scope';
	import { isTextEntry, justTyped } from './chat/prompt-focus';
	import { segmentThumb } from '$lib/components/ui/segment-thumb';
	import { guardrailView } from '$lib/utils/guardrail';
	import { approvalSummary, shownScope } from './permission-summary';

	export interface PermissionRequestData {
		request_id: string;
		tool_name: string;
		tool_input: Record<string, unknown>;
		queue_position?: number;
		queue_total?: number;
		// SDK 0.1.81 enrichment fields (Slice D) — optional, server only sends
		// when the underlying SDK populates them.
		title?: string;
		display_name?: string;
		description?: string;
		decision_reason?: string;
		blocked_path?: string;
		/** Set on a subagent's prompt; names the worker of a relayed one. */
		provider_agent?: PermissionWorkerTag | null;
		/** False when the prompt cannot be deferred (Switch model). This card
		 *  offers Approve and Deny only, so it never shows a Defer control. */
		deferrable?: boolean;
		/** How long an answer may be remembered (permission-scope.ts), from
		 *  the pending-permissions projection. Absent means this request only. */
		remember_scopes?: string[] | null;
		/** Why the server refused the last answer and left this one waiting. */
		answer_error?: string;
	}

	interface Props {
		request: PermissionRequestData;
		queueCount?: number;
		/** False while the chat has no connection: an answer could not reach the worker. */
		connected?: boolean;
		/** `false` when the answer was not sent; the buttons come back at once. */
		onRespond?: (detail: {
			request_id: string;
			decision: 'allow' | 'deny';
			remember?: 'none' | 'session' | 'profile';
			pattern?: string;
			shown_scope?: string;
		}) => boolean | void;
	}

	let { request, queueCount = 1, connected = true, onRespond }: Props = $props();

	let showDetails = $state(false);
	/**
	 * How long the answer lasts. It applies to whichever button is pressed
	 * next (Approve or Deny) and is sent with no input pattern, so a kept
	 * answer covers every later call of this tool. The choices on offer come
	 * from the server (`remember_scopes`); "Just this once" is the default.
	 */
	let scope = $state<RememberScope>('none');
	// Slice D: collapse/expand state for long descriptions + reason/blocked details
	let descriptionExpanded = $state(false);
	let enrichmentDetailsExpanded = $state(false);
	const DESCRIPTION_TRUNCATE_LEN = 120;

	// Every input field, whole: what is approved must be readable in full
	// before approving, so long values scroll instead of being cut.
	function formatToolInput(input: Record<string, unknown>): { key: string; value: string }[] {
		return Object.entries(input ?? {}).map(([key, value]) => ({
			key,
			value: typeof value === 'string'
				? value
				: typeof value === 'object' && value !== null
					? JSON.stringify(value, null, 2)
					: String(value)
		}));
	}

	const scopes = $derived(availableScopes(request));
	/** The lifetime that will actually be sent (falls back to once). */
	const effectiveScope = $derived(rememberFor(scope, request));
	// A provider safety check (ModelGuardrail) gets its own card: what was
	// blocked, which model it suggests, Continue / Stop. No remember choice
	// and no tool-argument dump (docs/internal/guardrail-contract.md).
	const guardrail = $derived(guardrailView(request));
	const labels = $derived(
		guardrail ? { allow: guardrail.continueLabel, deny: 'Stop' } : decisionLabels(effectiveScope)
	);

	/** The worker a relayed prompt came from: a subagent running on another
	 *  worker. Only allow-once or deny travels back there and a person decides
	 *  every one of its requests, so no "always" rule can apply to it. */
	const relayedFrom = $derived.by(() => {
		const tag = request.provider_agent;
		if (!tag || !tag.remote_approval_id) return null;
		return (tag.worker_name ?? '').trim() || 'another worker';
	});

	// Arming. A prompt must never be answered by input meant for something
	// else, so every way of answering it is held back for a moment after it
	// appears, and again whenever a new request replaces it:
	// - A pointer click on Approve / Deny counts only once the request has been
	//   visible for POINTER_ARM_DELAY_MS. The queue shows the next request's
	//   buttons where the last ones were, so the second click of a double-click
	//   would otherwise answer a request the user never saw.
	// - Enter (the page-wide approve shortcut, and Enter or Space on one of the
	//   prompt's focused buttons) counts only once the request has been visible
	//   for SHORTCUT_ARM_DELAY_MS, and only for a fresh press: never an
	//   auto-repeat, and never a key whose keydown predates the request. So an
	//   Enter typed a moment later to send a chat message (focus moves onto the
	//   prompt as it appears) and a held Enter cannot approve. After the window
	//   the first fresh press counts, with or without a keyup seen before it, so
	//   an idle keyboard or screen-reader user's first Enter works; a polite live
	//   region announces when the shortcuts become live.
	// - Escape denies (the safe side), so it also counts before the window once
	//   a keyup has been seen since the request appeared.
	// - A request is answered once: after an answer the buttons are disabled and
	//   further keys and clicks are ignored until the next request (or, if this
	//   one is still shown after ANSWER_RETRY_MS, e.g. the answer was lost on a
	//   dropped connection, until the buttons come back so it can be retried).
	// Enter and Escape are the prompt's only while the focus is in it: the
	// message box under it stays in use, and an Enter there sends. Enter waits
	// as above again each time the focus comes in, and never counts within a
	// moment of typing a message (prompt-focus.ts). A focused control keeps its
	// own keys: Enter on Deny or Details activates that button.
	const SHORTCUT_ARM_DELAY_MS = 500;
	const POINTER_ARM_DELAY_MS = 300;
	const ANSWER_RETRY_MS = 5000;
	let answered = $state(false);
	let shortcutsArmed = $state(false);
	let shortcutTimer: ReturnType<typeof setTimeout> | undefined;
	function armShortcuts() {
		shortcutsArmed = false;
		clearTimeout(shortcutTimer);
		shortcutTimer = setTimeout(() => (shortcutsArmed = true), SHORTCUT_ARM_DELAY_MS);
	}
	let focused = $state(false);
	function handleFocusIn(e: FocusEvent) {
		focused = true;
		if (!panelEl?.contains(e.relatedTarget as Node | null)) armShortcuts();
	}
	function handleFocusOut(e: FocusEvent) {
		focused = !!panelEl?.contains(e.relatedTarget as Node | null);
	}
	let pointerArmed = false;
	let keyupSeen = false;
	/** When this request appeared, on the clock events' `timeStamp` uses. */
	let shownAt = 0;
	/** An unarmed Enter / Space on one of the prompt's buttons: the click it
	 *  would generate is dropped too. */
	let keyClickBlocked = false;
	let panelEl: HTMLElement | undefined = $state();

	const requestId = $derived(request.request_id);
	$effect(() => {
		void requestId;
		// Everything per-request starts over when the request changes, even if
		// this component instance is reused for the next one.
		untrack(() => {
			scope = 'none';
			showDetails = false;
			descriptionExpanded = false;
			enrichmentDetailsExpanded = false;
			answered = false;
			armShortcuts();
			pointerArmed = false;
			keyupSeen = false;
			keyClickBlocked = false;
			// A synthetic event's timeStamp reads the same clock as input events.
			shownAt = new Event('permission-shown').timeStamp;
		});
		const pointerTimer = setTimeout(() => (pointerArmed = true), POINTER_ARM_DELAY_MS);
		return () => {
			clearTimeout(pointerTimer);
			clearTimeout(shortcutTimer);
		};
	});

	// A refused answer (the request stays waiting): take answers again at once.
	$effect(() => {
		if (request.answer_error) untrack(() => (answered = false));
	});

	$effect(() => {
		if (!answered) return;
		const retry = setTimeout(() => (answered = false), ANSWER_RETRY_MS);
		return () => clearTimeout(retry);
	});

	function answer(decision: 'allow' | 'deny', e?: MouseEvent) {
		if (answered || !connected) return;
		if (e) {
			if (!pointerArmed) return;
			// A click with no pointer behind it (detail 0) that an unarmed Enter
			// or Space on the button generated.
			if (e.detail === 0 && keyClickBlocked) return;
		}
		answered = true;
		const sent = onRespond?.({
			request_id: request.request_id,
			decision,
			remember: rememberFor(scope, request),
			// This card showed a watch's whole scope as its headline.
			shown_scope: shownScope(request)
		});
		if (sent === false) answered = false;
	}

	function handleAllow(e?: MouseEvent) {
		answer('allow', e);
	}

	function handleDeny(e?: MouseEvent) {
		answer('deny', e);
	}

	/** Not an auto-repeat, and not a key that was already down when this
	 *  request appeared. */
	function isFreshPress(e: KeyboardEvent): boolean {
		if (e.repeat) return false;
		return !(e.timeStamp > 0 && e.timeStamp < shownAt);
	}

	function handleKeyup(e: KeyboardEvent) {
		keyupSeen = true;
		if (keyClickBlocked) {
			// Space activates a focused button on keyup: hold that back as well,
			// then let later clicks through once this one would have fired.
			if (isSpaceKey(e)) e.preventDefault();
			setTimeout(() => (keyClickBlocked = false), 0);
		}
	}

	function isSpaceKey(e: KeyboardEvent): boolean {
		return e.key === ' ' || e.key === 'Spacebar';
	}

	function ownsKey(target: EventTarget | null, key: string): boolean {
		if (!(target instanceof HTMLElement)) return false;
		if (isTextEntry(target)) return true;
		// A <summary> toggles its fold on Enter: that must never approve.
		return key === 'Enter' && !!target.closest('button, a[href], input, summary');
	}

	function handleKeydown(e: KeyboardEvent) {
		if (e.defaultPrevented || e.isComposing) return;
		const isEnter = e.key === 'Enter' && !e.shiftKey;
		const isSpace = isSpaceKey(e);
		if (!isEnter && !isSpace && e.key !== 'Escape') return;
		const target = e.target instanceof HTMLElement ? e.target : null;
		if (target && isTextEntry(target)) return;
		const inPanel = !!target && !!panelEl?.contains(target);
		// Several waiting: their shared buttons above the prompt are part of it.
		if (!inPanel && !(target && panelEl?.closest('.permission-queue')?.contains(target))) return;

		const fresh = connected && !answered && isFreshPress(e) && !((isEnter || isSpace) && justTyped());
		if (isSpace) {
			// Space is not a shortcut; it only activates a focused button, and on
			// this prompt's buttons it is armed exactly like Enter.
			if (inPanel && target?.closest('button') && !(fresh && shortcutsArmed)) {
				e.preventDefault();
				keyClickBlocked = true;
			}
			return;
		}

		const armed = fresh && (shortcutsArmed || (!isEnter && keyupSeen));
		if (!armed) {
			// A native Enter activation of this prompt's own buttons (a focused
			// Approve after a click, then a held Enter) is held back too.
			if (isEnter && inPanel) {
				e.preventDefault();
				keyClickBlocked = true;
			}
			return;
		}
		if (ownsKey(target, e.key)) return;
		e.preventDefault();
		if (isEnter) handleAllow();
		else handleDeny();
	}

	const formattedInput = $derived(formatToolInput(request.tool_input));

	// What will happen, in one plain line, with the exact input underneath
	// (permission-summary.ts holds the rules; the phone dock uses the same).
	const plain = $derived(approvalSummary(request));
	// A caller's own title (a worker's tag on a subagent's prompt) is kept as
	// a line of context when it says more than the headline.
	const context = $derived(plain.context);
	const hasEnrichmentDetails = $derived(
		Boolean(request.decision_reason || request.blocked_path)
	);
	const descriptionTruncatedView = $derived.by(() => {
		if (plain.usesDescription) return null;
		const desc = request.description?.trim();
		if (!desc) return null;
		const needsTruncate = desc.length > DESCRIPTION_TRUNCATE_LEN;
		const visible = !needsTruncate || descriptionExpanded
			? desc
			: desc.slice(0, DESCRIPTION_TRUNCATE_LEN).trimEnd() + '…';
		return { visible, needsTruncate };
	});

</script>

<svelte:window onkeydown={handleKeydown} onkeyup={handleKeyup} />


<!-- Permission Request Panel -->
<div
	bind:this={panelEl}
	class="permission-panel"
	onfocusin={handleFocusIn}
	onfocusout={handleFocusOut}
	role="dialog"
	aria-labelledby="permission-title"
	tabindex="-1"
>
	{#if guardrail}
	<div class="guardrail-head" data-testid="guardrail-card">
		<div class="guardrail-icon" aria-hidden="true">
			<svg class="w-4.5 h-4.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
				<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 3l7 3v5c0 4.5-3 8.3-7 10-4-1.7-7-5.5-7-10V6l7-3z" />
				<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4m0 3.5h.01" />
			</svg>
		</div>
		<div class="flex-1 min-w-0">
			<p class="guardrail-kicker">Safety check{#if guardrail.category} · {guardrail.category}{/if}</p>
			<h3 id="permission-title" class="guardrail-title">{guardrail.heading}</h3>
		</div>
		{#if queueCount > 1}
			<span class="guardrail-queue" aria-label="{queueCount} requests waiting">{queueCount}</span>
		{/if}
	</div>
	<div class="ask-body space-y-2.5">
		{#if guardrail.explanation}
			<p class="guardrail-explanation">{guardrail.explanation}</p>
		{/if}
		<dl class="guardrail-models" aria-label="Models">
			<div>
				<dt>Requested</dt>
				<dd class="guardrail-requested" title={guardrail.requestedModel}>{guardrail.requestedLabel || 'Current model'}</dd>
			</div>
			<svg class="guardrail-arrow" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
				<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 12h14m-5-5l5 5-5 5" />
			</svg>
			<div>
				<dt>Suggested{#if guardrail.suggestedByApp}<span class="guardrail-by"> by AI Shuffle</span>{/if}</dt>
				<dd class="guardrail-suggested" title={guardrail.suggestedModel}>{guardrail.suggestedLabel || 'Another model'}</dd>
			</div>
		</dl>
		{#if guardrail.partialDiscarded}
			<p class="guardrail-aside">The partial reply was discarded; the retry starts this turn over.</p>
		{/if}
	</div>
	<p class="guardrail-hint ask-note">{guardrail.hint}</p>
	{:else}
	<!-- What it wants, large. Whose tool, which worker and how many wait: one quiet line. -->
	<div class="ask-head">
		<h3 id="permission-title"><span class="permission-headline">{plain.headline}</span><span class="sr-only"> Permission</span></h3>
		<div class="ask-meta">
			<p title={plain.toolId}>{plain.toolLabel}</p>
			{#if relayedFrom}<span>{relayedFrom} subagent</span>{/if}
			{#if queueCount > 1}<span class="ask-count" aria-label="{queueCount} requests waiting">1 of {queueCount}</span>{/if}
		</div>
		{#if context}
			<p class="permission-context">{context}</p>
		{/if}
	</div>

	<!-- Command/Action Summary -->
	<div class="ask-body">
		<!-- Slice D: SDK-provided description, rendered as supporting subhead. -->
		{#if descriptionTruncatedView}
			<p class="enrichment-description text-xs text-muted-foreground leading-relaxed mb-2">
				<span class="enrichment-description-text">{descriptionTruncatedView.visible}</span>
				{#if descriptionTruncatedView.needsTruncate}
					<button
						type="button"
						class="enrichment-expand-btn"
						onclick={() => (descriptionExpanded = !descriptionExpanded)}
					>
						{descriptionExpanded ? 'Show less' : 'Show more'}
					</button>
				{/if}
			</p>
		{/if}

		{#if plain.note}
			<p class="permission-note">{plain.note}</p>
		{/if}
		{#if plain.caution}
			<p class="permission-caution">{plain.caution} Read it before approving.</p>
		{/if}
		{#if plain.body !== null}
			<!-- The block scrolls past a readable height, so it takes focus for the keyboard. -->
			{#if plain.bodyOpen}
				<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
				<pre class="permission-code" aria-label={plain.bodyLabel} tabindex="0">{plain.body}</pre>
			{:else}
				<details class="permission-fold">
					<summary>Show the exact {plain.bodyLabel.toLowerCase()}</summary>
					<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
					<pre class="permission-code" aria-label={plain.bodyLabel} tabindex="0">{plain.body}</pre>
				</details>
			{/if}
		{/if}

		<!-- Slice D: enrichment details (decision_reason / blocked_path) -->
		{#if hasEnrichmentDetails}
			<button
				type="button"
				onclick={() => (enrichmentDetailsExpanded = !enrichmentDetailsExpanded)}
				class="mt-2 text-xs text-muted-foreground hover:text-foreground flex items-center gap-1 transition-colors"
				aria-expanded={enrichmentDetailsExpanded}
			>
				<svg
					class="w-3.5 h-3.5 transition-transform duration-200 {enrichmentDetailsExpanded ? 'rotate-90' : ''}"
					fill="none"
					stroke="currentColor"
					viewBox="0 0 24 24"
				>
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
				</svg>
				Details
			</button>
			{#if enrichmentDetailsExpanded}
				<div class="mt-2 space-y-2 animate-expand enrichment-details">
					{#if request.decision_reason}
						<div class="enrichment-row">
							<span class="enrichment-label">Reason</span>
							<p class="enrichment-value">{request.decision_reason}</p>
						</div>
					{/if}
					{#if request.blocked_path}
						<div class="enrichment-row">
							<span class="enrichment-label">Blocked path</span>
							<code class="enrichment-mono">{request.blocked_path}</code>
						</div>
					{/if}
				</div>
			{/if}
		{/if}

		<!-- Expand Details Toggle -->
		<button
			type="button"
			onclick={() => showDetails = !showDetails}
			class="mt-2 text-xs text-muted-foreground hover:text-foreground flex items-center gap-1 transition-colors"
		>
			<svg
				class="w-3.5 h-3.5 transition-transform duration-200 {showDetails ? 'rotate-90' : ''}"
				fill="none"
				stroke="currentColor"
				viewBox="0 0 24 24"
			>
				<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
			</svg>
			{showDetails ? 'Hide details' : 'Show details'}
		</button>

		<!-- Expanded Details -->
		{#if showDetails}
			<div class="mt-3 space-y-2 animate-expand">
				{#each formattedInput as { key, value }}
					<div class="text-sm">
						<span class="text-[10px] uppercase tracking-wider text-muted-foreground font-medium">{key}</span>
						<pre class="mt-1 p-2.5 bg-card/80 rounded-lg text-xs text-foreground overflow-x-auto whitespace-pre-wrap break-all font-mono border border-border/40 max-h-32 overflow-y-auto">{value}</pre>
					</div>
				{/each}
			</div>
		{/if}
	</div>
	{/if}

	<!-- How long the answer lasts. It applies to whichever button is pressed.
	     A relayed prompt, a model switch, and any request the server can only
	     answer once offer no choice. -->
	{#if guardrail}
		<!-- Single use: the hint above says what Continue covers. -->
	{:else if request.tool_name === 'ModelSwitch'}
		<p class="ask-note">A yes covers this model for this chat, including after app restarts.</p>
	{:else if relayedFrom}
		<p class="ask-note" data-testid="relayed-note">
			Asked by a subagent running on <strong>{relayedFrom}</strong>. Your answer applies
			to this request only; the subagent asks again for each one.
		</p>
	{/if}

	{#if request.answer_error && !answered}
		<p class="answer-error" role="alert">{request.answer_error}</p>
	{/if}
	{#if !connected}<p class="ask-note" role="status">Reconnect to answer</p>{/if}
	<div class="ask-foot">
	{#if !guardrail && scopes.length > 1}
		<fieldset class="scope-picker" data-scope={effectiveScope}>
			<legend class="sr-only">Remember this answer</legend>
			<div class="scope-options" use:segmentThumb>
				{#each scopes as option (option)}
					<!-- `on` moves the thumb when the choice is reset for the next request. -->
					<label class="scope-option" class:on={scope === option} data-option={option}>
						<input
							type="radio"
							name="scope-{request.request_id}"
							value={option}
							bind:group={scope}
							aria-label={scopeLabel(option)}
							aria-describedby="scope-hint-{request.request_id}"
						/>
						<span>{scopeLabel(option, option !== 'none')}</span>
					</label>
				{/each}
			</div>
			<p id="scope-hint-{request.request_id}" class="scope-hint" class:sr-only={effectiveScope === 'none'} aria-live="polite">
				{scopeHint(effectiveScope, request.tool_name)}
			</p>
		</fieldset>
	{/if}

		<div class="ask-buttons">
			<!-- Deny Button -->
			<button
				type="button"
				onclick={handleDeny}
				disabled={answered || !connected}
				class="deny-btn"
				data-testid={guardrail ? 'guardrail-stop' : undefined}
			>
				<span>{labels.deny}</span><kbd aria-hidden="true">Esc</kbd>
			</button>

			<!-- Approve Button -->
			<button
				type="button"
				onclick={handleAllow}
				disabled={answered || !connected}
				class="allow-btn"
				class:always={effectiveScope === 'profile'}
				data-testid={guardrail ? 'guardrail-continue' : undefined}
			>
				<span>{labels.allow}</span><kbd aria-hidden="true">Enter</kbd>
			</button>
		</div>

		<!-- Tells screen-reader users when the shortcuts start to count. -->
		<p class="sr-only" role="status" aria-live="polite" aria-atomic="true">
			{focused && shortcutsArmed && connected && !answered ? `Press Enter to ${labels.allow.toLowerCase()}, Escape to ${labels.deny.toLowerCase()}` : ''}
		</p>

	</div>
</div>

<style>
	.permission-panel:focus {
		outline: none;
	}

	/* The card itself (surface, edge, corners) is the chat's: ChatView. */
	.permission-panel { color: var(--foreground); }
	.ask-head { padding: 18px 20px 0; }
	.ask-head h3 { margin: 0; font-size: 1.3rem; font-weight: 600; line-height: 1.3; letter-spacing: -0.015em; }
	.ask-meta { display: flex; flex-wrap: wrap; gap: 2px 14px; margin-top: 4px; font-size: 0.8125rem; color: var(--muted-foreground); }
	.ask-count { margin-left: auto; font-variant-numeric: tabular-nums; }
	.ask-body { padding: 12px 20px 0; }
	.ask-note { margin: 0; padding: 12px 20px 0; font-size: 0.8125rem; line-height: 1.5; color: var(--muted-foreground); }
	.ask-note strong { color: var(--foreground); font-weight: 600; }
	.ask-foot { display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 4px 20px; padding: 10px 14px 14px 20px; }
	.ask-buttons { display: flex; gap: 6px; margin-left: auto; }

	.animate-expand {
		animation: expand 0.2s ease-out;
	}

	@keyframes expand {
		from {
			opacity: 0;
			transform: translateY(-8px);
		}
		to {
			opacity: 1;
			transform: translateY(0);
		}
	}

	/* How long the answer lasts: a small segmented control whose thumb slides
	   (ui/segment-thumb.ts). Each choice is a 44px target. "Always" tints the
	   thumb: the press beside it is a lasting decision. */
	.scope-picker { flex: 1 1 260px; min-width: 0; margin: 0; padding: 0; border: 0; }
	.scope-options {
		/* From the first frame: Chromium keeps the room the thumb took when it
		   was placed before this was its container, as empty space to scroll. */
		position: relative;
		--seg-r: calc(var(--radius-composer) * 0.5);
		display: inline-flex;
		flex-wrap: wrap;
		padding: 4px;
		border-radius: calc(var(--seg-r) + 4px);
		background: var(--ctl-track);
	}
	.scope-picker[data-scope='profile'] .scope-options {
		--seg-fill: color-mix(in oklab, var(--warning) 10%, var(--card));
		--seg-shadow: 0 0 0 1px color-mix(in oklab, var(--warning) 45%, var(--border));
	}
	.scope-option {
		position: relative;
		display: flex;
		align-items: center;
		min-height: 36px;
		padding: 0 14px;
		border-radius: var(--seg-r);
		font-size: 0.875rem;
		font-weight: 500;
		color: var(--muted-foreground);
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	/* The radio stays in the accessibility tree and takes keyboard focus. */
	.scope-option input { position: absolute; inset: -4px 0; width: auto; height: auto; margin: 0; opacity: 0; cursor: pointer; }
	.scope-option:hover, .scope-option:has(input:checked) { color: var(--foreground); }
	.scope-option:has(input:checked) { background: var(--segment-selected); }
	.scope-option[data-option='profile']:has(input:checked) { color: color-mix(in oklab, var(--warning) 80%, var(--foreground)); }
	.scope-option:has(input:focus-visible) { outline: 2px solid var(--ring); outline-offset: -2px; }
	.scope-hint { margin: 8px 0 4px; max-width: 46ch; font-size: 0.8125rem; line-height: 1.45; color: var(--muted-foreground); }

	.answer-error {
		margin: 12px 20px 0;
		padding-left: 10px;
		border-left: 3px solid var(--destructive);
		font-size: 0.8125rem;
		line-height: 1.45;
		color: var(--foreground);
	}

	.deny-btn, .allow-btn {
		display: inline-flex;
		align-items: center;
		gap: 8px;
		min-height: 44px;
		padding: 0 14px;
		border: 0;
		border-radius: calc(var(--radius-composer) * 0.7);
		font-size: 0.9375rem;
		font-weight: 600;
		white-space: nowrap;
		cursor: pointer;
		transition: background-color 150ms ease, transform var(--dur-quick) var(--spring-quick);
	}
	.deny-btn { background: transparent; color: var(--foreground); }
	.deny-btn:hover { background: var(--hover-overlay); }
	.allow-btn { background: var(--action); color: var(--action-foreground); }
	.allow-btn:hover { background: var(--action-hover); }
	.deny-btn:active, .allow-btn:active { transform: scale(0.97); }
	.deny-btn:focus-visible, .allow-btn:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	/* "Always allow" gains a warning edge. */
	.allow-btn.always { box-shadow: 0 0 0 2px color-mix(in oklch, var(--warning) 60%, transparent); }
	kbd { font: inherit; font-size: 0.75rem; font-weight: 500; opacity: 0.72; }
	/* The keys answer only while the focus is here: quiet until then. */
	.permission-panel:not(:focus-within) kbd { opacity: 0.35; }
	/* Answered, waiting for the next request. */
	.deny-btn:disabled, .allow-btn:disabled { opacity: 0.6; cursor: default; }

	/* Slice D: SDK enrichment subhead + details disclosure */
	.enrichment-description {
		font-size: 0.75rem;
		color: var(--muted-foreground);
		line-height: 1.5;
	}

	/* A multi-line description (a worker's tag line, a reason) keeps its breaks. */
	.enrichment-description-text {
		white-space: pre-line;
	}

	/* The headline wraps instead of being cut: it is what the person approves. */
	.permission-headline {
		min-width: 0;
		overflow-wrap: anywhere;
	}

	.permission-context {
		margin-top: 0.125rem;
		font-size: 0.75rem;
		color: var(--muted-foreground);
		overflow-wrap: anywhere;
	}

	/* A safety note from the producer (a Python cell's), outside the code. */
	.permission-note {
		margin: 0 0 0.5rem;
		font-size: 0.75rem;
		line-height: 1.5;
		color: var(--muted-foreground);
	}

	/* Why the headline does not say everything. */
	.permission-caution {
		margin: 0 0 0.5rem;
		font-size: 0.75rem;
		line-height: 1.5;
		font-weight: 600;
		/* Readable text (warning on light falls below 4.5:1); the bar marks it. */
		color: var(--foreground);
		border-left: 3px solid var(--warning);
		padding-left: 0.5rem;
	}

	.permission-fold > summary {
		cursor: pointer;
		font-size: 0.75rem;
		color: var(--muted-foreground);
		margin-bottom: 0.375rem;
	}

	.permission-fold > summary:hover {
		color: var(--foreground);
	}

	/* The exact input: kept whole, line breaks
	   and indentation intact, scrolling past a readable height. */
	.permission-code {
		margin: 0;
		max-height: 16rem;
		overflow: auto;
		padding: 0.625rem 0.75rem;
		border-radius: var(--radius, 0.75rem);
		border: 0;
		background: color-mix(in oklch, var(--muted) 45%, var(--card));
		color: var(--foreground);
		font-family: var(--font-mono);
		font-size: 0.8125rem;
		line-height: 1.5;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		tab-size: 4;
	}

	.enrichment-expand-btn {
		margin-left: 0.25rem;
		font-size: 0.6875rem;
		font-weight: 600;
		color: var(--foreground);
		text-decoration: underline;
		text-underline-offset: 2px;
		background: transparent;
		border: 0;
		padding: 0;
		cursor: pointer;
	}

	.enrichment-expand-btn:hover {
		color: var(--primary);
	}

	.enrichment-row {
		display: flex;
		flex-direction: column;
		gap: 0.25rem;
		padding: 0.5rem 0.625rem;
		border-radius: var(--radius, 0.75rem);
		background: var(--card);
		border: 1px solid var(--border);
	}

	.enrichment-label {
		font-size: 0.625rem;
		text-transform: uppercase;
		letter-spacing: 0.05em;
		color: var(--muted-foreground);
		font-weight: 600;
	}

	.enrichment-value {
		font-size: 0.75rem;
		color: var(--foreground);
		line-height: 1.5;
		margin: 0;
		word-break: break-word;
	}

	.enrichment-mono {
		font-family: var(--font-mono);
		font-size: 0.7rem;
		color: var(--foreground);
		padding: 0.2rem 0.4rem;
		background: var(--muted);
		border-radius: 0.375rem;
		word-break: break-all;
	}

	/* Provider safety check (ModelGuardrail). Warning tone from the theme's
	   own --warning, so it reads as "paused, your call", not as an error. */
	.guardrail-head {
		display: flex;
		align-items: flex-start;
		gap: 0.75rem;
		padding: 0.875rem 1.25rem 0.75rem;
		border-bottom: 1px solid color-mix(in oklab, var(--warning) 25%, var(--border));
		background: linear-gradient(
			180deg,
			color-mix(in oklab, var(--warning) 10%, var(--card)),
			var(--card)
		);
	}

	.guardrail-icon {
		flex-shrink: 0;
		display: flex;
		align-items: center;
		justify-content: center;
		width: 2.25rem;
		height: 2.25rem;
		border-radius: 0.75rem;
		color: var(--warning);
		border: 1px solid color-mix(in oklab, var(--warning) 40%, var(--border));
		background: color-mix(in oklab, var(--warning) 14%, var(--card));
	}

	.guardrail-kicker {
		margin: 0 0 0.125rem;
		font-size: 0.6875rem;
		font-weight: 600;
		letter-spacing: 0.04em;
		text-transform: uppercase;
		color: color-mix(in oklab, var(--warning) 80%, var(--foreground));
	}

	.guardrail-title {
		margin: 0;
		font-size: 0.9375rem;
		font-weight: 600;
		line-height: 1.35;
		color: var(--foreground);
		text-wrap: balance;
	}

	.guardrail-queue {
		flex-shrink: 0;
		min-width: 1.5rem;
		padding: 0.125rem 0.5rem;
		border-radius: 999px;
		font-size: 0.75rem;
		font-weight: 600;
		text-align: center;
		color: var(--muted-foreground);
		border: 1px solid var(--border);
	}

	.guardrail-explanation {
		margin: 0;
		font-size: 0.8125rem;
		line-height: 1.5;
		color: var(--foreground);
		white-space: pre-line;
		overflow-wrap: anywhere;
	}

	.guardrail-models {
		display: grid;
		grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
		align-items: center;
		gap: 0.5rem;
		margin: 0;
		padding: 0.5rem 0.75rem;
		border-radius: var(--radius, 0.75rem);
		border: 1px solid var(--border);
		background: color-mix(in oklch, var(--muted) 35%, var(--card));
	}

	.guardrail-models dt {
		font-size: 0.625rem;
		font-weight: 600;
		letter-spacing: 0.05em;
		text-transform: uppercase;
		color: var(--muted-foreground);
	}

	.guardrail-by {
		text-transform: none;
		letter-spacing: 0;
		font-weight: 500;
	}

	.guardrail-models dd {
		margin: 0.125rem 0 0;
		font-size: 0.875rem;
		font-weight: 600;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}

	.guardrail-requested {
		color: var(--muted-foreground);
		text-decoration: line-through;
		text-decoration-color: color-mix(in oklab, var(--warning) 60%, transparent);
	}

	.guardrail-suggested {
		color: var(--foreground);
	}

	.guardrail-arrow {
		width: 1rem;
		height: 1rem;
		color: var(--muted-foreground);
	}

	.guardrail-aside {
		margin: 0;
		font-size: 0.75rem;
		line-height: 1.45;
		color: var(--muted-foreground);
	}

	@media (prefers-reduced-motion: reduce) {
		.deny-btn, .allow-btn { transition: none; }
		.animate-expand { animation: none; }
	}

	/* A phone-width window: the words take the row, the buttons the next. */
	@media (max-width: 639px) {
		.ask-buttons { width: 100%; }
		.ask-buttons > button { flex: 1; justify-content: center; }
	}
</style>
