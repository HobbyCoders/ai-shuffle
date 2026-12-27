<script lang="ts">
	/**
	 * The voice aura's canvas: fills the bottom of its positioned parent, behind
	 * the parent's controls, and takes no pointer events. Motion and drawing are
	 * in voice-aura.ts. Frames run only while there is something to show.
	 */
	import { onDestroy, untrack } from 'svelte';
	import { createVoiceAura, type AuraPoint, type AuraTheme, type Rgb, type VoiceAuraMode } from './voice-aura';

	interface Props {
		mode: VoiceAuraMode;
		/** Read once per frame, so a meter never re-renders the parent. */
		level?: () => number;
		/** The button the dots fly out of and back into. */
		origin?: () => Element | null | undefined;
		/** What the mouse moves over, when it is more than the aura's parent. */
		surface?: () => HTMLElement | null | undefined;
	}

	let { mode, level = () => 0, origin, surface }: Props = $props();

	const FRAME_MS = 15;
	const CALM_FRAME_MS = 32;

	let host = $state<HTMLDivElement>();
	let canvas = $state<HTMLCanvasElement>();
	const aura = createVoiceAura();
	let ctx: CanvasRenderingContext2D | null = null;
	let frame: number | null = null;
	let last = 0;
	let size = { width: 0, height: 0 };
	let theme: AuraTheme;
	let mouse: AuraPoint | null = null;
	let release: (() => void) | null = null;
	let still = false;

	function measure() {
		if (!host || !canvas || !ctx) return;
		size = { width: host.clientWidth, height: host.clientHeight };
		const scale = Math.min(window.devicePixelRatio || 1, 2);
		canvas.width = Math.round(size.width * scale);
		canvas.height = Math.round(size.height * scale);
		ctx.setTransform(scale, 0, 0, scale, 0, 0);
	}

	/** The dots' colours come from the theme's own tokens, so every theme and preset fits. */
	function readTheme() {
		if (!host) return;
		const style = getComputedStyle(host);
		const probe = document.createElement('canvas');
		probe.width = probe.height = 1;
		const pixel = probe.getContext('2d', { willReadFrequently: true });
		if (!pixel) return;
		// Painted, because tokens come in any notation: hex, hsl or oklch.
		const read = (token: string): Rgb => {
			pixel.fillStyle = style.getPropertyValue(token);
			pixel.fillRect(0, 0, 1, 1);
			const [red, green, blue] = pixel.getImageData(0, 0, 1, 1).data;
			return [red, green, blue];
		};
		theme = {
			primary: read('--primary'), foreground: read('--foreground'),
			card: read('--card'), muted: read('--muted-foreground')
		};
	}

	function toLocal(clientX: number, clientY: number): AuraPoint | null {
		const box = host?.getBoundingClientRect();
		return box ? { x: clientX - box.left, y: clientY - box.top } : null;
	}

	function originPoint(): AuraPoint | null {
		const box = origin?.()?.getBoundingClientRect();
		return box?.width ? toLocal(box.left + box.width / 2, box.top + box.height / 2) : null;
	}

	function start() {
		if (frame !== null || !canvas || !host) return;
		ctx ??= canvas.getContext('2d');
		if (!ctx) return;
		still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false;
		measure();
		readTheme();
		const resize = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
		resize?.observe(host);
		// The theme can change under a long call.
		const themeChange = new MutationObserver(readTheme);
		themeChange.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style'] });
		release = () => {
			resize?.disconnect();
			themeChange.disconnect();
		};
		last = performance.now();
		frame = requestAnimationFrame(tick);
	}

	let shown: VoiceAuraMode = 'off';

	function tick(now: number) {
		if (!ctx) return;
		const elapsed = now - last;
		if (elapsed < (aura.calm ? CALM_FRAME_MS : FRAME_MS) && shown === mode) {
			frame = requestAnimationFrame(tick);
			return;
		}
		last = now;
		const turning = shown !== mode;
		shown = mode;
		const alive = aura.step(Math.min(elapsed, 100) / 1000, {
			...size, mode, level: level(), pointer: mouse,
			origin: turning ? originPoint() : null, still
		});
		if (alive) {
			aura.draw(ctx, theme);
			frame = requestAnimationFrame(tick);
		} else {
			ctx.clearRect(0, 0, size.width, size.height);
			stop();
		}
	}

	function stop() {
		if (frame !== null) cancelAnimationFrame(frame);
		frame = null;
		release?.();
		release = null;
	}

	$effect(() => {
		if (mode !== 'off' && canvas) untrack(start);
	});

	const shows = $derived(mode !== 'off');
	// On its own, because the surface can be bound after the dots start.
	$effect(() => {
		const panel = shows ? surface?.() ?? host?.parentElement : null;
		if (!panel) return;
		const move = (event: PointerEvent) => {
			// Not over a control: there the mouse is pressing something, not playing.
			const free = event.pointerType === 'mouse' && !(event.target as Element).closest('button, a, input');
			mouse = free ? toLocal(event.clientX, event.clientY) : null;
		};
		const leave = () => { mouse = null; };
		panel.addEventListener('pointermove', move);
		panel.addEventListener('pointerleave', leave);
		return () => {
			panel.removeEventListener('pointermove', move);
			panel.removeEventListener('pointerleave', leave);
			leave();
		};
	});
	onDestroy(stop);
</script>

<div class="voice-aura" bind:this={host} data-voice-aura={mode} aria-hidden="true">
	<canvas bind:this={canvas}></canvas>
</div>

<style>
	.voice-aura {
		position: absolute;
		inset: 0;
		overflow: hidden;
		border-radius: inherit;
		pointer-events: none;
	}
	canvas { display: block; width: 100%; height: 100%; }
</style>
