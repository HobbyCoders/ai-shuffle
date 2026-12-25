<script lang="ts">
	/**
	 * RollingText: a short value that rolls to the next one, like a counter. The
	 * new text rises in while the old one leaves; `down` turns it round. The
	 * element only ever holds the current text: the leaving one is drawn from an
	 * attribute, so screen readers and tests read one value.
	 */
	import { untrack } from 'svelte';

	interface Props {
		text: string | number;
		/** Roll downwards: a value that went down. Numbers work it out themselves. */
		down?: boolean;
	}

	let { text, down }: Props = $props();

	let last = untrack(() => text);
	let previous = $state<string | number | null>(null);
	let falling = $state(false);
	$effect.pre(() => {
		if (text === last) return;
		falling = down ?? (typeof text === 'number' && typeof last === 'number' && text < last);
		previous = last;
		last = text;
	});
</script>

<span class="roll">{#key text}<span class="now" class:moved={previous !== null} class:falling data-was={previous ?? undefined}>{text}</span>{/key}</span>

<style>
	/* Clipped above and below only: a wider leaving word must not be cut. */
	.roll { display: inline-block; white-space: nowrap; font-variant-numeric: tabular-nums; clip-path: inset(-0.1em -50vw); }
	.now { --from: 0.9em; position: relative; display: inline-block; }
	.now.falling { --from: -0.9em; }
	.now.moved { animation: roll-in 200ms var(--ease-draw) both; }
	.now.moved::before {
		content: attr(data-was) / '';
		position: absolute;
		inset: 0;
		display: flex;
		justify-content: center;
		pointer-events: none;
		animation: roll-out 200ms var(--ease-draw) both;
	}
	@keyframes roll-in { from { transform: translateY(var(--from)); } }
	/* It rides the same movement, one line ahead, and fades as it goes. */
	@keyframes roll-out {
		from { opacity: 0.9; transform: translateY(calc(-1 * var(--from))); }
		to { opacity: 0; transform: translateY(calc(-1 * var(--from))); }
	}
	@media (prefers-reduced-motion: reduce) {
		.now.moved { animation: none; }
		.now.moved::before { content: none; }
	}
</style>
