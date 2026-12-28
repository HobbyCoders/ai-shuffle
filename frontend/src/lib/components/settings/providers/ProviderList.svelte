<script lang="ts">
	/**
	 * The Providers list: under "Connected", one card per provider, its name and
	 * "Add account" first and its accounts below; under "Not connected", one card
	 * of the rest. Glyphs and names sit on one x in both.
	 */
	import ListGroupLabel from '../rows/ListGroupLabel.svelte';
	import CredentialRow from './CredentialRow.svelte';
	import NotConnectedRow from './NotConnectedRow.svelte';
	import ProviderGroupHeader from './ProviderGroupHeader.svelte';
	import { filterProviders, splitProviders, type ProviderView } from './providers-model';

	interface Props {
		views: ProviderView[];
		filter?: string;
	}

	let { views, filter = '' }: Props = $props();

	const groups = $derived(splitProviders(filterProviders(views, filter)));
</script>

<div class="pl">
{#if groups.connected.length}
	<ListGroupLabel label="Connected" />
	{#each groups.connected as provider (provider.id)}
		<div class="pg st-card" role="group" aria-label={provider.name}>
			<ProviderGroupHeader {provider} />
			{#each provider.credentials as credential (credential.item)}
				<CredentialRow {credential} {provider} />
			{/each}
		</div>
	{/each}
{/if}

{#if groups.notConnected.length}
	<ListGroupLabel label="Not connected" />
	<div class="pg st-card">
		{#each groups.notConnected as provider (provider.id)}
			<NotConnectedRow {provider} />
		{/each}
	</div>
{/if}

{#if !groups.connected.length && !groups.notConnected.length}
	<p class="pv-empty">Nothing matches.</p>
{/if}
</div>

<style>
	/* The cards of Settings > Usage: text starts 20px in, 8px of it outside the
	   row so a hovered row is a pill in its card. Then the glyph column;
	   accounts have no glyph, so they start on the text edge. */
	.pl {
		--pv-glyph: 28px;
		--pv-glyph-gap: 12px;
		--pv-row-inset: 12px;
	}
	/* With the list header's 12px, 24px under the filter. */
	.pl > :global(.st-lg:first-child) {
		margin-top: 4px;
	}
	.pg {
		position: relative;
		margin-inline: 0 !important; /* the page's row outdent (page.css) */
		padding: 8px;
		border: 0 !important;
		border-radius: 20px !important;
		background: color-mix(in oklab, var(--st-fg) 4%, transparent) !important;
	}
	.pg + .pg {
		margin-top: 16px;
	}
	.pl > :global(.st-lg:not(:first-child)) {
		padding-top: 32px;
	}
	.pl .pg.st-card > :global(*) {
		position: relative;
		border-radius: 12px;
	}
	/* Hairline between every row, as wide as the text. */
	.pg > :global(* + *)::before {
		content: '';
		position: absolute;
		inset: 0 var(--pv-row-inset) auto;
		height: 1px;
		background: var(--st-border);
	}
</style>
