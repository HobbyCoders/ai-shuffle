<script lang="ts">
	/**
	 * UserMessage — right-aligned prompt bubble.
	 *
	 * No avatar and no name label: the alignment already says who wrote it, and
	 * dropping the header lets a short prompt read as one compact object. The
	 * timestamp stays in the tooltip on desktop and becomes a quiet footer on
	 * mobile, alongside copy/rewind actions.
	 */
	import MessageActions from './MessageActions.svelte';
	import { formatMessageTime, formatMessageTimeFull, messageTimeISO } from '$lib/utils/message-time';
	import { shouldCollapseUserMessage, userBubbleParts } from '$lib/utils/message-presentation';
	import AttachmentChip from './AttachmentChip.svelte';
	import { QUESTION_SKIPPED_ANSWER, type QuestionAnswerMessage } from './question-answer';

	interface Props {
		content: string;
		timestamp?: Date | string;
		sessionId?: string | null;
		messageUuid?: string | null;  // UUID from JSONL for direct rewind
		userPromptOccurrence?: number | null;  // 0-based occurrence among identical-content user prompts — rewind fallback when uuid is absent
		rewindEligible?: boolean;
		streaming?: boolean;
		onRewindComplete?: (warning?: string, rewoundPrompt?: string, uploadPaths?: string[], unsentRestored?: boolean, uploadReferences?: import('$lib/api/rewind').UploadReference[]) => void;  // Optional warning for partial success
		notSent?: boolean;
		notSentMessageId?: string | null;
		uploadPaths?: string[];
		uploadReferences?: import('$lib/api/rewind').UploadReference[];
		midTurn?: boolean;  // Steered into a turn already under way: the time line says so
		/** Set when this message answers the question tray: shown as question and answer pairs. */
		questionAnswers?: QuestionAnswerMessage | null;
	}

	let { content, timestamp, sessionId = null, messageUuid = null, userPromptOccurrence = null, rewindEligible = true, streaming = false, onRewindComplete, midTurn = false, notSent = false, notSentMessageId = null, uploadPaths = [], uploadReferences = [], questionAnswers = null }: Props = $props();

	let isHovered = $state(false);
	let expanded = $state(false);
	const collapsible = $derived(shouldCollapseUserMessage(content));
	const collapsed = $derived(collapsible && !expanded);
	// Only paths the send recorded become chips; older messages stay plain text.
	const parts = $derived(userBubbleParts(content, uploadPaths));
	// A not-sent row's restore is the point of the row, so it never hides behind hover.
	const showActions = $derived((isHovered || notSent) && !streaming);
</script>

<div
	class="userrow"
	data-not-sent={notSent ? 'true' : undefined}
	onmouseenter={() => isHovered = true}
	onmouseleave={() => (isHovered = false)}
	role="article"
>
	<div class="usercol">
		<div class="bubble" title={formatMessageTimeFull(timestamp)}>
			{#if notSent}<div class="not-sent-label">Not sent (stopped)</div>{/if}
			{#if questionAnswers}
				{#if questionAnswers.lead}<div class="bubble-text qa-lead">{questionAnswers.lead}</div>{/if}
				<dl class="qa-pairs" data-testid="question-answers">
					{#each questionAnswers.pairs as pair}
						<div class="qa-pair">
							<dt class="qa-question">{pair.question}</dt>
							<dd class="bubble-text qa-answer" class:is-skipped={pair.answer === QUESTION_SKIPPED_ANSWER}>{pair.answer === QUESTION_SKIPPED_ANSWER ? 'Skipped' : pair.answer}</dd>
						</div>
					{/each}
				</dl>
			{:else}
			<div class="bubble-text" class:is-collapsed={collapsed}>{#each parts as part}{#if typeof part === 'string'}{part}{:else}<AttachmentChip path={part.path} />{/if}{/each}</div>
			{/if}
			{#if collapsible && !questionAnswers}
				<button
					type="button"
					class="message-disclosure"
					onclick={() => (expanded = !expanded)}
					aria-expanded={expanded}
					aria-label={expanded ? 'Collapse user message' : 'Expand full user message'}
				>
					{expanded ? 'Show less' : 'Show full message'}
					<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
						<path d={expanded ? 'm5 12 5-5 5 5' : 'm5 8 5 5 5-5'} />
					</svg>
				</button>
			{/if}
		</div>
		<div class="useractions" class:is-visible={showActions}>
			{#if timestamp}<span class="user-time"><time datetime={messageTimeISO(timestamp)} title={formatMessageTimeFull(timestamp)}>{formatMessageTime(timestamp)}</time>{#if midTurn}{' · mid-turn'}{/if}</span>{/if}
			<MessageActions
				{sessionId}
				messageContent={content}
				messageRole="user"
				{messageUuid}
				{notSentMessageId}
				{uploadPaths}
				{uploadReferences}
				{userPromptOccurrence}
				{rewindEligible}
				{onRewindComplete}
				visible={!streaming}
			/>
		</div>
	</div>
</div>

<style>
	.not-sent-label { font-weight: 600; margin-bottom: 0.5rem; }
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

	/* Space is always reserved so revealing the controls on hover never
	   reflows the transcript — only opacity changes. */
	.useractions {
		display: flex;
		align-items: center;
		gap: 5px;
		margin-top: 8px;
		opacity: 0;
		pointer-events: none;
		user-select: none;
		transition: opacity 0.12s ease;
	}

	.useractions.is-visible,
	.usercol:focus-within .useractions {
		opacity: 1;
		pointer-events: auto;
		user-select: auto;
	}

	.user-time {
		font-size: var(--fs-label);
		font-variant-numeric: tabular-nums;
		color: var(--subtle-foreground);
		white-space: nowrap;
	}

	.bubble {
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

	.bubble-text.is-collapsed {
		max-height: calc(1.58em * 8);
		overflow: hidden;
		-webkit-mask-image: linear-gradient(to bottom, black 78%, transparent 100%);
		mask-image: linear-gradient(to bottom, black 78%, transparent 100%);
	}

	/* An answered question: each question as a quiet label over its answer. */
	.qa-lead { margin-bottom: 0.5rem; }
	.qa-pairs { display: flex; flex-direction: column; gap: 0.5rem; margin: 0; }
	.qa-question {
		font-size: var(--fs-label);
		color: var(--muted-foreground);
		overflow-wrap: anywhere;
	}
	.qa-answer { margin: 0; }
	.qa-answer.is-skipped { color: var(--muted-foreground); font-style: italic; }

	.message-disclosure {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 4px;
		min-height: 32px;
		margin: 3px -6px -5px;
		padding: 4px 6px;
		border: 0;
		border-radius: 8px;
		background: transparent;
		color: var(--muted-foreground);
		font-size: 11.5px;
		font-weight: 600;
		cursor: pointer;
		transition: background-color 180ms ease-out, color 180ms ease-out;
	}

	.message-disclosure svg {
		width: 13px;
		height: 13px;
	}

	.message-disclosure:hover {
		background: var(--scrim);
		color: var(--foreground);
	}

	.message-disclosure:active {
		background: var(--active-overlay, var(--scrim));
	}

	.message-disclosure:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}

	:global(html.light) .bubble {
		background: var(--muted);
	}

	@media (max-width: 639px) {
		.usercol {
			max-width: 85%;
		}

		/* Controls stay visible on touch; base rule already reserves their space. */
		.useractions {
			opacity: 1;
			pointer-events: auto;
			user-select: auto;
		}

		.message-disclosure {
			min-height: 44px;
			margin-bottom: -9px;
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.useractions,
		.message-disclosure { transition: none; }
	}
</style>
