<script lang="ts">
	/**
	 * Settings > Memory: everything agents remember in one list, with search and
	 * filters: what you said, what an agent saved and what was learned from your
	 * chats. Three fixed items sit above it: Learning (the switch, its limit and
	 * recent passes), Built-in guidance and Memory health.
	 * Nothing here waits for an answer. What was just learned is marked New and
	 * can be undone.
	 * Each memory is edited with an explicit Save. Unsaved edits are kept when
	 * another row or page opens, and a tab close asks first.
	 */
	import { onDestroy, onMount } from 'svelte';
	import { BookOpen, Brain, GraduationCap, HeartPulse, Pin } from 'lucide-svelte';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import { FORBIDDEN_TEXT } from '$lib/settings/access.svelte';
	import CollectionPage from '../shell/CollectionPage.svelte';
	import EmptyDetail from '../shell/EmptyDetail.svelte';
	import ListItem from '../rows/ListItem.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import SelectField from '../rows/SelectField.svelte';
	import MemoryDetail from './MemoryDetail.svelte';
	import MemoryHealthDetail from './MemoryHealthDetail.svelte';
	import LearningDetail from './LearningDetail.svelte';
	import GuidanceDetail from './GuidanceDetail.svelte';
	import { LearnerModel, setupSummary } from './learner-model.svelte';
	import { memorySummary } from '../pages/memory-health';
	import { memoryHealth } from '$lib/stores/memory-health.svelte';
	import { GUIDANCE_ITEM, LEARNING_ITEM, MEMORY_HEALTH_ITEM } from '$lib/settings/entries/memory';
	import type { StatusTone } from '$lib/settings/types';
	import {
		FILTER_OPTIONS,
		NEW_MEMORY,
		acquireMemoryModel,
		memoryMeta,
		releaseMemoryModel,
		type MemoryFilter,
		type MemoryItem
	} from './memory-model.svelte';
	import '../pages/editors/editors.css';

	const CATEGORY = 'memory' as const;
	const HEALTH = MEMORY_HEALTH_ITEM;
	const model = acquireMemoryModel();
	const learner = new LearnerModel();

	onMount(() => {
		void model.load();
		void learner.load();
		// The health row reads its warning without being opened (#1042); a
		// request already on its way (the detail pane's) is shared.
		void memoryHealth.refresh();
	});
	onDestroy(() => releaseMemoryModel(model));

	$effect(() => {
		if (!model.anyDirty) return;
		const protectDraft = (event: BeforeUnloadEvent) => {
			event.preventDefault();
			event.returnValue = '';
		};
		window.addEventListener('beforeunload', protectDraft);
		return () => window.removeEventListener('beforeunload', protectDraft);
	});

	const selected = $derived(settingsNav.selectedItem(CATEGORY));
	const known = $derived(!!selected && (selected === NEW_MEMORY || !!model.item(selected) || !!model.forms[selected]));
	const total = $derived(model.items.length);
	const count = $derived.by(() => {
		const shown = model.visible.length === total ? `${total}` : `${model.visible.length} of ${total}`;
		return model.newCount ? `${shown} · ${model.newCount} new` : shown;
	});
	const scopeOptions = $derived([{ value: '', label: 'All places' }, ...model.scopes.map((s) => ({ value: s, label: s }))]);

	const EMPTY_FILTER: Record<MemoryFilter, string> = {
		active: 'No active memories.',
		new: 'Nothing new in the last few days.',
		archived: 'No archived memories.',
		all: 'No memories yet.'
	};

	/* The health row shows the last answer the worker gave, if any; the detail
	   pane asks again when it opens. */
	const healthLoad = $derived(memoryHealth.result?.status);
	const healthData = $derived(memoryHealth.result?.status === 'ok' ? memoryHealth.result.data : null);
	/* A failed check says so on the row, as the System row did, without
	   opening the detail. */
	const healthSummary = $derived(
		healthData
			? memorySummary(healthData)
			: healthLoad === 'error'
				? 'Unavailable'
				: healthLoad === 'forbidden'
					? FORBIDDEN_TEXT
					: 'Checks itself every hour'
	);
	const healthTone = $derived<StatusTone | undefined>(
		healthData ? (healthData.state === 'healthy' ? 'ok' : 'warn') : healthLoad === 'error' ? 'off' : undefined
	);

	/* Setup is one owner policy; a failed read must not look like "off". */
	const learningSummary = $derived(
		learner.data ? setupSummary(learner.data.setup) : learner.loadError ? 'Unavailable' : 'Loading…'
	);

	const everyChatText = (m: MemoryItem) =>
		m.scope === 'global' || !m.rule ? 'Every chat is told this' : 'Every chat in this project is told this';
	const summary = (m: MemoryItem) => (model.dirty(m.id) ? 'Unsaved changes' : memoryMeta(m));
</script>

<CollectionPage
	category={CATEGORY}
	count={model.loaded ? count : undefined}
	addLabel="Add memory"
	onAdd={() => settingsNav.selectItem(NEW_MEMORY, CATEGORY)}
	filterPlaceholder="Search memories"
	filterIcon="search"
	listLabel="Saved memories"
	bind:filter={model.query}
