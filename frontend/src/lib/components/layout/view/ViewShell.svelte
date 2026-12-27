<!--
Usage (all kit components export from $lib/components/layout/view):
<script lang="ts">
  import { ViewShell, ViewPanel, ViewMain, PanelIconButton, ListItem, DetailPane, EmptyDetail } from '$lib/components/layout/view';
  import { Plus } from 'lucide-svelte';
  let selected = $state(false);
</script>
<ViewShell label="Notes" detailOpen={selected} onBack={() => selected = false}>
  {#snippet panel()}
    <ViewPanel title="Notes">
      {#snippet actions()}<PanelIconButton label="New note" icon={Plus} onclick={() => selected = true} />{/snippet}
      <ListItem id="one" name="A note" selected={selected} onselect={() => selected = true} />
    </ViewPanel>
  {/snippet}
  {#snippet main(back)}
    {#if selected}
      <DetailPane name="A note" onBack={back}><p>Note content.</p></DetailPane>
    {:else}
      <ViewMain width="reading"><EmptyDetail title="Pick a note" message="Choose one from the list.">
        <button class="st-btn primary" onclick={() => selected = true}>New note</button>
      </EmptyDetail></ViewMain>
    {/if}
  {/snippet}
</ViewShell>
Pass main's `back` to DetailPane's onBack (or your detail's back control).
Keep detailOpen true when an item is selected; Shell owns phone push/pop history.
The list is a column at the left of the page's own card, beside the detail. In a
narrow card (stores/view-panel) and on the phone the two take turns.
-->
<script lang="ts" module>
	// Retained destinations share the browser stack: retire the old step before
	// another destination may push its own. A pop is asynchronous.
	const detailHistory = $state({ retiring: null as string | null });
</script>
<script lang="ts">
	import { getContext, onMount, tick, untrack, type Snippet } from 'svelte';
	import { page } from '$app/state';
	import { appHistory, holdEntry } from '$lib/navigation/app-history.svelte';
	import { panesStack } from '$lib/stores/view-panel.svelte';
	import { FEATURE_PANEL_CONTEXT, type FeaturePanelContext } from '../feature-panel-context';
	import '../../settings/shell/settings.css';

	interface Props {
		panel: Snippet;
		main: Snippet<[back: () => void]>;
		label: string;
		detailOpen?: boolean;
		onBack?: () => void;
		/** Settings already owns its multi-level history; other pages leave this on. */
		manageHistory?: boolean;
		/** Existing Settings/Agents provide their own stacked token scope. */
		inheritScope?: boolean;
		/** Legacy Settings owns inner page/detail panes; its outer slot is not a detail pane. */
		nestedPanes?: boolean;
		/** Content-first data destinations keep their main visible on phones, without a detail Back step. */
		contentFirst?: boolean;
		/** Optional observation, e.g. a page that auto-selects its first item only on desktop. */
		stacked?: boolean;
		/** Identity of the open item. The detail keeps scrolling on its own beside the
		 *  list, so when this changes the new item opens at its top. */
		detailKey?: unknown;
	}
	let { panel, main, label, detailOpen = false, onBack, manageHistory = true, inheritScope = false, nestedPanes = false, contentFirst = false,
		stacked = $bindable(false), detailKey }: Props = $props();
	const feature = getContext<FeaturePanelContext | undefined>(FEATURE_PANEL_CONTEXT);
	const active = $derived(feature?.active ?? true);
	const historyKey = $props.id();
	let width = $state(0);
	let mainSlot: HTMLElement | undefined = $state();
	let lastKey: unknown;
	let keyed = false;
	$effect(() => {
		const key = detailKey;
		if (keyed && key !== lastKey) mainSlot?.scrollTo?.({ top: 0 });
		lastKey = key;
		keyed = true;
	});
	onMount(() => {
		const measure = () => { width = window.innerWidth; };
		measure();
		window.addEventListener('resize', measure);
		return () => window.removeEventListener('resize', measure);
	});
	$effect(() => { stacked = panesStack(width); });

	let pushed = false;
	/** Releases this detail's entry from the navigations that must leave it first. */
	let releaseEntry: (() => void) | null = null;
	function letGo() {
		releaseEntry?.();
		releaseEntry = null;
	}
	const ours = (state: unknown) => (state as { viewPanelDetail?: string } | undefined)?.viewPanelDetail === historyKey;
	/** Pop this detail's own entry when it is the one on top (leaving, or a navigation away). */
	function retire() {
		pushed = false;
		letGo();
		if (untrack(() => ours(page.state))) {
			detailHistory.retiring = historyKey;
			void appHistory.back(1, ours);
		}
	}
	onMount(() => letGo);
	let previousOpen = false;
	$effect(() => {
		const open = active && stacked && detailOpen && !contentFirst;
		const retiring = detailHistory.retiring;
		if (!manageHistory) return;
		// Leaving a retained destination must remove its invisible Back stop.
		if (!active && pushed) retire();
		if (active && stacked && !detailOpen && previousOpen && pushed) {
			pushed = false;
			letGo();
			void appHistory.back(1, ours);
		}
		previousOpen = open;
		if (open && !pushed && !retiring) {
			let cancelled = false;
			// Let every retained destination retire first, irrespective of effect order.
			void tick().then(() => {
				if (cancelled || detailHistory.retiring) return;
				pushed = true;
				void appHistory.push((current) => (ours(current) ? null : { ...current, viewPanelDetail: historyKey }), undefined, { cover: true })
					.then((ok) => {
						const landed = ours(page.state);
						// No entry (no router: early boot, tests): the in-page back takes over.
						if (!ok && !landed) pushed = false;
						// A navigation (Settings, a chat) pops it before adding its own.
						else if (pushed && landed && !releaseEntry) releaseEntry = holdEntry(retire);
					});
			});
			return () => { cancelled = true; };
		}
	});
	let firstHistory = true;
	$effect(() => {
		const entry = (page.state as { viewPanelDetail?: string } | undefined)?.viewPanelDetail;
		if (detailHistory.retiring && entry !== detailHistory.retiring) detailHistory.retiring = null;
		if (firstHistory) { firstHistory = false; return; }
		untrack(() => {
			if (manageHistory && pushed && entry !== historyKey) {
				// A pop while wide/off screen still releases our step; it must not block
				// a fresh claim the next time this selected detail becomes stacked.
				pushed = false;
				letGo();
				if (active && stacked) onBack?.();
			}
		});
	});
	function back() {
		if (manageHistory && stacked && pushed) {
			void appHistory.back(1);
			return;
		}
		onBack?.();
	}
</script>

<div class="view-shell" class:settings-shell={!inheritScope} data-view-shell={label} data-stacked={stacked ? '' : undefined}
	data-content-first={contentFirst || undefined}
	data-pane={stacked ? (contentFirst || detailOpen ? 'detail' : 'panel') : undefined}>
	<div class="inline-panel" hidden={stacked && (contentFirst || detailOpen)} inert={stacked && (contentFirst || detailOpen)}>
		{@render panel()}
	</div>
	<section class="view-main-slot st-scroll" class:settings-viewport={nestedPanes} class:st-dpane={!nestedPanes} aria-label="Details" bind:this={mainSlot} hidden={stacked && !contentFirst && !detailOpen} inert={stacked && !contentFirst && !detailOpen}>
		<div class="view-titlebar" aria-hidden="true"></div>
		{@render main(back)}
	</section>
</div>

<style>
	.view-shell { display: grid; grid-template-columns: clamp(248px, 32%, 320px) minmax(0, 1fr); height: 100%; min-height: 0; min-width: 0; }
	.view-shell[data-stacked] { grid-template-columns: minmax(0, 1fr); }
	/* --shell-top: the hidden side panel's control floats over the page's top left. */
	.inline-panel { box-sizing: border-box; min-height: 0; min-width: 0; padding-top: var(--shell-top, 0px); border-right: 1px solid var(--border); }
	.view-main-slot { position: relative; display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: auto; scrollbar-gutter: stable both-edges; container: st-detail / inline-size; }
	/* One stable, invisible window-drag band, including when no object is
	   selected. Sticky so it stays at the top while the detail scrolls; the
	   negative margin keeps it out of layout. It precedes the controls in
	   document order so their Electron no-drag regions win. */
	.view-titlebar { position: sticky; top: 0; flex: none; height: var(--titlebar-height, 52px); margin-bottom: calc(-1 * var(--titlebar-height, 52px)); pointer-events: none; }
	.view-shell[data-stacked] .view-titlebar { display: none; }
	.inline-panel[hidden], .view-main-slot[hidden] { display: none; }
	.view-shell[data-stacked] .inline-panel { border-right: 0; }
	.view-shell[data-stacked] .view-main-slot { box-sizing: border-box; padding-top: var(--shell-top, 0px); scrollbar-gutter: auto; }
	.view-shell[data-stacked][data-content-first] :global(.st-dtop .st-back) { display: none; }
</style>
