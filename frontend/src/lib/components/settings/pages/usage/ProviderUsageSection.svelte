<script lang="ts">
	/**
	 * One provider account on Settings > Usage: its tile and name as the
	 * section heading, a link to the account under Providers, and its usage
	 * groups below as sub-sections (RowGroup renders them as h3, as in a
	 * detail pane). `anchor` is the search target for this account.
	 */
	import type { Snippet } from 'svelte';
	import { setInDetail } from '../../rows/row-context';
	import LinkValue from '../../rows/LinkValue.svelte';
	import ProviderTile from '../../providers/ProviderTile.svelte';
	import type { CredentialView, ProviderView } from '../../providers/providers-model';
	import { usageTitle } from './provider-usage';

	interface Props {
		provider: ProviderView;
		credential: CredentialView;
		anchor: string;
		children: Snippet;
	}

	let { provider, credential, anchor, children }: Props = $props();
	const headingId = $props.id();
	const title = $derived(usageTitle(provider, credential));

	setInDetail();
</script>

<section class="pu" aria-labelledby={headingId} data-setting-anchor={anchor}>
	<div class="pu-head">
		<ProviderTile {provider} />
		<h2 class="pu-name" id={headingId}>{title}</h2>
		<span class="pu-kind">{credential.kind}</span>
		<span class="pu-link">
			<LinkValue label="Manage" ariaLabel={`Manage ${title} in Providers`} target={{ category: 'providers', item: credential.item }} />
		</span>
	</div>
	{@render children()}
</section>

<style>
	.pu {
		margin-bottom: 48px;
	}
	.pu-head {
		display: flex;
		align-items: center;
		gap: 10px;
		min-width: 0;
	}
	.pu-name {
		margin: 0;
		min-width: 0;
		font-size: 15px;
		font-weight: 600;
		letter-spacing: -0.005em;
		color: var(--st-fg);
		overflow-wrap: anywhere;
	}
	.pu-kind {
		flex: none;
		font-size: 12px;
		color: var(--st-mfg);
		white-space: nowrap;
	}
	.pu-link {
		flex: none;
		margin-left: auto;
		font-size: 13px;
	}
</style>
