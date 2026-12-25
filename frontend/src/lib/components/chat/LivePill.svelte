<script lang="ts">
	/**
	 * The live activity pill: a dot matrix beside a word that a light in the
	 * theme's accent sweeps across. 30px tall, so it takes the 31px seat of a
	 * running call's row without moving the transcript.
	 */
	import DotMatrix from './DotMatrix.svelte';
	import type { MatrixPattern } from './dot-matrix';

	interface Props {
		/** What is happening, e.g. "Thinking". The light sweeps this. */
		label: string;
		/** The quiet rest of the line, e.g. "for 12s". */
		detail?: string;
		/** `idle` is unlit and still: nothing is running yet. */
		pattern: MatrixPattern;
		title?: string;
	}

	let { label, detail = '', pattern, title }: Props = $props();
</script>

<span class="live-pill" class:whole={!detail} class:idle={pattern === 'idle'} {title}>
	<DotMatrix {pattern} />
	<span class="live-text">
		<span class="live-label">{label}<span class="live-sweep" data-text={label} aria-hidden="true"></span></span>
		{#if detail}<span class="live-detail">{detail}</span>{/if}
	</span>
</span>

<style>
	.live-pill {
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
	}

	/* Only the detail can be cut short. Without one, what stands beside the pill
	   gives way (a long agent name in the thinking header). */
	.live-pill.whole {
		flex-shrink: 0;
	}

	.live-text {
		display: flex;
		gap: 0.28em;
		min-width: 0;
		white-space: nowrap;
	}

	.live-label {
		position: relative;
		flex: none;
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
		.live-pill:not(.idle) .live-label { color: var(--foreground); }
	}
</style>
