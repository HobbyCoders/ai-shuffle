<script lang="ts">
	/**
	 * Settings > Usage, the Claude subscription: unattended turns this hour (the loop guard's
	 * budget), the plan windows the CLI reported (`/usage/limits`), the plan's
	 * resets (banked weekly, 5-hour, full and Fable grants, and the once-a-week
	 * 5-hour reset), each used behind an inline confirm, and a link to the
	 * plan's own usage page on claude.ai. Claude windows report quota
	 * remaining; the meters show it as used. On a plan without a 5-hour window
	 * (Ultra) a 5-hour window past its reset is left out, as in the usage panel.
	 */
	import { onMount, untrack } from 'svelte';
	import { ExternalLink, RefreshCw } from 'lucide-svelte';
	import { providers } from '$lib/stores/providers.svelte';
	import { formatCountdown, isRetiredFiveHourWindow, planHasNoFiveHourLimit, windowLabel } from '$lib/stores/rate-limit';
	import { getSettingsAccess } from '$lib/settings/access.svelte';
	import RowGroup from '../../rows/RowGroup.svelte';
	import SettingRow from '../../rows/SettingRow.svelte';
	import Meter from '../../rows/Meter.svelte';
	import ValueText from '../../rows/ValueText.svelte';
	import InlineConfirm from '../../rows/InlineConfirm.svelte';
	import { LoopGuard } from '../../providers/loop-guard.svelte';
	import { ClaudeResets, RESET_KINDS, SESSION_RESET } from '../../providers/claude-resets.svelte';

	/** `name`: the section's heading. Use says which account it spends: this name and the account the resets were read for. */
	let { name }: { name?: string } = $props();

	const guard = new LoopGuard();
	const cli = $derived(providers.current.claude?.cli ?? null);
	/** This worker's Claude plan ("ultra", "max"), as `claude auth status` reports it. */
	const plan = $derived(cli?.plan ?? null);
	onMount(() => void guard.load());

	const CLAUDE_USAGE_URL = 'https://claude.ai/settings/usage';
	const access = getSettingsAccess();
	const s = $derived(guard.status);

	// Resets are the owner's, and only a signed-in CLI has any. They are read
	// on open and again for each new sign-in (this section stays mounted when
	// the CLI signs in to another account). Each later sign-in starts from an
	// empty list, so a failed read never leaves the previous account's resets
	// usable.
	const signIn = $derived(
		cli?.signed_in && !access.readOnly ? [cli.email, cli.org_name, cli.plan].map((v) => v ?? '').join('\u0000') : null
	);
	let resets = $state(untrack(() => new ClaudeResets()));
	let lastSignIn: string | null = null;
	let sessions = 0;
	$effect(() => {
		const current = signIn;
		if (current !== null && current !== lastSignIn) {
			untrack(() => {
				if (sessions++ > 0) resets = new ClaudeResets();
				resets.loadOnce();
			});
		}
		lastSignIn = current;
	});
	const weekly = $derived(resets.weekly);
	const session = $derived(resets.session);
	// The account comes with the resets, from the sign-in the worker read them
	// with: a refresh after the CLI signs in elsewhere renames both together.
	const account = $derived([name, resets.accountLabel].filter(Boolean).join(' · '));
	const question = $derived(account ? `Use on ${account}? Can’t be undone` : 'Can’t be undone');
	// Ticks while the tab is open (like the usage panel's clock), so
	// countdowns stay current and a 5-hour window that resets drops out.
	let now = $state(Date.now());
	$effect(() => {
		const clock = setInterval(() => {
			now = Date.now();
		}, 1000);
		return () => clearInterval(clock);
	});
	const noFiveHour = $derived(planHasNoFiveHourLimit('claude', plan));
	const windows = $derived(
		(providers.current.usage?.windows ?? []).filter(
			(w) =>
				w.type !== 'window_0m' && Number.isFinite(w.utilization) && !isRetiredFiveHourWindow(w, noFiveHour, now)
		)
	);

	function used(remaining: number): number {
		return Math.round(Math.min(100, Math.max(0, 100 - remaining)));
	}

	function countdown(at: string | null | undefined): string | undefined {
		const left = formatCountdown(at ?? null, now);
		return left ? `Resets in ${left}` : undefined;
	}
</script>

