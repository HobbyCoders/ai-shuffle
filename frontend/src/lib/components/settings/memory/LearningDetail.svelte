<script lang="ts">
	/**
	 * Settings > Memory > Learning: the on/off switch, the daily call limit, the
	 * model it runs on (each chat's own model and effort; the latest pass's is
	 * shown) and the recent passes with what each one wrote. Both settings are
	 * the owner policy, shared with every worker. Off means no learning calls at
	 * all; what is already in memory still applies.
	 */
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import { flashSaved } from '$lib/settings/save-status.svelte';
	import DetailPane from '../shell/DetailPane.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import SettingRow from '../rows/SettingRow.svelte';
	import Switch from '../rows/Switch.svelte';
	import NumberField from '../rows/NumberField.svelte';
	import Meter from '../rows/Meter.svelte';
	import ValueText from '../rows/ValueText.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import { GraduationCap } from 'lucide-svelte';
	import type { StatusTone } from '$lib/settings/types';
	import { capText, passSummary, reflectionText, signalText, tokenText, type LearnerModel } from './learner-model.svelte';
	import { agoText, dateText } from './memory-model.svelte';

	interface Props {
		model: LearnerModel;
		/** Whether a memory is still listed, so a pass can link to it. */
		listed: (id: string) => boolean;
	}

	let { model, listed }: Props = $props();
	const passes = $derived(model.data?.activity ?? []);

	const setup = $derived(model.data?.setup);
	/* Memory v3: one reflection per finished chat, unless the worker rolled back. */
	const reflecting = $derived(setup?.mode !== 'continuous');
	const LAST: Record<string, [string, StatusTone]> = {
		ok: ['Ran', 'ok'],
		skipped: ['Skipped', 'off'],
		budget: ['Limit reached', 'warn'],
		error: ['Failed', 'warn']
	};
	const last = $derived(setup?.reflection ? (LAST[setup.reflection.outcome] ?? LAST.error) : (['None yet', 'off'] as const));
	const lastValue = $derived(last[0]);
	const lastTone = $derived<StatusTone>(last[1]);

	async function toggle(on: boolean): Promise<boolean> {
		const ok = await model.setPolicy({ learner_enabled: on });
		if (ok) flashSaved();
		return ok;
	}

	async function setDaily(value: number) {
		if (await model.setPolicy({ learner_daily_calls: value })) flashSaved();
	}
</script>

<DetailPane
	name="Learning"
	icon={GraduationCap}
	status={setup ? (setup.enabled ? 'ok' : 'off') : undefined}
	statusText={setup ? (setup.enabled ? 'On' : 'Off') : undefined}
	subtitle="How agents pick things up from your chats"
	category="memory"
	item="learning"
