<script lang="ts">
	/**
	 * The live activity pill: a dot matrix beside a word that a light in the
	 * theme's accent sweeps across. 30px tall, so it takes the 31px seat of a
	 * running call's row without moving the transcript.
	 */
	import type { Snippet } from 'svelte';
	import DotMatrix from './DotMatrix.svelte';
	import type { MatrixPattern } from './dot-matrix';

	interface Props {
		/** What is happening, e.g. "Thinking". The light sweeps this. */
		label: string;
		/** The quiet rest of the line, e.g. "for 12s". */
		detail?: string;
		/** `idle` is unlit and still: nothing is running yet. */
		pattern: MatrixPattern;
		/** The word this label takes turns with: the wider of the two sets the width. */
		swapsWith?: string;
		/** Set, the pill has something to open and carries a chevron: whether it is open. */
		open?: boolean;
		/** The control that opens it, laid over the pill. The pill itself never
		 *  becomes a button: swapping the element would restart its light and dots. */
		control?: Snippet;
	}

	let { label, detail = '', pattern, swapsWith, open, control }: Props = $props();
</script>

<span class="live-pill" class:idle={pattern === 'idle'} class:opens={open !== undefined}>
	<DotMatrix {pattern} />
	<span class="live-text">
		<span class="live-label" data-swaps-with={swapsWith}>
			{#key label}<span class="live-word">{label}<span class="live-sweep" data-text={label} aria-hidden="true"></span></span>{/key}
		</span>
		{#if detail}<span class="live-detail">{detail}</span>{/if}
	</span>
	<span class="live-chevron" class:turned={open} aria-hidden="true">
		<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6" /></svg>
	</span>
	{@render control?.()}
</span>

<style>
	.live-pill {
		position: relative;
		/* The dots, from unlit to hottest: the theme's accent, leaning towards
		   the text colour at the top so it reads hotter in light and dark. */
		--live-dot-off: color-mix(in oklab, var(--primary) 16%, var(--card));
		--live-dot-lit: var(--primary);
		--live-dot-hot: color-mix(in oklab, var(--primary) 45%, var(--foreground));
		display: inline-flex;
		align-items: center;
		gap: 8px;
		flex: 0 1 auto;
		min-width: 0;
		max-width: 100%;
		height: 30px;
		padding: 0 12px 0 6px;
		border: 1px solid var(--border);
		border-radius: var(--radius-card);
		background: var(--card);
		box-shadow: var(--shadow-s);
		color: var(--muted-foreground);
		font-size: 13px;
		font-style: normal;
		font-weight: 500;
		line-height: 20px;
		font-variant-numeric: tabular-nums;
		transition: background-color 130ms ease;
	}

	.live-pill.opens:hover {
		background: linear-gradient(var(--scrim), var(--scrim)), var(--card);
	}

	.live-text {
		display: flex;
		gap: 0.28em;
		min-width: 0;
		white-space: nowrap;
	}

	.live-label {
		display: grid;
		flex: none;
	}

	/* Unseen, and only as wide as the word it holds the room for. */
	.live-label::before {
		content: attr(data-swaps-with);
		content: attr(data-swaps-with) / '';
		height: 0;
		visibility: hidden;
	}

	.live-word {
		position: relative;
		justify-self: start;
		animation: live-word-in 200ms ease-out;
	}

	@keyframes live-word-in {
		from { opacity: 0.25; }
	}

	/* Folded to nothing until there is something to open, so the pill's end
	   glides out and back instead of jumping. */
	.live-chevron {
		display: flex;
		flex: none;
		justify-content: flex-end;
		width: 0;
		margin-left: -8px;
		overflow: hidden;
		opacity: 0;
		transition: width 200ms ease, margin 200ms ease, opacity 200ms ease;
	}

	.opens .live-chevron {
		width: 13px;
		margin-left: -2px;
		opacity: 1;
	}

	.live-chevron svg {
		flex: none;
		transition: transform 160ms ease;
	}

	.live-chevron.turned svg {
		transform: rotate(180deg);
	}

	.live-detail {
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		font-weight: 400;
	}

	/* A window onto a lit copy of the label. The window slides right while the
	   copy slides back by as much, so the word stands still and only the light
	   moves: two transforms, no repaint. */
	.live-sweep,
	.live-sweep::after {
		position: absolute;
		inset: 0;
		padding: 5px 10px;
		margin: -5px -10px;
		animation: live-sweep 1.8s linear infinite;
	}

	.live-sweep {
		pointer-events: none;
		-webkit-mask-image: linear-gradient(90deg, transparent 22%, black 44%, black 56%, transparent 78%);
		mask-image: linear-gradient(90deg, transparent 22%, black 44%, black 56%, transparent 78%);
	}

	.live-sweep::after {
		content: attr(data-text);
		/* Where supported, no second reading of the label. */
		content: attr(data-text) / '';
		margin: 0;
		color: var(--foreground);
		text-shadow: 0 0 9px color-mix(in oklab, var(--primary) 85%, transparent);
		animation-direction: reverse;
	}

	.idle .live-sweep {
		display: none;
	}

	@keyframes live-sweep {
		from { transform: translateX(-70%); }
		to { transform: translateX(70%); }
	}

	@media (prefers-reduced-motion: reduce) {
		.live-sweep { display: none; }
		.live-word { animation: none; }
		.live-pill, .live-chevron, .live-chevron svg { transition: none; }
		.live-pill:not(.idle) .live-label { color: var(--foreground); }
	}
</style>
