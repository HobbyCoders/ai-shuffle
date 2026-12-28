<script lang="ts">
	/**
	 * ForkLine: the line a new chat is written on, and its branch.
	 *
	 * On the project's own checkout it is one line with a dot at its start. In a
	 * worktree a second line leaves it: pull the line up (or tap it) to fork,
	 * push it down (or tap) to undo. The worktree checkbox under it says the same in
	 * words, so this one is for the finger only. A sideways swipe across it is the
	 * page's: it changes the project.
	 *
	 * It answers each key with a ripple and moves with the voice while someone
	 * dictates. It draws only while something moves, then stops; with reduced
	 * motion it only ever shows where it rests.
	 */
	import { onDestroy, untrack } from 'svelte';
	import { reducedMotion } from '$lib/motion/spring';
	import { phoneLayout } from './phone-layout.svelte';

	interface Props {
		/** The chat will run in a worktree. */
		forked?: boolean;
		/** Take the worktree or leave it; absent where there is none to take. */
		onFork?: (forked: boolean) => void;
		/** Someone is dictating: how loud, 0 to 1. */
		listening?: boolean;
		level?: () => number;
	}

	let { forked = false, onFork, listening = false, level = () => 0 }: Props = $props();

	const HEIGHT = 58;
	/** Where the words' line lies, and how far below it the checkout's line lies once forked. */
	const REST = 14;
	const DROP = 30;
	const LIFE = 1.4;
	/** A pull this far does what it shows. */
	const PULL = 14;
	/** Less than this is a still finger: a tap. */
	const STILL = 6;

	let root = $state<HTMLElement | null>(null);
	let width = $state(0);
	/** 0 is one line, 1 is forked; a pull passes through what lies between. */
	let fork = $state(untrack(() => (forked ? 1 : 0)));
	let wave = $state('');
	let speed = 0;
	let loud = 0;
	let ripples: { x: number; power: number; age: number }[] = [];
	let frame = 0;
	let last = 0;
	let pull: { id: number; x: number; y: number; from: number; moved: boolean } | null = null;
	/** This touch pulls the line, so the page does not read it as a swipe too. */
	let pulling = false;

	const base = $derived(REST + DROP * Math.max(0, Math.min(1.15, fork)));
	const top = $derived(wave || `M${fork > 0.01 ? 84 : 1} ${REST}H${width}`);
	const branch = $derived(`M10 ${base.toFixed(1)}C46 ${base.toFixed(1)} 46 ${REST} 84 ${REST}`);

	/** Send a ripple along the line both ways from a point on the screen. */
	export function pluck(clientX: number, power = 1): void {
		if (!root || !width || reducedMotion()) return;
		ripples = [...ripples.slice(-6), { x: Math.max(0, Math.min(width, clientX - root.getBoundingClientRect().left)), power, age: 0 }];
		wake();
	}

	function wake() {
		if (reducedMotion()) {
			fork = forked ? 1 : 0;
			return;
		}
		if (frame) return;
		last = performance.now();
		frame = requestAnimationFrame(draw);
	}

	function draw(now: number) {
		const dt = Math.min(0.032, (now - last) / 1000);
		last = now;
		frame = 0;
		if (!pull) {
			const target = forked ? 1 : 0;
			speed += ((target - fork) * 260 - speed * 24) * dt;
			fork += speed * dt;
			if (Math.abs(target - fork) < 0.002 && Math.abs(speed) < 0.02) { fork = target; speed = 0; }
		}
		ripples = ripples.filter((r) => (r.age += dt) < LIFE);
		loud += ((listening ? Math.min(1, level()) : 0) - loud) * Math.min(1, dt * 14);
		if (loud < 0.004 && !listening) loud = 0;
		wave = ripples.length || loud ? shape(now / 1000) : '';
		if (listening || ripples.length || loud || pull || fork !== (forked ? 1 : 0)) frame = requestAnimationFrame(draw);
	}

	function shape(t: number): string {
		const start = fork > 0.01 ? 84 : 1;
		const steps = Math.max(16, Math.round((width - start) / 5));
		let d = '';
		for (let i = 0; i <= steps; i++) {
			const x = start + ((width - start) * i) / steps;
			// Still where it meets the dot or the fork, and at its own end; a phone's runs off the screen's edge there.
			const held = Math.min(1, i / 8, phoneLayout.active ? 1 : (steps - i) / 8);
			let y = REST;
			for (const r of ripples) {
				const q = (Math.abs(x - r.x) - r.age * 330) / 20;
				if (Math.abs(q) < 3) y -= Math.exp(-q * q) * Math.sin(q * 1.6 + 1.2) * Math.exp(-r.age * 3.2) * r.power * 15 * held;
			}
			y += Math.sin(x / 13 + t * 9) * Math.sin(x / 47 - t * 3) * loud * 12 * held;
			d += `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(2)}`;
		}
		return d;
	}

	$effect(() => {
		const target = forked ? 1 : 0;
		const talking = listening;
		untrack(() => {
			if (talking || fork !== target) wake();
		});
	});
	onDestroy(() => { if (frame) cancelAnimationFrame(frame); });

	function press(event: PointerEvent) {
		if (event.button !== 0 || !root) return;
		pulling = false;
		pull = { id: event.pointerId, x: event.clientX, y: event.clientY, from: forked ? 1 : 0, moved: false };
		try { root.setPointerCapture(event.pointerId); } catch { /* synthetic pointer */ }
	}
	function drag(event: PointerEvent) {
		if (!pull || pull.id !== event.pointerId) return;
		const up = pull.y - event.clientY;
		if (!pull.moved && Math.hypot(event.clientX - pull.x, up) > STILL) {
			// The first way it goes decides whose it is.
			if (Math.abs(event.clientX - pull.x) >= Math.abs(up)) {
				pull = null;
				return;
			}
			pull.moved = pulling = true;
		}
		if (!onFork || !pull.moved || reducedMotion()) return;
		fork = Math.max(-0.08, Math.min(1.08, pull.from + up / (PULL * 2)));
		speed = 0;
	}
	function release(event: PointerEvent) {
		drag(event);
		if (!pull || pull.id !== event.pointerId) return;
		const { y, from, moved } = pull;
		pull = null;
		const up = y - event.clientY;
		if (event.type === 'pointercancel') return wake();
		if (!moved) {
			pluck(event.clientX, 1.4);
			onFork?.(!from);
		} else if (onFork && (from ? up < -PULL : up > PULL)) onFork(!from);
		wake();
	}
