<script lang="ts">
	/**
	 * Slide to answer: Deny as a word, then a rail with a knob at its start.
	 * Sliding the knob to the end approves; it follows the finger and springs
	 * back short of the end. A tap on the rail only nudges the knob, so a stray
	 * tap never approves. The knob takes the arrow keys, and an Approve button
	 * that shows itself on focus answers for a keyboard or a screen reader.
	 *
	 * `armed` holds back taps for a moment after the request appears (a tap
	 * meant for something else must not answer it), the same rule as the
	 * desktop permission prompt.
	 */
	import { untrack } from 'svelte';
	import { Check, ChevronRight } from 'lucide-svelte';
	import { knobFraction, slideApproves } from '$lib/components/chat/phone/quick-controls';
	import { play } from '$lib/motion/move';

	interface Props {
		approveLabel?: string;
		denyLabel?: string;
		disabled?: boolean;
		/** Off because the chat is disconnected, so it looks off. A sent answer does not. */
		offline?: boolean;
		armed?: boolean;
		/** How far the knob is along the rail, 0 to 1. */
		travelled?: number;
		onApprove: () => void;
		onDeny: () => void;
	}

	let { approveLabel = 'Approve', denyLabel = 'Deny', disabled = false, offline = false, armed = true, travelled = $bindable(0), onApprove, onDeny }: Props = $props();

	let railRef = $state<HTMLElement | null>(null);
	let knobRef = $state<HTMLElement | null>(null);
	let dragging = $state(false);
	let dragId = -1;
	let startX = 0;
	let travel = $state(0);

	const ready = $derived(slideApproves(travelled));
	const slideLabel = $derived(`Slide to ${approveLabel.charAt(0).toLowerCase()}${approveLabel.slice(1)}`);

	const railTravel = () => Math.max(1, (railRef?.clientWidth ?? 0) - (knobRef?.offsetWidth ?? 48) - 8);

	// The answer did not go through: the knob goes back to its start.
	$effect(() => {
		if (!disabled) untrack(() => { if (!dragging) travelled = 0; });
	});

	function approve() {
		travel = railTravel();
		travelled = 1;
		onApprove();
	}

	function pointerDown(event: PointerEvent) {
		if (disabled || event.button !== 0) return;
		dragId = event.pointerId;
		travel = railTravel();
		startX = event.clientX;
		dragging = true;
		try { knobRef?.setPointerCapture?.(event.pointerId); } catch { /* synthetic pointer */ }
		event.preventDefault();
	}

	function pointerMove(event: PointerEvent) {
		if (event.pointerId !== dragId) return;
		travelled = knobFraction(event.clientX - startX, travel);
	}

	function pointerUp(event: PointerEvent) {
		if (event.pointerId !== dragId) return;
		dragId = -1;
		dragging = false;
		if (event.type !== 'pointercancel' && slideApproves(travelled)) {
			navigator.vibrate?.(16);
			approve();
		} else travelled = 0;
	}

	function keydown(event: KeyboardEvent) {
		if (disabled) return;
		if (event.key === 'ArrowRight' || event.key === 'ArrowUp') travelled = Math.min(1, travelled + 0.5);
		else if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') travelled = Math.max(0, travelled - 0.5);
		else if (event.key === 'Escape' && travelled !== 0) travelled = 0;
		else return;
		travel = railTravel();
		event.preventDefault();
		event.stopPropagation();
		if (travelled >= 1) approve();
	}

	function tap(answer: () => void) {
		if (disabled || !armed) return;
		answer();
	}

	/** Say how the rail works without answering. */
	function nudge(event: MouseEvent) {
		if (disabled || dragging || travelled || knobRef?.contains(event.target as Node)) return;
		play(knobRef, [{ transform: 'none' }, { transform: 'translateX(18px)', offset: 0.3 }, { transform: 'none' }]);
	}
</script>

