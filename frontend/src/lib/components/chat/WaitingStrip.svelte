<script lang="ts">
	/**
	 * WaitingStrip — a thin line above the composer in the agent conversation
	 * (#2261, phase 2): how many of the agent's actions wait for the owner
	 * (waiting, handed or unsure: the sidebar's count), and a jump to the
	 * oldest card with a two-second ring, so a card from two days ago is not
	 * lost up the thread. It is gone at zero.
	 *
	 * While it is mounted the actions are asked for every minute and when the
	 * page becomes visible, so a decision on another device shows here too.
	 */
	import { onMount } from 'svelte';
	import { agentActions } from '$lib/stores/agentActions.svelte';
	import { focusAgentAction, waitedFor } from '$lib/utils/agent-action';

	onMount(() => agentActions.watch());

	const waiting = $derived(agentActions.waiting);
	const oldest = $derived(waiting[0] ?? null);
	let now = $state(Date.now());
	$effect(() => {
		if (!oldest) return;
		now = Date.now();
		const timer = setInterval(() => (now = Date.now()), 60_000);
		return () => clearInterval(timer);
	});
	const waited = $derived(oldest ? waitedFor(oldest.created_at, now) : '');
	let missed = $state<string | null>(null);
	$effect(() => {
		// A jump that found nothing is forgotten once the oldest one changes.
		void oldest?.id;
		missed = null;
	});

	function jump() {
		if (!oldest) return;
		missed = focusAgentAction(oldest.id) ? null : oldest.id;
	}
</script>

{#if oldest}
	<div class="waiting-strip" role="status" data-testid="waiting-strip" data-waiting-count={waiting.length}>
		<span class="dot" aria-hidden="true"></span>
		<span class="count">{waiting.length} waiting for you</span>
		<span class="oldest">
			<span class="sep" aria-hidden="true">·</span>
			<span class="label">oldest{waited ? `, ${waited}` : ''}:</span>
			<span class="summary">{oldest.summary}</span>
		</span>
		<button type="button" class="jump" onclick={jump} aria-label="Show the oldest waiting card: {oldest.summary}">Show</button>
	</div>
	{#if missed === oldest.id}
		<p class="missed" role="status">That card is further up the conversation. Scroll up to find it.</p>
	{/if}
{/if}

<style>
	.waiting-strip {
		display: flex;
		align-items: center;
		gap: 8px;
		min-width: 0;
		margin: 0 0 6px;
		padding: 4px 4px 4px 12px;
		border: 1px solid var(--border);
		border-radius: var(--radius-control, 8px);
		background: var(--card);
		font-size: 12.5px;
		line-height: 1.4;
	}
	.dot {
		flex: none;
		width: 6px;
		height: 6px;
		border-radius: 50%;
		background: var(--primary);
	}
	.count { flex: none; font-weight: 600; color: var(--foreground); }
	.oldest {
		display: flex;
		align-items: baseline;
		gap: 6px;
		flex: 1 1 auto;
		min-width: 0;
		color: var(--muted-foreground);
	}
	.sep { color: var(--subtle-foreground); }
	.label { flex: none; }
	.summary { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.jump {
		flex: none;
		margin-left: auto;
		min-height: 28px;
		padding: 2px 12px;
		border: 1px solid var(--border-strong, var(--border));
		border-radius: calc(var(--radius-control, 8px) - 2px);
		background: var(--secondary);
		color: var(--foreground);
		font: inherit;
		font-weight: 500;
		cursor: pointer;
	}
	.jump:hover { background: var(--accent); }
	.jump:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.missed {
		margin: -2px 0 6px;
		padding: 0 4px;
		font-size: 12px;
		color: var(--muted-foreground);
	}
	/* Narrow: the count and Show stay; the oldest's summary gives way first. */
	@media (max-width: 420px) {
		.label { display: none; }
	}
</style>
