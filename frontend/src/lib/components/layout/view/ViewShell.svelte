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
On the desktop the list stands in the app's side panel, in place of the chats, and
the card belongs to the open item (mode `docked`). Pass `first` so the page opens on
an item instead of an empty card. In a window too narrow for the side panel the
list comes back into the card and the two take turns, as on the phone.
-->
<script lang="ts" module>
	// Retained destinations share the browser stack: retire the old step before
	// another destination may push its own. A pop is asynchronous.
	const detailHistory = $state({ retiring: null as string | null });
</script>
<script lang="ts">
	import { getContext, onMount, setContext, tick, untrack, type Snippet } from 'svelte';
	import { page } from '$app/state';
	import { platform } from '$lib/stores/platform.svelte';
	import { appHistory, holdEntry } from '$lib/navigation/app-history.svelte';
	import { panesStack, sidePanel } from '$lib/stores/view-panel.svelte';
	import { play } from '$lib/motion/move';
	import { springs } from '$lib/motion/spring';
	import { FEATURE_PANEL_CONTEXT, type FeaturePanelContext } from '../feature-panel-context';
	import { VIEW_LAYOUT_CONTEXT, type ViewLayout, type ViewMode } from './view-layout';
	import { listPlace, openFromList, returnToList } from './page-motion';
	import '../../settings/shell/settings.css';
	import './page.css';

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
		/** The list always stands beside the detail where there is room: it is never a page of its own. */
		beside?: boolean;
		/** On a `beside` page: something took the place of what the list chose (a file, of its folder), and Back leaves that first. */
		itemOpen?: boolean;
		/** Optional observation, e.g. a page that auto-selects its first item only on desktop. */
		stacked?: boolean;
		/** Identity of the open item. The detail keeps scrolling on its own beside the
		 *  list, so when this changes the new item opens at its top. */
		detailKey?: unknown;
		/** Opens the item a page starts on (the last one open, else the first); null while there is none.
		 *  Called while the list is in the side panel and the card has nothing in it. */
		first?: (() => void) | null;
	}
	let { panel, main, label, detailOpen = false, onBack, manageHistory = true, inheritScope = false, nestedPanes = false, contentFirst = false, beside = false, itemOpen = false,
		stacked = $bindable(false), detailKey, first = null }: Props = $props();
	const feature = getContext<FeaturePanelContext | undefined>(FEATURE_PANEL_CONTEXT);
	const active = $derived(feature?.active ?? true);
	const historyKey = $props.id();
	let width = $state(0);
	let mainSlot: HTMLElement | undefined = $state();
	let lastKey: unknown;
	let keyed = false;
	$effect(() => {
		const key = detailKey;
		if (keyed && key !== lastKey) {
			mainSlot?.scrollTo?.({ top: 0 });
			if (untrack(() => docks)) play(mainSlot, [{ opacity: 0, transform: 'translateY(8px)' }, { opacity: 1, transform: 'none' }], { spring: springs.quick });
		}
		lastKey = key;
		keyed = true;
	});
	onMount(() => {
		const measure = () => { width = window.innerWidth; };
		measure();
		window.addEventListener('resize', measure);
		return () => window.removeEventListener('resize', measure);
	});
	const docks = $derived(!platform.isMobile && !!sidePanel.list);
	$effect(() => { stacked = !docks && panesStack(width); });

	let shell: HTMLElement | undefined = $state();
	let listEl: HTMLElement | undefined = $state();
	// The list goes to the side panel and stays there while the page is kept
	// alive: moving it back and forth would lose where it was scrolled.
	$effect.pre(() => {
		const host = sidePanel.list, list = listEl, home = shell;
		if (platform.isMobile || !host || !list || !home) return;
		host.append(list);
		return () => home.prepend(list);
	});
	$effect(() => {
		const open = first;
		if (docks && active && !detailOpen && open) untrack(open);
	});
	/** How the desktop page is laid out; null on the phone, whose two panes take turns. */
	const mode = $derived<ViewMode | null>(platform.isMobile ? null
		: docks ? 'docked'
		: contentFirst ? 'page'
		: stacked ? (detailOpen ? 'item' : 'index')
		: detailOpen || beside ? 'split' : 'index');
	setContext<ViewLayout>(VIEW_LAYOUT_CONTEXT, {
		get mode() { return mode; },
		get back() { return beside || docks ? null : back; }
	});

	// Opening an item: its name flies from the row to the title and the list
	// closes up beside it. Back: the title returns to its row, in the same place
	// in the list. The layout never waits for either.
	/** The row that was just pressed; an item opened any other way does not fly. */
	let pressed: HTMLElement | null = null;
	let listTop = 0;
	let lastMode: ViewMode | null | undefined;
	function notePress(event: MouseEvent) {
		pressed = (event.target as Element).closest<HTMLElement>('[data-settings-item]');
		setTimeout(() => { pressed = null; }, 600);
	}
	$effect.pre(() => {
		const now = mode;
		untrack(() => {
			const was = lastMode;
			lastMode = now;
			if (!shell || !was || !now || was === now || !active || was === 'docked' || now === 'docked') return;
			const place = listPlace(shell);
			if (was === 'index') {
				listTop = place.top;
				const row = pressed;
				const title = openFromList(shell, place, row);
				if (row) void tick().then(() => {
					if (mainSlot?.contains(document.activeElement)) return;
					// Never into a title that is a field (a note's): the next key would edit it.
					const name = title();
					(name?.matches('input, textarea') ? mainSlot : name)?.focus({ preventScroll: true });
				});
			} else if (now === 'index') {
				const held = shell.contains(document.activeElement) || document.activeElement === document.body;
				const row = returnToList(shell, place, listTop);
				void tick().then(() => { if (held) row()?.focus({ preventScroll: true }); });
			}
		});
	});

	/** An open item is a step of its own, and Back returns to the list: not where the list is there all the time. */
	const steps = $derived(!contentFirst && ((detailOpen && (stacked || !(beside || docks))) || itemOpen));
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
	let itemStep = false;
	$effect(() => {
		const open = active && steps;
		const retiring = detailHistory.retiring;
		if (!manageHistory) return;
		// Leaving a retained destination must remove its invisible Back stop.
		if (!active && pushed) retire();
		// Not when the card only grew wide enough to show the list beside an open detail.
		if (active && !open && previousOpen && pushed && (itemStep || !detailOpen)) {
			pushed = false;
			letGo();
			void appHistory.back(1, ours);
		}
		previousOpen = open;
		itemStep = itemOpen;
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
				if (active && steps) onBack?.();
			}
		});
	});
	const noList = $derived(docks ? !active : mode === 'page' || (stacked && (contentFirst || detailOpen)));
	const noDetail = $derived(mode === 'index' || (stacked && !contentFirst && !detailOpen));
	function back() {
		if (manageHistory && pushed) {
			void appHistory.back(1);
			return;
		}
		onBack?.();
	}
