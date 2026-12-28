<script lang="ts" module>
	/**
	 * Up/Down between list rows. Any focusable element in a collection list can
	 * join by carrying `data-settings-nav-item` (ListItem does).
	 */
	export function moveListFocus(event: KeyboardEvent): void {
		if (event.altKey || (event.key !== 'ArrowDown' && event.key !== 'ArrowUp')) return;
		const from = event.currentTarget as HTMLElement;
		const scope = from.closest('[data-settings-list]') ?? from.parentElement;
		if (!scope) return;
		const all = Array.from(scope.querySelectorAll<HTMLElement>('[data-settings-nav-item]')).filter(
			(el) => el === from || (!el.hasAttribute('disabled') && !el.closest('[hidden]'))
		);
		const next = all[all.indexOf(from) + (event.key === 'ArrowDown' ? 1 : -1)];
		if (next) {
			event.preventDefault();
			next.focus();
		}
	}
</script>

<script lang="ts">
	/**
	 * ListItem: one object in a collection list. Tile with status dot, name,
	 * one-line summary, optional meta on the right. Selection comes from the
	 * navigation store unless `selected`/`onselect` are given.
	 */
	import type { Snippet } from 'svelte';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import type { SettingsIcon } from '$lib/settings/categories';
	import type { CategoryId, StatusTone } from '$lib/settings/types';
	import { platform } from '$lib/stores/platform.svelte';
	import { ChevronRight, Pin } from 'lucide-svelte';
	import StatusDot from './StatusDot.svelte';
	import Tile from './Tile.svelte';
	import StateLine, { type LineState } from '$lib/components/ui/StateLine.svelte';

	interface Props {
		id: string;
		name: string;
		/** Preserve a collection row's existing accessible action name. */
		ariaLabel?: string;
		summary?: string;
		meta?: string;
		/** Desktop pages: how the item stands, as the chats' own mark. */
		mark?: LineState;
		/** Desktop pages: one true line about it, in the page's middle column. */
		note?: string;
		/** The note is the news: it is written in full ink. */
		noteStrong?: boolean;
		icon?: SettingsIcon;
		/** Opt in only when the icon carries information; custom marks use lead. Pinned notes keep their mark automatically. */
		showIcon?: boolean;
		status?: StatusTone;
		/** Defaults to the current category. */
		category?: CategoryId;
		selected?: boolean;
		onselect?: (id: string) => void;
		/** Monospace name (log messages, ids). */
		mono?: boolean;
		/** `log`: a bare status dot instead of a tile, tighter row. `pinned`: tinted, outlined row (a pinned item such as the personal assistant). `value`: a 56px settings row, name left, summary right, then a chevron. */
		variant?: 'default' | 'log' | 'pinned' | 'value' | 'plain' | 'card';
		/** Replaces the tile. */
		lead?: Snippet;
		/** Chips after the name (Draft, Modified). */
		badges?: Snippet;
	}

	let {
		id,
		name,
		ariaLabel,
		summary,
		meta,
		mark,
		note,
		noteStrong = false,
		icon,
		showIcon = false,
		status,
		category,
		selected,
		onselect,
		mono = false,
		variant = 'default',
		lead,
		badges
	}: Props = $props();

	const meaningfulIcon = $derived(showIcon || icon === Pin);
	const desk = platform.isDesktop;
	const hasLead = $derived((desk && !!mark) || !!lead || variant === 'log' || (variant !== 'plain' && (meaningfulIcon || !!status)));
	const cat = $derived(category ?? settingsNav.category);
	const isSelected = $derived(selected ?? settingsNav.selectedItem(cat) === id);

	function select() {
		if (onselect) onselect(id);
		else settingsNav.selectItem(id, cat);
	}
</script>

<button
	type="button"
	class="st-it"
	class:log={variant === 'log'}
	class:pinned={variant === 'pinned'}
	class:value={variant === 'value'}
	class:card={variant === 'card'}
	class:plain={variant === 'plain'}
	class:navigation={variant === 'plain'}
	class:has-lead={hasLead}
	class:marked={desk && !!mark}
	aria-current={isSelected ? 'true' : undefined}
	aria-label={ariaLabel}
	data-settings-item={id}
	data-settings-nav-item
	onclick={select}
	onkeydown={moveListFocus}
