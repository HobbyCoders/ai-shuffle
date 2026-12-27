<script lang="ts" module>
	import { decodeProviderModel, getClaudeAuth, getModelLabel, getProviderDisplay, getProviders } from '$lib/constants/models';

	/** "Sonnet 5.5" for any stored model value (alias or prov:<id>:<model>). */
	export function modelLabel(value: string | null | undefined): string {
		return value ? getModelLabel(value) : '';
	}

	/** Which provider a stored model runs through ("Claude" for native aliases). */
	export function modelProvider(value: string | null | undefined): string {
		const decoded = decodeProviderModel(value);
		if (!decoded) return 'Claude';
		const provider = getProviders().find((p) => p.id === decoded.providerId);
		return provider ? getProviderDisplay(provider).name : decoded.providerId;
	}
</script>

<script lang="ts">
	/**
	 * The Models tab of an agent (issue #1827).
	 *
	 * With the subagent default available: a card with the one global default
	 * (Change, or Choose while none is set), then this agent's choice: use the
	 * default (no pinned model), use one model of its own whichever provider
	 * calls it, or pin a model per provider. Without the
	 * endpoint (an older worker answers 404) only the per-provider pickers show,
	 * as before. The last row is voice calls: they use this agent's model unless
	 * the owner keeps the agent out of calls or picks another model for them.
	 */
	import type { SubagentDefault } from '$lib/api/subagentDefault';
	import RowGroup from '$lib/components/settings/rows/RowGroup.svelte';
	import SettingRow from '$lib/components/settings/rows/SettingRow.svelte';
	import InlineBanner from '$lib/components/settings/rows/InlineBanner.svelte';
	import ModelPicker from '$lib/components/settings/ModelPicker.svelte';
	import { ANY_PROVIDER_KEY, NATIVE_PROVIDER_KEY, VOICE_OFF, VOICE_PROVIDER_KEY, isRegistryHydrated, subagentPickerValue } from '$lib/constants/models';
	import { modelMode, pinnedModel, runnableModel, voiceModel, type ModelMode } from './agentList';
	import { onMount, untrack } from 'svelte';
	import { providers as providersStore } from '$lib/stores/providers.svelte';
	import { claudeInUse, claudeUsageRecorded } from '$lib/components/settings/providers/providers-model';

	interface Props {
		providerModels: Record<string, string>;
		onModelsChange: (next: Record<string, string>) => void;
		/** undefined while loading; null when this worker has no subagent default. */
		subagentDefault: SubagentDefault | null | undefined;
		/** A load or save failed (not a 404). */
		defaultError?: string;
		onDefaultModel: (model: string) => void | Promise<void>;
	}

	let { providerModels, onModelsChange, subagentDefault, defaultError = '', onDefaultModel }: Props = $props();

	const providers = $derived(getProviders());
	// Claude is one caller provider among the others: its row shows while
	// Claude is in use on this worker (Settings > Providers' definition, so a
	// lapsed sign-in or a CLI probe that has not run yet does not hide it), or
	// while a pin for it still needs clearing.
	const store = $derived(providersStore.current);
	const showClaude = $derived(
		!!getClaudeAuth().auth_kind ||
			claudeInUse(store.claude, claudeUsageRecorded(store.usage)) ||
			!!providerModels[NATIVE_PROVIDER_KEY]
	);
	onMount(() => {
		if (!providersStore.current.claude) void providersStore.loadClaude();
	});
	const MODES: ModelMode[] = ['default', 'single', 'pinned'];
	/** The choice the saved models amount to. */
	const stored = $derived(modelMode(providerModels));
	/**
	 * A choice picked with no model chosen for it yet; lasts while this agent is
	 * open. The saved models stay in force until one is.
	 */
	let picked = $state<ModelMode | null>(null);
	const mode = $derived(picked ?? stored);
	/** What the agent runs on while the open choice still has no model. */
	const meanwhile = $derived.by(() => {
		if (mode === stored) return '';
		if (stored === 'pinned') return 'Pick a model. The saved pins stay until then.';
		if (stored === 'single') return `Pick a model. ${modelLabel(pinnedModel(providerModels))} stays until then.`;
		return 'Pick a model. The default stays until then.';
	});
	/** Models set aside by changing the choice, so changing back restores them. */
	let stash = $state<Partial<Record<ModelMode, Record<string, string>>>>({});
	// When a choice becomes the saved one again, restored here or changed
	// elsewhere, its older copy is out of date.
	$effect(() => {
		const current = stored;
		untrack(() => (stash = { ...stash, [current]: undefined }));
	});

	/** What a voice call runs this agent on while it has no voice choice of its own. */
	const followed = $derived(voiceModel(providerModels, subagentDefault?.model, providers, getClaudeAuth()));
	const cannotRun = $derived(
		!!followed && isRegistryHydrated() && !runnableModel(followed, providers, getClaudeAuth())
	);
	const voice = $derived(providerModels[VOICE_PROVIDER_KEY] || '');
	const voiceHint = $derived.by(() => {
		if (voice === VOICE_OFF) return "Calls can't hand it work.";
		if (voice) return 'Its model when a call hands it work.';
		if (cannotRun) return "Not offered: this model can't run here now.";
		return followed ? 'When a call hands it work.' : 'Not offered until this agent has a model.';
	});

	let changing = $state(false);

	function setProviderModel(key: string, model: string) {
		onModelsChange({ ...providerModels, [key]: model });
	}

	function voiceOnly(): Record<string, string> {
		const voice = providerModels[VOICE_PROVIDER_KEY];
		return voice ? { [VOICE_PROVIDER_KEY]: voice } : {};
	}

	/** Set the saved choice's models aside for changing back to it. */
	function setAside() {
		if (stored === 'default') return;
		const { [VOICE_PROVIDER_KEY]: _voice, ...models } = providerModels;
		stash = { ...stash, [stored]: models };
	}

	/**
	 * A model for the open choice; the first one replaces the models of the saved
	 * choice. An empty pick there (the picker reports one even when it is already
	 * the value) chooses nothing, so the saved models stay.
	 */
	function setAgentModel(key: string, model: string) {
		if (mode === stored) return setProviderModel(key, model);
		if (!model) return;
		setAside();
		picked = null;
		onModelsChange({ ...voiceOnly(), [key]: model });
	}

	function chooseMode(next: ModelMode) {
		if (next === mode) return;
		if (next === stored) {
			picked = null;
			return;
		}
		const saved = stash[next];
		if (next !== 'default' && !saved) {
			picked = next;
			return;
		}
		setAside();
		picked = null;
		onModelsChange({ ...saved, ...voiceOnly() });
	}

	function modeKey(event: KeyboardEvent) {
		if (!['ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight'].includes(event.key)) return;
		event.preventDefault();
		const step = event.key === 'ArrowDown' || event.key === 'ArrowRight' ? 1 : -1;
		const next = MODES[(MODES.indexOf(mode) + step + MODES.length) % MODES.length];
		chooseMode(next);
		const group = (event.currentTarget as HTMLElement).closest('[role="radiogroup"]');
		queueMicrotask(() => group?.querySelector<HTMLElement>(`[data-mode="${next}"]`)?.focus());
	}

	async function pickDefault(value: string) {
		if (!value) return;
		await onDefaultModel(value);
		changing = false;
	}
