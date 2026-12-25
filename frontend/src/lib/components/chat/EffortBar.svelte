<script lang="ts">
	/**
	 * EffortBar: the reasoning-effort bar of the desktop card and the phone's
	 * Model sheet. One tick per level; the level's name sits over the thumb,
	 * travels with it and rolls to the next name at each stop. Faster and Smarter
	 * mark the ends and step aside for it. A surface that shows the name itself
	 * turns that line off with `names` and reads `level`.
	 *
	 * A chat that never picked a level shows the one the model runs at. Where the
	 * provider does not say which that is, the thumb rests grey until a pick.
	 *
	 * A drag chooses once, where it lets go; one the browser takes for a scroll
	 * chooses nothing. Arrow keys choose at once, unless `deferred`: then Enter
	 * does. For a surface that closes on a pick.
	 */
	import { untrack } from 'svelte';
	import RollingText from '$lib/components/ui/RollingText.svelte';
	import Slider from '$lib/components/ui/Slider.svelte';
	import { effortLevelLabel } from '$lib/constants/model-effort';

	interface Props {
		options: readonly { value: string; label: string; description?: string }[];
		value: string | null | undefined;
		defaultValue?: string | null;
		onSelect: (value: string) => void;
		deferred?: boolean;
		names?: boolean;
		/** The name shown now, and whether it was reached going down. */
		level?: { text: string; down: boolean };
	}

	let { options, value, defaultValue = null, onSelect, deferred = false, names = true, level = $bindable() }: Props = $props();

	/** The newest pick, until the chat has answered every pick made here. */
	let asked = $state<string | null>(null);
	let asks = 0;
	const chosen = $derived(asked ?? value);
	const pinnedIndex = $derived(options.findIndex((option) => option.value === chosen));
	const runs = $derived(pinnedIndex >= 0 ? pinnedIndex : options.findIndex((option) => option.value === defaultValue));
	let preview = $state<number | null>(null);
	const index = $derived(Math.min(preview ?? Math.max(0, runs), options.length - 1));
	const unknown = $derived(runs < 0 && preview === null);
	const label = $derived(unknown ? effortLevelLabel(options, null, null) : (options[index]?.label ?? ''));

	// Where the thumb is drawn, which the name follows, and which way it last
	// went, which is the way the name rolls.
	let thumbAt = $state(0);
	let dragging = $state(false);
	/** Under a finger or the mouse: moving only shows a level, letting go picks it. */
	let pressed = false;
	let input: HTMLInputElement | undefined;
	let lastIndex = untrack(() => index);
	let goingDown = $state(false);
	$effect.pre(() => {
		if (index === lastIndex) return;
		goingDown = index < lastIndex;
		lastIndex = index;
	});
	$effect.pre(() => { level = { text: label, down: goingDown }; });

	function handleInput(next: number, event: Event & { currentTarget: HTMLInputElement }) {
		input = event.currentTarget;
		if (deferred || pressed) preview = next;
		// Against the newest pick, not the last answer: back to the saved level
		// while the way out is still being saved is a pick too.
		else if (options[next] && options[next].value !== chosen) pick(options[next].value);
	}

	function pick(next: string) {
		const ask = ++asks;
		asked = next;
		// The thumb moves before the chat answers. Once it has, put the thumb on
		// the level in force: a refused pick would leave it on one that does not run.
		void Promise.resolve(onSelect(next) as unknown).catch(() => {}).finally(() => {
			if (ask !== asks) return;
			asked = null;
			if (input) input.value = String(index);
		});
	}

	/** Let go, or Enter: choose what is shown, unless that is what runs already. */
	function choose() {
		const option = options[index];
		const moved = index !== runs;
		preview = null;
		if (!option) return;
		if (deferred) onSelect(option.value);
		else if (moved) pick(option.value);
	}

	function handleRelease(cancelled: boolean) {
		pressed = false;
		if (cancelled) preview = null;
		else choose();
	}

	function handleKeydown(event: KeyboardEvent) {
		if (event.key !== 'Enter' && event.key !== ' ') return;
		event.preventDefault();
		choose();
	}
</script>

{#if options.length === 1}
	<button type="button" class="single" aria-pressed={runs === 0} onclick={() => onSelect(options[0].value)}>{options[0].label}</button>
{:else if options.length}
	<div class="effort-bar" class:dragging style:--p={thumbAt}>
		{#if names}
			<div class="over" aria-hidden="true">
				<span class="end" class:aside={thumbAt < 0.34}>Faster</span>
				<span class="end" class:aside={thumbAt > 0.66}>Smarter</span>
				<span class="level" class:unknown data-effort-value><RollingText text={label} down={goingDown} /></span>
			</div>
		{/if}
		<Slider
			value={index}
			max={options.length - 1}
			stops={options.length}
			unpinned={unknown}
			aria-label="Reasoning effort"
			aria-valuetext={label}
			title={options[index]?.description}
			oninput={handleInput}
			onkeydown={handleKeydown}
			onblur={() => { if (!pressed) preview = null; }}
			ongrab={() => { pressed = true; }}
			onrelease={handleRelease}
			onposition={(position, held) => { thumbAt = position; dragging = held; }}
		/>
	</div>
{/if}

<style>
	.over {
		position: relative;
		display: flex;
		justify-content: space-between;
		height: 18px;
		margin-bottom: 5px;
		line-height: 18px;
	}
	.end {
		font-size: 12px;
		color: var(--subtle-foreground);
		transition: opacity 140ms ease;
	}
	.end.aside, .dragging .end { opacity: 0; }
	/* The name's own width shifts it back in step with the thumb, so it is centred
	   mid-bar and flush at either end without being measured. */
	.level {
		position: absolute;
		left: calc(var(--p) * 100%);
		font-size: 13px;
		font-weight: 550;
		white-space: nowrap;
		color: var(--foreground);
		transform: translateX(calc(var(--p) * -100%));
		transition: left var(--ctl-dur) var(--ease-snap), transform var(--ctl-dur) var(--ease-snap), color 140ms ease;
	}
	.dragging .level { transition-duration: 0ms; }
	.level.unknown { color: var(--muted-foreground); font-weight: 450; }

	.single {
		width: 100%;
		min-height: var(--slider-height, 26px);
		padding: 4px 12px;
		border: 0;
		border-radius: 6px;
		background: var(--ctl-track);
		color: var(--foreground);
		font: inherit;
		font-size: 13px;
		font-weight: 500;
		cursor: pointer;
		transition: background-color 140ms ease, color 140ms ease;
	}
	.single[aria-pressed='true'] { background: var(--ctl-accent); color: var(--ctl-on-accent); }
	.single:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
</style>
