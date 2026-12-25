<script lang="ts">
 import EmptyDetail from '../shell/EmptyDetail.svelte';
	/**
	 * FalCatalog: every fal.ai model the catalog knows. Search across name,
	 * description, id and tags; category chips. Picking an image, video, audio
	 * or 3D generation model makes it the remembered choice for that kind; any
	 * other model is pinned for the tool fal.ai files it under (editing, image
	 * to video...). A model no tool uses, or fal cannot run, is greyed out
	 * and says why. The price is that of a run with default options.
	 */
	import { catalogStore } from '$lib/stores/catalog';
	import { CATEGORY_LABELS, type CatalogModel } from '$lib/types/ai-models';
	import RowGroup from '../rows/RowGroup.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import ModelOption from './ModelOption.svelte';
	import SearchBox from './SearchBox.svelte';
	import { GENERATION_TOOL_KIND, toolMeta } from './media-tools.svelte';
	import { KIND_LABEL, priceView } from '$lib/utils/generation-choice';
	import { getModelsState } from './tasks.svelte';
	import { onMount, untrack } from 'svelte';

	const NO_TOOL = 'No tool uses this model';
	const PAGE = 60;

	const { tools } = getModelsState();

	let query = $state('');
	let category = $state<string | null>(null);
	let shown = $state(PAGE);

	// catalogStore is a plain store; catalogVersion makes these reactive.
	const all = $derived.by(() => {
		void tools.catalogVersion;
		return catalogStore.getAll();
	});
	const categories = $derived.by(() => {
		void tools.catalogVersion;
		return catalogStore.categories;
	});
	const size = $derived.by(() => {
		void tools.catalogVersion;
		return catalogStore.catalogSize;
	});
	const loading = $derived.by(() => {
		void tools.catalogVersion;
		return catalogStore.loading;
	});
	const error = $derived.by(() => {
		void tools.catalogVersion;
		return catalogStore.error;
	});

	const pricing = $derived.by(() => {
		void tools.catalogVersion;
		return catalogStore.pricing;
	});

	const q = $derived(query.trim().toLowerCase());
	const filtered = $derived.by(() => {
		let result = all;
		if (category) result = result.filter((m) => m.category === category);
		if (q) {
			result = result.filter(
				(m) =>
					m.display_name.toLowerCase().includes(q) ||
					m.description.toLowerCase().includes(q) ||
					m.endpoint_id.toLowerCase().includes(q) ||
					m.tags.some((t) => t.toLowerCase().includes(q))
			);
		}
		return result;
	});
	const page = $derived(filtered.slice(0, shown));

	// A new filter starts from the first page again.
	$effect(() => {
		void q;
		void category;
		shown = PAGE;
	});

	// The rows on screen get their price first, and again until they have one.
	const READING_MS = 2500;
	const RETRY_MS = 30_000;
	const ASK_AT_ONCE = 500;
	const asked = new Set<string>();
	let timer: ReturnType<typeof setTimeout> | undefined;
	let asking = false;
	let left = false;
	let account = untrack(() => tools.falAccount);

	async function askPrices() {
		clearTimeout(timer);
		if (asking || left || !all.length) return;
		const ids = page.filter((m) => !asked.has(m.endpoint_id) || (!m.price && !m.unavailable))
			.map((m) => m.endpoint_id).slice(0, ASK_AT_ONCE);
		if (!ids.length && !pricing.missing) return;
		asking = true;
		const key = account;
		let wait = RETRY_MS;
		try {
			await catalogStore.readPrices(ids);
			for (const id of ids) asked.add(id);
			wait = page.some((m) => !asked.has(m.endpoint_id)) ? 1 // more rows were shown meanwhile
				: catalogStore.pricing.reading ? READING_MS : catalogStore.pricing.missing ? RETRY_MS : 0;
		} catch {
			// The list stays as it is; asked again later.
		}
		asking = false;
		if (key !== account) {
			asked.clear();
			wait = 1;
		}
		if (wait && !left) timer = setTimeout(askPrices, wait);
	}
	const pageIds = $derived(page.map((m) => m.endpoint_id).join(' '));
	$effect(() => {
		if (pageIds) untrack(() => void askPrices());
	});
	// Prices belong to the key in use: a new one, or fal.ai turned on or off, asks for every row again.
	$effect(() => {
		const now = tools.falAccount;
		if (now === account) return;
		account = now;
		asked.clear();
		untrack(() => void askPrices());
	});
	onMount(() => () => {
		left = true;
		clearTimeout(timer);
	});

	const pricingText = $derived(
		!pricing.missing
			? page.some((m) => m.price) ? 'Prices are for one run with default options.' : ''
			: pricing.reading
				? `Reading prices from fal.ai: ${pricing.missing.toLocaleString()} to go.`
				: `fal.ai has not given ${pricing.missing.toLocaleString()} prices yet. They are asked for again soon.`
	);

	function categoryLabel(value: string): string {
		return CATEGORY_LABELS[value] ?? value;
	}

	/** Its place on the right: a price, what a run usually costs, or fal's rate. */
	function rowPrice(model: CatalogModel): string | undefined {
		if (model.unavailable) return undefined;
		if (!model.price) return pricing.reading ? 'Reading price' : undefined;
		const view = priceView(model.price);
		return view.figure === 'Unknown' ? (view.rate ?? 'No price') : view.figure;
	}

	function rowBadges(model: CatalogModel): string[] {
		if (!tools.isDefault(model.endpoint_id)) return [];
		const tool = tools.toolForCatalogModel(model);
		return [tool && GENERATION_TOOL_KIND[tool.id] ? 'Remembered' : 'Pinned'];
	}

	function rowNote(model: CatalogModel): string | undefined {
		return model.unavailable ?? (tools.toolForCatalogModel(model) ? undefined : 'No tool uses this');
	}

	function rowTitle(model: CatalogModel): string {
		if (model.unavailable) return `${model.endpoint_id}: ${model.unavailable}`;
		const tool = tools.toolForCatalogModel(model);
		if (!tool) return `${model.endpoint_id}: ${NO_TOOL}`;
		const kind = GENERATION_TOOL_KIND[tool.id];
		if (kind) return `${model.endpoint_id}: remember for ${KIND_LABEL[kind].plural}`;
		return `${model.endpoint_id}: pin for ${toolMeta(tool).name.toLowerCase()}`;
	}
