<script lang="ts">
	/**
	 * PendingMessages — prompts the user has already sent but the model has not
	 * seen yet.
	 *
	 * There is no send-later fork any more: a send during a live turn always goes
	 * out, and the backend decides when it lands (mid-turn steer, or the start of
	 * the next turn). Until it does, the message renders here as a normal
	 * right-aligned user bubble pinned below the transcript, so the chat reads as
	 * one continuous conversation instead of a separate queue tray.
	 *
	 * The bubble styling deliberately mirrors UserMessage's `.userrow`/`.bubble`
	 * (same padding, radius, surface) but carries none of its machinery — a
	 * pending prompt has no timestamp, no rewind target and no copy actions.
	 *
	 * Under the last ACTIONABLE bubble (no status) sits one quiet action row: a
	 * hint ("Not seen yet", and the running tool when known), a "Send now" link that
	 * cuts the running step short so the agent reads every pending message at once
	 * and carries on, and an "×" that unsends it and puts its text back in the
	 * composer to edit. Other actionable bubbles get the same "×" on hover. Send
	 * now is the only way to deliver sooner what is still pending, so a cancelling
	 * or already-sent tail never hides it. Once pressed, the hint reads "Sending
	 * now…" and both controls rest until the message lands (or, if nothing
	 * happens, become available again).
	 *
	 * An unsend is a request, not a fact (#2275): while the server decides, the
	 * bubble reads "Cancelling…" and its controls are disabled; if the agent had
	 * already read it, it reads "Already sent" and loses its controls. The text
	 * only returns to the composer on a confirmed withdrawal (store-side).
	 * Screen-reader announcements of those verdicts live in
	 * PendingStatusAnnouncer, outside the transcript's log region.
	 *
	 * `stopped` is a message Stop already refused, waiting for the stopped turn to
	 * settle before it becomes a "Not sent" row (see not-sent-hold). It has no
	 * controls, and only the last bubble keeps its action row, so stopping changes
	 * no bubble's height.
	 *
	 * `stale` (#524): the worker running this chat could not confirm the queue
	 * (its read came back unavailable, or never came back). The bubbles are the
	 * ones this tab last knew about and stay put; they only change chrome — a
	 * dashed outline and an "Unconfirmed" hint in place of "Not seen yet",
	 * which would otherwise claim something nobody could check. The store keeps
	 * retrying and drops the flag when an available snapshot lands.
	 */
	import type { QueuedMessage } from '$lib/stores/types';
	import { shouldCollapseUserMessage, userBubbleParts } from '$lib/utils/message-presentation';
	import AttachmentChip from './AttachmentChip.svelte';
	import QuestionAnswerPairs from './QuestionAnswerPairs.svelte';
	import type { QuestionAnswerMessage } from './question-answer';

	interface Props {
		messages: QueuedMessage[];
		/** Unsend one pending message (server-side removal); its text returns to the composer. */
		onRemove: (id: string) => void;
		/** Cut the running step short so this message is read now. False: not sent. */
		onSendNow: (id: string) => boolean;
		/** The tool running now, when that is certain. The hint does not say the message
		    waits for it alone: one that cannot join this turn waits for the whole turn. */
		runningTool?: string | null;
		/** The executing worker could not confirm these yet; they are kept, not dropped. */
		stale?: boolean;
		/** Who could not be reached, for the stale hint's tooltip. */
		ownerName?: string | null;
		/** Reads a queued answer to the question tray as pairs, like the delivered message. */
		questionAnswersFor?: (content: string) => QuestionAnswerMessage | null;
	}

	let { messages, onRemove, onSendNow, runningTool = null, stale = false, ownerName = null, questionAnswersFor }: Props = $props();

	const staleTitle = $derived(
		`${ownerName ? `Can't reach ${ownerName}` : "Can't reach the worker running this chat"} to confirm ` +
		'these messages. They are kept here and update when it answers.'
	);

	// The action row's bubble: the last one without a status, or — when every
	// bubble has one — the last bubble (whose row then shows its status only).
	const anchor = $derived.by(() => {
		for (let i = messages.length - 1; i >= 0; i--) if (!messages[i].status) return i;
		return messages.length - 1;
	});

	const STATUS_LABEL = { cancelling: 'Cancelling…', delivered: 'Already sent', stopped: 'Not sent' } as const;

	// Svelte delegates clicks at the root, where a synthetic click on a disabled
	// button still arrives — so the guard lives here too, not only in `disabled`.
	function unsend(msg: QueuedMessage) {
		if (!msg.status && !isSending(msg)) onRemove(msg.id);
	}

	// The message "Send now" was pressed for. Keyed by its client identity: its
	// row id changes when the server confirms it.
	const SENDING_NOW_MS = 20_000;
	const keyOf = (msg: QueuedMessage) => msg.clientMessageId ?? msg.id;
	let sendingNow = $state<string | null>(null);
	const isSending = (msg: QueuedMessage) => sendingNow === keyOf(msg);

	function sendNow(msg: QueuedMessage) {
		if (!msg.status && !isSending(msg) && onSendNow(msg.id)) sendingNow = keyOf(msg);
	}

	// Never a dead button: the server ends a step that will not stop well before
	// this, so a message still here was not reached. It can be pressed again.
	$effect(() => {
		if (sendingNow === null) return;
		const timer = setTimeout(() => (sendingNow = null), SENDING_NOW_MS);
		return () => clearTimeout(timer);
	});
