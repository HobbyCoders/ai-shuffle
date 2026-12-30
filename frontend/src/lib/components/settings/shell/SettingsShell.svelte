<script lang="ts" module>
	/** Shell width at or below which panes stack. */
	export const STACK_WIDTH = 600;
	/** Shell width at or below which the index narrows and the list is fixed. */
	export const MID_WIDTH = 900;
</script>

<script lang="ts">
	/**
	 * SettingsShell: the Settings page. A 224px index (title, search,
	 * categories) beside the content: a PreferencePage, or a CollectionPage
	 * loaded on first visit.
	 *
	 * - Deep links arrive as `initialItemId` (an encoded SettingsTarget from
	 *   `openSettings`); the shell applies it and clears the layout's one-shot
	 *   item id.
	 * - Ctrl+K focuses search while Settings is mounted and on screen (the
	 *   shell claims the key from the app's single Ctrl+K owner and releases it
	 *   on unmount); "/" does the same when focus is in Settings and not in a
	 *   field.
	 * - Stacked mode (phone app, or 600px or narrower) shows one pane at a time;
	 *   each step pushes a history entry so Android Back pops one level.
	 * - Read-only (not the owner): banner on top, controls disabled.
	 */
	import { getContext, onDestroy, tick, untrack } from 'svelte';
	import { page } from '$app/state';
	import { appHistory, leaveReloadedCovers, loadedOnCover } from '$lib/navigation/app-history.svelte';
	import { layout } from '$lib/stores/layout.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { sidePanel } from '$lib/stores/view-panel.svelte';
	import { FEATURE_PANEL_CONTEXT, type FeaturePanelContext } from '$lib/components/layout/feature-panel-context';
	import { settingsNav, decodeTarget, type SettingsHistoryState } from '$lib/settings/navigation.svelte';
	import { setSettingsAccess, settingsAccess } from '$lib/settings/access.svelte';
	import type { CategoryId } from '$lib/settings/types';
	import { saveStatus } from '$lib/settings/save-status.svelte';
	import {
		PREFERENCE_PAGES,
		isPreferenceCategory,
		loadCollection,
		loadedCollection,
		type CollectionCategory
	} from '../pages/index';
	import SettingsIndex from './SettingsIndex.svelte';
	import ViewShell from '../../layout/view/ViewShell.svelte';
	import ReadOnlyBanner from './ReadOnlyBanner.svelte';
	import './settings.css';
	import './cards.css';

	interface Props {
		/** One-shot deep link from the layout store (`encodeTarget`). */
		initialItemId?: string | null;
	}

	let { initialItemId = null }: Props = $props();

	setSettingsAccess(settingsAccess);
	const panel = getContext<FeaturePanelContext | undefined>(FEATURE_PANEL_CONTEXT);
	const active = $derived(panel?.active ?? true);

	let root: HTMLDivElement | undefined = $state();
	let width = $state(0);
	let stacked = $state(platform.isMobile);
	const mid = $derived(!stacked && width > STACK_WIDTH && width <= MID_WIDTH);
	const category = $derived(settingsNav.category);

	settingsNav.mounted += 1;
	// A stale target from an earlier visit must not fire now.
	if (!untrack(() => initialItemId)) {
		settingsNav.pendingAnchor = null;
		settingsNav.pendingItem = null;
		settingsNav.pendingOpen = null;
	}
	let seenFocus = settingsNav.focusRequest?.n ?? 0;
	onDestroy(() => {
		settingsNav.mounted -= 1;
		settingsNav.forgetPlace();
		saveStatus.reset();
	});

	// Container width drives stacked and mid layouts (narrow windows, split panes).
	$effect(() => {
		if (!root) return;
		width = root.getBoundingClientRect().width;
		if (typeof ResizeObserver === 'undefined') return;
		const ro = new ResizeObserver((entries) => {
			width = entries[0]?.contentRect.width ?? width;
		});
		ro.observe(root);
		return () => ro.disconnect();
	});

	let stackStarted = false;
	$effect(() => {
		const s = stacked;
		const onScreen = active;
		untrack(() => {
			settingsNav.stacked = s;
			if (!s) {
				stackStarted = false;
				settingsNav.depth = 0;
				return;
			}
			// Kept behind a chat or another page, Settings writes no history: its
			// steps would land on that page's entry and the address bar would name
			// Settings over it. Back on screen, the stack starts again above the
			// entry Settings opened on, so every page shown has its own entry.
			if (!onScreen) {
				stackStarted = false;
				return;
			}
			if (stackStarted) return;
			// A pending target builds every Back step from the index; otherwise
			// the page the reader was on stays open (#1043).
			stackStarted = true;
			if (initialItemId) settingsNav.resetStack('index', page.state as SettingsHistoryState);
			else if (!loadedOnCover()) settingsNav.startStack(page.state as SettingsHistoryState);
			// Reloaded under a drawer or sheet: this is that cover's entry, and
			// Settings' own is the one below it.
			else void leaveReloadedCovers().then(() => {
				if (stackStarted) settingsNav.startStack(page.state as SettingsHistoryState);
			});
		});
	});

	// The outgoing phone ViewShell pops its detail entry asynchronously. Track
	// only that marker, so our own Settings pushes do not replay the target.
	const retiringDetail = $derived((page.state as { viewPanelDetail?: string })?.viewPanelDetail);
	// Deep links (openSettings / legacy openSettingsTab).
	$effect(() => {
		const raw = initialItemId;
		if (!raw || retiringDetail) return;
		untrack(() => {
			const target = decodeTarget(raw);
			settingsNav.stacked = stacked;
			if (target) settingsNav.go(target);
			layout.clearFeatureItemId();
		});
	});

	// Android Back / browser Back while stacked.
	let firstHistory = true;
	$effect(() => {
		const state = page.state as SettingsHistoryState;
		const view = state?.settingsView;
		const depth = state?.settingsDepth;
		void view;
		void depth;
		if (firstHistory) {
			firstHistory = false;
			return;
		}
		// The app's own queued steps land on places Settings already moved to, or
		// pass through entries below it while it opens (a drawer or feature detail
		// leaving first). Following them would reset a deep link to the index.
		// Off screen, a chat entry still ends the kept stack.
		const onScreen = untrack(() => active);
		if (appHistory.busy && (onScreen || (state as { settingsOpen?: boolean } | null)?.settingsOpen)) return;
		untrack(() => settingsNav.followHistory(state, active));
	});

	// The address bar names the page on screen (`?settings=<page>[&item=<id>]`).
	// Side by side, switching pages adds no Back step: the entry gets the new
	// address instead. A phone page's own entry already carries its address.
	$effect(() => {
		if (!active || !(page.state as { settingsOpen?: boolean } | null)?.settingsOpen) return;
		void [settingsNav.stacked, settingsNav.view, settingsNav.category, settingsNav.selected[settingsNav.category]];
		untrack(() => void appHistory.readdress());
	});

	// Ctrl+K while Settings is on screen: the app's one Ctrl+K owner
	// (services/search-shortcut.ts) focuses Settings search while this holds.
	$effect(() => {
		if (!active) return;
		return settingsNav.claimSearchShortcut();
	});

	// The search is in the index, which the side panel may hold hidden: bring that out.
	let seenSearch = settingsNav.searchFocusRequest;
	$effect(() => {
		const n = settingsNav.searchFocusRequest;
		if (n === seenSearch) return;
		seenSearch = n;
		if (active && sidePanel.list) untrack(() => layout.setSidebarCollapsed(false));
	});

	function onkeydown(event: KeyboardEvent) {
		if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey || event.defaultPrevented) return;
		const t = event.target as HTMLElement | null;
		if (t && (t.closest('input, textarea, select, [contenteditable=""], [contenteditable="true"]') || t.isContentEditable))
			return;
		event.preventDefault();
		settingsNav.requestSearchFocus();
	}

	// Reveal a search/deep-link target once its row renders: scroll, flash, open.
	const reducedMotion = () =>
		typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

	function flash(el: Element) {
		el.classList.remove('st-flash');
		void (el as HTMLElement).offsetWidth;
		el.classList.add('st-flash');
		setTimeout(() => el.classList.remove('st-flash'), 2300);
	}

	async function reveal(selector: string, block: ScrollLogicalPosition, tries = 40): Promise<void> {
		await tick();
		const el = root?.querySelector(selector);
		if (el) {
			el.scrollIntoView?.({ block, behavior: reducedMotion() ? 'auto' : 'smooth' });
			flash(el);
			return;
		}
		if (tries > 0) setTimeout(() => void reveal(selector, block, tries - 1), 50);
	}

	$effect(() => {
		const anchor = settingsNav.pendingAnchor;
		if (!anchor) return;
		untrack(() => {
			settingsNav.consumeAnchor();
			void reveal(`[data-setting-anchor="${cssEscape(anchor)}"]`, 'center');
		});
	});

	$effect(() => {
		const item = settingsNav.pendingItem;
		if (!item) return;
		untrack(() => {
			settingsNav.consumeItem();
			void reveal(`[data-settings-item="${cssEscape(item)}"]`, 'nearest');
		});
	});

	// Focus the page or detail heading after a navigation.
	$effect(() => {
		const req = settingsNav.focusRequest;
		if (!req || req.n <= seenFocus) return;
		seenFocus = req.n;
		untrack(() => void focusHeading(req.pane, req.n, inputs));
	});

	// Keys and presses since the shell mounted. A heading that arrives late
	// must not take focus from someone who has gone on to do something else.
	let inputs = 0;
	let headingTimer: ReturnType<typeof setTimeout> | undefined;
	onDestroy(() => clearTimeout(headingTimer));

	// A first visit loads the page's code; on a slow link or a busy machine that
	// has taken over 5s, so keep looking for 15s. A newer navigation, a key or
	// a press ends it.
	async function focusHeading(pane: 'page' | 'detail', n: number, seen: number, tries = 300): Promise<void> {
		await tick();
		if (settingsNav.focusRequest?.n !== n || inputs !== seen) return;
		const el = root?.querySelector<HTMLElement>(`[data-settings-heading="${pane}"]`);
		if (el) {
			el.focus({ preventScroll: true });
			return;
		}
		// A collection may still be loading.
		clearTimeout(headingTimer);
		if (tries > 0) headingTimer = setTimeout(() => void focusHeading(pane, n, seen, tries - 1), 50);
	}

	function cssEscape(value: string): string {
		return typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(value) : value.replace(/["\\]/g, '\\$&');
	}

	// Settings categories share the one scroller (.settings-viewport), so a
	// category opens at its top, not where the previous one was left. Reopening
	// the same category from the index counts as opening it; its own list and
	// detail steps keep the offset CollectionPage gives them.
	// Turning the phone (stacked to split and back) is not opening anything.
	const shownCategory = $derived(settingsNav.view === 'index' ? null : category);
	let indexSelection = $state(0);
	let lastIndexSelection = 0;
	let lastShown: CategoryId | null | undefined;
	$effect(() => {
		const current = shownCategory;
		const selection = indexSelection;
		const changedCategory = lastShown !== undefined && current !== lastShown;
		const selectedFromIndex = selection !== lastIndexSelection;
		lastShown = current;
		lastIndexSelection = selection;
		if (current === null || (!changedCategory && !selectedFromIndex)) return;
		root?.querySelector<HTMLElement>('.settings-viewport')?.scrollTo?.({ top: 0 });
	});

	const PreferenceComponent = $derived(isPreferenceCategory(category) ? PREFERENCE_PAGES[category] : null);
	const collectionCategory = $derived(isPreferenceCategory(category) ? null : (category as CollectionCategory));
	const ReadyCollection = $derived(collectionCategory ? loadedCollection(collectionCategory) : undefined);
</script>

<svelte:window onkeydowncapture={() => inputs++} onpointerdowncapture={() => inputs++} />

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div
	class="settings-shell"
	class:awaiting-target={Boolean(initialItemId)}
	aria-busy={Boolean(initialItemId)}
	bind:this={root}
	data-stacked={stacked ? '' : undefined}
	data-mid={mid ? '' : undefined}
	data-view={stacked ? settingsNav.view : undefined}
	{onkeydown}
>
	<ViewShell label="Settings" inheritScope nestedPanes beside bind:stacked detailOpen={settingsNav.view !== 'index'}
		manageHistory={false} onBack={() => settingsNav.back()}>
		{#snippet panel()}<SettingsIndex {onkeydown} onCategorySelected={() => indexSelection++} />{/snippet}
		{#snippet main()}
	<div class="st-content">
		{#if settingsAccess.readOnly}<ReadOnlyBanner />{/if}
		{#if PreferenceComponent}
			<PreferenceComponent />
		{:else if ReadyCollection}
			<ReadyCollection />
		{:else if collectionCategory}
			{#await loadCollection(collectionCategory)}
				<div class="st-loading" aria-busy="true"></div>
			{:then Collection}
				<Collection />
			{:catch}
				<p class="st-empty" role="alert">Could not load this page. Reload to try again.</p>
			{/await}
		{/if}
	</div>
		{/snippet}
	</ViewShell>
</div>

<style>
	.settings-shell {
		display: flex;
		flex-direction: column;
		--st-page-top: 53px;
	}
	.st-loading {
		flex: 1;
	}
</style>
