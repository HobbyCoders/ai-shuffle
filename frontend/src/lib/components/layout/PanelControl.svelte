<script lang="ts">
	/**
	 * PanelControl: all that is left of the side panel while it is hidden. It
	 * brings the panel back, says when a chat behind it needs the owner or works, and keeps
	 * the menu, a new chat and search one step away. On a page the panel behind it
	 * is that page's list, so its button says the page's name; without room for that
	 * list it holds the chats, as always. Either way the way back to the chats, with
	 * what waits there, stands before it. It floats at the card's top
	 * left; `--shell-lead` (AppLayout) keeps the page's own header clear of it.
	 */
	import { ChevronLeft, PanelLeft, Search, SquarePen } from 'lucide-svelte';
	import StateLine from '$lib/components/ui/StateLine.svelte';
	import MenuButton from './places/MenuButton.svelte';

	export interface PanelBadge { needs: number; live: boolean; fresh: boolean; summary: string }
	interface Props {
		badge?: PanelBadge | null;
		/** The page on screen, when its list is what the panel holds. */
		page?: string | null;
		/** A page is on screen: back to the chats. */
		onBack?: (() => void) | null;
		menuOpen: boolean;
		onShow: () => void;
		onMenu: (button: HTMLElement) => void;
		onMenuClose: () => void;
		onNew: () => void;
		onSearch?: () => void;
	}
	let { badge = null, page = null, onBack = null, menuOpen, onShow, onMenu, onMenuClose, onNew, onSearch }: Props = $props();
</script>

{#snippet waiting(one = false)}
	<!-- `one`: a small icon carries only what matters most. -->
	{#if badge?.live && !(one && badge.needs)}<span class="live"><StateLine state="working" /></span>{/if}
	{#if badge?.needs}<span class="needs" aria-hidden="true">{badge.needs > 9 ? '9+' : badge.needs}</span>
	{:else if badge?.fresh && !(one && badge.live)}<span class="fresh" aria-hidden="true"></span>{/if}
{/snippet}

<div class="panel-control" role="group" aria-label="Side panel hidden" data-panel-control>
	{#if onBack}
		<button type="button" class="marked" data-panel-back aria-label={badge?.summary ? `Back to chats, ${badge.summary}` : 'Back to chats'} title="Back to chats" onclick={onBack}>
			<ChevronLeft size={18} strokeWidth={1.8} aria-hidden="true" />{@render waiting(true)}
		</button>
	{/if}
	{#if page}
		<button type="button" class="named" data-show-panel aria-label={`Show the ${page} list`} title={`Show the ${page} list`} onclick={onShow}>
			<PanelLeft size={17} strokeWidth={1.8} aria-hidden="true" /><span>{page}</span>
		</button>
	{:else}
		<button type="button" class="marked" data-show-panel aria-label={badge?.summary && !onBack ? `Show sidebar, ${badge.summary}` : 'Show sidebar'} title="Show sidebar" onclick={onShow}>
			<PanelLeft size={17} strokeWidth={1.8} aria-hidden="true" />{#if !onBack}{@render waiting()}{/if}
		</button>
	{/if}
	<MenuButton open={menuOpen} size={32} onOpen={onMenu} onClose={onMenuClose} />
	<button type="button" aria-label="New chat" title="New chat" onclick={onNew}><SquarePen size={17} strokeWidth={1.8} aria-hidden="true" /></button>
	{#if onSearch}<button type="button" aria-label="Search" title="Search (Ctrl K)" onclick={onSearch}><Search size={17} strokeWidth={1.8} aria-hidden="true" /></button>{/if}
</div>

<style>
	.panel-control {
		position: absolute;
		z-index: 40;
		display: flex;
		align-items: center;
		height: 40px;
		padding: 0 4px;
		border-radius: 20px;
		background: var(--popover);
		color: var(--muted-foreground);
		box-shadow: var(--float-edge), var(--shadow-s);
	}
	button {
		position: relative;
		display: grid;
		flex: none;
		place-items: center;
		width: 32px;
		height: 32px;
		padding: 0;
		border: 0;
		border-radius: 50%;
		background: none;
		color: inherit;
		cursor: pointer;
	}
	.named { display: inline-flex; align-items: center; gap: 7px; width: auto; padding: 0 12px 0 9px; border-radius: 16px; color: var(--foreground); font: inherit; font-size: 13.5px; font-weight: 550; white-space: nowrap; }
	button:hover, .panel-control :global(.menu-button:hover) { background: var(--row-hover); color: var(--foreground); }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.needs { position: absolute; top: -3px; right: -3px; min-width: 15px; height: 15px; padding: 0 3px; box-sizing: border-box; border-radius: 8px; background: var(--warning); color: var(--warning-foreground); font-size: 10px; font-weight: 650; line-height: 15px; text-align: center; }
	/* The rows' own working mark, small, under the icon, which makes room for it. */
	.marked > :global(svg) { transition: transform var(--dur-quick) var(--spring-quick); }
	.marked:has(.live) > :global(svg) { transform: translateY(-4px) scale(0.9); }
	.live { position: absolute; bottom: -1px; left: 3px; height: 14px; line-height: 0; transform: scale(0.65); }
	@media (prefers-reduced-motion: reduce) { .marked > :global(svg) { transition: none; } }
	.fresh { position: absolute; top: 3px; right: 3px; width: 7px; height: 7px; border-radius: 50%; background: var(--primary); }
</style>
