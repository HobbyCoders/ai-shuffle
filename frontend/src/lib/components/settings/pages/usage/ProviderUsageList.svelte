<script lang="ts">
	/**
	 * Settings > Usage, the provider half: one section per connected account
	 * that reports usage (the Claude subscription's plan windows, unattended
	 * turns and resets, ChatGPT / SuperGrok allowances and banked resets, OpenRouter and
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
	import { usageAccounts, usageLabel } from './provider-usage';
	import { watchResources } from '$lib/services/watch-resources';
	import { FORBIDDEN_TEXT } from '$lib/settings/access.svelte';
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
	// As on Providers: a failed or refused read is unknown, never "no accounts".
	const loading = $derived(!s.initialSnapshotReady || s.providersLoading || (!s.claude && !s.claudeError && !s.claudeForbidden));
	const readError = $derived(s.providersError || s.integrationsError || s.claudeError);
	// The registry is owner-only: its 403 waits for approval, Retry can't help.
	const forbidden = $derived(s.providersForbidden || (s.claudeForbidden && s.providers.length === 0));

	onMount(() => {
		void providers.refreshAll();
		void providers.loadUsage();
	});
	// An account added or removed elsewhere (another tab, another device).
	watchResources(['settings'], () => providers.invalidate());
</script>

{#if forbidden}
	<p class="pu-empty">{FORBIDDEN_TEXT}</p>
{:else if readError}
	<p class="pv-msg err" role="alert">{readError}</p>
	<p class="pu-retry">
		<button type="button" class="st-btn ghost" disabled={s.refreshing} aria-busy={s.refreshing} onclick={() => providers.refreshAll()}>Retry providers</button>
	</p>
{/if}

{#each accounts as a (a.credential.item)}
	<ProviderUsageSection account={a} anchor={usageAnchor(a.credential.item)}>
		{#if a.kind === 'claude'}
			<ClaudeUsage account={usageLabel(a)} />
		{:else if a.kind === 'subscription' && a.credential.row}
			{#key a.credential.row.id}<SubscriptionUsage row={a.credential.row} account={usageLabel(a)} />{/key}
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
	{#if !loading && !readError && !forbidden}
		<p class="pu-empty">
			No connected provider reports usage yet. Subscriptions, OpenRouter and xAI keys, Antigravity and fal.ai show theirs here.
			<LinkValue label="Providers" target={{ category: 'providers' }} />
		</p>
	{/if}
{/each}

<style>
	.pu-retry {
		margin: 0 0 24px;
	}
	.pu-empty {
		margin: 0 0 40px;
		font-size: 13px;
		line-height: 20px;
		color: var(--st-mfg);
	}
</style>
