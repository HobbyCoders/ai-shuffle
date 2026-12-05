<script lang="ts">
	/**
	 * An answered question tray, as the user bubble shows it: each question as a
	 * quiet label over its answer. Shared by the delivered message (UserMessage)
	 * and the queued one (PendingMessages) so both read the same.
	 */
	import { QUESTION_SKIPPED_ANSWER, type QuestionAnswerMessage } from './question-answer';

	let { value }: { value: QuestionAnswerMessage } = $props();
</script>

{#if value.lead}<div class="qa-text qa-lead">{value.lead}</div>{/if}
<dl class="qa-pairs" data-testid="question-answers">
	{#each value.pairs as pair}
		<div class="qa-pair">
			<dt class="qa-question">{pair.question}</dt>
			<dd class="qa-text qa-answer" class:is-skipped={pair.answer === QUESTION_SKIPPED_ANSWER}>{pair.answer === QUESTION_SKIPPED_ANSWER ? 'Skipped' : pair.answer}</dd>
		</div>
	{/each}
</dl>

<style>
	.qa-text {
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		word-break: break-word;
	}
	.qa-lead { margin-bottom: 0.5rem; }
	.qa-pairs { display: flex; flex-direction: column; gap: 0.5rem; margin: 0; }
	.qa-question {
		font-size: var(--fs-label);
		color: var(--muted-foreground);
		overflow-wrap: anywhere;
	}
	.qa-answer { margin: 0; }
	.qa-answer.is-skipped { color: var(--muted-foreground); font-style: italic; }
</style>
