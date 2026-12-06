<script lang="ts">
	/**
	 * Settings > Usage, one ChatGPT / SuperGrok subscription: the allowance
	 * windows the provider reports (utilization is quota used) and the banked
	 * resets, each with Use behind an inline confirm. A retry after a failed
	 * Use reuses its idempotency key. On a plan without a 5-hour window
	 * (ChatGPT Pro) a 5-hour window past its reset is left out, as in the
	 * usage panel.
	 */
	import { untrack } from 'svelte';
	import { RefreshCw } from 'lucide-svelte';
	import type { ModelProvider } from '$lib/api/model-providers';
	import { providers } from '$lib/stores/providers.svelte';
	import { formatCountdown, isRetiredFiveHourWindow, planHasNoFiveHourLimit, windowLabel } from '$lib/stores/rate-limit';
	import RowGroup from '../../rows/RowGroup.svelte';
	import SettingRow from '../../rows/SettingRow.svelte';
	import Meter from '../../rows/Meter.svelte';
	import ValueText from '../../rows/ValueText.svelte';
	import InlineConfirm from '../../rows/InlineConfirm.svelte';
	import { BankedResets, formatResetDate } from '../../providers/banked-resets.svelte';

	/** `account`: the section's "name · email", so Use says which account it spends. */
	let { row, account }: { row: ModelProvider; account?: string } = $props();

	let banked = $state(untrack(() => new BankedResets(() => row)));
	const signedIn = $derived(!!row.codex_access_token_set && !row.needs_reauth);
	const usageEntry = $derived(providers.current.usage?.providers?.find((p) => p.provider_id === row.id) ?? null);
	/** The account's plan when the usage entry has none ("pro", "plus"). */
	const plan = $derived(row.account_plan ?? null);

	// Reads the resets on open and again for each new sign-in: the row
	// becoming signed in, or its account changing while signed in (a hidden
	// tab can see A replaced by B directly). Reconnecting keeps the row id, so
	// this stays mounted. Each later sign-in starts from an empty inventory,
	// so a failed read never leaves the previous account's credits usable.
	// catalog_binding fingerprints the account id, or the token when the
	// sign-in has none, so a switch is seen even without an id or email.
	const signIn = $derived(
		signedIn ? [row.codex_account_id, row.account_email, row.catalog_binding].map((v) => v ?? '').join('\u0000') : null
	);
	let lastSignIn: string | null = null;
	let sessions = 0;
	$effect(() => {
		const current = signIn;
		if (current !== null && current !== lastSignIn) {
			untrack(() => {
				if (sessions++ > 0) banked = new BankedResets(() => row);
				void banked.refresh();
			});
		}
		lastSignIn = current;
	});

	// Ticks while the tab is open (like the usage panel's clock), so
	// countdowns stay current and a 5-hour window that resets drops out.
	let now = $state(Date.now());
	$effect(() => {
		const clock = setInterval(() => {
			now = Date.now();
		}, 1000);
		return () => clearInterval(clock);
	});
	const noFiveHour = $derived(
		planHasNoFiveHourLimit(usageEntry?.provider_type, usageEntry?.plan_type ?? plan)
	);
	const windows = $derived(
		(usageEntry?.windows ?? []).filter(
			(w) =>
				w.type !== 'window_0m' &&
				w.type !== 'grok_build' &&
				Number.isFinite(w.utilization) &&
				!isRetiredFiveHourWindow(w, noFiveHour, now)
		)
	);

	function resets(at: string | null | undefined): string | undefined {
		const left = formatCountdown(at ?? null, now);
		return left ? `Resets in ${left}` : undefined;
	}

	function creditHint(expiresAt: number | null, status: string): string {
		const date = formatResetDate(expiresAt);
		return date ? `Expires ${date}` : status;
	}
</script>

<RowGroup title="Allowance">
	{#each windows as w (w.type)}
		<SettingRow
			label={windowLabel(w.type)}
			hint={resets(w.resets_at)}
		>
			<Meter used={Math.round(w.utilization)} cap={100} unit="%" label={windowLabel(w.type)} />
		</SettingRow>
	{:else}
		<SettingRow label="Weekly use" hint="Read after the next turn">
			<ValueText value="Not reported yet" />
		</SettingRow>
	{/each}
</RowGroup>

{#if signedIn}
	<div class="su-resets">
	<RowGroup
		title="Banked resets"
		count={banked.hasLoaded ? `${banked.availableCount} available` : undefined}
	>
		{#snippet actions()}
			<button
				type="button"
				class="st-btn icon ghost sm"
				aria-label="Refresh resets"
				title="Refresh resets"
				disabled={banked.consumeActive || banked.loading || banked.refreshing}
				onclick={() => banked.refresh()}
			>
				<RefreshCw />
			</button>
		{/snippet}
		{#if banked.loading && !banked.hasLoaded}
			<SettingRow label="Loading banked resets" />
		{:else if banked.inventoryError && !banked.hasLoaded}
			<SettingRow label="Could not load resets">
				<button type="button" class="st-btn" onclick={() => banked.refresh()}>Try again</button>
			</SettingRow>
		{:else}
			{#each banked.credits as credit (credit.id)}
				<!-- wrapHint: an armed Use (its question names the account) drops
				     below the credit rather than squeezing its title out. -->
				<SettingRow
					label={banked.title(credit)}
					hint={creditHint(credit.expires_at, banked.statusLabel(credit))}
					help={banked.description(credit) ?? undefined}
					wrapHint
				>
					{#if banked.canUse(credit)}
						<InlineConfirm
							label="Use"
							confirmLabel={banked.consumingCreditId === credit.id
								? 'Using'
								: banked.retryPending(credit.id)
									? 'Try again'
									: 'Use'}
							question={account ? `Use on ${account}? Can’t be undone` : 'Can’t be undone'}
							tone="primary"
							variant="default"
							disabled={banked.consumeActive}
							onCancel={() => banked.cancel(credit.id)}
							onConfirm={() => banked.consume(credit.id)}
						>
							{#snippet trigger(arm)}
								<button
									type="button"
									class="st-btn"
									aria-label={account ? `Use ${banked.title(credit)} on ${account}` : undefined}
									disabled={banked.consumeActive}
									onclick={() => {
										banked.arm(credit.id);
										arm();
									}}>Use</button
								>
							{/snippet}
						</InlineConfirm>
					{:else}
						<span class="pv-badge">{banked.statusLabel(credit)}</span>
					{/if}
				</SettingRow>
			{:else}
				<SettingRow label="No banked resets" />
			{/each}
		{/if}
	</RowGroup>
	{#if banked.availableCount > banked.detailedAvailableCount}
		<p class="pv-msg">{banked.detailedAvailableCount} of {banked.availableCount} available reset details are shown.</p>
	{/if}
	{#if banked.inventoryError && banked.hasLoaded}<p class="pv-msg err" role="alert">{banked.inventoryError}</p>{/if}
	{#if banked.consumeError}<p class="pv-msg err" role="alert">{banked.consumeError}</p>{/if}
	{#if banked.outcomeMessage}<p class="pv-msg ok">{banked.outcomeMessage}</p>{/if}
	<p class="st-vh" aria-live="polite">{banked.liveMessage}</p>
	</div>
{/if}

<style>
	/* The Use question names the account (a long email): let it wrap. */
	.su-resets :global(.st-ask) {
		white-space: normal;
		overflow-wrap: anywhere;
		text-align: right;
	}
	@media (max-width: 600px) {
		.su-resets :global(.st-ask) {
			text-align: left;
		}
	}
</style>
