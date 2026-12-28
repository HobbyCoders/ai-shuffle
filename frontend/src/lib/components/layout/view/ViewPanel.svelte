<script lang="ts" module>
	import type { Snippet as ActionSnippet } from 'svelte';
	/** The active native destination lends its original actions to the shell bar. */
	export const phonePanelActions = $state({ owner: null as symbol | null, label: '', visible: false, content: null as ActionSnippet | null });
</script>
<script lang="ts">
	/**
	 * A page's list (ViewShell's panel), with its own Settings token scope. On the
	 * desktop it is the page while nothing is open: a large name, one quiet line of
	 * facts, the page's main action as the one filled button, then the rows. In the
	 * app's side panel it reads like the chats there: the name, then its rows.
	 */
	import { getAllContexts, getContext, onMount, type Snippet } from 'svelte';
	import { FEATURE_PANEL_CONTEXT, type FeaturePanelContext } from '../feature-panel-context';
	import { ChevronLeft } from 'lucide-svelte';
	import { VIEW_LAYOUT_CONTEXT, type ViewLayout } from './view-layout';
	import PanelContext from './PanelContext.svelte';
	import PanelIconButton from './PanelIconButton.svelte';
	import type { SettingsIcon } from '$lib/settings/categories';
	import { platform } from '$lib/stores/platform.svelte';
	import '../../settings/shell/settings.css';
	import ListEmptyScope from '../../settings/shell/ListEmptyScope.svelte';
	interface Props {
		title: string;
		count?: string | number;
		/** Desktop: the quiet line under the page's name. Only what is true now. */
		facts?: string;
		/** The page's main action: the one filled button there, an icon button in a column or the phone's bar. */
		main?: { label: string; icon: SettingsIcon; onclick: () => void; disabled?: boolean };
		actions?: Snippet;
		search?: Snippet;
		filters?: Snippet;
		footer?: Snippet;
		children?: Snippet;
		listLabel?: string;
		loading?: boolean;
		onkeydown?: (event: KeyboardEvent) => void;
	}
	let { title, count, facts, main, actions, search, filters, footer, children, listLabel,
		loading = false, onkeydown }: Props = $props();
	const contexts = getAllContexts();
	const feature = getContext<FeaturePanelContext | undefined>(FEATURE_PANEL_CONTEXT);
	const layout = getContext<ViewLayout | undefined>(VIEW_LAYOUT_CONTEXT);
	const index = $derived(layout?.mode === 'index');
	const docked = $derived(layout?.mode === 'docked');
	const owner = Symbol('phone-panel-actions');
	let element: HTMLElement | undefined = $state();
	let visible = $state(false);
	onMount(() => {
		const update = () => { visible = !!element?.getBoundingClientRect().width && !!element?.getBoundingClientRect().height; };
		// Every supported browser has ResizeObserver; jsdom test renders do not.
		const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(update);
		observer?.observe(element!);
		update();
		return () => observer?.disconnect();
	});
	$effect(() => {
		if (feature?.active === false) return;
		phonePanelActions.owner = owner;
		phonePanelActions.label = title;
		phonePanelActions.visible = visible;
		phonePanelActions.content = nativeActions;
		return () => {
			if (phonePanelActions.owner === owner) {
				phonePanelActions.owner = null;
				phonePanelActions.label = '';
				phonePanelActions.visible = false;
				phonePanelActions.content = null;
			}
		};
	});
</script>

