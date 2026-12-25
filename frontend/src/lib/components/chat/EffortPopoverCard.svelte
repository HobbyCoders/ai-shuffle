<script lang="ts">
	/**
	 * EffortPopoverCard — the compact reasoning-effort card behind the desktop
	 * composer's effort tag (mockup: docs/design/composer-split-chips.mockup.html,
	 * state 03).
	 *
	 * Two short lines: the level's name riding over the bar (EffortBar), and the
	 * bar with the Fast service tier's bolt beside it when the picked model
	 * carries one. Where the route also offers OpenAI's Ultrafast, the same bolt
	 * cycles Standard → Fast (one bolt) → Ultrafast (two bolts) → Standard;
	 * everywhere else it toggles Fast.
	 *
	 * `value === null` means the chat never picked a level: the bar shows the one
	 * the model runs at.
	 */
	import { fastAppliesNotice, speedAppliesNotice } from '$lib/utils/fast-outcome';
	import { SPEED_NAMES, SPEED_OPTIONS, nextSpeed, pickedSpeed, ultrafastCost, type ComposerSpeed, type UltrafastBilling } from './speed-tier';
	import { Zap } from 'lucide-svelte';
	import EffortBar from './EffortBar.svelte';
	import { NO_ADJUSTABLE_EFFORT } from '$lib/constants/model-effort';

	interface ControlOption {
		value: string;
		label: string;
		description: string;
	}

	interface Props {
		options: ControlOption[];
		explanation?: string;
		defaultValue?: string | null;
		value: string | null;
		onSelect: (value: string) => void | Promise<unknown>;
		/** Whether the picked model carries the fast service tier. */
		fastSupported?: boolean;
		fastEnabled?: boolean;
		/** The chat's own Fast setting has not loaded yet (#418). */
		fastPending?: boolean;
		/** The worker said the running turn keeps its speed until the next message. */
		fastWaitsForNextMessage?: boolean;
		onToggleFast?: () => void;
		/** The route also carries Ultrafast: the bolt cycles through three tiers. */
		ultrafastSupported?: boolean;
		/** The chat's Fast runs as Ultrafast. */
		ultrafastEnabled?: boolean;
		/** How the model's Ultrafast is paid for, which words its cost line. */
		ultrafastBilling?: UltrafastBilling;
		/** Settles once the chat has answered the pick. */
		onSelectSpeed?: (speed: ComposerSpeed) => void | Promise<unknown>;
	}

	let {
		options,
		explanation = NO_ADJUSTABLE_EFFORT,
		defaultValue = null,
		value,
		onSelect,
		fastSupported = false,
		fastEnabled = false,
		fastPending = false,
		fastWaitsForNextMessage = false,
		onToggleFast,
		ultrafastSupported = false,
		ultrafastEnabled = false,
		ultrafastBilling = 'api',
		onSelectSpeed
	}: Props = $props();

	const speedPicker = $derived(fastSupported && ultrafastSupported);
	// Once this card has shown the three-tier bolt it keeps that layout until it
	// closes, even if Ultrafast goes away meanwhile (an older worker ran the
	// pick as Fast): the bolt stays where the next click expects it.
	let tierShown = $state(false);
	$effect.pre(() => { if (speedPicker) tierShown = true; });
	const tierLayout = $derived(speedPicker || tierShown);
	const costNote = $derived(ultrafastCost(ultrafastBilling));
	const speed = $derived(pickedSpeed({ fastEnabled, ultrafastSupported, ultrafastEnabled }));
	// The chat answers each pick after the worker saves it. Until every pick
	// has settled, the bolt shows and steps from the newest one asked for, so
	// a quick second click moves on from it instead of repeating it.
	let requested = $state<ComposerSpeed | null>(null);
	let inFlight = 0;
	const boltSpeed = $derived(speedPicker ? (requested ?? speed) : speed);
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

