<script lang="ts">
	/**
	 * Read-only: the instructions AI Shuffle ships for each model family. They
	 * come with the app; what agents learn adds to them, never changes them.
	 */
	import { BookOpen } from 'lucide-svelte';
	import DetailPane from '../shell/DetailPane.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import type { LearnerModel } from './learner-model.svelte';

	interface Props {
		model: LearnerModel;
	}

	let { model }: Props = $props();
	const blocks = $derived(model.data?.guidance ?? []);
</script>

<DetailPane
	name="Built-in guidance"
	icon={BookOpen}
	badge="Read only"
	subtitle="Ships with AI Shuffle. Your memories add to it and never change it."
	category="memory"
	item="guidance"
	width="reading"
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
	{/snippet}
	{#snippet children()}
		{#if !blocks.length && !model.loadError}
			<p class="st-empty">{model.data ? 'No built-in guidance.' : 'Loading…'}</p>
		{/if}
		{#each blocks as b (b.title)}
			<RowGroup title={b.title}>
				<div class="lb-block">
					<p class="lb-for">For {b.families.join(', ')}</p>
					<p class="lb-body">{b.text}</p>
				</div>
			</RowGroup>
		{/each}
	{/snippet}
</DetailPane>

<style>
	.lb-block {
		padding: 12px 14px;
	}
	.lb-for {
		margin: 0 0 6px;
		font-size: 12px;
		color: var(--st-mfg);
	}
	.lb-body {
		margin: 0;
		font-size: 13px;
		line-height: 1.55;
		color: var(--st-fg);
		white-space: pre-wrap;
		overflow-wrap: anywhere;
	}
</style>
