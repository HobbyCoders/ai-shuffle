<script lang="ts" module>
	/**
	 *  - `idle`: not started, or waiting for its turn
	 *  - `handoff`: starting, or running somewhere else
	 *  - `active`: working now
	 *  - `done`, `failed`, `cancelled` (stopped, dismissed, skipped)
	 *  - `blocked`: cannot start until something else changes
	 *  - `attention`: waiting for the person
	 */
	export type WorkState = 'idle' | 'handoff' | 'active' | 'done' | 'failed' | 'cancelled' | 'blocked' | 'attention';
</script>

<script lang="ts">
	/**
	 * StateIcon: where a piece of work stands, as one family of ring glyphs. Tool
	 * calls, agents, plan steps, git steps and chats all read the same way.
	 *
	 * It draws itself in when the state changes, never when it first appears: a
	 * long transcript opens still. `draw` asks for it on arrival too. Only
	 * `active` keeps moving, by turning the whole drawing, which the compositor
	 * does without a repaint.
	 *
	 * Decorative by default; pass `label` where no text beside it says the state.
	 */
	import { untrack } from 'svelte';

	interface Props {
		state: WorkState;
		size?: number;
		label?: string;
		/** Take the text colour instead of the state's own. */
		plain?: boolean;
		draw?: boolean;
		/** A record, not live work: `active` rests half full instead of turning. */
		still?: boolean;
		class?: string;
		'data-testid'?: string;
	}

	let { state: current, size = 16, label, plain = false, draw = false, still = false, class: className = '', 'data-testid': testid }: Props = $props();

	let last = untrack(() => current);
	let leaving = $state<WorkState | null>(null);
	let moved = $state(untrack(() => draw));
	$effect.pre(() => {
		if (current === last) return;
		leaving = last;
		last = current;
		moved = true;
	});
</script>

