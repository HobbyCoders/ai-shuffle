<script lang="ts">
	/** What the composer's Vault tool (ComposerPanel) does with the panel, without the composer. */
	import { vaultSummary } from '$lib/stores/vault';
	import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
	const summary = $derived($vaultSummary);
</script>

{#if summary?.manageable && summary.toggle}
	<button type="button" aria-label="Vault" aria-expanded={$openHeaderDropdown === 'vault'} aria-controls={summary.panelId} onclick={summary.toggle}>Vault</button>
{/if}