</script>

{#if messages.length > 0}
	<div class="pending-messages" class:is-stale={stale}>
		{#each messages as msg, i (msg.id)}
			{@const isAnchor = i === anchor}
			<!-- A row with recorded uploads keeps its attachment chips: a tray answer has none. -->
			{@const answers = msg.uploadPaths?.length ? null : questionAnswersFor?.(msg.content) ?? null}
			<div class="userrow" role="article" data-queue-confirmed={msg.id !== msg.clientMessageId} data-queue-status={msg.status}>
				<div class="usercol">
					<div class="bubble" class:is-cancelling={msg.status === 'cancelling'}>
						{#if answers}
							<div class="qa-body" class:is-clamped={shouldCollapseUserMessage(msg.content)}><QuestionAnswerPairs value={answers} /></div>
						{:else}
							<div class="bubble-text" class:is-clamped={shouldCollapseUserMessage(msg.content)}>{#each userBubbleParts(msg.content, msg.uploadPaths ?? []) as part}{#if typeof part === 'string'}{part}{:else}<AttachmentChip path={part.path} />{/if}{/each}</div>
						{/if}
						{#if !isAnchor && msg.status !== 'delivered' && msg.status !== 'stopped'}
							<button
								type="button"
								class="hover-remove"
								aria-label="Unsend message and edit it"
								title={msg.status === 'cancelling' ? 'Cancelling…' : 'Unsend and edit'}
								disabled={msg.status === 'cancelling'}
								onclick={() => unsend(msg)}
							>×</button>
						{/if}
					</div>
					{#if isAnchor || (msg.status && msg.status !== 'stopped')}
						<div class="pending-actions" class:is-anchor={isAnchor}>
							{#if msg.status}
								<span
									class="pending-status"
									class:is-delivered={msg.status === 'delivered'}
								>{STATUS_LABEL[msg.status]}</span>
							{:else if msg.unconfirmed}
								<span class="pending-hint is-stale" title="Sending was not confirmed. Unsend this message to recover the text and try again.">Send unconfirmed</span>
							{:else if stale}
								<span class="pending-hint is-stale" title={staleTitle}>Unconfirmed · retrying…</span>
							{:else if isSending(msg)}
								<span class="pending-hint">Sending now…</span>
							{:else}
								<span class="pending-hint">Not seen yet{runningTool ? ` · ${runningTool} running` : ''}</span>
							{/if}
							{#if isAnchor && msg.status !== 'delivered' && msg.status !== 'stopped'}
								<span class="pending-sep" aria-hidden="true">·</span>
								<button
									type="button"
									class="pending-action"
									title="Stop what is running so this is read now"
									disabled={msg.status === 'cancelling' || isSending(msg)}
									onclick={() => sendNow(msg)}
								>Send now</button>
								<button
									type="button"
									class="pending-remove"
									aria-label="Unsend message and edit it"
									title={msg.status === 'cancelling' ? 'Cancelling…' : 'Unsend and edit'}
									disabled={msg.status === 'cancelling' || isSending(msg)}
									onclick={() => unsend(msg)}
								>×</button>
							{/if}
						</div>
					{/if}
				</div>
			</div>
		{/each}
	</div>
{/if}

<style>
	.pending-messages {
		display: flex;
		flex-direction: column;
		gap: 12px;
	}

	/* ── Bubble: same values as UserMessage's .userrow / .usercol / .bubble ── */
	.userrow {
		display: flex;
		justify-content: flex-end;
		width: 100%;
		min-width: 0;
	}

	.usercol {
		display: flex;
		flex-direction: column;
		align-items: flex-end;
		max-width: 80%;
		min-width: 0;
	}

	.bubble {
		position: relative;
		padding: 10px 14px;
		border-radius: 16px;
		background: var(--card);
		border: 1px solid var(--border);
		color: var(--card-foreground);
		font-size: 14px;
		line-height: 1.58;
		min-width: 0;
	}

	.bubble-text {
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		word-break: break-word;
	}

	/* Long prompts are clamped rather than given disclosure chrome — a pending
	   bubble is transient, and the full text is still in the transcript once it
	   lands. */
	.bubble-text.is-clamped,
	.qa-body.is-clamped {
		max-height: calc(1.58em * 8);
		overflow: hidden;
		-webkit-mask-image: linear-gradient(to bottom, black 78%, transparent 100%);
		mask-image: linear-gradient(to bottom, black 78%, transparent 100%);
	}

	:global(html.light) .bubble {
		background: var(--muted);
	}

	/* ── Hover "×" on every bubble but the last (which owns the action row) ── */
	.hover-remove {
		position: absolute;
		top: -6px;
		left: -8px;
		display: flex;
		align-items: center;
		justify-content: center;
		width: 18px;
		height: 18px;
		padding: 0;
		border: 1px solid var(--border);
		border-radius: 50%;
		background: var(--card);
		color: var(--muted-foreground);
		font-size: 12px;
		line-height: 1;
		cursor: pointer;
		opacity: 0;
		pointer-events: none;
		transition: opacity 0.12s ease, color 0.12s ease;
	}

	.bubble:hover .hover-remove,
	.hover-remove:focus-visible {
		opacity: 1;
		pointer-events: auto;
	}

	.hover-remove:hover:not(:disabled) {
		color: var(--foreground);
	}

	/* ── Unconfirmed by the executing worker (#524): same bubble, quieter edge ── */
	.pending-messages.is-stale .bubble {
		border-style: dashed;
		border-color: color-mix(in oklab, var(--border) 60%, var(--muted-foreground));
	}

	.pending-hint.is-stale {
		cursor: help;
		text-decoration: underline dotted color-mix(in oklab, var(--subtle-foreground) 60%, transparent);
		text-underline-offset: 2px;
	}

	/* ── Unsend in flight / refused ── */
	.bubble.is-cancelling .bubble-text {
		opacity: 0.6;
	}

	.pending-status.is-delivered {
		color: var(--warning);
	}

	/* Light --warning is ~3.6:1 on the page at this 11px size; pulling it toward
	   the foreground keeps the hue and clears 4.5:1. Dark --warning already does. */
	:global(html.light) .pending-status.is-delivered {
		color: color-mix(in oklab, var(--warning) 72%, var(--foreground));
	}

	.hover-remove:disabled,
	.pending-action:disabled,
	.pending-remove:disabled {
		cursor: not-allowed;
	}

	.pending-action:disabled,
	.pending-remove:disabled,
	.bubble:hover .hover-remove:disabled {
		opacity: 0.45;
	}

	/* ── The quiet metadata row under the last bubble ──
	   The words sit where they always did (4px under the bubble); Send now and
	   × are real 32px boxes (44px on touch) that grow down from that line, so
	   the row is taller but the words stay put and no target covers the bubble. */
	.pending-actions {
		display: flex;
		align-items: flex-start;
		gap: 5px;
		max-width: 100%;
		font-size: 11px;
		color: var(--subtle-foreground);
	}

	/* A long tool name gives way; the controls beside it never move. */
	.pending-hint {
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}

	/* The last bubble's row keeps the buttons' height after it loses them
	   ("Not sent" after Stop, "Already sent"), so the bubble above never drops. */
	.pending-actions.is-anchor {
		min-height: 32px;
	}

	.pending-actions > span {
		padding-top: 4px;
	}

	.pending-sep {
		color: var(--subtle-foreground);
	}

	.pending-action,
	.pending-remove {
		display: inline-flex;
		align-items: flex-start;
		justify-content: center;
		min-height: 32px;
		padding: 4px 2px 0;
		border: none;
		border-radius: 0.25rem;
		background: none;
		font: inherit;
		color: var(--muted-foreground);
		cursor: pointer;
		flex: none;
		transition: color 0.15s ease;
	}

	.pending-remove {
		min-width: 32px;
		/* Its own box is most of the spacing, so the glyph stays close to
		   Send now; 2px of clear gap keeps the two boxes from touching. */
		margin-inline-start: -3px;
		font-size: 13px;
	}

	.pending-action:hover:not(:disabled),
	.pending-remove:hover:not(:disabled) {
		color: var(--foreground);
	}

	.pending-action:focus-visible,
	.pending-remove:focus-visible,
	.hover-remove:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}

	@media (max-width: 639px) {
		.usercol {
			max-width: 85%;
		}
	}

	@media (pointer: coarse), (max-width: 639px) {
		/* The whole transparent Send now box is a hit target, including corners. */
		.pending-action {
			border-radius: 0;
		}

		/* Finger-sized boxes; the glyphs and words keep their size. */
		.pending-action,
		.pending-remove {
			min-width: 44px;
			min-height: 44px;
		}

		.pending-actions.is-anchor {
			min-height: 44px;
		}

		/* The hovering × sits on the bubble's corner: a bigger target would cover
		   the bubble's words, so it keeps its 24px reach. */
		.hover-remove::before {
			content: '';
			position: absolute;
			top: 50%;
			left: 50%;
			width: 24px;
			height: 24px;
			transform: translate(-50%, -50%);
		}

		/* No hover on touch — keep the per-bubble control reachable. */
		.hover-remove {
			opacity: 1;
			pointer-events: auto;
		}

		.hover-remove:disabled {
			opacity: 0.45;
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.hover-remove,
		.pending-action,
		.pending-remove { transition: none; }
	}
</style>
