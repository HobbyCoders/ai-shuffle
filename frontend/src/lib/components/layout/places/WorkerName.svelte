<script lang="ts">
	/** The connected worker's name, as the way to switch: the menu's first line, and one of home's while the connection has trouble. */
	import { ChevronDown } from 'lucide-svelte';

	interface Props {
		worker: { name: string | null; trouble: string | null; label: string; onOpen: () => void };
		/** A finger sliding over the menu can let go here (menu-slide). */
		slideTo?: boolean;
		/** What pressing it does, for a screen reader. */
		action?: string;
	}
	let { worker, slideTo = false, action = 'Switch worker' }: Props = $props();
</script>

<button type="button" class="worker-name" data-slide-to={slideTo ? 'worker' : undefined} aria-haspopup="dialog" aria-label="{worker.label}. {action}" onclick={worker.onOpen}>
	<span class="nm">{worker.name}</span>
	{#if worker.trouble}<span class="trouble">{worker.trouble}</span>{/if}
	<ChevronDown size={16} strokeWidth={2} aria-hidden="true" />
</button>

<style>
	.worker-name {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		max-width: 100%;
		min-height: 44px;
		padding: 0;
		border: 0;
		background: none;
		color: var(--foreground);
		font: inherit;
		font-size: 17px;
		font-weight: 550;
		letter-spacing: -0.012em;
		text-align: left;
		cursor: pointer;
		transition: translate var(--dur-quick) var(--spring-quick, ease), opacity var(--dur-quick) ease;
		-webkit-tap-highlight-color: transparent;
	}
	.worker-name:active { opacity: 0.45; }
	.worker-name:global([data-under]) { translate: 8px 0; }
	:global(:is(.phone-sheet, .desk-menu):has([data-under])) .worker-name:not(:global([data-under])) { opacity: 0.35; }
	.worker-name:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 10px; }
	.nm { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.trouble { flex: none; font-weight: 400; color: var(--muted-foreground); }
	.worker-name :global(svg) { flex: none; color: var(--muted-foreground); }
	@media (prefers-reduced-motion: reduce) { .worker-name { transition: none; } }
</style>