>
	{#snippet banner()}
		{#if model.loadError}
			<InlineBanner tone="warn">
				<span role="alert">{model.loadError}</span>
				{#snippet actions()}
					<button type="button" class="st-btn sm" disabled={model.loading} onclick={() => model.load()}>Retry</button>
				{/snippet}
			</InlineBanner>
		{/if}
		{#if model.error}
			<InlineBanner tone="warn"><span role="alert">{model.error}</span></InlineBanner>
		{/if}
	{/snippet}
	{#snippet children()}
		{#if setup}
			<RowGroup title="Setup">
				<SettingRow
					id="memory.learning"
					hint={setup.enabled
						? 'Reads finished chats and remembers what you corrected'
						: 'Off: no learning calls. Everything in memory still applies'}
				>
					<Switch checked={setup.enabled} onchange={toggle} disabled={model.busy} />
				</SettingRow>
				<SettingRow id="memory.learningCalls" hint={capText(setup)} dim={!setup.enabled}>
					<NumberField
						value={setup.daily_calls_setting}
						min={0}
						max={1000}
						unit="calls"
						label="Daily learning calls (0 = automatic)"
						disabled={!setup.enabled || model.busy}
						onchange={setDaily}
					/>
				</SettingRow>
				<SettingRow label="Used today" dim={!setup.enabled}>
					<Meter used={setup.calls_today} cap={setup.daily_cap} label="Learning calls used today" />
				</SettingRow>
			</RowGroup>
			<RowGroup title="Model">
				{#if reflecting}
					<SettingRow label="Last reflection" wrapHint hint={reflectionText(setup.reflection)}>
						<span data-testid="learning-last-reflection"><ValueText value={lastValue} status={lastTone} /></span>
					</SettingRow>
				{/if}
				<SettingRow
					label="Runs on"
					hint={setup.model
						? `Same model and effort as the chat it learns from · Last pass: ${setup.model}`
						: 'Same model and effort as the chat it learns from'}
				>
					<ValueText value="Each chat’s model" />
				</SettingRow>
				<SettingRow label="Reads per pass" hint={setup.billing === 'subscription' ? 'Larger excerpts on a flat-rate subscription' : 'Capped small on pay-per-use providers'}>
					<ValueText value={`Up to ~${Math.round(setup.pass_chars / 4000).toLocaleString()}k tokens`} />
				</SettingRow>
			</RowGroup>
			<RowGroup title="Recent learning" count={passes.length || undefined}>
				{#if !passes.length}
					<p class="st-empty lb-pad">Nothing yet. This runs after a chat settles.</p>
				{:else}
					<ol class="lb-passes">
						{#each passes as p, i (i)}
							<li class="lb-pass" class:fail={p.outcome === 'error' || p.outcome === 'budget'}>
								<div class="lb-row">
									<span class="lb-sum">{passSummary(p)}</span>
									<time class="lb-at" title={dateText(p.at)}>{agoText(p.at)}</time>
								</div>
								{#if p.model || tokenText(p) || p.signals?.length}
									<div class="lb-tok">
										{[p.signals?.length ? `For ${signalText(p.signals)}` : '', p.model, tokenText(p)].filter(Boolean).join(' · ')}
									</div>
								{/if}
								{#if p.rules.length}
									<ul class="lb-rules">
										{#each p.rules as r (r.id)}
											<li>
												{#if r.text && listed(r.id)}
													<button type="button" class="lb-link" onclick={() => settingsNav.selectItem(r.id, 'memory')}>{r.text}</button>
												{:else}
													<span class="lb-gone">{r.text ?? 'Since removed'}</span>
												{/if}
											</li>
										{/each}
									</ul>
								{/if}
								{#if p.merged_rules?.length}
									<ul class="lb-rules" aria-label="Duplicates merged">
										{#each p.merged_rules as r (r.id)}
											<li><span class="lb-gone" title="Archived: merged into the one above">{r.text ?? 'A merged duplicate'}</span></li>
										{/each}
									</ul>
								{/if}
							</li>
						{/each}
					</ol>
				{/if}
			</RowGroup>
			{#if reflecting}
				<InlineBanner tone="info" compact>
					Each chat is looked at once, after it settles or goes quiet, in one model call. That happens only when you corrected the
					agent, sounded frustrated, asked it to remember something, or the same problem kept repeating; other chats are skipped
					without a call. It reads your messages and the agent’s replies, not its tool calls.
				</InlineBanner>
			{:else}
				<InlineBanner tone="info" compact>
					The learner never reads a whole chat. It reads a short digest of what changed since its last pass, and only
					when a chat settles or you sound frustrated with the agent. Swearing or words like “wrong” and “stop” flag a chat so its lesson is
					learned sooner.
				</InlineBanner>
			{/if}
		{:else if model.loading}
			<p class="st-empty" role="status">Loading…</p>
		{/if}
	{/snippet}
</DetailPane>

<style>
	.lb-pad {
		padding: 12px 14px;
	}
	.lb-passes {
		list-style: none;
		margin: 0;
		padding: 0;
	}
	.lb-pass {
		padding: 10px 14px;
		border-top: 1px solid var(--st-line);
	}
	.lb-pass:first-child {
		border-top: 0;
	}
	.lb-row {
		display: flex;
		align-items: baseline;
		gap: 12px;
	}
	.lb-sum {
		flex: 1;
		min-width: 0;
		font-size: 13px;
		color: var(--st-fg);
	}
	.lb-pass.fail .lb-sum {
		color: var(--st-warn, var(--st-fg));
	}
	.lb-at,
	.lb-tok {
		font-size: 12px;
		color: var(--st-mfg);
		white-space: nowrap;
		font-variant-numeric: tabular-nums;
	}
	.lb-tok {
		margin-top: 2px;
	}
	.lb-rules {
		margin: 6px 0 0;
		padding-left: 18px;
		font-size: 12.5px;
		color: var(--st-mfg);
	}
	.lb-rules li + li {
		margin-top: 3px;
	}
	.lb-link {
		all: unset;
		cursor: pointer;
		color: var(--st-primary);
		overflow-wrap: anywhere;
	}
	.lb-link:hover {
		text-decoration: underline;
	}
	.lb-link:focus-visible {
		outline: 2px solid var(--st-primary);
		outline-offset: 2px;
		border-radius: 2px;
	}
	.lb-gone {
		text-decoration: line-through;
		overflow-wrap: anywhere;
	}
</style>