{#snippet nativeActions()}<PanelContext {contexts}><div class="settings-shell native-panel-actions">{@render actions?.()}{@render mainIcon()}</div></PanelContext>{/snippet}
{#snippet mainIcon()}{#if main}<PanelIconButton label={main.label} icon={main.icon} onclick={main.onclick} disabled={main.disabled} />{/if}{/snippet}
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<section bind:this={element} class="settings-shell view-panel" class:native={platform.isMobile} class:index class:docked class:slim={docked || layout?.mode === 'split'} aria-label={title} aria-busy={loading || undefined} {onkeydown}>
	<header class="panel-header">
		{#if index}
			<div class="page-name"><h1 data-page-title>{title}</h1>{#if facts !== undefined}<p>{facts}</p>{/if}</div>
		{:else if layout?.mode === 'split' && layout.back}
			<h1><button type="button" class="to-list" aria-label={`Back to the ${title} list`} onclick={layout.back}><ChevronLeft aria-hidden="true" />{title}</button></h1>
		{:else}
			<h1>{title}</h1>
			{#if count !== undefined}<span class="panel-count">{count}</span>{/if}
		{/if}
		<div class="panel-actions">
			{#if !platform.isMobile}
				{@render actions?.()}
				{#if index && main}
					<button type="button" class="st-btn primary page-main" onclick={main.onclick} disabled={main.disabled}>{main.label}</button>
				{:else}{@render mainIcon()}{/if}
			{/if}
		</div>
	</header>
	{#if search || filters}
		<div class="panel-tools">
			{#if search}<div class="panel-search">{@render search()}</div>{/if}
			{#if filters}<div class="panel-filters">{@render filters()}</div>{/if}
		</div>
	{/if}
	<div class="panel-body st-scroll" data-settings-list role="region" aria-label={listLabel ?? `${title} list`}>
		<ListEmptyScope>{@render children?.()}</ListEmptyScope>
	</div>
	{#if footer}<footer class="panel-footer">{@render footer()}</footer>{/if}
</section>

<style>
	.view-panel { display: flex; flex-direction: column; height: 100%; min-height: 0; min-width: 0; background: var(--background); color: var(--foreground); container: view-panel / inline-size; }
	.panel-header { display: flex; flex: none; align-items: center; gap: 8px; height: 52px; padding: 0 8px 0 20px; }
	h1 { margin: 0; min-width: 0; font-size: 16px; font-weight: 600; line-height: 1.5; letter-spacing: -0.005em; }
	.panel-count { font-size: 12px; color: var(--st-mfg); font-variant-numeric: tabular-nums; }
	.panel-actions { margin-left: auto; display: flex; align-items: center; gap: 2px; }
	.panel-search { flex: none; padding: 0 8px 8px; }
	.panel-filters { display: flex; flex: none; align-items: center; gap: 8px; flex-wrap: wrap; padding: 4px 8px 8px; }
	.panel-body { flex: 1; min-height: 0; overflow-y: auto; overscroll-behavior: contain; padding: 0 8px 12px; }
	.panel-body:has(:global(.st-empty-detail)) { display: flex; flex-direction: column; }
	.panel-body :global(.st-empty-detail:not(.list-hero)) { min-height: 0; flex: none; justify-content: flex-start; padding: 12px; }
	/* A phone list that is truly empty fills the space under the search field. */
	.panel-body :global(.st-empty-detail.list-hero) { flex: 1; justify-content: center; }
	@media (max-width: 600px) { .panel-body :global(.st-empty-detail:not(.list-hero)) { padding-inline: 0; } }
	.panel-filters:not(:has(*)) { display: none; }
	.view-panel:has(:global(.st-empty-detail)) .panel-search { padding-bottom: 0; }
	.view-panel:has(:global(.st-empty-detail)) .panel-filters { display: none; }
	.panel-footer { flex: none; padding: 8px; }
	/* The page itself: it scrolls as one, its rows reach 16px past its text. */
	.index { overflow-y: auto; scrollbar-gutter: stable; }
	.index > :global(*) { box-sizing: border-box; flex: none; width: 100%; max-width: calc(1180px + 2 * var(--page-inset)); margin-inline: auto; padding-inline: var(--page-inset); }
	.index { --page-inset: clamp(20px, 4.6cqi, 48px); }
	/* `.view-panel` too: over the title-bar height the desktop app gives a panel's header (app.css). */
	.view-panel.index .panel-header { height: auto; min-height: 72px; gap: 16px; padding-top: 34px; }
	.page-name { min-width: 0; }
	.page-name h1 { font-size: 40px; font-weight: 640; line-height: 50px; letter-spacing: -0.036em; overflow-wrap: anywhere; }
	.page-name p { min-height: 22px; margin: 2px 0 0; font-size: 15px; line-height: 22px; color: var(--st-mfg); }
	.index .panel-actions { gap: 8px; }
	.page-main { height: 38px; padding: 0 18px; border-radius: 19px; font-size: 14px; font-weight: 600; }
	.panel-tools { display: contents; }
	.index .panel-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding-top: 22px; }
	.index .panel-search { flex: 0 1 340px; min-width: 200px; padding: 0; }
	.index .panel-filters { flex: 0 1 auto; min-width: 0; padding: 0; }
	.index .panel-body { flex: 1 0 auto; display: block; overflow: visible; padding-top: 18px; padding-bottom: 56px; }
	.index .panel-body:has(:global(.list-hero)) { display: flex; flex-direction: column; }
	/* Search results stand in for the list: nothing of it is left to jump up the page. */
	.index .panel-body:has(:global(> nav:empty)) { display: none; }
	.index .panel-footer { padding-block: 0 32px; }
	@container view-panel (max-width: 560px) { .page-name h1 { font-size: 32px; line-height: 40px; } }
	/* The column beside an open item: its name leads back to the page. */
	.view-panel.slim .panel-header { padding-left: 8px; height: 60px; }
	.slim .panel-header h1:not(:has(button)) { padding-left: 12px; }
	/* In the side panel, on its plane: set like the chats' headline, clear of the
	   bar at the foot (Sidebar .dock), under which the rows fade out. */
	.view-panel.docked { background: none; }
	.view-panel.docked .panel-header { height: auto; min-height: 32px; margin: 20px 0 12px; padding: 0 12px 0 24px; }
	.view-panel.docked .panel-header h1:not(:has(button)) { padding: 0; font-size: 28px; line-height: 1.15; letter-spacing: -0.03em; }
	.docked .panel-count { align-self: flex-end; margin-left: 2px; font-size: 15px; line-height: 26px; }
	.docked .panel-search { padding: 0 12px 10px; }
	.docked .panel-filters { padding: 0 12px 10px; }
	.docked .panel-body { padding: 0 12px 92px; scroll-padding: 8px 0 88px; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
	.docked:has(> .panel-footer) .panel-body { padding-bottom: 12px; }
	.docked .panel-footer { padding: 8px 12px 76px; }
	.to-list { display: flex; align-items: center; gap: 4px; height: 36px; padding: 0 12px 0 8px; border: 0; border-radius: 18px; background: none; color: inherit; font: inherit; }
	.to-list :global(svg) { color: var(--st-mfg); }
	.to-list:hover { background: var(--st-hover); }
	/* The real phone shell already names the page in its app bar. Keep actions. */
	.native .panel-header { display: none; }
	.native-panel-actions { display: flex; align-items: center; gap: 2px; container: none; flex: none; width: max-content; min-width: 44px; height: auto; background: none; }
	.native h1, .native .panel-count { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
	.native .panel-search { padding-top: 12px; }
	@media (max-width: 600px) {
		.view-panel { background: var(--background); }
		.panel-header { padding-inline: 16px 8px; }
		.panel-search, .panel-filters { padding-left: 16px; padding-right: 16px; }
		.panel-body { padding-left: 16px; padding-right: 16px; }
	}
</style>
