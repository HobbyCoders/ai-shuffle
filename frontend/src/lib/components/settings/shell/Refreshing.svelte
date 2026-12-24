<script lang="ts">
	/**
	 * Beside a page title while the page shows its last answer and asks again
	 * (`LastAnswer`). It appears only when the fresh answer takes a moment, so a
	 * quick one does not flicker.
	 */
	import { RefreshCw } from 'lucide-svelte';
	import { isRefreshing } from '$lib/settings/last-answer.svelte';
	import type { CategoryId } from '$lib/settings/types';

	let { page }: { page: CategoryId } = $props();
</script>

{#if isRefreshing(page)}
	<span class="st-refreshing" role="status"><RefreshCw /><span class="l">Refreshing</span></span>
{/if}

<style>
	.st-refreshing {
		display: inline-flex;
		align-items: center;
		gap: 5px;
		font-size: 12.5px;
		color: var(--st-mfg);
		white-space: nowrap;
		animation: st-refreshing-in 0.15s 0.25s ease-out backwards;
	}
	.st-refreshing :global(svg.lucide) {
		width: 13px;
		height: 13px;
	}
	/* Shares the space kept for the Saved tick, so a long title stays on one line on a phone. */
	.st-refreshing + :global(.st-saved) {
		min-width: 0;
	}
	.st-refreshing:has(+ :global(.st-saved > .in)) {
		display: none;
	}
	@keyframes st-refreshing-in {
		from {
			opacity: 0;
		}
	}
	/* A list column narrowed beside Settings keeps the icon and the spoken label. */
	@container st-list (max-width: 359px) {
		.l {
			position: absolute;
			width: 1px;
			height: 1px;
			overflow: hidden;
			clip: rect(0 0 0 0);
		}
	}
</style>
