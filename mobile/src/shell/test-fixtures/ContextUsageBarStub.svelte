<script lang="ts">
	/**
	 * Test double for the shared usage ring: a button that calls `onTrigger`
	 * (the quick bar opens the Context and usage sheet from it) and the bindable
	 * percent / over-limit / unknown-window values. `inline` draws a marker for
	 * that sheet's body instead of the button.
	 */
	let {
		percent = $bindable(0),
		overLimit = $bindable(false),
		unknownWindowUsed = $bindable(null),
		inline = false,
		onTrigger,
		expanded = false
	}: {
		onOpenChange?: (open: boolean) => void; showPercent?: boolean; percent?: number; overLimit?: boolean;
		unknownWindowUsed?: string | null; inline?: boolean; onTrigger?: () => void; expanded?: boolean;
	} = $props();
	percent = 42;
	// A test sets this to drive the over-the-limit state.
	overLimit = (globalThis as { __usageStubOverLimit?: boolean }).__usageStubOverLimit ?? false;
	unknownWindowUsed = null;
</script>

{#if inline}
	<div data-testid="usage-inline">Context window details</div>
{:else}
	<button type="button" class="usage-indicator" aria-haspopup="dialog" aria-expanded={expanded} aria-label="Context and usage — 42% of context window used" onclick={() => onTrigger?.()}>42%</button>
{/if}
