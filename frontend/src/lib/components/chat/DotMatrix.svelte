<script lang="ts" module>
	import { LOOP_MS, MATRIX_SIZE, STILL_MS, matrixLevels, type MatrixPattern } from './dot-matrix';

	/** The box the grid sits in, in CSS pixels. */
	const BOX = 22;
	/** 20 frames a second is smooth at this size. */
	const FRAME_MS = 50;
	/** The level where a dot reaches the lit colour; above it, it goes hot. */
	const LIT = 0.75;

	/** The last strip drawn per pattern: the pill comes and goes between calls. */
	const strips = new Map<string, { key: string; strip: HTMLCanvasElement }>();

	function drawStrip(times: number[], pattern: MatrixPattern, scale: number, colors: string[]): HTMLCanvasElement | null {
		const strip = document.createElement('canvas');
		const ctx = strip.getContext('2d');
		if (!ctx) return null;
		// Whole device pixels per dot and per frame, so every dot stays sharp.
		const gap = Math.max(1, Math.round(scale * 0.9));
		const pitch = Math.floor((BOX * scale + gap) / MATRIX_SIZE);
		const dot = pitch - gap;
		const cell = Math.ceil(BOX * scale);
		const inset = Math.round((BOX * scale - (pitch * MATRIX_SIZE - gap)) / 2);
		const [off, lit, hot] = colors;
		strip.width = cell * times.length;
		strip.height = cell;
		times.forEach((t, frame) => {
			matrixLevels(pattern, t).forEach((level, i) => {
				const x = frame * cell + inset + (i % MATRIX_SIZE) * pitch;
				const y = inset + Math.floor(i / MATRIX_SIZE) * pitch;
				const fill = (color: string, alpha: number) => {
					ctx.globalAlpha = alpha;
					ctx.fillStyle = color;
					ctx.beginPath();
					ctx.roundRect(x, y, dot, dot, dot / 4);
					ctx.fill();
				};
				fill(off, 1);
				if (level > 0.01) fill(lit, Math.min(1, level / LIT));
				if (level > LIT) fill(hot, (level - LIT) / (1 - LIT));
			});
		});
		return strip;
	}
</script>

<script lang="ts">
	/**
	 * The live pill's animated dot matrix. The whole loop is drawn once, as a
	 * film strip, and CSS steps along it: the compositor does the animation, so
	 * a turn that runs for an hour costs the page nothing per frame.
	 */
	let { pattern }: { pattern: MatrixPattern } = $props();

	let canvas: HTMLCanvasElement;

	const frames = $derived(Math.max(1, Math.round(LOOP_MS[pattern] / FRAME_MS)));

	$effect(() => {
		const shown = pattern;
		const count = frames;
		let painted = '';

		function paint() {
			const ctx = canvas.getContext('2d');
			if (!ctx) return;
			const style = getComputedStyle(canvas);
			const colors = ['off', 'lit', 'hot'].map((name) => style.getPropertyValue(`--live-dot-${name}`));
			// Zoomed out, a dot would be less than a pixel: draw at 1 and let CSS shrink it.
			const scale = Math.max(1, window.devicePixelRatio || 1);
			const still = !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
			const key = [scale, still, ...colors].join('|');
			if (key === painted) return;
			let drawn = strips.get(shown);
			if (drawn?.key !== key) {
				const times = Array.from({ length: count }, (_, i) => (still ? STILL_MS[shown] : (i * LOOP_MS[shown]) / count));
				const strip = drawStrip(times, shown, scale, colors);
				if (!strip) return;
				strips.set(shown, (drawn = { key, strip }));
			}
			canvas.width = drawn.strip.width;
			canvas.height = drawn.strip.height;
			canvas.style.width = `${canvas.width / scale}px`;
			canvas.style.height = `${canvas.height / scale}px`;
			ctx.drawImage(drawn.strip, 0, 0);
			painted = key;
		}
		paint();

		// A theme or preset change is written on <html>; a zoom resizes the window.
		const themed = new MutationObserver(paint);
		themed.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style'] });
		window.addEventListener('resize', paint);
		return () => {
			themed.disconnect();
			window.removeEventListener('resize', paint);
		};
	});
</script>

<span class="dot-matrix" data-pattern={pattern} aria-hidden="true">
	<canvas bind:this={canvas} style:animation-duration="{LOOP_MS[pattern]}ms" style:animation-timing-function="steps({frames})"></canvas>
</span>

<style>
	.dot-matrix {
		flex: none;
		width: 22px;
		height: 22px;
		overflow: hidden;
	}

	canvas {
		display: block;
		max-width: none;
		animation: dot-matrix-film 1s infinite;
	}

	.dot-matrix[data-pattern='idle'] canvas {
		animation: none;
	}

	@keyframes dot-matrix-film {
		to { transform: translateX(-100%); }
	}

	@media (prefers-reduced-motion: reduce) {
		canvas { animation: none; }
	}
</style>
