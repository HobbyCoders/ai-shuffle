<script lang="ts">
	/**
	 * The desktop's frame for the usage panel, behind the context ring.
	 * ContextUsageBar owns the position and closing.
	 */
	import UsagePanel, { type UsagePanelProps } from './UsagePanel.svelte';

	let { shift, element = $bindable(null), ...panel }: UsagePanelProps & { shift: number; element?: HTMLDivElement | null } = $props();
</script>

<div class="usage-popover" bind:this={element} style:transform="translateX({shift}px)" role="dialog" aria-label="Context and usage">
	<UsagePanel {...panel} />
</div>

<style>
	/* Opens upward and inward from the ring. ContextUsageBar measures the room
	   the chat column leaves; a short window scrolls inside. */
	.usage-popover {
		position: absolute;
		right: 0;
		bottom: calc(100% + 6px);
		z-index: 50;
		box-sizing: border-box;
		display: flex;
		flex-direction: column;
		width: min(308px, var(--usage-popover-room, calc(100vw - 24px)));
		max-height: min(var(--usage-popover-height, calc(100dvh - 24px)), calc(100dvh - 24px));
		overflow: hidden;
		border: 1px solid color-mix(in oklab, var(--foreground) 13%, transparent);
		border-radius: var(--radius-card);
		background: var(--popover);
		box-shadow: var(--shadow-l);
		/* Position corrections must be immediate, not globally animated. */
		transition: none;
	}
</style>