</script>

{#snippet pickers()}
	{#each providers as provider (provider.id)}
		{@const display = getProviderDisplay(provider)}
		<SettingRow label={display.name} hint={display.subtext || provider.name}>
			<ModelPicker
				label={display.name}
				value={subagentPickerValue(provider.id, providerModels[provider.id])}
				allowEmpty
				emptyLabel="Not offered"
				allowCustom={false}
				onSelect={(value) => setAgentModel(provider.id, value)}
			/>
		</SettingRow>
	{/each}
	{#if showClaude}
		<!-- Like every row above, any model: a Claude caller may pin this agent
		     onto another provider (e.g. GPT on ChatGPT); dispatch honours it. -->
		<SettingRow label="Claude" hint="Callers on native Claude.">
			<ModelPicker
				label="Claude"
				value={subagentPickerValue(NATIVE_PROVIDER_KEY, providerModels[NATIVE_PROVIDER_KEY])}
				allowEmpty
				emptyLabel="Not offered"
				allowCustom={false}
				onSelect={(value) => setAgentModel(NATIVE_PROVIDER_KEY, value)}
			/>
		</SettingRow>
	{/if}
	{#if providerModels[ANY_PROVIDER_KEY] && (stored === 'pinned' || !subagentDefault)}
		<!-- Both kinds at once (set through the API or an agent): show the one
		     the empty rows above fall back to. -->
		<SettingRow label="Any other provider" hint="Callers without a row above.">
			<ModelPicker
				label="Any other provider"
				value={providerModels[ANY_PROVIDER_KEY]}
				allowEmpty
				emptyLabel="Not set"
				allowCustom={false}
				onSelect={(value) => setProviderModel(ANY_PROVIDER_KEY, value)}
			/>
		</SettingRow>
	{/if}
{/snippet}

{#snippet voiceRow()}
	<!-- Voice is not a provider: the call is funded by its own row, and the
	     workers it dispatches can run on any leg. -->
	<SettingRow label="Voice calls" hint={voiceHint}>
		<ModelPicker
			label="Voice calls"
			value={voice}
			allowEmpty
			emptyLabel={followed ? `Same as this agent (${modelLabel(followed)})` : 'Same as this agent'}
			extraOptions={[{ value: VOICE_OFF, label: 'Not in voice calls' }]}
			allowCustom={false}
			onSelect={(value) => setProviderModel(VOICE_PROVIDER_KEY, value)}
		/>
	</SettingRow>
{/snippet}

{#if defaultError}
	<InlineBanner>{defaultError}</InlineBanner>
{/if}

{#if subagentDefault === undefined}
	<p class="st-note" role="status">Loading models…</p>
{:else if subagentDefault}
	{@const dm = subagentDefault.model}
	<RowGroup title="All agents">
		<SettingRow
			label="Subagent default"
			hint={dm ? 'For agents without their own model.' : 'Unpinned agents need one.'}
			expanded={changing ? changeEditor : undefined}
		>
			{#if dm}
				<span class="valtx">{modelLabel(dm)}</span>
				<span class="chip">{modelProvider(dm)}</span>
			{:else}
				<span class="valtx none">No subagent default yet</span>
			{/if}
			<button
				type="button"
				class="st-btn sm"
				class:primary={!dm && !changing}
				aria-expanded={changing}
				onclick={() => (changing = !changing)}
			>
				{changing ? 'Done' : dm ? 'Change' : 'Choose'}
			</button>
		</SettingRow>
	</RowGroup>
	{#snippet changeEditor()}
		<div class="change">
			<ModelPicker value={dm ?? ''} allowCustom={false} onSelect={(value) => void pickDefault(value)} />
		</div>
	{/snippet}

	<RowGroup title="This agent">
		<div class="tiers" role="radiogroup" aria-label="Model for this agent">
			{#each MODES as id (id)}
				{@const on = mode === id}
				<button
					type="button"
					class="tier"
					role="radio"
					data-mode={id}
					aria-checked={on}
					tabindex={on ? 0 : -1}
					onclick={() => chooseMode(id)}
					onkeydown={modeKey}
				>
					<span class="rd" aria-hidden="true"></span>
					<span class="tx">
						{#if id === 'default'}
							<span class="t">Use the subagent default</span>
							<span class="h">No setup needed.</span>
							<span class="res">{dm ? `${modelLabel(dm)} · for all agents` : 'Choose a default first.'}</span>
						{:else if id === 'single'}
							<span class="t">Use one model for this agent</span>
							<span class="h">Whichever provider calls it.</span>
							<span class="res">{(on && meanwhile) || 'Other agents keep the default.'}</span>
						{:else}
							<span class="t">Pin a model per provider</span>
							<span class="h">Advanced. Depends on the caller.</span>
							<span class="res">{(on && meanwhile) || 'Stays fixed until you change it.'}</span>
						{/if}
					</span>
				</button>
				{#if on && id === 'single'}
					<div class="pins">
						<SettingRow label="Model" hint="For work other agents hand to this one.">
							<ModelPicker
								label="Model"
								value={stored === 'single' ? providerModels[ANY_PROVIDER_KEY] : ''}
								allowCustom={false}
								onSelect={(value) => value && setAgentModel(ANY_PROVIDER_KEY, value)}
							/>
						</SettingRow>
					</div>
				{:else if on && id === 'pinned'}
					<div class="pins">{@render pickers()}</div>
				{/if}
			{/each}
		</div>
		{@render voiceRow()}
	</RowGroup>
	{#if mode === 'pinned'}
		<p class="st-note">Leave a provider empty to hide it there.</p>
	{/if}
{:else}
	<RowGroup title="Models">
		{@render pickers()}
		{@render voiceRow()}
	</RowGroup>
	<p class="st-note">Leave a provider empty to hide it there.</p>
{/if}

<style>
	.valtx {
		font-size: 13px;
		font-weight: 500;
		white-space: nowrap;
	}
	.valtx.none {
		color: var(--st-warning);
	}
	.chip {
		flex: none;
		display: inline-flex;
		align-items: center;
		gap: 3px;
		padding: 1px 7px;
		border-radius: 999px;
		font-size: 10.5px;
		font-weight: 600;
		background: var(--st-muted);
		color: var(--st-mfg);
		line-height: 1.5;
	}
	.change {
		display: flex;
		justify-content: flex-end;
	}
	.tiers > * + .tier,
	.tiers + :global(.st-row) {
		border-top: 1px solid var(--st-border);
	}
	.tier {
		display: grid;
		grid-template-columns: auto minmax(0, 1fr);
		gap: 12px;
		align-items: start;
		width: 100%;
		padding: 12px 16px;
		border: 0;
		background: none;
		text-align: left;
		color: inherit;
		transition: background 0.12s;
	}
	.tier:hover {
		background: var(--st-hover);
	}
	.tier:focus-visible {
		outline-offset: -2px;
	}
	.tier[aria-checked='true'] {
		background: color-mix(in oklch, var(--primary) 5%, transparent);
	}
	.rd {
		margin-top: 2px;
		width: 16px;
		height: 16px;
		border-radius: 50%;
		border: 1.5px solid var(--st-border-strong);
		flex: none;
	}
	.tier[aria-checked='true'] .rd {
		border: 5px solid var(--st-primary);
	}
	.tx {
		display: grid;
		gap: 1px;
		min-width: 0;
	}
	.t {
		font-size: 14px;
		font-weight: 450;
	}
	.h {
		font-size: 12.5px;
		color: var(--st-mfg);
	}
	.res {
		font-size: 11.5px;
		color: var(--st-subtle);
		margin-top: 3px;
	}
	.pins {
		border-top: 1px solid var(--st-border);
		background: color-mix(in oklch, var(--st-muted) 35%, transparent);
	}
	.pins > :global(.st-row + .st-row) {
		border-top: 1px solid var(--st-border);
	}
	.pins > :global(.st-row) {
		padding-left: 44px;
	}
	.st-note {
		margin: 8px 2px 0;
		font-size: 12.5px;
		color: var(--st-mfg);
	}
	@container (max-width: 560px) {
		.pins > :global(.st-row) {
			padding-left: 14px;
		}
		.tier {
			padding: 12px 14px;
		}
	}
	@media (prefers-reduced-motion: reduce) {
		.tier {
			transition: none;
		}
	}
</style>
