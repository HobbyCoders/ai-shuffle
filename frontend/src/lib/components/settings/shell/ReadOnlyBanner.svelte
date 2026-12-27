<script lang="ts">
	/**
	 * The one read-only notice: this device is not the owner, so every setting
	 * shows but nothing can change. It offers no approval, because there is none:
	 * a browser paired with a code never becomes the owner, and an account phone
	 * that is not approved cannot sign in at all. Sits above the content.
	 */
	import { ShieldAlert } from 'lucide-svelte';
</script>

<div class="st-readonly" role="status">
	<ShieldAlert />
	<b>This device is not the owner</b>
	<span class="why">Settings are read-only here</span>
</div>

<style>
	.st-readonly {
		display: flex;
		align-items: center;
		gap: 10px;
		flex-wrap: wrap;
		padding: 9px 20px;
		background: var(--st-warning-soft);
		border-bottom: 1px solid var(--st-border);
		font-size: 13px;
		flex: none;
	}
	.st-readonly > :global(svg.lucide) {
		color: var(--st-warning);
	}
	b {
		font-weight: 600;
	}
	.why {
		color: var(--st-mfg);
	}
</style>
