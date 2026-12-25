<script lang="ts">
	/**
	 * Slider: the app's one range control, a filled bar with the thumb inside it.
	 *
	 *  - `stops`: marks for a short list of positions (the effort levels). The
	 *    thumb follows the finger between them and snaps when it lets go.
	 *  - `text`: a plain amount, written inside the bar, with a thin handle.
	 *
	 * A real range input lies on top, unseen: keyboard, touch and assistive tech
	 * all get the native control, and the drawing underneath only follows it.
	 */
	import type { HTMLInputAttributes } from 'svelte/elements';

	type InputEvent = Event & { currentTarget: HTMLInputElement };

	interface Props extends Omit<HTMLInputAttributes, 'type' | 'value' | 'min' | 'max' | 'step' | 'oninput' | 'class' | 'style'> {
		value: number;
		min?: number;
		max: number;
		step?: number | 'any';
		stops?: number;
		/** Written inside the bar. Decorative: `aria-valuetext` is what is read out. */
		text?: string;
		/** Nothing is chosen: the thumb only marks a resting place. */
		unpinned?: boolean;
		oninput?: (value: number, event: InputEvent) => void;
		/** A pointer pressed the bar; `onrelease` always follows. */
		ongrab?: () => void;
		/** The pointer let go; `cancelled` when the browser took it for a scroll. */
		onrelease?: (cancelled: boolean) => void;
		/** Where the thumb is drawn, 0 to 1, while it moves. */
		onposition?: (position: number, dragging: boolean) => void;
	}

	let { value, min = 0, max, step = 1, stops = 0, text, unpinned = false, disabled = false, oninput, ongrab, onrelease, onposition, ...rest }: Props = $props();

	const clamp = (n: number) => Math.max(0, Math.min(1, n));
	const settled = $derived(max > min ? clamp((value - min) / (max - min)) : 0);
	// Between two stops while a finger or the mouse holds the thumb.
	let held = $state<number | null>(null);
	const position = $derived(held ?? settled);
	$effect(() => onposition?.(position, held !== null));

	let bar = $state<HTMLElement | null>(null);
	/** Laid out, so a scale from being pressed does not count. */
	const thumbWidth = () => (text === undefined ? (bar?.querySelector<HTMLElement>('.thumb')?.offsetWidth ?? 0) : 8);

	/** iOS moves a range only from its thumb: put the value where the finger is. */
	let followed = false;
	function follow(input: HTMLInputElement, at: number) {
		const raw = at * (max - min);
		const places = String(step).split('.')[1]?.length ?? 0;
		const next = step === 'any' ? min + raw : Number(Math.min(max, min + Math.round(raw / step) * step).toFixed(places));
		if (Number(input.value) === next) return;
		followed = true;
		input.value = String(next);
		input.dispatchEvent(new Event('input', { bubbles: true }));
	}

	let release: (() => void) | null = null;
	function grab(event: PointerEvent & { currentTarget: HTMLInputElement }) {
		if (disabled || event.button !== 0) return;
		release?.();
		const input = event.currentTarget;
		const startX = event.clientX;
		const startValue = input.value;
		followed = false;
		ongrab?.();
		const at = (e: PointerEvent) => {
			const box = input.getBoundingClientRect();
			const thumb = thumbWidth();
			return box.width > thumb ? clamp((e.clientX - box.left - thumb / 2) / (box.width - thumb)) : null;
		};
		const move = (e: PointerEvent) => {
			if (e.pointerId !== event.pointerId) return;
			// A click that wobbles is still a click: it slides to its stop.
			if (held === null && Math.abs(e.clientX - startX) < 3) return;
			held = at(e) ?? held;
			if (held !== null && e.pointerType === 'touch') follow(input, held);
		};
		const end = (e: PointerEvent) => {
			if (e.pointerId !== event.pointerId) return;
			const cancelled = e.type === 'pointercancel';
			const place = at(e);
			if (!cancelled && place !== null && e.pointerType === 'touch') follow(input, place);
			release?.();
			if (followed && cancelled) {
				// It was a scroll: put back what following the finger changed.
				input.value = startValue;
				input.dispatchEvent(new Event('input', { bubbles: true }));
			} else if (followed) {
				// The browser reports a change only for a value it moved itself.
				input.dispatchEvent(new Event('change', { bubbles: true }));
			}
			onrelease?.(cancelled);
		};
		release = () => {
			window.removeEventListener('pointermove', move);
			window.removeEventListener('pointerup', end);
			window.removeEventListener('pointercancel', end);
			held = null;
			release = null;
		};
		window.addEventListener('pointermove', move);
		window.addEventListener('pointerup', end);
		window.addEventListener('pointercancel', end);
	}
	$effect(() => () => release?.());
</script>