</script>

{#if error}
	<InlineBanner tone="warn">
		{error}
		{#snippet actions()}
			<button type="button" class="st-btn sm" onclick={() => catalogStore.load(true)}>Retry</button>
		{/snippet}
	</InlineBanner>
{/if}
<RowGroup title="Browse fal.ai" count={category || q ? `${filtered.length.toLocaleString()} shown` : undefined} bare>
	<SearchBox bind:value={query} placeholder="Search {size.toLocaleString()} models" label="Search catalog" />
	<div class="chips" role="group" aria-label="Category">
		<button type="button" class="chip" aria-pressed={category === null} onclick={() => (category = null)}>
			All {size.toLocaleString()}
		</button>
		{#each categories as cat (cat.category)}
			<button
				type="button"
				class="chip"
				aria-pressed={category === cat.category}
				onclick={() => (category = category === cat.category ? null : cat.category)}
			>
				{categoryLabel(cat.category)} {cat.count.toLocaleString()}
			</button>
		{/each}
	</div>
	{#if page.length}
		<p class="pricing" role="status">{pricingText}</p>
		<div class="st-mopts">
			{#each page as model (model.endpoint_id)}
				<ModelOption
					name={model.display_name}
					id={model.endpoint_id}
					kind={categoryLabel(model.category)}
					badges={rowBadges(model)}
					note={rowNote(model)}
					meta={rowPrice(model)}
					pressed={tools.isDefault(model.endpoint_id)}
					unusable={!!rowNote(model)}
					disabled={tools.saving !== null}
					title={rowTitle(model)}
					onpick={() => tools.selectFromCatalog(model)}
				/>
			{/each}
		</div>
		{#if filtered.length > shown}
			<button type="button" class="st-btn ghost sm more" onclick={() => (shown += PAGE)}>
				Show {Math.min(PAGE, filtered.length - shown)} more of {filtered.length.toLocaleString()}
			</button>
		{/if}
	{:else if loading}
		<p class="empty">Loading the catalog…</p>
	{:else if q || category}
		<EmptyDetail message="No models match. Clear the search or pick another category." actionLabel="Clear" onAction={() => { query = ''; category = null; }} />
	{:else}
		<p class="empty">The catalog is empty. Refresh to fetch it from fal.ai.</p>
	{/if}
</RowGroup>

<style>
	.chips {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
		margin: 10px 0 12px;
	}
	.chip {
		font-size: 12.5px;
		padding: 3px 10px;
		border-radius: 999px;
		border: 1px solid var(--st-border-strong);
		color: var(--st-mfg);
		background: none;
		font-variant-numeric: tabular-nums;
	}
	.chip:hover:not([aria-pressed='true']) {
		color: var(--st-fg);
	}
	.chip[aria-pressed='true'] {
		background: var(--st-fg);
		color: var(--st-bg);
		border-color: transparent;
	}
	.st-mopts {
		background: var(--st-card);
		border: 1px solid var(--st-border);
		border-radius: var(--st-radius);
		overflow: hidden;
	}
	.pricing {
		margin: 0 2px 8px;
		min-height: 1.5em;
		font-size: 12.5px;
		line-height: 1.5;
		color: var(--st-mfg);
		font-variant-numeric: tabular-nums;
	}
	.empty {
		margin: 0;
		padding: 16px 2px;
		font-size: 13px;
		color: var(--st-mfg);
	}
	.more {
		margin-top: 6px;
	}
</style>
