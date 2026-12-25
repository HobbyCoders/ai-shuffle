<script lang="ts">
	/**
	 * WritingLine: the line a new chat is written on.
	 *
	 * It lies still. `pluck(x)` sends a ripple out both ways from x (the caret,
	 * a tapped project), so it answers each key. It draws only while a ripple is
	 * running, then stops; with reduced motion it never moves.
	 */
	import { onDestroy } from 'svelte';
	import { reducedMotion } from '$lib/motion/spring';

	interface Props {
		height?: number;
		class?: string;
	}

	let { height = 36, class: className = '' }: Props = $props();

	const STRANDS = [1, 0.6, 0.32];
	const LIFE = 1.4;
	let width = $state(0);
	let paths = $state<string[]>([]);
	let ripples: { x: number; power: number; age: number }[] = [];
	let frame = 0;
	let last = 0;

	const flat = $derived(`M1 ${height / 2}H${Math.max(1, width - 1)}`);

	export function pluck(x = width / 2, power = 1): void {
		if (!width || reducedMotion()) return;
		ripples = [...ripples.slice(-6), { x: Math.max(0, Math.min(width, x)), power, age: 0 }];
		if (!frame) {
			last = performance.now();
			frame = requestAnimationFrame(draw);
		}
	}

	function draw(now: number) {
		const dt = Math.min(0.04, (now - last) / 1000);
		last = now;
		ripples = ripples.filter((r) => (r.age += dt) < LIFE);
		if (!ripples.length) {
			frame = 0;
			paths = [];
			return;
		}
		const steps = Math.max(16, Math.round(width / 5));
		paths = STRANDS.map((_, strand) => {
			let d = '';
			for (let i = 0; i <= steps; i++) {
				const x = 1 + ((width - 2) * i) / steps;
				const pinned = Math.min(1, Math.sin((Math.PI * i) / steps) * 2.2);
				let y = height / 2;
				for (const r of ripples) {
					const q = (Math.abs(x - r.x) - r.age * 330) / 20;
					if (Math.abs(q) > 3) continue;
					y -= Math.exp(-q * q) * Math.sin(q * 1.6 + 1.2) * Math.exp(-r.age * 3.2) * r.power * height * (0.42 - strand * 0.12) * pinned;
				}
				d += `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(2)}`;
			}
			return d;
		});
		frame = requestAnimationFrame(draw);
	}

	onDestroy(() => { if (frame) cancelAnimationFrame(frame); });
</script>

<div class="writing-line {className}" style:height="{height}px" bind:clientWidth={width} aria-hidden="true">
	<svg {width} {height} viewBox="0 0 {Math.max(1, width)} {height}">
		{#each STRANDS as opacity, i (i)}
			<path d={paths[i] ?? flat} style:opacity={i && !paths.length ? 0 : opacity} />
		{/each}
	</svg>
</div>

<style>
	.writing-line { width: 100%; color: var(--muted-foreground); }
	svg { display: block; overflow: visible; }
	path { fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
</style>
