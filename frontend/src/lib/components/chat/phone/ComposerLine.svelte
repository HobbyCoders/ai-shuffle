<script lang="ts">
	/**
	 * The status line above the composer's box, in a running chat
	 * (docs/specs/phone-chat-controls.md): the model, its effort and how full
	 * this chat's context is, each one tap from changing or reading more. The
	 * track under it fills with the context. A plan limit is named only when it
	 * is nearly used up. It never says that the agent works: the transcript does.
	 *
	 * After a tap on the effort its bar takes the line's place, with the speed's
	 * bolt at its end. That moves neither the box, the keyboard nor the send
	 * button. Choosing, a tap elsewhere, Escape and Android Back put the line back.
	 */
	import { onDestroy, tick, untrack } from 'svelte';
	import { Lock } from 'lucide-svelte';
	import { overlayEntry } from '$lib/navigation/app-history.svelte';
	import { activeSession } from '$lib/stores/active-session';
	import SpeedLabel from '../SpeedLabel.svelte';
	import { SPEED_NAMES, effortSpeedLabel, shownSpeed, type ComposerSpeed } from '../speed-tier';
	import type { ComposerSetupState, ComposerSheetKind, ComposerUsageState } from '../composer-shell';
	import EffortControl from './EffortControl.svelte';

	interface Props {
		/** A sheet is open, and which one: for the expanded states. */
		sheetOpen: boolean;
		openSheet?: ComposerSheetKind | null;
		onOpenSheet?: (kind: ComposerSheetKind) => void;
		/** What runs this chat. */
		setup?: ComposerSetupState | null;
		usage?: ComposerUsageState | null;
		onEffort?: (value: string) => void;
		/** The bolt, for a model with Fast alone and for one with Ultrafast too. */
		onToggleFast?: () => void;
		onSelectSpeed?: (speed: ComposerSpeed) => void | Promise<unknown>;
		/** The effort cannot be changed on the line: what a tap on it opens instead. */
		onNoEffort?: () => void;
		/** The sheet's DOM id, for the buttons' `aria-controls`. */
		panelId?: string;
	}

	let {
		sheetOpen, openSheet = null, onOpenSheet, setup = null, usage = null, onEffort, onToggleFast, onSelectSpeed, onNoEffort, panelId
	}: Props = $props();

	// ── The words on the line ─────────────────────────────────────────────
	const reading = $derived(usage?.read ? usage : null);
	const contextWords = $derived(
		!reading ? 'Usage' : reading.used !== null ? `Context ${reading.used}` : reading.over ? 'Context over limit' : `Context ${reading.percent}%`
	);
	const usageName = $derived(
		[
			!reading ? 'Usage'
				: reading.used !== null ? `Context and usage: ${reading.used} tokens in this chat's context`
				: reading.over ? "Context and usage: this chat's context is over the limit"
				: `Context and usage: this chat's context is ${reading.percent}% full`,
			usage?.plan?.text ?? ''
		].filter(Boolean).join(', ')
	);
	const filled = $derived(!reading || reading.used !== null ? 0 : reading.over ? 1 : Math.max(0.02, reading.percent / 100));

	let root = $state<HTMLElement | null>(null);

	// ── The effort bar ────────────────────────────────────────────────────
	let effortOpen = $state(false);
	let effortTimer: ReturnType<typeof setTimeout> | undefined;
	const effortAdjusts = $derived(!!onEffort && !setup?.modelLocked && (setup?.effortOptions?.length ?? 0) > 0);
	const speed = $derived(setup?.speed ?? null);
	const speedAdjusts = $derived(!!speed && !setup?.modelLocked);
	/** There is something to change on the bar. */
	const barAdjusts = $derived(effortAdjusts || speedAdjusts);
	/** The speed the next turn asks for, drawn into the effort word. */
	const lineSpeed = $derived(speed ? shownSpeed({ ...speed, fastSupported: true }) : 'standard');
	/** A model with Fast and no levels: the word names the setting, not its value, so it keeps one width.
	    Locked, there is nothing to set: it names the speed, when that is not Standard. */
	const effortWord = $derived(setup?.effort || (speedAdjusts ? 'Speed' : lineSpeed === 'standard' ? '' : SPEED_NAMES[lineSpeed]));
	/** The bar shows where the thumb landed before the line comes back. */
	const EFFORT_REST_MS = 380;

	async function openEffort(keys: boolean) {
		if (!barAdjusts) return onNoEffort?.();
		clearTimeout(effortTimer);
		effortOpen = true;
		entry.opened();
		await tick();
		if (keys) root?.querySelector<HTMLElement>('.effort :is(input, button)')?.focus({ preventScroll: true });
	}
	/** The bolt was reached for: a level that is resting no longer closes the bar. */
	const stay = () => clearTimeout(effortTimer);
	function closeEffort() {
		if (!effortOpen) return;
		clearTimeout(effortTimer);
		const held = root?.querySelector('.effort')?.contains(document.activeElement);
		effortOpen = false;
		entry.dismissed();
		if (held) void tick().then(() => root?.querySelector<HTMLElement>('[data-line="effort"]')?.focus({ preventScroll: true }));
	}
	function pickEffort(value: string) {
		if (value !== setup?.effortValue) onEffort?.(value);
		clearTimeout(effortTimer);
		effortTimer = setTimeout(closeEffort, EFFORT_REST_MS);
	}
	// Another model or chat may have other levels, or none.
	$effect(() => { if (!barAdjusts) untrack(closeEffort); });

	// ── Putting the line back ─────────────────────────────────────────────
	const entry = overlayEntry('composerLine', closeEffort);
	// Another chat starts from its own line.
	let chat: string | null | undefined;
	$effect(() => {
		const next = $activeSession.sessionId ?? null;
		if (chat !== undefined && next !== chat) untrack(closeEffort);
		chat = next;
	});
	onDestroy(() => {
		clearTimeout(effortTimer);
		if (untrack(() => effortOpen)) entry.dismissed();
		entry.release();
	});
	function pressElsewhere(event: PointerEvent) {
		if (!effortOpen || !(event.target instanceof Element)) return;
		if (root?.contains(event.target) && event.target.closest('.effort')) {
			if (event.target.closest('.fast-toggle')) stay();
			return;
		}
		closeEffort();
	}
	function escape(event: KeyboardEvent) {
		if (!effortOpen || event.key !== 'Escape' || event.defaultPrevented) return;
		event.preventDefault();
		event.stopPropagation();
		closeEffort();
	}
	/** A press on the line keeps the focus, so an open keyboard stays open. */
	const keepFocus = (event: MouseEvent) => event.preventDefault();
