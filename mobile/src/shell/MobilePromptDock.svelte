<script lang="ts">
	/**
	 * What waits on the owner in the open chat, docked above the composer
	 * (issue #1816): permission prompts, Vault requests and the
	 * agent's questions. It replaces the permission modal and the question
	 * tray on the phone and never renders inside a composer sheet.
	 *
	 * Permission and one-shot access approvals are answered by sliding the
	 * knob right (approve) or left (deny), or by tapping Deny / Approve, with
	 * a choice of how long the answer lasts above them (Once, This chat,
	 * Always) when the server offers one. A Vault request that needs private
	 * inputs opens the Vault panel (a bottom sheet) through Review. A question shows
	 * its options as large buttons plus "Type an answer" and "Skip this
	 * question"; a multi-part, multi-select or model-picker question falls back
	 * to the shared question form. Several waiting items show "1 of N", which
	 * cycles.
	 *
	 * The code or command shows its first whole lines; a longer one opens in
	 * full in a sheet, and closing that returns to the same request and scope.
	 * On a phone on its side what is asked and the answer sit side by side.
	 */
	import { untrack } from 'svelte';
	import { get } from 'svelte/store';
	import { SvelteSet } from 'svelte/reactivity';
	import { ChevronDown, ChevronRight, KeyRound, ShieldAlert, MessageCircleQuestionMark, Pencil, SendHorizontal, SkipForward, Terminal, Check, X } from 'lucide-svelte';
	import UserQuestion from '$lib/components/UserQuestion.svelte';
	import type { QuestionDraft, QuestionResponse, UserQuestionData } from '$lib/components/UserQuestion.svelte';
	import type { PermissionRequestData } from '$lib/components/PermissionRequest.svelte';
	import { approvalSummary, revealHidden, shownScope, type ApprovalSummary } from '$lib/components/permission-summary';
	import { vaultSummary, type PendingAccessItem } from '$lib/stores/vault';
	import { notify } from '$lib/stores/notifications';
	import { sentQuestions } from '$lib/stores/session/sent-questions';
	import type { PromptDockProps } from '$lib/components/chat/composer-shell';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import SlideToAnswer from './SlideToAnswer.svelte';
	import { guardrailView } from '$lib/utils/guardrail';
	import {
		availableScopes,
		decisionLabels,
		rememberFor,
		scopeHint,
		scopeLabel,
		type RememberScope
	} from '$lib/components/permission-scope';

	let { sessionId, permissions, questions, working = false, connected = true, onPermission, onQuestion }: PromptDockProps = $props();

	type Item =
		| { kind: 'permission'; id: string; request: PermissionRequestData }
		| { kind: 'question'; id: string; request: UserQuestionData }
		| { kind: 'access'; id: string; item: PendingAccessItem };

	const summary = $derived($vaultSummary);
	const accessItems = $derived<PendingAccessItem[]>(
		summary && sessionId && summary.sessionId === sessionId && summary.pending > 0 ? summary.items ?? [] : []
	);

	const queue = $derived<Item[]>([
		...permissions.map((request) => ({ kind: 'permission' as const, id: `p:${request.request_id}`, request })),
		...accessItems.map((item) => ({ kind: 'access' as const, id: `a:${item.id}`, item })),
		...questions.map((request) => ({ kind: 'question' as const, id: `q:${request.request_id}`, request }))
	]);

	/** The item on show; falls back to the first when it is answered or gone. */
	let shownId = $state<string | null>(null);
	const current = $derived(queue.find((item) => item.id === shownId) ?? queue[0] ?? null);
	/**
	 * The shown item's id as a plain string. The queue is rebuilt with new
	 * objects on every session update (each streamed token while the agent
	 * works), so per-item state must reset only when this id changes. Keying
	 * the reset on `current` itself closed the typed-answer field, dropped the
	 * draft and re-disabled the options many times a second.
	 */
	const currentId = $derived(current?.id ?? null);
	const position = $derived(current ? queue.indexOf(current) + 1 : 0);

	function next() {
		if (queue.length < 2 || !current) return;
		shownId = queue[(queue.indexOf(current) + 1) % queue.length].id;
	}

	// ── Per-item state: arming, answered-once, answer lifetime, typed answer ─────
	const ARM_MS = 300;
	const RETRY_MS = 5000;
	let armed = $state(false);
	let answered = $state(false);
	/** How long a permission answer lasts (permission-scope.ts). */
	let scope = $state<RememberScope>('none');
	let typing = $state(false);
	let typed = $state('');
	let flash = $state<{ ok: boolean; text: string } | null>(null);
	let typeRef = $state<HTMLInputElement | null>(null);
	/** The code or the safety note does not fit its lines on the card. */
	let codeClipped = $state(false);
	let noteClipped = $state(false);
	let noteOpen = $state(false);
	let codeSheet = $state(false);

	/**
	 * A question's draft by queue id (#899). An answered question leaves the
	 * dock at once (#891) and comes back if delivery fails (`relay_offline`):
	 * the typed answer, or the shared form's picks, written answers and
	 * skips, come back with it. `sent` marks a question this dock answered,
	 * so its return also clears the "Answer sent" flash.
	 */
	type Draft = { typing: boolean; typed: string; form?: QuestionDraft; sent?: boolean };
	const drafts = new Map<string, Draft>();
	function keep(id: string, patch: Partial<Draft>) {
		drafts.set(id, { typing: false, typed: '', ...drafts.get(id), ...patch });
	}

	/**
	 * Questions folded down to their header, by queue id, so the owner can
	 * read the chat above and come back to answer. The body is hidden, not
	 * unmounted, so a typed answer or the shared form's picks survive. A new
	 * question always arrives open.
	 */
	const folded = new SvelteSet<string>();
	const isFolded = $derived(!!currentId && folded.has(currentId));
	function toggleFold() {
		if (!currentId) return;
		if (folded.has(currentId)) folded.delete(currentId);
		else folded.add(currentId);
	}
	// Forget a draft once its question is neither open nor on its way. The
	// open list is rebuilt whenever the sent marks change, so a relay_offline
	// return is safe because the mark drops and the question reappears in the
	// same update. Only this chat's questions count as open, so a draft for
	// another chat's question is dropped on a switch (as before this dock kept drafts).
	$effect(() => {
		const open = new Set(questions.map((request) => request.request_id));
		untrack(() => {
			const sent = get(sentQuestions);
			for (const id of drafts.keys()) {
				const requestId = id.slice(2);
				if (!open.has(requestId) && !sent.has(requestId)) drafts.delete(id);
			}
			for (const id of folded) {
				const requestId = id.slice(2);
				if (!open.has(requestId) && !sent.has(requestId)) folded.delete(id);
			}
		});
	});

	$effect(() => {
		const id = currentId;
		untrack(() => {
			armed = false;
			answered = false;
			scope = 'none';
			noteOpen = false;
			codeSheet = false;
			const draft = id ? drafts.get(id) : undefined;
			typing = draft?.typing ?? false;
			typed = draft?.typed ?? '';
			if (id && draft?.sent) {
				flash = null;
				keep(id, { sent: false });
			}
		});
		if (!id) return;
		const timer = setTimeout(() => (armed = true), ARM_MS);
		return () => clearTimeout(timer);
	});

	// A refused permission answer leaves the request waiting with a reason
	// (the store swaps in a new request object): take answers again at once.
	const currentPermission = $derived(current?.kind === 'permission' ? current.request : null);
	$effect(() => {
		if (currentPermission?.answer_error) untrack(() => { answered = false; flash = null; });
	});

	$effect(() => {
		if (!answered) return;
		const retry = setTimeout(() => (answered = false), RETRY_MS);
		return () => clearTimeout(retry);
	});

	function showResult(ok: boolean, text: string) {
		flash = { ok, text };
		setTimeout(() => { if (flash?.text === text) flash = null; }, 1000);
	}

	// ── Permission ────────────────────────────────────────────────────────
	/** The one request whose code the sheet shows; read from the queue, so it closes with it. */
	const shownCode = $derived(currentPermission && !guardrailView(currentPermission) ? approvalSummary(currentPermission) : null);

	function showAllLabel(plain: ApprovalSummary): string {
		if (plain.bodyLabel === 'Command') return 'Show whole command';
		return plain.bodyLabel === 'Code to run' ? 'Show all code' : `Show all of the ${plain.bodyLabel.toLowerCase()}`;
	}

	/** Reports whether a node holds more than it shows, as it, its text or its width changes. */
	function clips(node: HTMLElement, options: { text: string; report: (clipped: boolean) => void }) {
		let { report } = options;
		const measure = () => {
			// Folded away it has no size: keep the last answer.
			if (node.clientHeight) report(node.scrollHeight > node.clientHeight + 1 || node.scrollWidth > node.clientWidth + 1);
		};
		const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
		observer?.observe(node);
		measure();
		return {
			update(next: typeof options) {
				report = next.report;
				measure();
			},
			destroy: () => observer?.disconnect()
		};
	}

	function relayedFrom(request: PermissionRequestData): string | null {
		const tag = request.provider_agent;
		if (!tag || !tag.remote_approval_id) return null;
		return (tag.worker_name ?? '').trim() || 'another worker';
	}

	function answerPermission(request: PermissionRequestData, decision: 'allow' | 'deny') {
		if (answered) return;
		answered = true;
		onPermission({
			request_id: request.request_id,
			decision,
			remember: rememberFor(scope, request),
			// The dock showed a watch's whole scope as its headline.
			shown_scope: shownScope(request)
		});
		const guardrail = guardrailView(request);
		showResult(
			decision === 'allow',
			guardrail
				? decision === 'allow' ? guardrail.continueLabel.replace(/^Continue/, 'Continuing') : 'Stopped'
				: decision === 'allow' ? 'Approved' : 'Denied'
		);
	}

	// ── Vault ────────────────────────────────────────────────────
	const KIND_LABEL: Record<PendingAccessItem['kind'], string> = {
		machine: 'SSH machine',
		folder: 'Folder',
		service: 'HTTPS service',
		action: 'One-shot approval'
	};

	async function answerAccess(item: PendingAccessItem, allow: boolean) {
		if (answered || !summary?.decide) return;
		answered = true;
		const ok = await summary.decide(item.id, allow);
		if (ok) showResult(allow, allow ? 'Allowed once' : 'Denied');
		else {
			answered = false;
			notify.error('Could not answer this request. Try again or open Review.');
		}
	}

	// ── Question ──────────────────────────────────────────────────────────
	/** One single-choice question: answered by a tap or a typed line. A model question needs its picker. */
	function simple(request: UserQuestionData): boolean {
		const qs = request.questions ?? [];
		return qs.length === 1 && !qs[0].multiSelect && !qs[0].picker;
	}

	function questionKey(request: UserQuestionData): string {
		const q = request.questions[0];
		return q.question || q.header || 'question_0';
	}

	function answerQuestion(request: UserQuestionData, answer: string) {
		const text = answer.trim();
		if (!text || answered || !connected) return;
		answered = true;
		keep(`q:${request.request_id}`, { sent: true });
		onQuestion({
			request_id: request.request_id,
			tool_use_id: request.tool_use_id,
			answers: { [questionKey(request)]: text },
			skipped: []
		});
		showResult(true, 'Answer sent');
	}

	function skipQuestion(request: UserQuestionData) {
		if (answered || !connected || !armed) return;
		answered = true;
		keep(`q:${request.request_id}`, { sent: true });
		onQuestion({
			request_id: request.request_id,
			tool_use_id: request.tool_use_id,
			answers: {},
			skipped: [questionKey(request)]
		});
		showResult(true, 'Question skipped');
	}

	function sendForm(response: QuestionResponse) {
		keep(`q:${response.request_id}`, { sent: true });
		onQuestion(response);
	}

	function startTyping() {
		typing = true;
		if (currentId) keep(currentId, { typing: true });
		queueMicrotask(() => typeRef?.focus());
	}
