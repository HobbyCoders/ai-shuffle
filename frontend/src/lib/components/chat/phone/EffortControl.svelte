<script lang="ts">
	/**
	 * EffortControl: the composer's one effort control. The reasoning-effort bar
	 * with the level in words before it and the speed's bolt after it, on the
	 * composer's status line (ComposerLine) and in a new chat's panel
	 * (ComposerPanel). When a change of speed counts only from the next message,
	 * it says so.
	 */
	import { fastAppliesNotice, speedAppliesNotice } from '$lib/utils/fast-outcome';
	import EffortBar from '../EffortBar.svelte';
	import SpeedBolt from '../SpeedBolt.svelte';
	import { SPEED_NAMES, pickedSpeed, shownSpeed, type ComposerSpeed } from '../speed-tier';
	import '../speed-energy.css';
	import type { ComposerSetupState } from '../composer-shell';
	import { phoneLayout } from './phone-layout.svelte';

	interface Props {
		setup: ComposerSetupState;
		/** The notes take room under the bar instead of floating over it. */
		notesInFlow?: boolean;
		onEffort?: (value: string) => void;
		/** The bolt, for a model with Fast alone and for one with Ultrafast too. */
		onToggleFast?: () => void;
		onSelectSpeed?: (speed: ComposerSpeed) => void | Promise<unknown>;
	}

	let { setup, notesInFlow = false, onEffort, onToggleFast, onSelectSpeed }: Props = $props();

	let level = $state<{ text: string; down: boolean }>();
	const effortAdjusts = $derived(!!onEffort && !setup.modelLocked && (setup.effortOptions?.length ?? 0) > 0);
	const speed = $derived(setup.speed ?? null);
	const speedAdjusts = $derived(!!speed && !setup.modelLocked);
	/** The status line closes on a pick, so its arrow keys wait for Enter. A desktop's panel stays open. */
	const deferred = $derived(phoneLayout.active || !notesInFlow);
	/** The speed the next turn asks for. */
	const lineSpeed = $derived(speed ? shownSpeed({ ...speed, fastSupported: true }) : 'standard');
	/** The speed the bolt shows: the newest one asked for. */
	let stepped = $state<ComposerSpeed>();
	const speedNow = $derived(speed ? (stepped ?? pickedSpeed(speed)) : 'standard');
	const notes = $derived.by(() => {
		if (!speed || !speedAdjusts || speed.fastPending) return [];
		const all: { id: string; text: string }[] = [];
		if (speed.fastWaitsForNextMessage) {
			all.push({ id: 'fast-applies-notice', text: speed.ultrafastSupported ? speedAppliesNotice(pickedSpeed(speed)) : fastAppliesNotice(speed.fastEnabled) });
		}
		return all;
	});
	/** A press keeps the focus, so an open keyboard stays open. */
	const keepFocus = (event: MouseEvent) => event.preventDefault();
</script>

<div class="effort speed-energy" class:in-flow={notesInFlow} role="group" aria-label={effortAdjusts ? 'Reasoning effort' : 'Speed'}
	class:fast-active={speedAdjusts && !!speed?.fastEnabled && !speed.fastPending} class:ultrafast-active={speedAdjusts && lineSpeed === 'ultrafast'}>
	<span class="speed-flow" aria-hidden="true"></span>
	{#if effortAdjusts && setup.effortOptions && onEffort}
		<span class="level" aria-hidden="true">{level?.text}</span>
		<EffortBar options={setup.effortOptions} value={setup.effortValue} defaultValue={setup.effortDefault} {deferred} names={false} bind:level onSelect={onEffort} />
	{:else}
		<span class="level alone">{[setup.effort, speed?.fastPending ? 'Speed' : SPEED_NAMES[speedNow]].filter(Boolean).join(', ')}</span>
	{/if}
	{#if speed && speedAdjusts}
		<SpeedBolt {...speed} size={18} onmousedown={keepFocus} bind:shown={stepped} {onToggleFast} {onSelectSpeed} />
	{/if}
	<div class="notes" role="status">
		{#each notes as note (note.id)}<p data-testid={note.id}>{note.text}</p>{/each}
	</div>
</div>

<style>
	.effort {
		--slider-height: 34px;
		position: relative;
		display: flex;
		align-items: center;
		gap: 14px;
		padding: 5px 8px;
		border-radius: 14px;
		isolation: isolate;
	}
	/* The controls' own grey, made solid: the light behind them must not show through. */
	@media (forced-colors: none) {
		.effort { --ctl-track: color-mix(in srgb, var(--foreground) 16%, var(--under, var(--background))); }
	}
	.level { flex: none; min-width: 4.4em; font-size: 15px; font-weight: 550; color: var(--foreground); }
	.effort :global(.effort-bar) { flex: 1; min-width: 0; }
	.level.alone { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	/* A model with one level: the level is a button. */
	.effort :global(.single) { min-height: 44px; margin-block: -5px; border-radius: 12px; font-size: 15px; }
	/* The desktop's bolt, as high as the bar, on a 44px target of one width in every speed. */
	.effort :global(.fast-toggle) { position: relative; flex: none; width: 44px; height: 34px; border-radius: 8px; }
	.effort :global(.fast-toggle)::after { content: ''; position: absolute; inset: -5px 0; }
	.effort :global(.fast-toggle svg + svg) { margin-left: -7px; }
	/* A touch screen keeps :hover on what was tapped last. */
	@media (hover: none) { .effort :global(.fast-toggle:not(.on):hover) { color: var(--muted-foreground); } }
	/* Floats: it takes no room and no taps. */
	.notes {
		position: absolute;
		inset: auto 8px calc(100% + 6px);
		pointer-events: none;
	}
	.notes:not(:empty) { padding: 8px 10px; border-radius: 12px; background: var(--popover); box-shadow: 0 0 0 1px var(--menu-border), var(--menu-shadow); }
	.notes p { margin: 0; font-size: 13px; line-height: 18px; text-wrap: balance; color: var(--muted-foreground); }
	.notes p + p { margin-top: 4px; }
	.in-flow { flex-wrap: wrap; }
	.in-flow .notes { position: static; flex: 1 0 100%; }
	.in-flow .notes:not(:empty) { margin-top: -6px; padding: 0; background: none; box-shadow: none; }
	.in-flow .notes:empty { display: none; }
</style>