</script>

<svelte:window onpointerdowncapture={pressElsewhere} onkeydowncapture={escape} />

<div class="composer-line" class:out={effortOpen} bind:this={root} data-no-drawer-swipe>
	<div class="status" class:aside={effortOpen} role="group" aria-label="Model and usage" inert={effortOpen}>
		<div class="words">
			{#if setup?.model}
				<button type="button" class="word model" class:other={!!setup.modelWarn} title={setup.modelWarn} data-line="model" aria-haspopup="dialog" aria-controls={panelId} aria-expanded={sheetOpen && openSheet === 'model'}
					aria-label={`Model: ${setup.model}${setup.modelLocked ? ', locked for this chat' : ''}`} onmousedown={keepFocus} onclick={() => onOpenSheet?.('model')}
				>{#if setup.modelLocked}<Lock size={13} strokeWidth={2} aria-hidden="true" />{/if}<span class="cut">{setup.model}</span></button>
			{/if}
			{#if effortWord}
				<button type="button" class="word" data-line="effort" aria-label={setup?.effort ? effortSpeedLabel('Effort: ', setup.effort, lineSpeed) : `Speed: ${speed?.fastPending ? 'loading' : SPEED_NAMES[lineSpeed]}`} aria-expanded={barAdjusts ? effortOpen : undefined}
					disabled={setup?.modelLocked} onmousedown={keepFocus} onclick={(event) => void openEffort(event.detail === 0)}><SpeedLabel text={effortWord} speed={lineSpeed} bolt={!!speed} /></button>
			{/if}
			<button type="button" class="word usage" data-line="usage" class:warning={reading?.severity === 'warning'} class:danger={reading?.severity === 'danger' || reading?.over}
				aria-haspopup="dialog" aria-controls={panelId} aria-expanded={sheetOpen && openSheet === 'usage'} aria-label={usageName} onmousedown={keepFocus} onclick={() => onOpenSheet?.('usage')}
			>{#if usage?.plan}<span class="plan" class:danger={usage.plan.over}>{usage.plan.text}</span>{/if}<span class="context" class:yields={!!usage?.plan}>{contextWords}</span></button>
		</div>
		<div class="track" data-context-track aria-hidden="true"><i class={reading?.over ? 'danger' : reading?.severity} style:transform={`scaleX(${filled})`}></i></div>
	</div>

	{#if effortOpen && setup}
		<div class="bar">
			<EffortControl {setup} onEffort={onEffort ? pickEffort : undefined}
				onToggleFast={() => { stay(); onToggleFast?.(); }} onSelectSpeed={(next) => { stay(); return onSelectSpeed?.(next); }} />
		</div>
	{/if}
</div>

<style>
	.composer-line { position: relative; container-type: inline-size; }
	/* Over what stands above the line while the effort bar has a note to show there. */
	.composer-line.out { z-index: 21; }

	button {
		border: 0;
		background: transparent;
		color: inherit;
		font: inherit;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -3px; border-radius: 12px; }

	/* ── Status ─────────────────────────────────────────────────────────── */
	.status {
		padding: 0 14px 6px;
		transition: opacity 0.16s ease, transform var(--dur-move) var(--spring-move), visibility 0s;
	}
	.status.aside { visibility: hidden; opacity: 0; transform: translateY(-6px); transition: opacity 0.12s ease, transform var(--dur-quick) ease, visibility 0s linear 0.12s; }
	/* With very large text the reading takes a second line rather than being cut. */
	.words { display: flex; flex-wrap: wrap; align-items: center; margin: 0 -8px; }
	.word {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 5px;
		flex: none;
		min-width: 44px;
		min-height: 44px;
		padding: 0 8px;
		color: var(--muted-foreground);
		font-size: 15px;
		line-height: 20px;
		white-space: nowrap;
		font-variant-numeric: tabular-nums;
	}
	.word:active { opacity: 0.55; }
	.word:disabled { cursor: default; opacity: 1; }
	.word.model { max-width: 46%; color: var(--foreground); font-weight: 550; }
	.cut { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	.usage { gap: 12px; margin-left: auto; }
	.usage.warning .context, .plan { color: color-mix(in oklab, var(--warning) 68%, var(--foreground)); }
	.usage.danger .context, .plan.danger { color: var(--destructive); }
	/* Narrow, with a limit to name: the track and the button's name keep the reading. */
	@container (max-width: 21.5rem) { .context.yields { display: none; } }

	.track { height: 2px; overflow: hidden; border-radius: 1px; background: color-mix(in oklab, var(--foreground) 12%, transparent); }
	.track i { display: block; height: 100%; border-radius: inherit; background: var(--foreground); transform-origin: 0 50%; transition: transform var(--dur-move) var(--spring-move), background-color 0.2s ease; }
	.track i.warning { background: var(--warning); }
	.track i.danger { background: var(--destructive); }

	/* The bar is 14px from the screen's edges; the streaks (speed-energy.css) reach past it. */
	.bar { position: absolute; inset: auto 6px 4px; animation: line-in var(--dur-move) var(--spring-move); }
	@keyframes line-in { from { opacity: 0; transform: translateX(-10px) scaleX(0.96); } }

	@media (prefers-reduced-motion: reduce) {
		.status, .status.aside, .track i { transition: none; }
		.bar { animation: none; }
	}
</style>
