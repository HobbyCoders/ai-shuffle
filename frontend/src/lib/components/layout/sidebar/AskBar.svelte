<script lang="ts">
	/**
	 * AskBar: the bar at the foot of the side panel, the phone's thumb bar on the
	 * desktop. The menu, the words that start a chat (a kept draft shows there) and
	 * search. The bar never changes its job: after the owner has dealt with a chat,
	 * a slim line above it offers the next one that needs him. The new chat page
	 * flies its words from `data-ask-words`.
	 */
	import { tick } from 'svelte';
	import { Search, X } from 'lucide-svelte';
	import MenuButton from '../places/MenuButton.svelte';

	interface Props {
		words: string;
		/** The words are the owner's own unsent ones. */
		draft?: boolean;
		onAsk: () => void;
		onSearch?: () => void;
		menuOpen?: boolean;
		onMenu: (button: HTMLElement) => void;
		onMenuClose: () => void;
		next?: { title: string; open: () => void; dismiss: () => void } | null;
	}
	let { words, draft = false, onAsk, onSearch, menuOpen = false, onMenu, onMenuClose, next = null }: Props = $props();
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
	<MenuButton open={menuOpen} onOpen={onMenu} onClose={onMenuClose} />
	<button type="button" class="ask" bind:this={askRef} aria-label={draft ? `Continue your draft: ${words}` : words} title="New chat" onclick={onAsk}>
		<span class="words" class:draft data-ask-words>{words}</span>
	</button>
	{#if onSearch}
		<button type="button" class="tool" aria-label="Search" title="Search (Ctrl K)" onclick={onSearch}><Search size={18} strokeWidth={1.8} aria-hidden="true" /></button>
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
	.ask { flex: 1; min-width: 0; gap: 12px; padding: 0 10px; font-size: 16px; text-align: left; }
	.words { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted-foreground); }
	.words.draft, .next .words { color: var(--foreground); }
	/* Comes up out of the bar it belongs to. */
	.next-line { display: flex; align-items: center; gap: 2px; margin-bottom: 6px; padding-left: 5px; color: var(--foreground); animation: next-in var(--dur-quick) var(--spring-quick); }
	.next-line button { height: 32px; border-radius: 16px; }
	.next { flex: 1; min-width: 0; gap: 12px; padding: 0 10px; font-size: 14px; text-align: left; }
	.next b { flex: none; font-weight: 600; }
	.dismiss { flex: none; justify-content: center; width: 32px; margin-right: 5px; color: var(--muted-foreground); }
	@keyframes next-in { from { opacity: 0; transform: translateY(10px); } }
	@media (prefers-reduced-motion: reduce) { .next-line { animation: none; } }
</style>