{#snippet glyph(kind: WorkState)}
	{#if kind === 'idle'}
		<circle class="dashes" cx="12" cy="12" r="9.6" stroke-dasharray="1.6 5.94" stroke-dashoffset="0.8" />
	{:else if kind === 'cancelled'}
		<circle class="dashes" cx="12" cy="12" r="9.6" stroke-dasharray="0.6 6.94" stroke-dashoffset="0.3" />
		<path class="cross" d="m9 9 6 6M15 9l-6 6" />
	{:else if kind === 'handoff'}
		<path class="ring" pathLength="1" d="M12 2.4a9.6 9.6 0 0 0 0 19.2" />
		<path class="arrow" d="M8 12h7.6M12.4 8.8l3.2 3.2-3.2 3.2" />
		<g class="ahead"><path d="M21.6 11.6v.8" /><path d="M21.6 11.6v.8" transform="rotate(-45 12 12)" /><path d="M21.6 11.6v.8" transform="rotate(45 12 12)" /></g>
	{:else}
		<circle class="ring" class:late={kind === 'blocked'} pathLength="1" cx="12" cy="12" r="9.6" transform={kind === 'blocked' ? 'rotate(-45 12 12)' : 'rotate(-90 12 12)'} />
		{#if kind === 'active'}
			<!-- Half a disc, drawn as a thick half circle so it can sweep open. -->
			<circle class="pie" cx="12" cy="12" r="3.05" stroke-width="6.1" stroke-linecap="butt" pathLength="2" stroke-dasharray="1 1" transform="rotate(-90 12 12)" />
		{:else if kind === 'done'}
			<path class="tick" pathLength="1" d="m8.3 12.5 2.5 2.5 4.9-5.6" />
			<circle class="pulse" cx="12" cy="12" r="9.6" />
		{:else if kind === 'failed'}
			<path class="cross" d="m9 9 6 6M15 9l-6 6" />
		{:else if kind === 'blocked'}
			<path class="slash" pathLength="1" d="M18.4 5.6 5.6 18.4" />
		{:else if kind === 'attention'}
			<path class="bang" d="M12 7.3v5.2M12 16.5v.01" />
		{/if}
	{/if}
{/snippet}

<span class="state-icon {className}" class:plain class:still data-work-state={current} data-testid={testid}
	role={label ? 'img' : undefined} aria-label={label} aria-hidden={label ? undefined : 'true'}
	style:width="{size}px" style:height="{size}px">
	{#if leaving}
		<svg class="glyph leaving {leaving}" viewBox="0 0 24 24" onanimationend={() => (leaving = null)}>{@render glyph(leaving)}</svg>
	{/if}
	{#key current}
		<svg class="glyph {current}" class:draw={moved} viewBox="0 0 24 24">{@render glyph(current)}</svg>
	{/key}
</span>

<style>
	.state-icon { position: relative; display: inline-block; flex: none; vertical-align: middle; }
	.glyph {
		position: absolute;
		inset: 0;
		display: block;
		width: 100%;
		height: 100%;
		overflow: visible;
		fill: none;
		stroke: currentColor;
		stroke-width: 2.4;
		stroke-linecap: round;
		stroke-linejoin: round;
		color: var(--subtle-foreground);
	}
	.active, .handoff { color: var(--primary); }
	.done { color: var(--success); }
	.failed { color: var(--destructive); }
	.blocked, .attention { color: var(--warning); }
	.plain .glyph { color: inherit; }

	.active { animation: turn 1.8s linear infinite; }
	.still .active:not(.leaving) { animation: none; }
	@keyframes turn { to { transform: rotate(360deg); } }
	/* Waiting for the person: it calls, gently, by size so it never fades out. */
	.attention { animation: call 2.4s ease-in-out infinite; }
	@keyframes call { 50% { transform: scale(0.86); } }

	.pulse { opacity: 0; transform-origin: 12px 12px; }

	/* ── Drawing in ─────────────────────────────────────────────────────── */
	.leaving { animation: leave 140ms ease-out both; }
	@keyframes leave { to { opacity: 0; transform: scale(0.94); } }

	.draw .ring { stroke-dasharray: 1; animation: stroke 420ms var(--ease-draw) both; }
	.draw .ring.late { animation-duration: 340ms; }
	.draw .tick { stroke-dasharray: 1; animation: stroke 220ms 340ms var(--ease-draw) both; }
	.draw .slash { stroke-dasharray: 1; animation: stroke 200ms 300ms var(--ease-draw) both; }
	/* `both` holds the offset; the opacity hides the round cap it leaves behind. */
	@keyframes stroke { from { stroke-dashoffset: 1; opacity: 0; } 8% { opacity: 1; } to { stroke-dashoffset: 0; opacity: 1; } }

	.draw .pie { animation: pie 420ms var(--ease-draw) both; }
	@keyframes pie { from { stroke-dasharray: 0 2; } to { stroke-dasharray: 1 1; } }
	/* It opens first, then starts to turn. */
	.active.draw { animation-delay: 420ms; }

	.draw.idle, .draw.cancelled {
		-webkit-mask: conic-gradient(#000 var(--sweep), transparent 0);
		mask: conic-gradient(#000 var(--sweep), transparent 0);
		animation: sweep 460ms var(--ease-draw) both;
	}
	@keyframes sweep { from { --sweep: 0deg; transform: rotate(-60deg); } to { --sweep: 360deg; transform: none; } }

	.draw .cross, .draw .arrow, .draw .bang { transform-origin: 12px 12px; }
	.draw .cross { animation: cross 320ms 260ms var(--ease-snap) both; }
	@keyframes cross { from { opacity: 0; transform: rotate(-60deg) scale(0.3); } }
	.draw .arrow { animation: arrow 340ms 120ms var(--ease-snap) both; }
	@keyframes arrow { from { opacity: 0; transform: translateX(-6px); } }
	.draw .ahead { transform-origin: 21px 12px; animation: ahead 240ms 380ms var(--ease-snap) both; }
	@keyframes ahead { from { opacity: 0; transform: scale(0.3); } }
	.draw .bang { animation: bang 300ms 300ms var(--ease-snap) both; }
	@keyframes bang { from { opacity: 0; transform: translateY(-4px); } }

	/* Done lands: the ring gives a little and sends one ripple out. */
	.draw.done { animation: land 340ms 520ms ease-out; }
	@keyframes land { 35% { transform: scale(1.12); } }
	.draw .pulse { animation: pulse 520ms 560ms ease-out both; }
	@keyframes pulse { from { opacity: 0.45; transform: scale(1); } to { opacity: 0; transform: scale(1.6); } }
	/* Blocked: the bar rocks once and settles. */
	.draw.blocked { animation: rock 460ms 480ms ease-in-out; }
	@keyframes rock { 40% { transform: rotate(-9deg); } 75% { transform: rotate(3deg); } }

	@media (prefers-reduced-motion: reduce) {
		.glyph, .glyph :global(*) { animation: none !important; }
		.draw.idle, .draw.cancelled { -webkit-mask: none; mask: none; }
		.leaving { display: none; }
	}
</style>