<div class="effort-pop-card" class:fast-active={fastSupported && fastEnabled && !fastPending}
	class:ultrafast-active={speedPicker && speed === 'ultrafast' && !fastPending}>
	<!-- Shown in every tier, as the phone sheet does: the card opens upward from
	     its bottom edge, so a line that came and went mid-cycle would move the
	     bolt out from under the next click. If Ultrafast goes away while the card
	     is open, the line keeps its room, unseen. -->
	{#if tierLayout && costNote}
		<p class="speed-cost" class:held={!speedPicker} aria-hidden={!speedPicker || undefined}
			data-testid="ultrafast-cost">{costNote}</p>
	{/if}

	<div aria-live="polite">
		{#if fastSupported && fastWaitsForNextMessage}
			<p class="fast-applies" data-testid="fast-applies-notice">{speedPicker ? speedAppliesNotice(speed) : fastAppliesNotice(fastEnabled)}</p>
		{/if}
	</div>

	<div class="pop-row">
		{#if options.length === 0}
			<p class="effort-explanation">{explanation}</p>
		{:else}
			<div class="bar"><EffortBar {options} {value} {defaultValue} {onSelect} /></div>
		{/if}
		{#if fastSupported}
			<!-- One bolt for Fast, two for Ultrafast. Where the route carries
			     Ultrafast each click moves one tier on and wraps to Standard. -->
			<button
				type="button"
				class="fast-toggle"
				class:tiers={tierLayout}
				class:on={boltSpeed !== 'standard' && !fastPending}
				class:pending={fastPending}
				disabled={fastPending}
				onclick={clickBolt}
				aria-pressed={fastPending ? 'mixed' : boltSpeed !== 'standard'}
				aria-busy={fastPending || undefined}
				aria-label={boltLabel}
				title={boltTitle}
				data-speed={fastPending ? undefined : boltSpeed}
				data-testid="speed-bolt"
			>
				<Zap size={13} strokeWidth={2} aria-hidden="true" />
				{#if speedPicker && boltSpeed === 'ultrafast' && !fastPending}<Zap size={13} strokeWidth={2} aria-hidden="true" />{/if}
			</button>
		{/if}
	</div>
</div>

<style>
	.effort-explanation { flex: 1; min-width: 0; margin: 0; font-size: 12px; line-height: 1.4; color: var(--muted-foreground); }
	.fast-applies {
		margin: 0 0 8px;
		font-size: 12px;
		line-height: 1.4;
		color: var(--muted-foreground);
	}
	.effort-pop-card {
		padding: 9px 10px 10px;
		min-width: 0;
		position: relative;
		isolation: isolate;
		border-radius: inherit;
	}

	/* Decorative energy stays behind the controls and never catches a click.
	   Three short passes celebrate activation, then settle to a quiet glow. */
	.effort-pop-card::before,
	.effort-pop-card::after {
		content: '';
		position: absolute;
		inset: 0;
		z-index: -1;
		border-radius: inherit;
		pointer-events: none;
		opacity: 0;
	}

	.fast-active::before {
		background: radial-gradient(ellipse at top right, color-mix(in oklch, var(--primary) 13%, transparent), transparent 75%);
		box-shadow: inset 0 0 0 1px color-mix(in oklch, var(--primary) 28%, transparent);
		opacity: 1;
	}

	.fast-active::after {
		background: linear-gradient(110deg, transparent 35%, color-mix(in oklch, var(--primary) 12%, transparent) 49%, color-mix(in oklch, var(--primary) 24%, transparent) 50%, transparent 65%);
		background-size: 300% 100%;
		animation: fast-energy-sweep 1.6s ease-out 3;
	}

	/* Ultrafast: the same sweep, quicker. */
	.ultrafast-active::after {
		animation-duration: 1s;
	}

	@keyframes fast-energy-sweep {
		0% { background-position: 100% 0; opacity: 0; }
		15% { opacity: 1; }
		70% { background-position: 0% 0; opacity: 0; }
		100% { background-position: 0% 0; opacity: 0; }
	}

	/* The bolt sits beside the bar, on its line. */
	.pop-row { display: flex; align-items: flex-end; gap: 8px; }
	.bar { --slider-height: 26px; flex: 1; min-width: 0; }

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

	.speed-cost.held {
		visibility: hidden;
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

	/* Ultrafast's cost, said while it is the picked tier. */
	.speed-cost {
		margin: 0 0 8px;
		font-size: 11.5px;
		line-height: 1.4;
		color: var(--muted-foreground);
	}

	@media (prefers-reduced-motion: reduce) {
		.fast-active::after,
		.fast-toggle.on :global(svg),
		.fast-toggle.pending {
			animation: none;
		}

		.fast-toggle {
			transition: none;
		}
	}
</style>
