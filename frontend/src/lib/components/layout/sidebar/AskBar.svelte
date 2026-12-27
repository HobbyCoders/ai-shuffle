<script lang="ts">
	/**
	 * AskBar: the bar at the foot of the side panel, the phone's thumb bar on the
	 * desktop. The menu, the words that start a chat (a kept draft shows there) and
	 * search. After the owner has dealt with a chat it offers the next one that
	 * needs him. The new chat page flies its words from `data-ask-words`.
	 */
	import { Search } from 'lucide-svelte';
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
		next?: { title: string; open: () => void } | null;
	}
	let { words, draft = false, onAsk, onSearch, menuOpen = false, onMenu, onMenuClose, next = null }: Props = $props();
</script>

<div class="ask-bar" data-ask-bar>
	<MenuButton open={menuOpen} onOpen={onMenu} onClose={onMenuClose} />
	{#if next}
		<button type="button" class="ask next" data-ask-next onclick={next.open} title={next.title}>
			<span class="words">Next: {next.title}</span><b>Open</b>
		</button>
	{:else}
		<button type="button" class="ask" aria-label={draft ? `Continue your draft: ${words}` : words} title="New chat" onclick={onAsk}>
			<span class="words" class:draft data-ask-words>{words}</span>
		</button>
		{#if onSearch}
			<button type="button" class="tool" aria-label="Search" title="Search (Ctrl K)" onclick={onSearch}><Search size={18} strokeWidth={1.8} aria-hidden="true" /></button>
		{/if}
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
	.ask { flex: 1; min-width: 0; gap: 12px; padding: 0 10px; font-size: 16px; text-align: left; animation: words-in var(--dur-move) ease; }
	.words { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted-foreground); }
	.words.draft, .next .words { color: var(--foreground); }
	.next { font-size: 15px; }
	.next b { flex: none; padding-right: 6px; font-weight: 600; }
	@keyframes words-in { from { opacity: 0; } }
	@media (prefers-reduced-motion: reduce) { .ask { animation: none; } }
</style>
