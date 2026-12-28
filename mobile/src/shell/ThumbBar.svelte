<script lang="ts">
	/**
	 * ThumbBar - the phone's one bar at the thumb, on home and on every page.
	 *
	 * Home: the menu (places), "Ask anything" (a new chat with the keyboard up)
	 * and search. A page: Back and the menu. A chat has none, because its
	 * composer takes the place. Pressing the menu and sliding up picks a place in
	 * one movement (menu-slide). After something that can be undone the bar says
	 * so and offers Undo until the notice runs out.
	 */
	import { ChevronLeft, Search } from 'lucide-svelte';
	import { slideToPlace } from '$lib/components/layout/places/menu-slide';

	interface Props {
		onMenu: () => void;
		onMenuClose?: () => void;
		menuOpen?: boolean;
		/** Home: what "Ask anything" reads, and does. */
		ask?: { label: string; go: () => void };
		onSearch?: () => void;
		/** A page: the step back, and where it leads when that is another part of the page. */
		back?: { label?: string; go: () => void };
		notice?: { text: string; undo: () => void } | null;
	}

	let { onMenu, onMenuClose = () => {}, menuOpen = false, ask, onSearch, back, notice = null }: Props = $props();
</script>

{#snippet menu()}
	<button type="button" class="tool" aria-label="Open menu" aria-haspopup="dialog" aria-expanded={menuOpen} data-no-drawer-swipe onclick={onMenu}
		use:slideToPlace={{ open: onMenu, close: onMenuClose }}>
		<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
			<path d="M4 9h16M4 15.5h10" />
		</svg>
	</button>
{/snippet}

<div class="thumb" data-thumb-bar={ask ? 'home' : 'page'}>
	{#if notice}
		<div class="notice" role="status">
			<span>{notice.text}</span>
			<button type="button" class="undo" onclick={notice.undo}>Undo</button>
		</div>
	{:else if ask}
		{@render menu()}
		<button type="button" class="ask" onclick={ask.go}><span>{ask.label}</span></button>
		{#if onSearch}
			<button type="button" class="tool" aria-label="Search" onclick={onSearch}><Search size={22} strokeWidth={1.8} aria-hidden="true" /></button>
		{/if}
	{:else if back}
		<button type="button" class="back" aria-label={back.label ? `Back to ${back.label}` : 'Back'} onclick={back.go}>
			<ChevronLeft size={24} strokeWidth={1.8} aria-hidden="true" /><span>{back.label || 'Back'}</span>
		</button>
		{@render menu()}
	{/if}
</div>

<style>
	.thumb {
		display: flex;
		align-items: center;
		height: 56px;
		margin: 0 10px calc(10px + env(safe-area-inset-bottom, 0px));
		padding: 0 6px;
		box-sizing: border-box;
		border-radius: 28px;
		background: var(--muted);
		color: var(--foreground);
	}
	button {
		display: inline-flex;
		align-items: center;
		height: 44px;
		padding: 0;
		border: 0;
		border-radius: 22px;
		background: none;
		color: inherit;
		font: inherit;
		font-size: 17px;
		letter-spacing: -0.012em;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	button:active { background: color-mix(in oklab, currentColor 9%, transparent); }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	button[aria-haspopup] { touch-action: none; }
	.tool { flex: none; justify-content: center; width: 44px; }
	.ask { flex: 1; min-width: 0; padding: 0 8px; color: var(--muted-foreground); text-align: left; white-space: nowrap; overflow: hidden; }
	.back { flex: 1; min-width: 0; gap: 6px; padding: 0 10px; }
	.back span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.back :global(svg) { flex: none; }
	.notice { display: flex; flex: 1; align-items: center; justify-content: space-between; min-width: 0; padding-left: 14px; font-size: 17px; letter-spacing: -0.012em; }
	.notice span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.undo { flex: none; padding: 0 14px; font-weight: 600; color: color-mix(in oklab, var(--primary) 80%, var(--foreground)); }
</style>
