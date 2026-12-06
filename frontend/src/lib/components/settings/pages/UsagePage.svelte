<script lang="ts">
	/**
	 * Usage: each connected provider account's usage first (plan windows,
	 * allowances and banked resets, credit and balances), then Spending (the
	 * daily spending limit and job time limit), Usage limits (resume after a
	 * provider's usage limit resets) and PR watch. One registry entry
	 * (entries/usage.ts) per `<SettingRow id>`; the provider accounts are
	 * searchable through its `searchSource()`.
	 */
	import PreferencePage from '../shell/PreferencePage.svelte';
	import ProviderUsageList from './usage/ProviderUsageList.svelte';
	import SpendingRows from './SpendingRows.svelte';
	import LimitResumeRows from './LimitResumeRows.svelte';
	import PrWatchRows from './PrWatchRows.svelte';
</script>

<PreferencePage category="usage">
	<ProviderUsageList />
	<SpendingRows />
	<LimitResumeRows />
	<PrWatchRows />
</PreferencePage>