</script>

{#snippet codeBox(plain: ApprovalSummary)}
	<div class="cmd-box" class:clipped={codeClipped}>
		<pre class="cmd" aria-label={plain.bodyLabel} use:clips={{ text: plain.body ?? '', report: (clipped) => (codeClipped = clipped) }}>{#if plain.bodyLabel === 'Command'}<span class="p">$ </span>{/if}{plain.body}</pre>
		{#if codeClipped}
			<button type="button" class="cmd-all" aria-haspopup="dialog" onclick={() => (codeSheet = true)}>{showAllLabel(plain)}<ChevronRight size={15} aria-hidden="true" /></button>
		{/if}
	</div>
{/snippet}

{#if current}
	<div class="prompt-dock" data-no-drawer-swipe>
		<section class="prompt" aria-label="Waiting on you" aria-live="polite">
			{#if flash}
				<div class="p-result" class:ok={flash.ok} class:no={!flash.ok} role="status">
					{#if flash.ok}<Check size={18} aria-hidden="true" />{:else}<X size={18} aria-hidden="true" />{/if}{flash.text}
				</div>
			{:else if current.kind === 'permission'}
				{@const request = current.request}
				{@const guardrail = guardrailView(request)}
				{#if guardrail}
					<!-- A provider safety check: Continue on the suggested model for
					     this turn, or Stop (docs/internal/guardrail-contract.md). -->
					{#if request.answer_error && !answered}<p class="p-error" role="alert">{request.answer_error}</p>{/if}
					<div class="p-head" data-testid="guardrail-card">
						<ShieldAlert size={17} class="t-ico keyc" aria-hidden="true" />
						<strong class="g-title">{guardrail.heading}</strong>
						{#if queue.length > 1}
							<button type="button" class="count" onclick={next} aria-label={`${position} of ${queue.length}. Show the next request`}>{position} of {queue.length}<ChevronRight size={14} aria-hidden="true" /></button>
						{/if}
					</div>
					{#if guardrail.category}<p class="g-cat">Flagged as {guardrail.category}</p>{/if}
					{#if guardrail.explanation}<p class="g-why">{guardrail.explanation}</p>{/if}
					<p class="g-models">
						<span class="g-req">{guardrail.requestedLabel || 'Current model'}</span>
						<span aria-hidden="true">→</span>
						<span class="g-sr">, suggested:</span>
						<strong>{guardrail.suggestedLabel || 'another model'}</strong>
						{#if guardrail.suggestedByApp}<small>suggested by AI Shuffle</small>{/if}
					</p>
					<p class="p-note">{guardrail.hint}{#if guardrail.partialDiscarded} The partial reply was discarded.{/if}</p>
					<!-- One slider per request: a slide begun on one never answers the next. -->
					{#key currentId}
						<SlideToAnswer approveLabel={guardrail.continueLabel} denyLabel="Stop" disabled={answered} {armed}
							onApprove={() => answerPermission(request, 'allow')}
							onDeny={() => answerPermission(request, 'deny')} />
					{/key}
				{:else}
				<!-- What will happen in one plain line, the exact input under it
				     (permission-summary.ts, shared with the desktop prompt). -->
				{@const plain = approvalSummary(request)}
				{@const labels = decisionLabels(rememberFor(scope, request))}
				<div class="p-what">
				{#if request.answer_error && !answered}<p class="p-error" role="alert">{request.answer_error}</p>{/if}
				<div class="p-head">
					<Terminal size={17} class="t-ico" aria-hidden="true" />
					<strong class="p-headline">{plain.headline}</strong>
					{#if queue.length > 1}
						<button type="button" class="count" onclick={next} aria-label={`${position} of ${queue.length}. Show the next request`}>{position} of {queue.length}<ChevronRight size={14} aria-hidden="true" /></button>
					{/if}
				</div>
				<p class="p-tool" title={plain.toolId}>{plain.toolLabel}{#if plain.context}{` · ${plain.context}`}{/if}</p>
				{#if plain.caution}<p class="p-caution">{plain.caution} Read it before approving.</p>{/if}
				{#if !plain.usesDescription && request.description?.trim()}
					<!-- The request's own explanation (computer control: which apps and why). -->
					<p class="p-note p-desc">{revealHidden(request.description.trim())}</p>
				{/if}
				{#if plain.body !== null}
					{#if plain.bodyOpen}
						{@render codeBox(plain)}
					{:else}
						<details class="p-fold">
							<summary>Show the exact {plain.bodyLabel.toLowerCase()}</summary>
							{@render codeBox(plain)}
						</details>
					{/if}
				{/if}
				{#if plain.note}
					<div class="p-fine" class:open={noteOpen}>
						<p class="p-note" use:clips={{ text: plain.note, report: (clipped) => { if (!noteOpen) noteClipped = clipped; } }}>{plain.note}</p>
						{#if noteClipped || noteOpen}
							<button type="button" class="p-more" aria-expanded={noteOpen} aria-label={noteOpen ? 'Less about this request' : 'More about this request'} onclick={() => (noteOpen = !noteOpen)}>{noteOpen ? 'Less' : 'More'}</button>
						{/if}
					</div>
				{/if}
				</div>
				<div class="p-decide">
				{#if request.tool_name === 'ModelSwitch'}
					<!-- A relayed switch still says which worker's subagent asks (#1881). -->
					{#if relayedFrom(request)}<p class="p-from">From <strong>{relayedFrom(request)}</strong></p>{/if}
					<p class="p-note">A yes covers this model for this chat, including after app restarts.</p>
				{:else if relayedFrom(request)}
					<p class="p-note">From {relayedFrom(request)}. Answer each time.</p>
				{:else if availableScopes(request).length > 1}
					{@const kept = rememberFor(scope, request)}
					<div class="scope-row" role="radiogroup" aria-label="Remember this answer" data-scope={kept}>
						{#each availableScopes(request) as option (option)}
							<button
								type="button"
								role="radio"
								class="scope-chip"
								data-option={option}
								aria-checked={kept === option}
								aria-label={scopeLabel(option)}
								onclick={() => (scope = option)}
							>{scopeLabel(option, true)}</button>
						{/each}
					</div>
					{#if kept !== 'none'}<p class="scope-hint" class:warn={kept === 'profile'}>{scopeHint(kept, request.tool_name)}</p>{/if}
				{/if}
				{#key currentId}
					<SlideToAnswer approveLabel={labels.allow} denyLabel={labels.deny} disabled={answered} {armed}
						onApprove={() => answerPermission(request, 'allow')}
						onDeny={() => answerPermission(request, 'deny')} />
				{/key}
				</div>
				{/if}
			{:else if current.kind === 'access'}
				{@const item = current.item}
				<div class="p-head">
					<KeyRound size={17} class="t-ico keyc" aria-hidden="true" />
					<strong>{item.kind === 'action' ? 'Approval' : 'Vault request'}</strong>
					<span class="what">{KIND_LABEL[item.kind]}</span>
					{#if queue.length > 1}
						<button type="button" class="count" onclick={next} aria-label={`${position} of ${queue.length}. Show the next request`}>{position} of {queue.length}<ChevronRight size={14} aria-hidden="true" /></button>
					{/if}
				</div>
				<!-- A subagent's item, shown in its main chat: say who asks. -->
				{#if item.subagent}<p class="p-from">Asked by subagent <strong>{item.subagent}</strong></p>{/if}
				<p class="p-body">{item.detail}</p>
				{#if item.kind === 'action' && summary?.decide}
					{#key currentId}
						<SlideToAnswer approveLabel="Allow" disabled={answered} {armed}
							onApprove={() => answerAccess(item, true)}
							onDeny={() => answerAccess(item, false)} />
					{/key}
				{:else}
					<button type="button" class="review-btn" onclick={() => summary?.open()}>Review</button>
				{/if}
			{:else}
				{@const request = current.request}
				{@const question = request.questions[0]}
				{@const bodyId = `q-body-${request.request_id}`}
				<div class="p-head">
					<MessageCircleQuestionMark size={17} class="t-ico q" aria-hidden="true" />
					<strong>Question</strong>
					{#if isFolded && question && connected}
						<!-- Folded: one line of the question, so it is clear what waits.
						     Offline, the status wins: a folded card must still say it
						     can't be answered until the connection is back. -->
						<span class="q-peek">{question.question || question.header}</span>
					{:else}
						<span class="what">{!connected ? 'Reconnect to answer' : request.nonblocking && working ? 'Still working' : 'Waiting for you'}</span>
					{/if}
					{#if queue.length > 1}
						<button type="button" class="count" onclick={next} aria-label={`${position} of ${queue.length}. Show the next request`}>{position} of {queue.length}<ChevronRight size={14} aria-hidden="true" /></button>
					{/if}
					<button type="button" class="fold" class:open={!isFolded} aria-expanded={!isFolded} aria-controls={bodyId}
						aria-label={isFolded ? 'Show the question' : 'Hide the question'} onclick={toggleFold}>
						<ChevronDown size={18} aria-hidden="true" />
					</button>
				</div>
				<!-- Hidden rather than unmounted: folding keeps the draft. -->
				<div id={bodyId} class="q-body" hidden={isFolded}>
				{#if simple(request) && question}
					<p class="p-body q-text">{question.question}</p>
					{#if typing || !question.options?.length}
						<form class="q-type" onsubmit={(event) => { event.preventDefault(); answerQuestion(request, typed); }}>
							<input bind:this={typeRef} bind:value={typed} oninput={(event) => keep(current.id, { typed: event.currentTarget.value })} type="text" placeholder="Type your answer" aria-label="Your answer" disabled={!connected || answered} enterkeyhint="send" />
							<button type="submit" class="q-send" aria-label="Send answer" disabled={!typed.trim() || !connected || answered}><SendHorizontal size={18} aria-hidden="true" /></button>
						</form>
					{:else}
						<div class="q-opts">
							{#each question.options as option, i (i)}
								<button type="button" class="q-opt" disabled={!connected || answered || !armed} onclick={() => answerQuestion(request, option.label)}>
									<span class="q-label">{option.label}</span>
									{#if option.description}<small>{option.description}</small>{/if}
								</button>
							{/each}
						</div>
					{/if}
					<!-- The answers are the main thing; these two are the quiet way out. -->
					<div class="q-foot">
						{#if !typing && question.options?.length}
							<button type="button" class="q-alt" disabled={!connected || answered} onclick={startTyping}><Pencil size={15} aria-hidden="true" />Type an answer</button>
						{/if}
						<button type="button" class="q-alt" disabled={!connected || answered || !armed} onclick={() => skipQuestion(request)}><SkipForward size={15} aria-hidden="true" />Skip this question</button>
					</div>
				{:else}
					<div class="q-form">
						{#key request.request_id}
							<UserQuestion touch data={request} onRespond={sendForm} disabled={!connected}
								draft={drafts.get(current.id)?.form} onDraft={(requestId, form) => keep(`q:${requestId}`, { form })} />
						{/key}
					</div>
				{/if}
				</div>
			{/if}
		</section>
	</div>
{/if}

<!-- Outside the card, so a pull on the sheet never scrolls it. -->
<PhoneSheet open={codeSheet && !!shownCode?.body} title={shownCode?.bodyLabel ?? ''} subtitle={shownCode?.toolLabel} marker="prompt-code" onClose={() => (codeSheet = false)}>
	<pre class="cmd-full">{#if shownCode?.bodyLabel === 'Command'}<span class="p">$ </span>{/if}{shownCode?.body}</pre>
</PhoneSheet>

<style>
	/* One card, as wide as the composer's and 8px above it (the composer's own
	   top padding is 12px). */
	.prompt-dock { position: relative; z-index: 2; padding: 8px 12px 0; margin-bottom: -4px; }
	.prompt {
		max-width: 48rem;
		margin: 0 auto;
		padding: 10px 12px 12px;
		border: 1px solid var(--border-strong);
		border-radius: calc(var(--radius) * 1.6);
		/* The shared form's pinned action row paints this surface. */
		--q-surface: color-mix(in oklch, var(--card) 55%, var(--muted));
		background: var(--q-surface);
		color: var(--foreground);
		max-height: min(56dvh, 28rem);
		overflow-y: auto;
		overscroll-behavior: contain;
		animation: dock-in 0.24s cubic-bezier(0.22, 1, 0.36, 1);
	}
	@keyframes dock-in { from { opacity: 0; transform: translateY(8px); } }
	.p-head { display: flex; align-items: center; gap: 8px; min-width: 0; min-height: 30px; padding: 0 2px; font-size: 13.5px; }
	.p-head :global(.t-ico) { flex-shrink: 0; color: var(--tool-bash, var(--success)); }
	.p-head :global(.t-ico.keyc) { color: var(--warning); }
	.p-head :global(.t-ico.q) { color: var(--primary); }
	.p-head strong { flex-shrink: 0; font-weight: 650; }
	.p-head .what { color: var(--muted-foreground); }
	/* The headline wraps instead of being cut: it is what the person approves. */
	.p-head strong.p-headline { flex: 1 1 auto; min-width: 0; line-height: 1.3; overflow-wrap: anywhere; }
	.p-tool { margin: 0 2px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; color: var(--muted-foreground); }
	/* Readable text (warning on light falls below 4.5:1); the bar marks it. */
	.p-caution { margin: 6px 2px 0; padding-left: 8px; border-left: 3px solid var(--warning); font-size: 12.5px; font-weight: 600; color: var(--foreground); }
	.p-desc { white-space: pre-line; overflow-wrap: anywhere; }
	.p-fold { margin-top: 6px; }
	.p-fold > summary { display: flex; align-items: center; min-height: 44px; padding: 0 2px; font-size: 12.5px; color: var(--muted-foreground); cursor: pointer; }
	.p-fold > summary:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.p-fold > .cmd-box { margin-top: 0; }
	.count {
		display: flex;
		align-items: center;
		gap: 2px;
		flex-shrink: 0;
		min-height: 44px;
		margin: -7px -6px -7px auto;
		padding: 0 6px 0 10px;
		border: 0;
		border-radius: 999px;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 12px;
		font-variant-numeric: tabular-nums;
		cursor: pointer;
	}
	.count:hover { background: var(--hover-overlay); color: var(--foreground); }
	/* Folds a question to its header so the chat above can be read. */
	.fold {
		display: grid;
		place-items: center;
		flex-shrink: 0;
		width: 44px;
		height: 44px;
		margin: -7px -8px -7px auto;
		padding: 0;
		border: 0;
		border-radius: 999px;
		background: transparent;
		color: var(--muted-foreground);
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	.count + .fold { margin-left: 0; }
	.fold:hover { background: var(--hover-overlay); color: var(--foreground); }
	/* Open, the chevron points down (fold it away); folded, up (bring it back). */
	.fold :global(svg) { transform: rotate(180deg); transition: transform 0.18s ease; }
	.fold.open :global(svg) { transform: none; }
	.q-peek { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted-foreground); }
	.q-body[hidden] { display: none; }
	/* The box carries the padding, so the text is cut between two lines. */
	.cmd-box {
		margin: 8px 0 0;
		padding: 8px 10px;
		border: 1px solid var(--border);
		border-radius: calc(var(--radius) - 2px);
		background: var(--code-bg, var(--background));
	}
	.cmd-box.clipped { padding-bottom: 0; }
	.cmd {
		max-height: calc(var(--cmd-lines, 5) * 18px);
		margin: 0;
		padding: 0;
		border: 0;
		background: none;
		overflow: hidden;
	}
	.cmd, .cmd-full {
		color: var(--foreground);
		font-family: var(--font-mono);
		font-size: 12.5px;
		line-height: 18px;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		user-select: text;
	}
	.cmd-full { margin: 0; padding: 12px 14px; border: 1px solid var(--border); border-radius: calc(var(--radius) * 1.15); background: var(--code-bg, var(--background)); }
	.cmd-all {
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 4px;
		width: calc(100% + 20px);
		min-height: 44px;
		margin: 8px -10px 0;
		border: 0;
		border-top: 1px solid var(--border);
		background: transparent;
		color: var(--foreground);
		font: inherit;
		font-size: 13px;
		font-weight: 550;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	:is(.cmd-all, .p-more):active { background: var(--active-overlay); }
	/* The producer's standing note: one quiet line, the rest behind More. */
	.p-fine { display: flex; align-items: center; min-height: 44px; margin: 0 2px; }
	.p-fine .p-note { flex: 1; min-width: 0; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.p-fine.open { flex-direction: column; align-items: stretch; padding-top: 10px; }
	.p-fine.open .p-note { white-space: normal; }
	.p-what:has(> .p-fine) + .p-decide > .scope-row { margin-top: 0; }
	.p-more { flex: none; align-self: flex-end; min-width: 44px; min-height: 44px; margin-right: -8px; padding: 0 8px; border: 0; border-radius: var(--radius); background: transparent; color: var(--foreground); font: inherit; font-size: 12.5px; font-weight: 600; cursor: pointer; -webkit-tap-highlight-color: transparent; }
	.cmd .p, .cmd-full .p { color: var(--subtle-foreground); }
	.p-from { margin: 2px 2px 0; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12.5px; color: var(--muted-foreground); }
	.p-from strong { font-weight: 600; color: var(--foreground); }
	.p-body { margin: 4px 2px 6px; font-size: 13.5px; line-height: 1.45; overflow-wrap: anywhere; }
	.q-text { margin: 6px 2px 0; font-size: 14.5px; font-weight: 550; }
	.p-note { margin: 6px 2px 0; font-size: 12.5px; color: var(--muted-foreground); }
	/* Provider safety check: the heading wraps (it is the message), the
	   models line reads requested → suggested. */
	.p-head strong.g-title { flex: 1 1 auto; min-width: 0; line-height: 1.3; }
	.g-cat { margin: 2px 2px 0 27px; font-size: 12px; font-weight: 600; color: color-mix(in oklab, var(--warning) 80%, var(--foreground)); }
	.g-why { margin: 6px 2px 0; font-size: 13px; line-height: 1.45; color: var(--foreground); overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 4; line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }
	.g-models { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px; margin: 8px 2px 0; padding: 7px 10px; border-radius: 10px; border: 1px solid var(--border); background: color-mix(in oklch, var(--muted) 35%, var(--card)); font-size: 13px; }
	.g-req { color: var(--muted-foreground); text-decoration: line-through; text-decoration-color: color-mix(in oklab, var(--warning) 60%, transparent); }
	.g-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
	.g-models small { flex-basis: 100%; font-size: 11.5px; color: var(--muted-foreground); }
	/* The answer stays in reach when the rest of the card has to scroll. */
	.p-decide { position: sticky; bottom: -12px; z-index: 1; margin: 0 -12px -12px; padding: 0 12px 12px; background: var(--q-surface); }
	/* How long the answer lasts: three 44px chips in one row. */
	.scope-row { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 4px; margin: 8px 0 2px; padding: 2px; border: 1px solid var(--border); border-radius: var(--radius); background: color-mix(in oklch, var(--muted) 60%, var(--card)); }
	.scope-chip { min-height: 44px; padding: 0 6px; border: 1px solid transparent; border-radius: calc(var(--radius) - 3px); background: transparent; color: var(--muted-foreground); font: inherit; font-size: 13px; font-weight: 550; cursor: pointer; -webkit-tap-highlight-color: transparent; }
	.scope-chip[aria-checked='true'] { background: var(--segment-selected); border-color: var(--border); color: var(--foreground); box-shadow: var(--shadow-s); }
	.scope-chip[data-option='profile'][aria-checked='true'] { color: var(--warning); border-color: color-mix(in oklab, var(--warning) 45%, var(--border)); background: color-mix(in oklab, var(--warning) 10%, var(--card)); }
	.p-error { margin: 6px 2px 0; padding: 6px 10px; border: 1px solid color-mix(in oklab, var(--destructive) 40%, var(--border)); border-radius: calc(var(--radius) - 2px); background: color-mix(in oklab, var(--destructive) 8%, var(--card)); font-size: 12.5px; line-height: 1.4; }
	.scope-hint { margin: 4px 2px 6px; font-size: 12px; line-height: 1.4; color: var(--muted-foreground); }
	.scope-hint.warn { color: color-mix(in oklab, var(--warning) 80%, var(--foreground)); }
	.p-result { display: flex; align-items: center; justify-content: center; gap: 8px; min-height: 56px; font-size: 14px; font-weight: 600; }
	.p-result.ok { color: var(--success, var(--primary)); }
	.p-result.no { color: var(--destructive); }
	.review-btn { width: 100%; min-height: 48px; margin-top: 8px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--muted); color: var(--foreground); font: inherit; font-size: 14px; font-weight: 600; cursor: pointer; }
	.review-btn:hover { background: var(--accent); }
	.q-opts { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
	.q-opt {
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		justify-content: center;
		gap: 3px;
		min-height: 52px;
		padding: 10px 14px;
		border: 1px solid var(--border);
		border-radius: var(--radius);
		background: var(--card);
		color: var(--foreground);
		font: inherit;
		font-size: 14px;
		text-align: left;
		cursor: pointer;
	}
	.q-opt small { font-size: 12px; color: var(--muted-foreground); }
	.q-opt:hover:not(:disabled) { background: var(--hover-overlay); }
	.q-opt:disabled { cursor: default; opacity: 0.7; }
	.q-type { display: flex; gap: 8px; margin-top: 12px; }
	.q-type input {
		flex: 1;
		min-width: 0;
		min-height: 44px;
		padding: 0 12px;
		border: 1px solid var(--border-strong);
		border-radius: var(--radius);
		background: var(--card);
		color: var(--foreground);
		font: inherit;
		font-size: 16px;
	}
	.q-type input:focus { outline: 2px solid var(--ring); outline-offset: 1px; }
	.q-send { display: grid; place-items: center; width: 44px; height: 44px; border: 0; border-radius: var(--radius); background: var(--primary); color: var(--primary-foreground); cursor: pointer; }
	.q-send:disabled { background: var(--muted); color: var(--subtle-foreground); cursor: default; }
	/* Side by side; a narrow phone or large text puts one under the other. */
	.q-foot { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 0 4px; margin: 4px -4px -8px; }
	.q-alt { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; padding: 0 6px; border: 0; border-radius: var(--radius); background: none; color: var(--muted-foreground); font: inherit; font-size: 13px; cursor: pointer; }
	.q-alt:only-child { margin-left: auto; }
	@media (hover: hover) { .q-alt:hover:not(:disabled) { color: var(--foreground); } }
	.q-alt:active:not(:disabled) { background: var(--active-overlay); }
	.q-alt:disabled { cursor: default; opacity: 0.6; }
	.q-form { margin-top: 10px; }
	/* The shared form holds more than a tap card; let it fit without scrolling. */
	.prompt:has(.q-form) { max-height: min(56dvh, 30rem); }
	.count:focus-visible, .fold:focus-visible, .scope-chip:focus-visible, .review-btn:focus-visible, .q-opt:focus-visible, .q-send:focus-visible, .q-alt:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }

	/* Typing with the keyboard up: keep the decision, drop to one line of context. */
	:global(.input-slot:has(.ProseMirror-focused)) .prompt .p-fold,
	:global(.input-slot:has(.ProseMirror-focused)) .prompt .scope-row,
	:global(.input-slot:has(.ProseMirror-focused)) .prompt .scope-hint,
	:global(.input-slot:has(.ProseMirror-focused)) .prompt :is(.p-note, .p-fine),
	:global(.input-slot:has(.ProseMirror-focused)) .prompt .q-opts,
	:global(.input-slot:has(.ProseMirror-focused)) .prompt .q-foot { display: none; }
	/* An input the headline could not say whole stays in view, two lines high. */
	:global(.input-slot:has(.ProseMirror-focused)) .prompt { --cmd-lines: 2; }
	@media (max-height: 720px) {
		.prompt { --cmd-lines: 3; }
		.prompt:has(.q-form) { max-height: 64dvh; }
		.q-form { margin-top: 4px; }
	}

	/* A phone on its side: what is asked scrolls in one column, the answer stays
	   put in the other. The card gets what the screen's own edges, the bar (56px),
	   its gap (4px) and the composer (154px) leave, but never less than the choice
	   and the slider (114px). */
	@media (max-height: 480px) and (min-width: 500px) {
		.prompt-dock:has(.p-decide) { padding-top: 4px; }
		.prompt:has(> .p-decide) {
			display: grid;
			/* 270px: a slider as wide as an upright 320px phone's. */
			grid-template-columns: minmax(0, 1fr) minmax(270px, 1fr);
			column-gap: 14px;
			max-height: max(114px, calc(100dvh - env(safe-area-inset-top, 0px) - env(safe-area-inset-bottom, 0px) - 214px));
			padding-block: 3px;
		}
		.p-decide { display: flex; flex-direction: column; align-self: start; top: 0; bottom: auto; margin: 0; padding: 0; }
		.p-decide > .scope-row { margin: 0; padding: 0; }
		/* The choice and the slider come first; the sentence about them may scroll. */
		.p-decide > .scope-hint { order: 1; margin-bottom: 0; }
	}

	@media (prefers-reduced-motion: reduce) {
		.prompt { animation: none; }
		.fold :global(svg) { transition: none; }
	}
</style>