</script>

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="fork-line" class:forked data-fork-line bind:this={root} bind:clientWidth={width} style:height="{HEIGHT}px" aria-hidden="true" data-no-drawer-swipe
	onmousedown={(event) => event.preventDefault()} onpointerdown={press} onpointermove={drag} onpointerup={release} onpointercancel={release}
	ontouchend={(event) => { if (pulling) event.stopPropagation(); }}>
	<svg {width} height={HEIGHT} viewBox="0 0 {Math.max(1, width)} {HEIGHT}">
		<g class="own" style:opacity={Math.max(0, Math.min(1, fork * 1.6))}><path d={`M1 ${base.toFixed(1)}H${width}`} /></g>
		<g class="words-line">
			{#if fork > 0.01}<path d={branch} />{/if}
			<path d={top} />
		</g>
		<circle class="dot" cx="10" cy={base} r="5" />
	</svg>
</div>

<style>
	/* A pull is this line's own; a sideways swipe still changes the project. */
	.fork-line { width: 100%; touch-action: none; cursor: pointer; -webkit-tap-highlight-color: transparent; user-select: none; -webkit-user-select: none; }
	svg { display: block; overflow: visible; }
	path { fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
	.own { color: color-mix(in oklab, var(--foreground) 38%, transparent); }
	.words-line { color: color-mix(in oklab, var(--foreground) 62%, transparent); transition: color 0.25s; }
	.forked .words-line { color: var(--primary); }
	.dot { fill: var(--foreground); }
	@media (prefers-reduced-motion: reduce) { .words-line { transition: none; } }
</style>
