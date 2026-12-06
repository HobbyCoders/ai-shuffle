<script lang="ts">
	/**
	 * Settings > Usage, the provider half: one section per connected account
	 * that reports usage (the Claude subscription's plan windows and unattended
	 * turns, ChatGPT / SuperGrok allowances and banked resets, OpenRouter and
	 * xAI credit, the Antigravity quota, the fal.ai balance).
	 */
	import { onMount } from 'svelte';
	import { providers } from '$lib/stores/providers.svelte';
	import { buildProviders, claudeUsageRecorded } from '../../providers/providers-model';
	import { supportsOpenRouterBilling } from '$lib/api/openrouter-billing';
	import { supportsXAIBalance } from '$lib/api/provider-balances';
	import LinkValue from '../../rows/LinkValue.svelte';
	import ProviderUsageSection from './ProviderUsageSection.svelte';
	import ClaudeUsage from './ClaudeUsage.svelte';
	import SubscriptionUsage from './SubscriptionUsage.svelte';
	import KeyUsage from './KeyUsage.svelte';
	import AntigravityUsage from './AntigravityUsage.svelte';
	import FalUsage from './FalUsage.svelte';
	import { usageAccounts } from './provider-usage';
	import { usageAnchor } from './usage-target';
	import '../../providers/providers.css';

	const s = $derived(providers.current);
	const accounts = $derived(
		usageAccounts(
			buildProviders({
				rows: s.providers,
				claude: s.claude,
				anthropicKeyMasked: s.anthropicKeyMasked,
				fal: { keySet: s.falKeySet, masked: s.falKeyMasked, enabled: s.falEnabled },
				usage: s.usage?.providers,
				claudeUsed: claudeUsageRecorded(s.usage)
			})
		)
	);
	const loading = $derived(!s.initialSnapshotReady || s.providersLoading);

	onMount(() => {
		void providers.refreshAll();
		void providers.loadUsage();
	});
</script>

{#each accounts as a (a.credential.item)}
	<ProviderUsageSection provider={a.provider} credential={a.credential} anchor={usageAnchor(a.credential.item)}>
		{#if a.kind === 'claude'}
			<ClaudeUsage />
		{:else if a.kind === 'subscription' && a.credential.row}
			{#key a.credential.row.id}<SubscriptionUsage row={a.credential.row} />{/key}
		{:else if a.kind === 'key' && a.credential.row}
			{#key a.credential.row.id}<KeyUsage
					providerId={a.credential.row.id}
					openRouter={supportsOpenRouterBilling(a.credential.row)}
					xai={supportsXAIBalance(a.credential.row)}
				/>{/key}
		{:else if a.kind === 'antigravity' && a.credential.row}
			<AntigravityUsage rowId={a.credential.row.id} />
		{:else if a.kind === 'fal'}
			<FalUsage />
		{/if}
	</ProviderUsageSection>
{:else}
	{#if !loading}
		<p class="pu-empty">
			No connected provider reports usage yet. Subscriptions, OpenRouter and xAI keys, Antigravity and fal.ai show theirs here.
			<LinkValue label="Providers" target={{ category: 'providers' }} />
		</p>
	{/if}
{/each}

<style>
	.pu-empty {
		margin: 0 0 40px;
		font-size: 13px;
		line-height: 20px;
		color: var(--st-mfg);
	}
</style>
