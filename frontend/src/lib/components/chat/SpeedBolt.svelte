<script lang="ts">
	/**
	 * SpeedBolt: the service tier's one button, on the desktop's effort card and
	 * at the end of the phone's effort bar. It toggles Fast; where the route also
	 * offers OpenAI's Ultrafast, the same bolt cycles Standard → Fast (one bolt)
	 * → Ultrafast (two bolts) → Standard.
	 *
	 * Rendered only for a model that carries Fast. The surface around it says
	 * what a tier costs and when a change counts.
	 */
	import { Zap } from 'lucide-svelte';
	import { SPEED_NAMES, SPEED_OPTIONS, nextSpeed, pickedSpeed, type ComposerSpeed } from './speed-tier';

	interface Props {
		fastEnabled?: boolean;
		/** The chat's own Fast setting has not loaded yet (#418). */
		fastPending?: boolean;
		onToggleFast?: () => void;
		/** The route also carries Ultrafast: the bolt cycles through three tiers. */
		ultrafastSupported?: boolean;
		/** The chat's Fast runs as Ultrafast. */
		ultrafastEnabled?: boolean;
		/** Settles once the chat has answered the pick. */
		onSelectSpeed?: (speed: ComposerSpeed) => void | Promise<unknown>;
		/** Keep the two-bolt width in every tier. */
		tiers?: boolean;
		/** The icon's size in px. */
		size?: number;
		/** A press leaves the focus where it is (the phone's open keyboard). */
		onmousedown?: (event: MouseEvent) => void;
		/** The tier the bolt shows: the newest one asked for, until the chat has answered. */
		shown?: ComposerSpeed;
	}

	let {
		fastEnabled = false,
		fastPending = false,
		onToggleFast,
		ultrafastSupported: speedPicker = false,
		ultrafastEnabled = false,
		onSelectSpeed,
		tiers = speedPicker,
		size = 13,
		onmousedown,
		shown = $bindable()
	}: Props = $props();

	const speed = $derived(pickedSpeed({ fastEnabled, ultrafastSupported: speedPicker, ultrafastEnabled }));
	// The chat answers each pick after the worker saves it. Until every pick
	// has settled, the bolt shows and steps from the newest one asked for, so
	// a quick second click moves on from it instead of repeating it.
	let requested = $state<ComposerSpeed | null>(null);
	let inFlight = 0;
	const boltSpeed = $derived(speedPicker ? (requested ?? speed) : speed);
	$effect.pre(() => { shown = boltSpeed; });
	const upcoming = $derived(nextSpeed(boltSpeed, speedPicker));
	const boltLabel = $derived(fastPending ? (speedPicker ? 'Speed: loading' : 'Fast mode: loading')
		: speedPicker ? `Speed: ${SPEED_NAMES[boltSpeed]}` : 'Fast mode');
	const boltTitle = $derived.by(() => {
		if (fastPending) return `${speedPicker ? 'Speed' : 'Fast mode'}: loading this chat's own setting`;
		if (!speedPicker) return 'Fast mode: faster output at a higher price. Switching clears the prompt cache.';
		const next = upcoming === 'standard' ? 'Click to go back to Standard.'
			: `Click for ${SPEED_OPTIONS.find((option) => option.value === upcoming)?.title}`;
		return `Speed: ${SPEED_NAMES[boltSpeed]}. ${next}`;
	});

	function clickBolt() {
		if (fastPending) return;
		if (!speedPicker) { onToggleFast?.(); return; }
		const target = upcoming;
		requested = target;
		inFlight++;
		// A refused pick falls back to the tier in force once nothing is pending.
		void Promise.resolve(onSelectSpeed?.(target)).catch(() => {}).finally(() => {
			if (--inFlight === 0) requested = null;
		});
	}
</script>

<!-- One bolt for Fast, two for Ultrafast. Where the route carries
     Ultrafast each click moves one tier on and wraps to Standard. -->
<button
	type="button"
	class="fast-toggle"
	class:tiers
	class:on={boltSpeed !== 'standard' && !fastPending}
	class:pending={fastPending}
	disabled={fastPending}
	{onmousedown}
	onclick={clickBolt}
	aria-pressed={fastPending ? 'mixed' : boltSpeed !== 'standard'}
	aria-busy={fastPending || undefined}
	aria-label={boltLabel}
	title={boltTitle}
	data-speed={fastPending ? undefined : boltSpeed}
	data-testid="speed-bolt"
>
	<Zap {size} strokeWidth={2} aria-hidden="true" />
	{#if speedPicker && boltSpeed === 'ultrafast' && !fastPending}<Zap {size} strokeWidth={2} aria-hidden="true" />{/if}
</button>

<style>
	.fast-toggle {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		min-width: 26px;
		height: 26px;
		padding: 0 6px;
		background: var(--ctl-track);
		border: 0;
		border-radius: 6px;
		color: var(--muted-foreground);
		cursor: pointer;
		transition: background-color 0.12s ease, color 0.12s ease;
	}

	.fast-toggle:hover {
		color: var(--foreground);
	}

	.fast-toggle.on {
		background: color-mix(in oklab, var(--primary) 18%, var(--card));
		color: var(--primary);
		box-shadow: 0 0 12px color-mix(in oklch, var(--primary) 20%, transparent);
	}

	.fast-toggle.on :global(svg) {
		fill: currentColor;
		animation: fast-bolt-charge 480ms ease-out;
	}

	/* The click always lands on the button itself. Leaving Ultrafast removes
	   the second bolt mid-click, and the dock's click-outside check would read
	   a detached target as a click outside the popover and close it. */
	.fast-toggle :global(svg) {
		pointer-events: none;
	}

	/* Ultrafast: the second bolt tucks behind the first. */
	.fast-toggle :global(svg + svg) {
		margin-left: -5px;
	}

	/* A three-tier bolt keeps the two-bolt width (13 + 13 - 5 + 12 px padding) in
	   every tier, so repeated clicks on one spot all reach it. */
	.fast-toggle.tiers {
		min-width: 33px;
	}

	@keyframes fast-bolt-charge {
		0% { transform: scale(0.75) rotate(12deg); }
		55% { transform: scale(1.18) rotate(-8deg); }
		100% { transform: scale(1) rotate(0); }
	}

	/* Waiting for the chat's own value (#418): neither on nor off. */
	.fast-toggle.pending {
		cursor: progress;
		color: var(--subtle-foreground, var(--muted-foreground));
		animation: fast-pending 1.4s ease-in-out infinite;
	}

	@keyframes fast-pending {
		0%, 100% { opacity: 0.4; }
		50% { opacity: 0.9; }
	}

	.fast-toggle:focus-visible {
		outline: 1px solid var(--primary);
		outline-offset: 2px;
	}

	@media (prefers-reduced-motion: reduce) {
		.fast-toggle.on :global(svg),
		.fast-toggle.pending {
			animation: none;
		}

		.fast-toggle {
			transition: none;
		}
	}
</style>
