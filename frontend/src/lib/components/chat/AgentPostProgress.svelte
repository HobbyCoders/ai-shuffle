<script lang="ts">
	/**
	 * The status line of a task's progress post (#2261): "In progress ·
	 * updated 2:14 PM" or "Done · 2:14 PM". The post is one card updated in
	 * place; the text above says which step it is on, this says how fresh it is.
	 */
	import type { AgentPostProgress } from '$lib/utils/agent-post';
	import { formatMessageTime, formatMessageTimeFull, messageTimeISO } from '$lib/utils/message-time';

	interface Props {
		progress: AgentPostProgress;
	}

	let { progress }: Props = $props();
</script>

<div class="post-progress" class:done={progress.done} data-agent-progress={progress.done ? 'done' : 'running'}>
	<span class="state"><span class="dot" aria-hidden="true"></span>{progress.done ? 'Done' : 'In progress'}</span>
	{#if progress.updatedAt}
		<span class="sep" aria-hidden="true">·</span>
		<time datetime={messageTimeISO(progress.updatedAt)} title={formatMessageTimeFull(progress.updatedAt)}
			>{progress.done ? '' : 'updated '}{formatMessageTime(progress.updatedAt)}</time
		>
	{/if}
</div>

<style>
	.post-progress {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 2px 6px;
		margin: 0 0 6px;
		font-size: 12px;
		line-height: 18px;
		color: var(--subtle-foreground);
	}
	.state {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		font-weight: 500;
		color: var(--muted-foreground);
	}
	.dot {
		width: 6px;
		height: 6px;
		flex: none;
		border-radius: 50%;
		background: var(--primary);
	}
	.done .dot { background: var(--success, var(--primary)); }
	time { white-space: nowrap; }
</style>