>
	{#snippet filters()}
		<span class="mem-filters">
			<SelectField
				label="Show"
				value={model.filter}
				options={FILTER_OPTIONS}
				width={160}
				onchange={(v) => (model.filter = v as MemoryFilter)}
			/>
			{#if model.scopes.length > 1}
				<SelectField label="Where it applies" value={model.scope} options={scopeOptions} width={180} onchange={(v) => (model.scope = v)} />
			{/if}
		</span>
	{/snippet}
	{#snippet list()}
		<div class="mem-list" data-setting-anchor="memory.list">
			<div class="st-card">
				<ListItem
					id={LEARNING_ITEM}
					name="Learning"
					icon={GraduationCap}
					showIcon
					category={CATEGORY}
					summary={learningSummary}
					status={learner.data ? (learner.data.setup.enabled ? 'ok' : 'off') : undefined}
				/>
				<ListItem
					id={GUIDANCE_ITEM}
					name="Built-in guidance"
					icon={BookOpen}
					showIcon
					category={CATEGORY}
					summary="Instructions AI Shuffle ships for each model family"
				/>
				<ListItem id={HEALTH} name="Memory health" icon={HeartPulse} showIcon category={CATEGORY} summary={healthSummary} status={healthTone} />
			</div>
			{#if model.loadError}
				<InlineBanner tone="warn">
					<span role="alert">{model.loadError}</span>
					{#snippet actions()}
						<button type="button" class="st-btn sm" disabled={model.loading} onclick={() => model.load()}>Retry</button>
					{/snippet}
				</InlineBanner>
			{/if}
			{#if model.forbidden}
				<div class="st-card"><p class="st-empty">{FORBIDDEN_TEXT}</p></div>
			{:else if model.loading && !model.loaded}
				<div class="st-card"><p class="st-empty" role="status">Loading memories…</p></div>
			{:else if model.loaded}
				{#if model.shown.length}<div class="st-card">
				{#each model.shown as m (m.id)}
					<ListItem id={m.id} name={m.text} category={CATEGORY} summary={summary(m)}>
						{#snippet lead()}
							<span class="mark">
								{#if m.always || m.rule}
									<span class="glyph" title={everyChatText(m)}><Pin aria-hidden="true" /></span><span class="st-vh">{everyChatText(m)}.</span>
								{/if}
							</span>
						{/snippet}
						{#snippet badges()}
							{#if m.new}<span class="mem-new">New</span>{/if}
						{/snippet}
					</ListItem>
				{/each}
				</div>{/if}
				{#if model.hiddenCount > 0}
					<button type="button" class="st-btn mem-more" onclick={() => model.showMore()}>
						Show more ({model.hiddenCount.toLocaleString()} left)
					</button>
				{/if}
				{#if total === 0}
					<EmptyDetail icon={Brain} message="No memories yet. Agents pick things up as you work with them, and it appears here." idle />
				{:else if model.visible.length === 0}
					{#if model.narrowed}
						<EmptyDetail message="Nothing matches." actionLabel="Clear" onAction={() => model.clearSearch()} />
					{:else}
						<EmptyDetail message={EMPTY_FILTER[model.filter]} idle />
					{/if}
				{/if}
			{/if}
		</div>
	{/snippet}
	{#snippet detail()}
		{#if selected === HEALTH}
			<MemoryHealthDetail />
		{:else if selected === LEARNING_ITEM}
			<LearningDetail model={learner} listed={(id) => !!model.item(id)} />
		{:else if selected === GUIDANCE_ITEM}
			<GuidanceDetail model={learner} />
		{:else if selected && known}
			{#key selected}
				<MemoryDetail {model} id={selected} />
			{/key}
		{:else if selected && model.loaded}
			<EmptyDetail icon={Brain} title="Not found" message="This memory was deleted, or isn't on this worker." />
		{:else}
			<EmptyDetail icon={Brain} message="Select a memory to read or change it." idle />
		{/if}
	{/snippet}
</CollectionPage>

<style>
	.mem-filters {
		display: flex;
		flex-wrap: wrap;
		gap: 8px;
		margin-top: 8px;
		min-width: 0;
	}
	.mem-list :global(.st-it) {
		align-items: start;
		padding-block: 8px;
		/* Off-screen rows skip layout, which keeps long lists smooth. */
		content-visibility: auto;
		contain-intrinsic-size: auto 62px;
	}
	.mem-list :global(.st-it .nm) {
		display: -webkit-box;
		-webkit-box-orient: vertical;
		-webkit-line-clamp: 2;
		line-clamp: 2;
		white-space: normal;
		overflow: hidden;
		overflow-wrap: anywhere;
		font-weight: 400;
		line-height: 1.4;
	}
	.mem-list :global(.st-it .sm) {
		margin-top: 2px;
	}
	.mark {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		width: 14px;
		height: 19px;
		color: var(--st-subtle);
	}
	/* On the desktop a memory with no mark starts on the card's text edge. */
	:global(html[data-platform='desktop']) .mem-list :global(.st-it:has(.mark:empty)) {
		grid-template-columns: minmax(0, 1fr) auto;
	}
	:global(html[data-platform='desktop']) .mem-list :global(.lead:has(> .mark:empty)) {
		display: none;
	}
	.mem-list :global(.st-it > .lead) {
		min-height: 20px;
	}
	.glyph {
		display: inline-flex;
	}
	.mark :global(svg.lucide) {
		width: 13px;
		height: 13px;
	}
	.mem-new {
		display: inline-flex;
		align-items: center;
		margin-left: 6px;
		padding: 0 7px;
		border-radius: 999px;
		font-size: 11px;
		font-weight: 500;
		line-height: 18px;
		white-space: nowrap;
		color: var(--st-primary);
		background: var(--st-primary-soft);
		box-shadow: inset 0 0 0 1px var(--st-primary-line);
	}
	.mem-more {
		width: 100%;
		margin-top: 8px;
		justify-content: center;
	}
</style>
