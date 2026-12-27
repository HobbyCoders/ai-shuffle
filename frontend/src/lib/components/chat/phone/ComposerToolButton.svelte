<script lang="ts">
	/**
	 * The phone composer's one tool button. The tools come out of it into the
	 * status line's place (ComposerLine) and go back into it. Put away, it
	 * carries at most one small mark for something the person must know; its name
	 * says that in words.
	 */
	import { Moon, ShieldOff, Wrench, X } from 'lucide-svelte';
	import { vaultSummary } from '$lib/stores/vault';
	import type { ComposerSetupState } from '../composer-shell';
	import { toolButtonLabel, toolMarks, vaultTool } from './composer-tools';

	interface Props {
		open: boolean;
		newChat: boolean;
		setup?: ComposerSetupState | null;
		/** The DOM id of the row it opens. */
		trayId: string;
		/** `byKeys`: opened by a keyboard or a screen reader, so focus goes along. */
		onToggle: (byKeys: boolean) => void;
	}

	let { open, newChat, setup = null, trayId, onToggle }: Props = $props();

	const marks = $derived(toolMarks(vaultTool($vaultSummary, newChat), setup));
	const mark = $derived(open ? undefined : marks[0]);
</script>

<!-- A press keeps the focus where it is: with the keyboard up, it stays up. -->
<button
	type="button"
	class="composer-tools"
	data-tools-toggle
	aria-label={toolButtonLabel(marks)}
	aria-expanded={open}
	aria-controls={open ? trayId : undefined}
	onmousedown={(event) => event.preventDefault()}
	onclick={(event) => onToggle(event.detail === 0)}
>
	<span class="glyph" class:open aria-hidden="true">
		<Wrench size={21} strokeWidth={1.75} />
		<X size={22} strokeWidth={1.75} />
	</span>
	{#if mark}
		<span class="mark {mark}" data-mark={mark} aria-hidden="true">
			{#if mark === 'bypass'}<ShieldOff size={11} strokeWidth={2.4} />
			{:else if mark === 'away'}<Moon size={11} strokeWidth={2.4} />
			{:else if mark === 'vault-error'}!
			{:else}{($vaultSummary?.pending ?? 0) > 9 ? '9+' : $vaultSummary?.pending}{/if}
		</span>
	{/if}
</button>

<style>
	button {
		position: relative;
		display: grid;
		place-items: center;
		flex: none;
		width: 44px;
		height: 44px;
		padding: 0;
		border: 0;
		border-radius: var(--composer-btn-radius, 22px);
		background: transparent;
		color: var(--muted-foreground);
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	button[aria-expanded='true'], button:active { color: var(--foreground); }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	@media (hover: hover) { button:hover { color: var(--foreground); } }

	/* The wrench turns away and the cross turns in: one movement, from wherever it is. */
	.glyph { position: relative; display: block; width: 22px; height: 22px; }
	.glyph > :global(svg) { position: absolute; inset: 0; margin: auto; transition: transform var(--dur-move) var(--spring-move), opacity var(--dur-quick) ease; }
	.glyph > :global(svg:last-child) { transform: rotate(-90deg) scale(0.4); opacity: 0; }
	.glyph.open > :global(svg:first-child) { transform: rotate(90deg) scale(0.4); opacity: 0; }
	.glyph.open > :global(svg:last-child) { transform: none; opacity: 1; }

	/* The ring in the surface's own colour keeps the mark legible on the icon. */
	.mark {
		position: absolute;
		top: 5px;
		right: 4px;
		display: grid;
		place-items: center;
		box-sizing: border-box;
		min-width: 17px;
		height: 17px;
		padding: 0 3px;
		border-radius: 999px;
		background: var(--foreground);
		color: var(--background);
		box-shadow: 0 0 0 2px var(--mark-ring, var(--composer-surface, var(--background)));
		font-size: 11px;
		font-weight: 700;
		line-height: 17px;
		font-variant-numeric: tabular-nums;
	}
	.mark.vault-waiting { background: var(--warning); color: var(--warning-foreground); }
	.mark.vault-error, .mark.bypass { background: var(--destructive); color: var(--destructive-foreground); }

	@media (prefers-reduced-motion: reduce) {
		.glyph > :global(svg) { transition: none; }
	}
</style>
