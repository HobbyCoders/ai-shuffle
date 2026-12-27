<script lang="ts">
	/**
	 * EffortPopoverCard — the compact reasoning-effort card behind the desktop
	 * composer's effort tag (mockup: docs/design/composer-split-chips.mockup.html,
	 * state 03).
	 *
	 * Two short lines: the level's name riding over the bar (EffortBar), and the
	 * bar with the Fast service tier's bolt beside it when the picked model
	 * carries one (SpeedBolt, which the phone's effort bar shares).
	 *
	 * `value === null` means the chat never picked a level: the bar shows the one
	 * the model runs at.
	 */
	import { fastAppliesNotice, speedAppliesNotice } from '$lib/utils/fast-outcome';
	import { pickedSpeed, ultrafastCost, type ComposerSpeed, type UltrafastBilling } from './speed-tier';
	import EffortBar from './EffortBar.svelte';
	import SpeedBolt from './SpeedBolt.svelte';
	import './speed-energy.css';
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
</script>

<div class="effort-pop-card speed-energy" class:fast-active={fastSupported && fastEnabled && !fastPending}
	class:ultrafast-active={speedPicker && speed === 'ultrafast' && !fastPending}>
	<!-- Shown in every tier: the card opens upward from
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
			<SpeedBolt {fastEnabled} {fastPending} {onToggleFast} {ultrafastSupported} {ultrafastEnabled} {onSelectSpeed} tiers={tierLayout} />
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

	/* The bolt sits beside the bar, on its line. */
	.pop-row { display: flex; align-items: flex-end; gap: 8px; }
	.bar { --slider-height: 26px; flex: 1; min-width: 0; }

	.speed-cost.held {
		visibility: hidden;
	}

	/* Ultrafast's cost, said while it is the picked tier. */
	.speed-cost {
		margin: 0 0 8px;
		font-size: 11.5px;
		line-height: 1.4;
		color: var(--muted-foreground);
	}
</style>
