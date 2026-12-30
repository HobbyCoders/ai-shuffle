<script lang="ts">
	/**
	 * One provider account on Settings > Usage: a card of its own, so every
	 * figure on it reads as this account's. Its tile and name head it, with a
	 * link to the account under Providers; its usage groups are captions below
	 * (RowGroup renders them as h3). `anchor` is the search target.
	 */
	import type { Snippet } from 'svelte';
	import { setInDetail } from '../../rows/row-context';
	import LinkValue from '../../rows/LinkValue.svelte';
	import ProviderTile from '../../providers/ProviderTile.svelte';
	import type { UsageAccount } from './provider-usage';

	interface Props {
		account: UsageAccount;
		anchor: string;
		children: Snippet;
	}

	let { account, anchor, children }: Props = $props();
	const headingId = $props.id();
	const provider = $derived(account.provider);
	const credential = $derived(account.credential);
	const title = $derived(account.title);

	setInDetail();
</script>

<section class="pu" aria-labelledby={headingId} data-setting-anchor={anchor}>
	<div class="pu-head">
		<ProviderTile {provider} />
		<div class="pu-title">
			<h2 class="pu-name" id={headingId}>{title}</h2>
			<span class="pu-id"><span class="pu-kind">{credential.kind}</span>{#if account.identity}{' · '}<span>{account.identity}</span>{/if}</span>
		</div>
		<span class="pu-link">
			<LinkValue label="Manage" ariaLabel={`Manage ${title} in Providers`} target={{ category: 'providers', item: credential.item }} />
		</span>
	</div>
	{@render children()}
</section>

<style>
	.pu {
		margin-bottom: 16px;
		padding: 18px 20px 12px;
		border-radius: 20px;
		background: color-mix(in oklab, var(--st-fg) 4%, transparent);
	}
	/* The last account, before the page's own settings. */
	.pu:not(:has(+ .pu)) {
		margin-bottom: 48px;
	}
	.pu-head {
		display: flex;
		align-items: center;
		gap: 12px;
		min-width: 0;
		padding-bottom: 14px;
	}
	/* Groups are captions under the account's name, each ruled off from the last. */
	.pu :global(.st-grp.detail),
	.pu :global(.st-grp.detail:first-child) {
		margin: 0;
		padding: 10px 0 6px;
		border-top: 1px solid var(--st-border);
	}
	.pu :global(.st-grp.detail .st-gt) {
		min-height: 28px;
		margin: 0;
		color: var(--st-mfg);
		font-size: 13px;
		font-weight: 500;
		line-height: 18px;
		letter-spacing: 0;
	}
	/* The card's own inset stands in for the page's row insets, on every width. */
	.pu :global(.st-card) {
		margin-inline: 0 !important;
		border: 0;
		background: none;
	}
	.pu :global(.st-card > .st-row) {
		min-height: 44px;
		padding: 6px 0 !important;
		border-top: 0 !important;
		background-image: none !important;
	}
	.pu :global(.st-meter) {
		--st-meter: var(--st-primary);
		width: min(280px, 34cqi);
	}
	.pu :global(.pv-acts) {
		margin: 4px 0 8px;
	}
	.pu :global(.pv-msg) {
		margin: 0 0 10px;
	}
	.pu-title {
		display: flex;
		flex-direction: column;
		min-width: 0;
	}
	.pu-id {
		font-size: 13px;
		line-height: 18px;
		color: var(--st-mfg);
		overflow-wrap: anywhere;
	}
	.pu-name {
		margin: 0;
		min-width: 0;
		font-size: 18px;
		font-weight: 620;
		line-height: 24px;
		letter-spacing: -0.016em;
		color: var(--st-fg);
		overflow-wrap: anywhere;
	}
	.pu-kind {
		white-space: nowrap;
	}
	.pu-link {
		flex: none;
		margin-left: auto;
		font-size: 13px;
	}
</style>