{#if s}
	<RowGroup title="This hour">
		<SettingRow label="Unattended, this worker" hint={s.applies ? undefined : 'Loop guard not active'}>
			<Meter used={s.usage.install_last_hour} cap={s.install_turns_per_hour} label="Unattended turns this hour" />
		</SettingRow>
	</RowGroup>
{/if}

<RowGroup title="Plan windows">
	{#each windows as w (w.type)}
		<SettingRow label={windowLabel(w.type)} hint={countdown(w.resets_at)}>
			<Meter used={used(w.utilization)} cap={100} unit="%" label={windowLabel(w.type)} />
		</SettingRow>
	{:else}
		<SettingRow label="Plan windows" hint="After the next Claude turn">
			<ValueText value="Not reported yet" />
		</SettingRow>
	{/each}
</RowGroup>

{#if signIn !== null}
	<div class="cu-resets">
	<RowGroup title="Resets" count={weekly?.eligible && resets.weeklyLeft ? `${resets.weeklyLeft} to use` : undefined}>
		{#snippet actions()}
			<button
				type="button"
				class="st-btn icon ghost sm"
				aria-label="Refresh resets"
				title="Refresh resets"
				disabled={resets.busy || resets.loading}
				onclick={() => resets.load()}
			>
				<RefreshCw />
			</button>
		{/snippet}
		{#if !resets.hasLoaded && (resets.loading || !resets.loadError)}
			<SettingRow label="Loading resets" />
		{:else if !resets.hasLoaded}
			<SettingRow label="Could not load resets">
				<button type="button" class="st-btn" disabled={resets.loading} onclick={() => resets.load()}>Try again</button>
			</SettingRow>
		{:else if !weekly && !session}
			<SettingRow label="No resets on this plan" />
		{:else}
			<!-- Keyed on the account: when a refresh lists another account's
			     resets, every row is rebuilt, so a confirm opened for the
			     previous account closes instead of spending from the new one. -->
			{#key resets.accountKey}
			{#if session}
				<!-- wrapHint: an armed confirm (its question names the account)
				     drops below the row's title rather than squeezing it out. -->
				<SettingRow label="5-hour reset" hint={resets.sessionHint()} wrapHint>
					{#if resets.canUseSession()}
						<InlineConfirm
							label="Reset"
							confirmLabel={resets.claiming === SESSION_RESET ? 'Resetting' : 'Reset'}
							{question}
							tone="primary"
							variant="default"
							disabled={resets.busy}
							onCancel={() => resets.cancel(SESSION_RESET)}
							onConfirm={() => resets.useSession()}
						>
							{#snippet trigger(arm)}
								<button
									type="button"
									class="st-btn"
									aria-label={account ? `Use the 5-hour reset on ${account}` : undefined}
									disabled={resets.busy}
									onclick={() => {
										resets.arm(SESSION_RESET);
										arm();
									}}>Reset</button
								>
							{/snippet}
						</InlineConfirm>
					{:else}
						<span class="pv-badge">{session.eligible ? 'Used' : 'Unavailable'}</span>
					{/if}
				</SettingRow>
			{/if}
			{#if weekly && !weekly.eligible}
				<SettingRow label="Banked resets" hint={resets.weeklyIneligible()}>
					<span class="pv-badge">Unavailable</span>
				</SettingRow>
			{:else if weekly}
				{#each weekly.grants as grant (grant.id)}
					<SettingRow label={grant.label || RESET_KINDS[grant.kind].name} hint={resets.grantHint(grant)} wrapHint>
						{#if resets.canUseGrant(grant)}
							<InlineConfirm
								label="Use"
								confirmLabel={resets.claiming === grant.id
									? 'Using'
									: resets.retryPending(grant.id)
										? 'Try again'
										: 'Use'}
								{question}
								tone="primary"
								variant="default"
								disabled={resets.busy}
								onCancel={() => resets.cancel(grant.id)}
								onConfirm={() => resets.useWeekly(grant.id)}
							>
								{#snippet trigger(arm)}
									<button
										type="button"
										class="st-btn"
										aria-label={account
											? `Use ${grant.label || RESET_KINDS[grant.kind].name} on ${account}`
											: undefined}
										disabled={resets.busy}
										onclick={() => {
											resets.arm(grant.id);
											arm();
										}}>Use</button
									>
								{/snippet}
							</InlineConfirm>
						{:else}
							<span class="pv-badge">{grant.resets_left === 0 ? 'Used' : 'Not yet'}</span>
						{/if}
					</SettingRow>
				{:else}
					<SettingRow label="Banked resets" hint="None granted yet" />
				{/each}
			{/if}
			{/key}
		{/if}
	</RowGroup>
	{#if resets.loadError && resets.hasLoaded}<p class="pv-msg err" role="alert">{resets.loadError}</p>{/if}
	{#if resets.loadError && !resets.hasLoaded}<p class="pv-msg">{resets.loadError}</p>{/if}
	{#if resets.claimError}<p class="pv-msg err" role="alert">{resets.claimError}</p>{/if}
	{#if resets.outcomeMessage}<p class="pv-msg ok">{resets.outcomeMessage}</p>{/if}
	<p class="st-vh" aria-live="polite">{resets.liveMessage}</p>
	</div>
{/if}

<RowGroup title="Plan usage">
	<SettingRow label="See your Claude plan usage at claude.ai">
		<a class="pv-link" href={CLAUDE_USAGE_URL} target="_blank" rel="noopener noreferrer">
			Open claude.ai<ExternalLink />
		</a>
	</SettingRow>
</RowGroup>

<style>
	/* The confirm's question names the account (a long email): let it wrap. */
	.cu-resets :global(.st-ask) {
		white-space: normal;
		overflow-wrap: anywhere;
		text-align: right;
	}
	@media (max-width: 600px) {
		.cu-resets :global(.st-ask) {
			text-align: left;
		}
	}
</style>
