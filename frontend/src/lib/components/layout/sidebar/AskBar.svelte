<script lang="ts">
	/**
	 * AskBar: the bar at the foot of the side panel, the phone's thumb bar on the
	 * desktop. The menu, the words that start a chat and search. A kept draft
	 * stays on its own page and never shows here. On a page, and in search, a way back
	 * to the chats stands before the menu and says what waits there. After the owner has dealt with a chat,
	 * a slim line above it offers the next one that needs him. The new chat page
	 * flies its words from `data-ask-words`.
	 */
	import { tick } from 'svelte';
	import { ChevronLeft, Search, X } from 'lucide-svelte';
	import StateLine from '$lib/components/ui/StateLine.svelte';
	import type { PanelBadge } from '../PanelControl.svelte';
	import MenuButton from '../places/MenuButton.svelte';

	interface Props {
		words: string;
		onAsk: () => void;
		onSearch?: () => void;
		menuOpen?: boolean;
		onMenu: (button: HTMLElement) => void;
		onMenuClose: () => void;
		/** The panel shows something else than the chats: back to them. */
		back?: { label: string; go: () => void; badge: PanelBadge | null } | null;
		searching?: boolean;
		next?: { title: string; open: () => void; dismiss: () => void } | null;
	}
	let { words, onAsk, onSearch, menuOpen = false, onMenu, onMenuClose, back = null, searching = false, next = null }: Props = $props();
	let askRef = $state<HTMLButtonElement>();
	function dismiss() {
		next?.dismiss();
		void tick().then(() => { if (!document.activeElement || document.activeElement === document.body) askRef?.focus(); });
	}
</script>

{#if next}
	<div class="next-line">
		<button type="button" class="next" data-ask-next onclick={next.open} title={next.title}>
			<span class="words">Next: {next.title}</span><b>Open</b>
		</button>
		<button type="button" class="dismiss" aria-label="Dismiss" title="Dismiss" onclick={dismiss}><X size={14} strokeWidth={2} aria-hidden="true" /></button>
	</div>
{/if}

<div class="ask-bar" data-ask-bar>
	{#if back}
		<button type="button" class="tool back" data-panel-back aria-label={back.badge?.summary ? `${back.label}, ${back.badge.summary}` : back.label} title={back.label} onclick={back.go}>
			<ChevronLeft size={21} strokeWidth={1.8} aria-hidden="true" />
			{#if back.badge?.needs}<span class="needs" aria-hidden="true">{back.badge.needs > 9 ? '9+' : back.badge.needs}</span>
			{:else if back.badge?.live}<span class="live"><StateLine state="working" /></span>
			{:else if back.badge?.fresh}<span class="fresh" aria-hidden="true"></span>{/if}
		</button>
	{/if}
	<MenuButton open={menuOpen} onOpen={onMenu} onClose={onMenuClose} />
	<button type="button" class="ask" bind:this={askRef} title="New chat" onclick={onAsk}>
		<span class="words" data-ask-words>{words}</span>
	</button>
	{#if onSearch}
		<button type="button" class="tool" class:on={searching} aria-label="Search" aria-expanded={searching} title="Search (Ctrl K)" onclick={onSearch}><Search size={18} strokeWidth={1.8} aria-hidden="true" /></button>
	{/if}
</div>

<style>
	.ask-bar {
		display: flex;
		align-items: center;
		height: 52px;
		padding: 0 5px;
		border-radius: 26px;
		background: var(--background);
		color: var(--foreground);
		box-shadow: var(--float-edge), 0 1px 3px color-mix(in oklch, black 5%, transparent);
	}
	button {
		display: inline-flex;
		align-items: center;
		height: 42px;
		padding: 0;
		border: 0;
		border-radius: 21px;
		background: none;
		color: inherit;
		font: inherit;
		cursor: pointer;
	}
	button:hover { background: var(--row-hover); }
	button:active { background: var(--row-selected); }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.tool { flex: none; justify-content: center; width: 42px; }
	.tool.on { background: var(--row-selected); }
	.back { position: relative; animation: back-in var(--dur-quick) var(--spring-quick); }
	@keyframes back-in { from { width: 0; opacity: 0; } }
	/* What waits behind it, as the hidden panel's control says it. */
	.needs { position: absolute; top: 3px; right: 2px; min-width: 15px; height: 15px; padding: 0 3px; box-sizing: border-box; border-radius: 8px; background: var(--warning); color: var(--warning-foreground); font-size: 10px; font-weight: 650; line-height: 15px; text-align: center; }
	.live { position: absolute; bottom: 2px; left: 8px; height: 14px; line-height: 0; transform: scale(0.65); }
	.back:has(.live) > :global(svg) { transform: translateY(-4px); }
	.fresh { position: absolute; top: 8px; right: 8px; width: 7px; height: 7px; border-radius: 50%; background: var(--primary); }
	.ask { flex: 1; min-width: 0; gap: 12px; padding: 0 10px; font-size: 16px; text-align: left; }
	.words { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted-foreground); }
	.next .words { color: var(--foreground); }
	/* Comes up out of the bar it belongs to. */
	.next-line { display: flex; align-items: center; gap: 2px; margin-bottom: 6px; padding-left: 5px; color: var(--foreground); animation: next-in var(--dur-quick) var(--spring-quick); }
	.next-line button { height: 32px; border-radius: 16px; }
	.next { flex: 1; min-width: 0; gap: 12px; padding: 0 10px; font-size: 14px; text-align: left; }
	.next b { flex: none; font-weight: 600; }
	.dismiss { flex: none; justify-content: center; width: 32px; margin-right: 5px; color: var(--muted-foreground); }
	@keyframes next-in { from { opacity: 0; transform: translateY(10px); } }
	@media (prefers-reduced-motion: reduce) { .next-line, .back { animation: none; } }
</style>
