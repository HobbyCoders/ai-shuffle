<script lang="ts">
	/**
	 * What waits on the owner in the open chat (issue #1816): permission
	 * prompts, Vault requests and the agent's questions. The composer's card
	 * grows upwards to hold it and shrinks back once it is answered. It replaces
	 * the permission modal and the question tray on the phone and never renders
	 * inside a composer sheet.
	 *
	 * Permission and one-shot access approvals are answered by sliding the knob
	 * to the end (approve) or tapping Deny. How long the answer lasts is one word
	 * ("Once") that opens the choices the server offers. A Vault request that
	 * needs private inputs opens the Vault panel (a bottom sheet) through Review.
	 * A question shows its answers as plain rows plus "Type an answer" and
	 * "Skip"; a multi-part, multi-select or model-picker question falls back
	 * to the shared question form. Several waiting items show "1 of N", which
	 * cycles.
	 *
	 * The code or command shows its first whole lines; a longer one opens in
	 * full in a sheet, and closing that returns to the same request and scope.
	 * On a phone on its side what is asked and the answer sit side by side.
	 */
	import { tick, untrack } from 'svelte';
	import { get } from 'svelte/store';
	import { SvelteSet } from 'svelte/reactivity';
	import { ArrowUp, Check, ChevronDown, ChevronRight, X } from 'lucide-svelte';
	import UserQuestion from '$lib/components/UserQuestion.svelte';
	import type { QuestionDraft, QuestionResponse, UserQuestionData } from '$lib/components/UserQuestion.svelte';
	import type { PermissionRequestData } from '$lib/components/PermissionRequest.svelte';
	import { approvalSummary, revealHidden, shownScope, type ApprovalSummary } from '$lib/components/permission-summary';
	import { vaultSummary, type PendingAccessItem } from '$lib/stores/vault';
	import { notify } from '$lib/stores/notifications';
	import { sentQuestions } from '$lib/stores/session/sent-questions';
	import type { PromptDockProps } from '$lib/components/chat/composer-shell';
	import { cardPrompt } from '$lib/components/chat/phone/card-motion';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import StateLine from '$lib/components/ui/StateLine.svelte';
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
	/** The choices are open; closed, one word says the current one. */
	let scopeOpen = $state(false);
	let scopeWord = $state<HTMLButtonElement | null>(null);
	/** How far the knob is slid, 0 to 1: the line's gap closes with it. */
	let travelled = $state(0);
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
			scopeOpen = false;
			travelled = 0;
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

	function openScope() {
		scopeOpen = true;
		void tick().then(() => document.querySelector<HTMLElement>('.prompt .scope-chip[aria-checked="true"]')?.focus({ preventScroll: true }));
	}
	function pickScope(option: RememberScope) {
		scope = option;
		scopeOpen = false;
		void tick().then(() => scopeWord?.focus({ preventScroll: true }));
	}

	function relayedFrom(request: PermissionRequestData): string | null {
		const tag = request.provider_agent;
		if (!tag || !tag.remote_approval_id) return null;
		return (tag.worker_name ?? '').trim() || 'another worker';
	}

	function answerPermission(request: PermissionRequestData, decision: 'allow' | 'deny') {
		if (answered || !connected) return;
		answered = true;
		const sent = onPermission({
			request_id: request.request_id,
			decision,
			remember: rememberFor(scope, request),
			// The dock showed a watch's whole scope as its headline.
			shown_scope: shownScope(request)
		});
		// Never say Approved for an answer the worker did not get.
		if (sent === false) {
			answered = false;
			notify.error('Could not send your answer. Try again when the chat is connected.');
			return;
		}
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
	/** Left without a word typed: the answers come back. */
	function leaveTyping(request: UserQuestionData) {
		if (typed.trim() || answered || !request.questions[0]?.options?.length) return;
		typing = false;
		if (currentId) keep(currentId, { typing: false });
	}
</script>

{#snippet codeBox(plain: ApprovalSummary)}
	<div class="cmd-box">
		<pre class="cmd" aria-label={plain.bodyLabel} use:clips={{ text: plain.body ?? '', report: (clipped) => (codeClipped = clipped) }}>{#if plain.bodyLabel === 'Command'}<span class="p">$ </span>{/if}{plain.body}</pre>
		{#if codeClipped}
			<button type="button" class="word cmd-all" aria-haspopup="dialog" onclick={() => (codeSheet = true)}>{showAllLabel(plain)}</button>
		{/if}
	</div>
{/snippet}

{#snippet counter()}
	{#if queue.length > 1}
		<button type="button" class="count" onclick={next} aria-label={`${position} of ${queue.length}. Show the next request`}>{position} of {queue.length}<ChevronRight size={16} aria-hidden="true" /></button>
	{/if}
{/snippet}

{#if current}
	<div class="prompt-dock" data-no-drawer-swipe>
		<!-- Open while it waits; the slide to approve closes the gap by hand. -->
		<span class="prompt-line"><StateLine state="needs" width="100%" gap={flash ? 0 : 2 * (1 - travelled)} /></span>
		<!-- The composer's card is the surface: it grows to hold this (card-motion.ts). -->
		<section class="prompt" aria-label="Waiting on you" aria-live="polite" use:cardPrompt>
			{#if flash}
				<div class="p-result" role="status">
					{#if flash.ok}<Check size={20} aria-hidden="true" />{:else}<X size={20} aria-hidden="true" />{/if}{flash.text}
				</div>
			{:else if current.kind === 'permission'}
				{@const request = current.request}
				{@const guardrail = guardrailView(request)}
				{#if guardrail}
					<!-- A provider safety check: Continue on the suggested model for
					     this turn, or Stop (docs/internal/guardrail-contract.md). -->
					{#if request.answer_error && !answered}<p class="p-error" role="alert">{request.answer_error}</p>{/if}
					<div class="p-head" data-testid="guardrail-card">
						<strong class="p-title">{guardrail.heading}</strong>
						{@render counter()}
					</div>
					{#if guardrail.category}<p class="p-note">Flagged as {guardrail.category}</p>{/if}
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
					<div class="p-slide">
						{#if !connected}<p class="p-tool" role="status">Reconnect to answer</p>{/if}
						{#key currentId}
							<SlideToAnswer bind:travelled approveLabel={guardrail.continueLabel} denyLabel="Stop" disabled={answered || !connected} offline={!connected} {armed}
								onApprove={() => answerPermission(request, 'allow')}
								onDeny={() => answerPermission(request, 'deny')} />
						{/key}
					</div>
				{:else}
				<!-- What will happen in one plain line, the exact input under it
				     (permission-summary.ts, shared with the desktop prompt). -->
				{@const plain = approvalSummary(request)}
				{@const verbatim = plain.body !== null && plain.bodyLabel === 'Command' && plain.headline.endsWith(`: ${plain.body}`)}
				{@const headline = verbatim ? plain.headline.slice(0, -`: ${plain.body}`.length) : plain.headline}
				{@const labels = decisionLabels(rememberFor(scope, request))}
				<div class="p-what">
				{#if request.answer_error && !answered}<p class="p-error" role="alert">{request.answer_error}</p>{/if}
				<div class="p-head">
					<strong class="p-title p-headline" class:long={headline.length > 80}>{headline}</strong>
					{@render counter()}
				</div>
				{#if plain.context || !headline.toLowerCase().includes(plain.toolLabel.toLowerCase())}
					<p class="p-tool" title={plain.toolId}>{plain.toolLabel}{#if plain.context}{` · ${plain.context}`}{/if}</p>
				{/if}
				{#if plain.caution}<p class="p-caution">{plain.caution} Read it before approving.</p>{/if}
				{#if !plain.usesDescription && request.description?.trim()}
					<!-- The request's own explanation (computer control: which apps and why). -->
					<p class="p-note p-desc">{revealHidden(request.description.trim())}</p>
				{/if}
				{#if plain.body !== null}
					{#if plain.bodyOpen || verbatim}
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
							<button type="button" class="word p-more" aria-expanded={noteOpen} aria-label={noteOpen ? 'Less about this request' : 'More about this request'} onclick={() => (noteOpen = !noteOpen)}>{noteOpen ? 'Less' : 'More'}</button>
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
					<!-- One quiet word until it is asked for; a pick puts the choices away. -->
					{#if scopeOpen}
						<div class="scope-row" role="radiogroup" aria-label="Remember this answer" data-scope={kept}>
							{#each availableScopes(request) as option (option)}
								<button
									type="button"
									role="radio"
									class="word scope-chip"
									data-option={option}
									aria-checked={kept === option}
									aria-label={scopeLabel(option)}
									onclick={() => pickScope(option)}
								>{scopeLabel(option, true)}</button>
							{/each}
						</div>
					{:else}
						<button type="button" class="word scope-word" bind:this={scopeWord} aria-expanded="false" data-scope={kept}
							aria-label={`Remember this answer: ${scopeLabel(kept)}`} onclick={openScope}>{scopeLabel(kept, true)}<ChevronDown size={16} aria-hidden="true" /></button>
					{/if}
					{#if kept !== 'none'}<p class="scope-hint" class:warn={kept === 'profile'}>{scopeHint(kept, request.tool_name)}</p>{/if}
				{/if}
				{#if !connected}<p class="p-tool" role="status">Reconnect to answer</p>{/if}
				{#key currentId}
					<SlideToAnswer bind:travelled approveLabel={labels.allow} denyLabel={labels.deny} disabled={answered || !connected} offline={!connected} {armed}
						onApprove={() => answerPermission(request, 'allow')}
						onDeny={() => answerPermission(request, 'deny')} />
				{/key}
				</div>
				{/if}
			{:else if current.kind === 'access'}
				{@const item = current.item}
				<div class="p-head">
					<strong class="p-title">{item.kind === 'action' ? 'Approval' : 'Vault request'}</strong>
					{@render counter()}
				</div>
				<p class="p-tool">{KIND_LABEL[item.kind]}</p>
				<!-- A subagent's item, shown in its main chat: say who asks. -->
				{#if item.subagent}<p class="p-from">Asked by subagent <strong>{item.subagent}</strong></p>{/if}
				<p class="p-body">{item.detail}</p>
				{#if item.kind === 'action' && summary?.decide}
					<div class="p-slide">
						{#key currentId}
							<SlideToAnswer bind:travelled approveLabel="Allow" disabled={answered} {armed}
								onApprove={() => answerAccess(item, true)}
								onDeny={() => answerAccess(item, false)} />
						{/key}
					</div>
				{:else}
					<button type="button" class="review-btn" onclick={() => summary?.open()}>Review</button>
				{/if}
			{:else}
				{@const request = current.request}
				{@const question = request.questions[0]}
				{@const bodyId = `q-body-${request.request_id}`}
				{@const plainQuestion = simple(request) && !!question}
				<div class="p-head">
					<!-- Folded: one line of the question, so it is clear what waits. -->
					<strong class="p-title q-title" class:peek={isFolded} class:long={(question?.question.length ?? 0) > 110}>
						{#if question && (plainQuestion || isFolded)}{question.question || question.header}{:else}{request.questions.length > 1 ? `${request.questions.length} questions` : 'Question'}{/if}
					</strong>
					{@render counter()}
					<button type="button" class="fold" class:open={!isFolded} aria-expanded={!isFolded} aria-controls={bodyId}
						aria-label={isFolded ? 'Show the question' : 'Hide the question'} onclick={toggleFold}>
						<ChevronDown size={20} aria-hidden="true" />
					</button>
				</div>
				{#if !connected}<p class="p-tool">Reconnect to answer</p>
				{:else if request.nonblocking && working}<p class="p-tool">Work goes on while this waits</p>{/if}
				<!-- Hidden rather than unmounted: folding keeps the draft. -->
				<div id={bodyId} class="q-body" hidden={isFolded}>
				{#if plainQuestion}
					{#if typing || !question.options?.length}
						<form class="q-type" onsubmit={(event) => { event.preventDefault(); answerQuestion(request, typed); }}>
							<input bind:this={typeRef} bind:value={typed} oninput={(event) => keep(current.id, { typed: event.currentTarget.value })} onblur={() => leaveTyping(request)} type="text" placeholder="Type your answer" aria-label="Your answer" disabled={!connected || answered} enterkeyhint="send" />
							<button type="submit" class="q-send" aria-label="Send answer" disabled={!typed.trim() || !connected || answered}><ArrowUp size={20} aria-hidden="true" /></button>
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
					<div class="q-foot" class:off={!connected}>
						{#if !typing && question.options?.length}
							<button type="button" class="word" disabled={!connected || answered} onclick={startTyping}>Type an answer</button>
						{/if}
						<button type="button" class="word q-skip" aria-label="Skip this question" onpointerdown={(event) => event.preventDefault()} disabled={!connected || answered || !armed} onclick={() => skipQuestion(request)}>Skip</button>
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
	/* The upper half of the composer's card. It paints nothing itself: the
	   composer's surface reaches up behind it (phone-composer.css), so the two
	   are one shape that grows and shrinks. */
	.prompt-dock {
		/* As wide as the composer's column, which stops growing on a phone on its side. */
		position: relative;
		z-index: 2;
		box-sizing: border-box;
		width: 100%;
		max-width: calc(var(--column-width) + 20px);
		margin: 0 auto;
		padding: 0 10px;
	}
	.prompt-line { display: block; height: 14px; margin: 4px 22px 4px; }
	.prompt {
		/* The shared form's pinned action row paints this surface. */
		--q-surface: var(--composer-surface, var(--muted));
		box-sizing: border-box;
		/* What the title bar, the line above and the composer leave: with large text or a long draft that is less than its share. */
		--room: calc(var(--app-viewport-height, 100dvh) - var(--composer-height, 120px) - env(safe-area-inset-top, 0px) - 84px);
		max-height: min(56dvh, 30rem, max(180px, var(--room)));
		padding: 18px 16px 10px;
		overflow-y: auto;
		overscroll-behavior: contain;
		scrollbar-width: none;
		border-radius: var(--composer-radius, 26px) var(--composer-radius, 26px) 0 0;
		color: var(--foreground);
	}
	.prompt::-webkit-scrollbar { display: none; }
	p { margin: 0; }
	.p-head { display: flex; align-items: flex-start; gap: 4px; min-width: 0; }
	/* It wraps instead of being cut: it is what the person answers. */
	.p-title { flex: 1 1 auto; min-width: 0; font-size: 1.25rem; font-weight: 600; line-height: 1.3; letter-spacing: -0.012em; overflow-wrap: anywhere; text-wrap: pretty; }
	.p-title.long { font-size: 1.0625rem; line-height: 1.4; letter-spacing: normal; }
	.q-title.peek { overflow: hidden; font-size: 1.0625rem; line-height: 1.5; text-overflow: ellipsis; white-space: nowrap; }
	.p-tool { min-width: 0; margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 0.875rem; color: var(--muted-foreground); }
	.p-note, .p-from { margin-top: 6px; font-size: 0.875rem; line-height: 1.4; color: var(--muted-foreground); }
	.p-from { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.p-from strong { font-weight: 600; color: var(--foreground); }
	/* Readable text (warning on light falls below 4.5:1); the bar marks it. */
	.p-caution { margin-top: 10px; padding-left: 10px; border-left: 2px solid var(--warning); font-size: 0.875rem; line-height: 1.4; color: var(--foreground); }
	.p-desc { white-space: pre-line; overflow-wrap: anywhere; }
	.p-body { margin: 12px 0 14px; font-size: 1rem; line-height: 1.45; overflow-wrap: anywhere; }
	.p-error { margin: 0 0 10px; padding-left: 10px; border-left: 2px solid var(--destructive); font-size: 0.875rem; line-height: 1.4; }

	/* A quiet word that acts. */
	.word {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		min-width: 44px;
		min-height: 44px;
		padding: 0 8px;
		border: 0;
		border-radius: var(--radius-control, 12px);
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 0.9375rem;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	.word:active:not(:disabled) { opacity: 0.6; }
	.word:disabled { cursor: default; }
	.q-foot.off { opacity: 0.5; }
	@media (hover: hover) { .word:hover:not(:disabled) { color: var(--foreground); } }

	.count, .fold {
		display: flex;
		flex: none;
		align-items: center;
		justify-content: center;
		gap: 2px;
		min-width: 44px;
		height: 44px;
		margin: -9px -10px -9px 0;
		padding: 0;
		border: 0;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 0.875rem;
		font-variant-numeric: tabular-nums;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	.count { padding-left: 10px; }
	/* Folds a question to its title so the chat above can be read: down puts it
	   away, up brings it back. */
	.fold :global(svg) { transform: rotate(180deg); transition: transform var(--dur-quick) var(--spring-quick); }
	.fold.open :global(svg) { transform: none; }
	.q-body[hidden] { display: none; }

	.p-fold > summary { display: flex; align-items: center; min-height: 44px; font-size: 0.9375rem; color: var(--muted-foreground); cursor: pointer; list-style: none; }
	.p-fold > summary::-webkit-details-marker { display: none; }
	.p-fold > .cmd-box { margin-top: 0; }
	.cmd-box { margin-top: 12px; }
	.cmd { max-height: calc(var(--cmd-lines, 5) * 21px); margin: 0; padding: 0; border: 0; background: none; overflow: hidden; }
	.cmd, .cmd-full {
		color: var(--foreground);
		font-family: var(--font-mono);
		font-size: 0.875rem;
		line-height: 21px;
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		user-select: text;
		-webkit-user-select: text;
	}
	.cmd-full { margin: 0; padding: 4px 0 16px; border: 0; background: none; }
	.cmd .p, .cmd-full .p { color: var(--muted-foreground); }
	.cmd-all { margin-left: -8px; }
	/* The producer's standing note: one quiet line, the rest behind More. */
	.p-fine { display: flex; align-items: center; min-height: 44px; }
	.p-fine .p-note { flex: 1; min-width: 0; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.p-fine.open { flex-direction: column; align-items: stretch; padding-top: 10px; }
	.p-fine.open .p-note { white-space: normal; }
	.p-more { flex: none; align-self: flex-end; margin-right: -8px; }

	/* Provider safety check: the models line reads requested → suggested. */
	.g-why { margin-top: 10px; font-size: 1rem; line-height: 1.45; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 4; line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }
	.g-models { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px; margin-top: 10px; font-size: 1rem; }
	.g-req { color: var(--muted-foreground); text-decoration: line-through; }
	.g-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
	.g-models small { flex-basis: 100%; font-size: 0.8125rem; color: var(--muted-foreground); }

	/* The answer stays in reach when the rest has to scroll. */
	.p-decide { position: sticky; bottom: -10px; z-index: 1; margin: 0 -16px -10px; padding: 8px 16px 10px; background: var(--q-surface); }
	.p-what:has(> .p-fine) + .p-decide { padding-top: 0; }
	.p-slide { padding-top: 14px; }
	.scope-word { margin: 0 0 4px -8px; }
	.scope-row { display: flex; gap: 8px; margin: 0 0 4px -8px; }
	/* The chosen word is said by weight and a line under it, not by colour alone. */
	.scope-chip[aria-checked='true'] { color: var(--foreground); font-weight: 600; text-decoration: underline; text-decoration-thickness: 1.5px; text-underline-offset: 8px; }
	.scope-hint { margin: 0 0 10px; font-size: 0.875rem; line-height: 1.4; color: var(--muted-foreground); }
	.scope-hint.warn { padding-left: 10px; border-left: 2px solid var(--warning); color: var(--foreground); }

	.p-result { display: flex; align-items: center; gap: 8px; min-height: 52px; font-size: 1.0625rem; font-weight: 600; }
	.review-btn { width: 100%; min-height: 52px; border: 0; border-radius: 26px; background: var(--action); color: var(--action-foreground); font: inherit; font-size: 1rem; font-weight: 600; cursor: pointer; }

	.q-opts { display: flex; flex-direction: column; margin: 8px -16px 0; }
	.q-opt {
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		justify-content: center;
		gap: 2px;
		min-height: 52px;
		padding: 8px 16px;
		border: 0;
		background: transparent;
		color: var(--foreground);
		font: inherit;
		font-size: 1.0625rem;
		line-height: 1.35;
		text-align: start;
		overflow-wrap: anywhere;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	.q-opt small { font-size: 0.875rem; color: var(--muted-foreground); }
	@media (hover: hover) { .q-opt:hover:not(:disabled) { background: var(--hover-overlay); } }
	.q-opt:active:not(:disabled) { background: var(--active-overlay); }
	/* Held back for a moment on arrival: that must not flash. Offline says so in words. */
	.q-opt:disabled { cursor: default; }
	.q-type { display: flex; align-items: center; gap: 8px; margin-top: 10px; border-bottom: 1.5px solid var(--border-strong); }
	.q-type:focus-within { border-color: var(--foreground); }
	.q-type input { flex: 1; min-width: 0; height: 52px; padding: 0; border: 0; outline: 0; background: transparent; color: var(--foreground); font: inherit; font-size: 1.0625rem; }
	.q-type input::placeholder { color: var(--muted-foreground); }
	.q-send { position: relative; display: grid; flex: none; place-items: center; width: 40px; height: 40px; padding: 0; border: 0; border-radius: 50%; background: var(--action); color: var(--action-foreground); cursor: pointer; }
	.q-send::after { content: ''; position: absolute; inset: -4px; }
	.q-send:disabled { background: transparent; color: var(--muted-foreground); cursor: default; }
	/* Side by side; a narrow phone or large text puts one under the other. */
	.q-foot { display: flex; flex-wrap: wrap; justify-content: space-between; margin: 0 -8px; }
	.q-skip:only-child { margin-left: auto; }
	.q-form { margin-top: 10px; }
	:is(.word, .count, .fold, .review-btn, .q-opt, .q-send):focus-visible, .p-fold > summary:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	/* Typing with the keyboard up: keep the decision, drop to one line of context. */
	:global(.prompt-stack:has(+ .input-slot .ProseMirror-focused)) .prompt :is(.p-fold, .scope-word, .scope-row, .scope-hint, .p-note, .p-fine, .q-opts, .q-foot) { display: none; }
	/* An input the headline could not say whole stays in view, two lines high. */
	:global(.prompt-stack:has(+ .input-slot .ProseMirror-focused)) .prompt { --cmd-lines: 2; }
	@media (max-height: 720px) {
		.prompt { --cmd-lines: 3; }
		.prompt:has(.q-form) { max-height: min(64dvh, max(180px, var(--room))); }
		.q-form { margin-top: 4px; }
	}

	/* A phone on its side: what is asked scrolls in one column, the answer stays
	   put in the other. The card gets what the screen's own edges, the bar, the
	   line above it and the composer leave, but never less than the choice and
	   the slider. */
	@media (max-height: 480px) and (min-width: 500px) {
		.prompt-line { margin-block: 0; }
		.prompt:has(> .p-decide) {
			display: grid;
			/* 270px: a slider as wide as an upright 320px phone's. */
			grid-template-columns: minmax(0, 1fr) minmax(270px, 1fr);
			column-gap: 14px;
			max-height: max(116px, var(--room));
			padding-block: 8px 4px;
		}
		.p-decide { display: flex; flex-direction: column; align-self: start; top: 0; bottom: auto; margin: 0; padding: 0; }
		.scope-word { align-self: flex-start; }
		/* The choice and the slider come first; the sentence about them may scroll. */
		.p-decide > .scope-hint { order: 1; margin: 6px 0 0; }
	}

	@media (prefers-reduced-motion: reduce) {
		.fold :global(svg) { transition: none; }
	}
</style>
