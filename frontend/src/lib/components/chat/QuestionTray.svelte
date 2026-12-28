<script lang="ts">
	import { ChevronDown } from 'lucide-svelte';
	import { tick } from 'svelte';
	import { dockHeight } from './dock-height';
	import { returnToMessage, typingGoesToMessage } from './prompt-focus';
	import UserQuestion, { type UserQuestionData, type QuestionResponse } from '$lib/components/UserQuestion.svelte';

	interface Props {
		requests: UserQuestionData[];
		working?: boolean;
		connected?: boolean;
		onRespond: (detail: QuestionResponse) => void;
		/**
		 * Requests just answered, awaiting the server's ack (#891). They are
		 * hidden, not unmounted: a failed delivery shows them again with the
		 * user's draft.
		 */
		sent?: ReadonlySet<string>;
	}
	let { requests, working = false, connected = true, onRespond, sent }: Props = $props();
	const open = $derived(sent?.size ? requests.filter(request => !sent.has(request.request_id)) : requests);
	const id = $props.id();
	let expanded = $state(true);
	let selectedId = $state<string | null>(null);
	const selected = $derived(open.find(request => request.request_id === selectedId) ?? open[0]);
	// An answered request leaves with the control that had the focus: it goes on
	// to the next request, or back to the message box.
	let tray = $state<HTMLElement | null>(null);
	let shown: string | undefined;
	$effect.pre(() => {
		const next = selected?.request_id;
		const leaves = shown !== undefined && next !== shown && !open.some(request => request.request_id === shown);
		shown = next;
		if (!leaves || !tray?.contains(document.activeElement)) return;
		void tick().then(() => {
			const field = next ? tray?.querySelector<HTMLElement>('.request:not([hidden]) :is(fieldset input, textarea):not(:disabled)') : null;
			if (field) field.focus({ preventScroll: true });
			else returnToMessage();
		});
	});
	const count = $derived(open.reduce((total, request) => total + request.questions.length, 0));
	const status = $derived(!connected ? 'Reconnect to answer' : selected?.nonblocking && working ? 'Still working' : selected?.nonblocking ? 'Answer to continue' : 'Waiting for your answer');

	// The room the question body has on a desktop-sized window: the chat's
	// height minus everything else docked with it (the composer with its
	// draft, the tray header, the Vault and call rows). Measured, because a
	// tall draft can outgrow any fixed reserve and push the composer's
	// controls out of the chat. The rest of the slot does not depend on the
	// body's height, so the measurement settles in one pass.
	let content = $state<HTMLDivElement | null>(null);
	let room = $state<number | null>(null);
	// No room at all on a desktop-sized window: the body is clipped to
	// nothing, so take it out of the tab order too (it stays mounted and
	// measured, and comes back as soon as the draft or window gives room).
	let starved = $state(false);
	$effect(() => {
		const body = content;
		const view = body?.closest('.chat-view');
		const prompts = body?.closest('.prompt-stack');
		const composer = view?.querySelector('.input-slot');
		if (!body || !view || !prompts || !composer || typeof ResizeObserver === 'undefined') return;
		const wide = window.matchMedia('(min-width: 640px)');
		const measure = () => {
			if (body.hidden) return;
			room = Math.max(0, Math.floor(view.clientHeight - (dockHeight(view) - body.getBoundingClientRect().height)));
			starved = wide.matches && room === 0;
		};
		const observer = new ResizeObserver(measure);
		observer.observe(view);
		observer.observe(prompts);
		observer.observe(composer);
		measure();
		return () => observer.disconnect();
	});
</script>

{#if requests.length > 0}
	<div class="question-tray-dock" hidden={open.length === 0}>
		<section class="question-tray" aria-label="Questions for you" bind:this={tray} use:typingGoesToMessage>
			<button type="button" class="tray-toggle" aria-expanded={expanded} aria-controls={`${id}-content`} onclick={() => expanded = !expanded}>
				<span class="title">Questions for you</span>{#if count > 1}<span class="count">{count}</span>{/if}
				<span class="status">{status}</span><ChevronDown size={14} class={expanded ? 'expanded' : ''} />
			</button>
			<!-- Hide rather than unmount: collapse and request switching retain drafts. -->
			<div id={`${id}-content`} hidden={!expanded} class="tray-content" bind:this={content} inert={starved} style:--tray-room={room === null ? undefined : `${room}px`}>
				{#if open.length > 1}
					<div class="request-tabs" role="group" aria-label="Pending requests">
						{#each open as request, index (request.request_id)}
							<button type="button" aria-pressed={selected?.request_id === request.request_id} onclick={() => selectedId = request.request_id}>
								{request.questions[0]?.header || `Request ${index + 1}`}{request.questions.length > 1 ? ` · ${request.questions.length}` : ''}
							</button>
						{/each}
					</div>
				{/if}
				{#each requests as request (request.request_id)}
					<div class="request" hidden={selected?.request_id !== request.request_id}>
						<UserQuestion data={request} {onRespond} disabled={!connected} />
					</div>
				{/each}
			</div>
		</section>
	</div>
{/if}

<style>
	/* On the composer's own card (ChatView's .desk-prompts): no surface here. */
	.question-tray-dock { padding: 0 24px; }
	@media (max-width: 480px) { .question-tray-dock { padding: 0 10px; } }
	.question-tray { max-width: var(--column-width); margin: 0 auto; color: var(--foreground); overflow: hidden; }
	.tray-toggle { width: 100%; display: flex; align-items: center; gap: 0.5rem; min-height: 40px; padding: 0.625rem 1rem 0.375rem 1.25rem; border: 0; background: none; color: var(--muted-foreground); cursor: pointer; text-align: left; font: inherit; font-size: 0.8125rem; }
	.tray-toggle:hover { color: var(--foreground); }
	.count { font-variant-numeric: tabular-nums; }
	.status { margin-left: auto; }
	.tray-toggle :global(svg) { flex-shrink: 0; }
	.tray-toggle :global(.expanded) { transform: rotate(180deg); }
	.tray-content { max-height: min(40dvh, 22rem); overflow-y: auto; overscroll-behavior: contain; }
	/* A desktop-sized window shows the whole question, with no fixed cap. It
	   only stops where it would push the composer out of the chat (the
	   measured room, see the script); the header folds it away to read the
	   chat. Phone-width windows keep the cap. */
	@media (min-width: 640px) {
		.tray-content { max-height: var(--tray-room, max(8rem, calc(var(--chat-surface-height, 100dvh) - 14rem))); }
	}
	[hidden] { display: none !important; }
	.request-tabs { display: flex; gap: 6px; padding: 0 1rem; flex-wrap: wrap; }
	.request-tabs button { border: 1px solid transparent; border-radius: 4px; padding: 4px 7px; background: none; color: var(--muted-foreground); font: inherit; font-size: 0.6875rem; cursor: pointer; }
	.request-tabs button[aria-pressed='true'] { border-color: var(--border); background: var(--muted); color: var(--foreground); }
	button:focus-visible { outline: 2px solid var(--ring, var(--foreground)); outline-offset: -2px; }
	@media (max-width: 380px) { .status { max-width: 7rem; text-align: right; } }
</style>