<span bind:this={bar} class="slider" class:unpinned class:disabled class:amount={text !== undefined} class:held={held !== null} style:--p={position}>
	<span class="fill" aria-hidden="true"></span>
	{#if stops > 1}
		<span class="ticks" aria-hidden="true">
			{#each { length: stops } as _, i (i)}
				<i class="tick" class:on={!unpinned && i / (stops - 1) <= position} style:--at={i / (stops - 1)}></i>
			{/each}
		</span>
	{/if}
	{#if text !== undefined}
		<span class="text" aria-hidden="true">{text}</span>
		<span class="text over" aria-hidden="true">{text}</span>
	{/if}
	<span class="thumb" aria-hidden="true"></span>
	<input {...rest} type="range" {min} {max} {step} {value} {disabled} onpointerdown={grab}
		oninput={(event) => oninput?.(Number(event.currentTarget.value), event)} />
</span>

<style>
	.slider {
		--h: var(--slider-height, 22px);
		--inset: 2px;
		--thumb: calc(var(--h) * 0.68);
		/* The thumb and the fill around it: what is left is its travel. */
		--held-w: calc(var(--thumb) + 2 * var(--inset));
		--edge: calc(var(--p) * (100% - var(--held-w)) + var(--held-w));
		position: relative;
		display: block;
		width: 100%;
		height: var(--h);
		overflow: hidden;
		border-radius: calc(var(--h) * 0.24);
		background: var(--ctl-track);
		box-shadow: inset 0 0 0 1px var(--ctl-edge-soft);
	}
	.fill, .thumb, .ticks, .text { position: absolute; pointer-events: none; }
	.fill {
		inset: 0 auto 0 0;
		width: var(--edge);
		border-radius: inherit;
		background: var(--ctl-accent);
		transition: width var(--ctl-dur) var(--ease-snap), background-color 160ms ease;
	}
	.thumb {
		top: var(--inset);
		bottom: var(--inset);
		left: calc(var(--edge) - var(--held-w) + var(--inset));
		width: var(--thumb);
		border-radius: calc(var(--h) * 0.16);
		background: var(--switch-thumb);
		box-shadow: 0 0 0 0.5px var(--switch-thumb-edge), 0 1px 2px var(--switch-thumb-edge);
		transition: left var(--ctl-dur) var(--ease-snap), transform 120ms ease;
	}
	.held :is(.fill, .thumb), .held .text.over { transition-duration: 0ms; }
	.slider:not(.amount):has(input:active) .thumb { transform: scale(0.94); }

	.ticks { inset: 0 calc(var(--held-w) / 2); }
	.tick {
		position: absolute;
		top: 32%;
		bottom: 32%;
		left: calc(var(--at) * 100% - 1px);
		width: 2px;
		border-radius: 1px;
		background: color-mix(in oklab, var(--foreground) 34%, transparent);
	}
	.tick.on { background: color-mix(in oklab, var(--ctl-on-accent) 55%, transparent); }

	/* An amount: a thin handle just inside the fill's end, and the value in the
	   bar, in the fill's own ink where the fill covers it. */
	.amount { --thumb: 8px; }
	.amount .thumb {
		top: 24%;
		bottom: 24%;
		left: calc(var(--edge) - 6px);
		width: 2px;
		border-radius: 1px;
		background: var(--ctl-on-accent);
		box-shadow: none;
	}
	.text {
		inset: 0;
		display: flex;
		align-items: center;
		padding: 0 9px;
		font-size: 12px;
		font-weight: 500;
		font-variant-numeric: tabular-nums;
		color: var(--muted-foreground);
	}
	.text.over {
		color: var(--ctl-on-accent);
		/* Stops short of the handle, so the value and the handle never touch. */
		clip-path: inset(0 calc(100% - var(--edge)) 0 0);
		transition: clip-path var(--ctl-dur) var(--ease-snap);
	}

	.unpinned .fill { background: color-mix(in oklab, var(--foreground) 14%, transparent); }
	.disabled { opacity: 0.5; }

	input {
		position: absolute;
		inset: 0 var(--inset);
		width: calc(100% - 2 * var(--inset));
		height: 100%;
		margin: 0;
		opacity: 0;
		cursor: grab;
		appearance: none;
		-webkit-appearance: none;
		touch-action: pan-y;
	}
	input:active { cursor: grabbing; }
	input:disabled { cursor: default; }
	input::-webkit-slider-runnable-track { height: 100%; }
	input::-webkit-slider-thumb { appearance: none; -webkit-appearance: none; width: var(--thumb); height: 100%; }
	input::-moz-range-thumb { width: var(--thumb); height: 100%; border: 0; }
	.slider:has(input:focus-visible) { outline: 2px solid var(--ring); outline-offset: 2px; }

	@media (forced-colors: active) {
		.slider { border: 1px solid ButtonText; }
		.fill { background: Highlight; }
		.thumb { background: ButtonText; }
	}
</style>