</script>

<div bind:this={shell} class="view-shell" class:settings-shell={!inheritScope} data-view-shell={label} data-mode={mode ?? undefined} data-stacked={stacked ? '' : undefined}
	data-content-first={contentFirst || undefined}
	data-pane={stacked ? (contentFirst || detailOpen ? 'detail' : 'panel') : undefined}>
	<!-- svelte-ignore a11y_no_static_element_interactions, a11y_click_events_have_key_events -->
	<div class="inline-panel" class:docked={docks} bind:this={listEl} hidden={noList} inert={noList} onclickcapture={notePress}>
		{@render panel()}
	</div>
	<section class="view-main-slot st-scroll" class:settings-viewport={nestedPanes} class:st-dpane={!nestedPanes} aria-label="Details" tabindex="-1" bind:this={mainSlot} hidden={noDetail} inert={noDetail}>
		<div class="view-titlebar" aria-hidden="true"></div>
		{@render main(back)}
	</section>
</div>

<style>
	.view-shell { display: grid; grid-template-columns: clamp(248px, 28%, 300px) minmax(0, 1fr); height: 100%; min-height: 0; min-width: 0; }
	.view-shell[data-stacked], .view-shell:is([data-mode='index'], [data-mode='page'], [data-mode='docked']) { grid-template-columns: minmax(0, 1fr); }
	/* --shell-top: the hidden side panel's control floats over the page's top left. */
	.inline-panel { box-sizing: border-box; min-height: 0; min-width: 0; padding-top: var(--shell-top, 0px); border-right: 1px solid var(--border); }
	.inline-panel.docked { height: 100%; padding-top: 0; border-right: 0; }
	.view-main-slot { outline: none; position: relative; display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: auto; scrollbar-gutter: stable both-edges; container: st-detail / inline-size; }
	/* One stable, invisible window-drag band, including when no object is
	   selected. Sticky so it stays at the top while the detail scrolls; the
	   negative margin keeps it out of layout. It precedes the controls in
	   document order so their Electron no-drag regions win. */
	.view-titlebar { position: sticky; top: 0; flex: none; height: var(--titlebar-height, 52px); margin-bottom: calc(-1 * var(--titlebar-height, 52px)); pointer-events: none; }
	.view-shell[data-stacked] .view-titlebar { display: none; }
	.inline-panel[hidden], .view-main-slot[hidden] { display: none; }
	.view-shell:is([data-stacked], [data-mode='index']) .inline-panel { border-right-width: 0; /* Its colour stays, or the line would fade in from the text's. */ }
	.view-shell[data-stacked] .view-main-slot { box-sizing: border-box; padding-top: var(--shell-top, 0px); scrollbar-gutter: auto; }
	.view-shell:is([data-mode='page'], [data-mode='docked']) .view-main-slot { box-sizing: border-box; padding-top: var(--shell-top, 0px); }
	.view-shell[data-stacked][data-content-first] :global(.st-dtop .st-back) { display: none; }
</style>