>
	{#if variant === 'value'}
		<span class="nm">{name}</span>
		<span class="vl">{#if status}<StatusDot tone={status} />{/if}<span class="vt">{summary}</span></span>
		<ChevronRight class="chev" aria-hidden="true" />
	{:else}
	{#if hasLead}
		<span class="lead">
			{#if desk && mark}
				<StateLine state={mark} />
			{:else if lead}
				{@render lead()}
			{:else if variant === 'log'}
				<StatusDot tone={status ?? 'off'} />
			{:else if meaningfulIcon}
				<Tile {icon} {status} ring={isSelected ? 'accent' : 'bg'} />
			{:else}
				<StatusDot tone={status ?? 'off'} />
			{/if}
		</span>
	{/if}
	<span class="tx">
		{#if badges}
			<span class="nml"><span class="nm" class:st-mono={mono}>{name}</span>{@render badges()}</span>
		{:else}
			<span class="nm" class:st-mono={mono}>{name}</span>
		{/if}
		{#if summary}<span class="sm">{summary}</span>{/if}
	</span>
	{#if desk && note}<span class="note" class:strong={noteStrong}>{note}</span>{/if}
	<span class="trailing">{#if meta}<span class="meta">{meta}</span>{/if}{#if variant === 'card'}<ChevronRight class="chev" aria-hidden="true" />{/if}</span>
	<!-- Drawn only in a grouped page list (mobile.css, .list-group). -->
	{#if platform.isMobile && variant !== 'card'}<ChevronRight class="go" aria-hidden="true" />{/if}
	{/if}
</button>

<style>
	.st-it {
		position: relative;
		display: grid;
		grid-template-columns: minmax(0, 1fr) auto;
		align-items: center;
		gap: 10px;
		min-height: 48px;
		width: 100%;
		padding: 6px 10px 6px 12px;
		border: 0;
		border-radius: var(--st-radius-md);
		background: none;
		text-align: left;
		color: inherit;
	}
	.st-it:hover {
		background: var(--st-hover);
	}
	.st-it[aria-current='true'] {
		background: var(--st-accent);
	}
	.st-it:focus-visible {
		outline-offset: -2px;
	}
	.st-it.has-lead { grid-template-columns: auto minmax(0, 1fr) auto; }
	.lead { display: flex; align-items: center; justify-content: center; min-width: 0; }
	/* A list panel's rows share the Chats session row grid (SessionCard .scard):
	   an 8px inset, a 16px leading slot that is always reserved, then a 6px gap,
	   so every panel's titles start on the Chats title x. The pin or status dot
	   sits centred in the slot; a row with no marker leaves it empty. On a
	   phone the slot starts on the 16px page gutter, so the row reaches 8px into
	   the gutter and pads back by the same 8px: the highlight gets the desktop
	   inset round its marker and trailing text, and the title x does not move. */
	:global(.view-panel) .st-it:not(.value):not(.card) {
		grid-template-columns: 16px minmax(0, 1fr) auto;
		column-gap: 6px;
	}
	:global(.view-panel) .st-it:not(.value):not(.card) > .tx { grid-column: 2; }
	:global(.view-panel) .st-it:not(.value):not(.card) > .trailing { margin-left: 4px; }
	:global(.view-panel) .st-it:not(.value):not(.card) > .trailing:empty { margin-left: 0; }
	:global(.view-panel) .st-it .lead { width: 16px; overflow: visible; }
	@media (min-width: 601px) {
		:global(.view-panel:not(.native)) .st-it:not(.value):not(.card) { padding-left: 8px; }
	}
	@media (max-width: 600px) {
		:global(.view-panel) .st-it:not(.value):not(.card) {
			width: calc(100% + 16px);
			margin-inline: -8px;
			padding-inline: 8px 10px;
		}
	}
	.st-it.navigation { min-height: 34px; padding-block: 4px; }
	.st-it.navigation .nm { font-size: 13px; }
	.st-it:active:not(:disabled) { background: var(--st-accent); }
	.st-it:disabled { opacity: .45; cursor: not-allowed; }
	@media (max-width: 600px), (pointer: coarse) { .st-it.navigation { min-height: 44px; } }
	.st-it.log:not(.navigation) { min-height: 48px; }
	/* Opt-in settings collection row: same inset, divider and rhythm as value rows. */
	.st-it.card { min-height: 56px; padding: 10px 16px; border-radius: 0; }
	.st-it.card + :global(.st-it.card) { border-top: 1px solid var(--st-border); }
	.st-it.card .nm { font-size: 14px; }
	.st-it.card .sm { font-size: 13px; }
	.st-it.card .trailing { display: flex; align-items: center; gap: 12px; }
	.st-it.card :global(.chev) { width: 16px; height: 16px; color: var(--st-subtle); }
	.st-it.value {
		grid-template-columns: minmax(auto, 40%) minmax(0, 1fr) 16px;
		gap: 12px;
		min-height: 56px;
		padding: 6px 16px;
		border-radius: 0;
	}
	.st-it.value:first-child {
		border-radius: var(--st-radius-lg) var(--st-radius-lg) 0 0;
	}
	.st-it.value:last-child {
		border-radius: 0 0 var(--st-radius-lg) var(--st-radius-lg);
	}
	.st-it.value:only-child {
		border-radius: var(--st-radius-lg);
	}
	.st-it.value + :global(.st-it.value) {
		border-top: 1px solid var(--st-border);
	}
	.vl {
		display: flex;
		align-items: center;
		justify-content: flex-end;
		gap: 7px;
		min-width: 0;
		font-size: 13px;
		color: var(--st-mfg);
	}
	.vt {
		min-width: 0;
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.st-it.value :global(.chev) {
		width: 16px;
		height: 16px;
		color: var(--st-subtle);
	}
	.st-it.pinned {
		border: 1px solid var(--st-primary-line);
		background: var(--st-primary-soft);
	}
	.st-it.pinned[aria-current='true'] {
		background: color-mix(in oklab, var(--st-primary) 20%, var(--st-accent));
	}
	.st-it.pinned .meta {
		color: var(--st-mfg);
	}
	/* ---- desktop pages (ViewPanel .index): a mark, a name with its detail, how it stands, when ---- */
	.note { display: none; }
	:global(.view-panel.index) .st-it:not(.value):not(.card):not(.navigation) {
		box-sizing: border-box;
		grid-template-columns: minmax(180px, 34%) minmax(0, 1fr) auto;
		column-gap: 28px;
		width: calc(100% + 32px);
		min-height: 66px;
		margin-inline: -16px;
		padding: 8px 16px;
		border-radius: var(--radius-card, 12px);
	}
	:global(.view-panel.index) .st-it.has-lead:not(.value):not(.card):not(.navigation) { grid-template-columns: 26px minmax(180px, 34%) minmax(0, 1fr) auto; column-gap: 14px; }
	:global(.view-panel.index) .st-it:not(.value):not(.card):not(.navigation) > :is(.lead, .tx, .trailing) { grid-column: auto; margin-left: 0; }
	:global(.view-panel.index) .st-it.has-lead > .note { padding-left: 14px; }
	:global(.view-panel.index) .st-it .lead { width: 26px; justify-content: flex-start; }
	:global(.view-panel.index) .st-it > .trailing { grid-column: -2; }
	:global(.view-panel.index) .st-it > .tx:nth-last-child(2) { grid-column-end: -2; }
	:global(.view-panel.index) .st-it:not(.navigation) .nm { font-size: 17px; font-weight: 600; line-height: 24px; letter-spacing: -0.014em; }
	:global(.view-panel.index) .st-it:not(.navigation) .sm { font-size: 14px; line-height: 20px; }
	:global(.view-panel.index) .note { display: block; font-size: 15px; line-height: 22px; color: var(--st-mfg); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	:global(.view-panel.index) .note.strong { color: var(--st-fg); }
	:global(.view-panel.index) .st-it .meta { font-size: 14px; color: var(--st-mfg); }
	@container view-panel (max-width: 640px) {
		:global(.view-panel.index) .st-it:not(.value):not(.card):not(.navigation) { grid-template-columns: minmax(0, 1fr) auto; }
		:global(.view-panel.index) .st-it.has-lead:not(.value):not(.card):not(.navigation) { grid-template-columns: 26px minmax(0, 1fr) auto; }
		/* The note takes the detail's place under the name. */
		:global(.view-panel.index) .st-it > .note { grid-row: 2; grid-column: 1 / -2; }
		:global(.view-panel.index) .st-it.has-lead > .note { grid-column: 2 / -2; padding-left: 0; }
		:global(.view-panel.index) .st-it:has(> .note) .sm { display: none; }
	}
	/* The slim column beside an open item. */
	:global(.view-panel.slim) .st-it:not(.value):not(.card):not(.navigation) { grid-template-columns: minmax(0, 1fr) auto; column-gap: 10px; min-height: 54px; padding: 7px 12px; border-radius: 12px; }
	:global(.view-panel.slim) .st-it.has-lead:not(.value):not(.card):not(.navigation) { grid-template-columns: 26px minmax(0, 1fr) auto; }
	:global(.view-panel.slim) .st-it:not(.value):not(.card) > .tx { grid-column: auto; }
	:global(.view-panel.slim) .st-it.navigation:not(.value):not(.card) { grid-template-columns: minmax(0, 1fr) auto; padding-inline: 12px; border-radius: 10px; }
	:global(.view-panel.slim) .st-it .lead { width: 26px; justify-content: flex-start; }
	:global(.view-panel.slim) .st-it:not(.navigation) .nm { font-size: 14px; line-height: 20px; }
	:global(.view-panel.slim) .st-it:not(.navigation) .sm { font-size: 13px; line-height: 18px; }
	.st-it :global(.go) { display: none; }
	.nml {
		display: flex;
		align-items: center;
		gap: 6px;
		min-width: 0;
	}
	.tx {
		min-width: 0;
		display: grid;
	}
	.nm {
		font-size: 13.5px;
		font-weight: 500;
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	@media (max-width: 600px) { .st-it:not(.value):not(.card) { padding-inline: 0; } .st-it.card .nm { font-size: 15px; } .nm, .st-it.navigation .nm { font-size: 15px; } }
	.nm.st-mono {
		font-weight: 400;
		font-size: 12px;
	}
	.sm {
		font-size: 12px;
		color: var(--st-mfg);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.meta {
		font-size: 12px;
		color: var(--st-subtle);
		white-space: nowrap;
		font-variant-numeric: tabular-nums;
	}
</style>