<div class="answer" class:offline role="group" aria-label={`${approveLabel} or ${denyLabel.toLowerCase()}`} data-no-drawer-swipe>
	<button type="button" class="rail-end deny" {disabled} onclick={() => tap(onDeny)}>{denyLabel}</button>
	<!-- A tap here only shows how it works; the knob and the button inside answer. -->
	<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
	<div class="rail" class:dragging class:ready class:disabled bind:this={railRef} onclick={nudge}
		style:--x={`${travelled * (travel || 0)}px`} style:--left={1 - travelled}>
		<span class="rail-label" aria-hidden="true">{slideLabel}</span>
		<span class="fill" aria-hidden="true"></span>
		<div
			bind:this={knobRef}
			class="knob"
			role="slider"
			tabindex={disabled ? -1 : 0}
			aria-label={slideLabel}
			aria-valuemin={0}
			aria-valuemax={1}
			aria-valuenow={Number(travelled.toFixed(2))}
			aria-disabled={disabled || undefined}
			onpointerdown={pointerDown}
			onpointermove={pointerMove}
			onpointerup={pointerUp}
			onpointercancel={pointerUp}
			onkeydown={keydown}
		>
			{#if ready}<Check size={20} aria-hidden="true" />{:else}<ChevronRight size={20} aria-hidden="true" />{/if}
		</div>
		<button type="button" class="rail-end approve" {disabled} onclick={(event) => { event.stopPropagation(); tap(approve); }}>{approveLabel}</button>
	</div>
</div>

<style>
	.answer { display: flex; align-items: center; gap: 8px; }
	.answer.offline { opacity: 0.5; }
	.rail-end {
		border: 0;
		background: transparent;
		color: var(--foreground);
		font: inherit;
		font-size: 1rem;
		font-weight: 600;
		line-height: 1.2;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	/* What the answer covers can always be read, so a longer label wraps. */
	.deny { flex: none; min-width: 60px; max-width: 34%; min-height: 52px; margin-left: -8px; padding: 0 8px; border-radius: 26px; text-align: start; text-wrap: balance; }
	.deny:active { opacity: 0.6; }
	.rail-end:disabled { cursor: default; }

	.rail {
		--knob: 48px;
		position: relative;
		display: grid;
		flex: 1;
		align-items: center;
		min-width: 0;
		min-height: 56px;
		border-radius: 28px;
		background: color-mix(in oklab, var(--foreground) 8%, transparent);
		overflow: hidden;
		user-select: none;
		-webkit-user-select: none;
	}
	.fill {
		position: absolute;
		inset: 0;
		background: var(--primary);
		clip-path: inset(0 calc(100% - var(--knob) - 8px - var(--x)) 0 0 round 28px);
		opacity: calc((1 - var(--left)) * 6);
		transition: clip-path var(--dur-quick) var(--spring-quick), opacity var(--dur-quick);
	}
	/* Clear of the resting knob on the left and as much on the right, so it is
	   centred in the room the knob leaves. */
	.rail-label {
		grid-area: 1 / 1;
		padding: 6px 16px 6px calc(var(--knob) + 16px);
		color: var(--muted-foreground);
		font-size: 0.9375rem;
		line-height: 1.25;
		text-align: center;
		text-wrap: balance;
		overflow-wrap: anywhere;
		opacity: calc(var(--left) * 1.6 - 0.6);
		pointer-events: none;
	}
	.knob {
		position: absolute;
		left: 4px;
		top: calc(50% - var(--knob) / 2);
		display: grid;
		place-items: center;
		width: var(--knob);
		height: var(--knob);
		border-radius: 50%;
		background: var(--action);
		color: var(--action-foreground);
		transform: translateX(var(--x));
		transition: transform var(--dur-quick) var(--spring-quick);
		cursor: grab;
		touch-action: none;
		-webkit-tap-highlight-color: transparent;
	}
	.dragging .knob { cursor: grabbing; }
	.dragging .knob, .dragging .fill { transition: none; }
	/* A finger is wider than the knob. */
	.knob::after { content: ''; position: absolute; inset: -4px -12px -4px -4px; }
	/* For the keyboard and screen readers: on the rail once it has the focus. */
	.approve {
		position: absolute;
		inset: 4px 4px 4px auto;
		width: 1px;
		overflow: hidden;
		padding: 0;
		border-radius: 24px;
		opacity: 0;
		white-space: nowrap;
		pointer-events: none;
	}
	.approve:focus-visible { width: auto; padding: 0 18px; background: var(--action); color: var(--action-foreground); opacity: 1; pointer-events: auto; }
	.knob:focus-visible, .rail-end:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.knob:focus-visible { outline-offset: 2px; }
	@media (prefers-reduced-motion: reduce) {
		.knob, .fill { transition: none; }
	}
</style>
