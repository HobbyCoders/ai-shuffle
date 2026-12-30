<script lang="ts" module>
	import type { LiveCompaction } from '$lib/stores/session/v2/reducer';

	/** How long a thinking estimate counts as live: past this it says Working again. */
	export const THINKING_FRESH_MS = 15000;

	/** The thought being streamed, once it has text to read. */
	export interface PillThought {
		open: boolean;
		/** The provider's own summary of the reasoning, not the reasoning itself. */
		summary: boolean;
		/** The element that shows its text while it is open. */
		textId: string;
	}

	/** How long a failed compaction's reason stays on the activity line. */
	export const COMPACTION_FAILURE_VISIBLE_MS = 8000;

	/** Why the compaction is running, when known: who asked, else the trigger. */
	export function compactionReason(c: LiveCompaction): string | null {
		if (c.requestedBy === 'app') return 'requested by AI Shuffle';
		if (c.requestedBy === 'user' || c.trigger === 'manual') return 'manual';
		if (c.trigger === 'auto') return 'auto';
		return null;
	}

	/** True while the compaction has the line instead of "Working". */
	export function compactionVisible(c: LiveCompaction | null | undefined, now: number): boolean {
		if (!c) return false;
		if (c.phase === 'running') return true;
		const at = c.at ? Date.parse(c.at) : NaN;
		// No timestamp: the next turn boundary clears it anyway.
		return !Number.isFinite(at) || now - at < COMPACTION_FAILURE_VISIBLE_MS;
	}
</script>

<script lang="ts">
	/** Persistent live-turn status. It is intentionally independent from tool rows,
	 * so a think gap can never make the transcript appear frozen. While the model
	 * thinks it says "Thinking", on the same clock, and opens the thought, which the
	 * transcript draws just above it (MessageArea). While the conversation is being
	 * compacted it says so instead of "Working".
	 *
	 * It moves between places as the turn's rows come and go, so it holds nothing:
	 * what it says, and the moment it says it for, are MessageArea's. */
	import { untrack } from 'svelte';
	import { formatDuration } from '$lib/utils/work-log';
	import { formatTokenCount } from './context-usage';
	import type { MatrixPattern } from './dot-matrix';
	import type { TurnElapsed } from './turn-clock';
	import LivePill from './LivePill.svelte';
	import StateIcon from '$lib/components/ui/StateIcon.svelte';

	interface Props {
		/** The moment it speaks for. */
		now: number;
		/** The turn's reading at a given moment (turn-clock.ts). */
		elapsedAt?: TurnElapsed | null;
		/** The compaction to report instead, while there is one to show. */
		compaction?: LiveCompaction | null;
		/** The turn is held until the database has room, so nothing is working yet. */
		queued?: boolean;
		/** The turn is thinking, for longer than a moment (thoughts.svelte.ts). */
		thinking?: boolean;
		/** The provider's live estimate of a thought whose text it keeps to itself. */
		tokens?: number | null;
		/** The pill has something to open. */
		opens?: boolean;
		/** What it opens. Null once that is over, even while the word lingers. */
		thought?: PillThought | null;
		onToggleThought?: (event: MouseEvent) => void;
	}

	let { now, elapsedAt = null, compaction = null, queued = false, thinking = false, tokens = null, opens = false, thought = null, onToggleThought }: Props = $props();

	function since(iso: string | null): string | null {
		if (!iso) return null;
		const start = Date.parse(iso);
		if (!Number.isFinite(start)) return null;
		return formatDuration(Math.max(0, now - start));
	}

	const elapsedMs = $derived(elapsedAt?.(now) ?? null);
	const elapsed = $derived(elapsedMs === null ? null : formatDuration(elapsedMs));
	const openable = $derived(opens && !compaction && !queued);
	const pressable = $derived(openable && !!thought);

	let root = $state<HTMLElement | null>(null);
	let button = $state<HTMLButtonElement | null>(null);
	// The thought ended under someone's keyboard focus: it stays here, where the
	// next Tab carries on, rather than going back to the top of the page.
	$effect.pre(() => {
		if (!pressable && untrack(() => button) === document.activeElement) untrack(() => root)?.focus({ preventScroll: true });
	});

	/** The pill: what is happening, then the quiet rest of the line. */
	const pill = $derived.by((): { label: string; detail?: string; pattern: MatrixPattern; swapsWith?: string } => {
		const c = compaction;
		if (c) {
			const reason = compactionReason(c);
			const detail = [reason && `(${reason})`, since(c.at)].filter(Boolean).join(' ');
			return { label: 'Compacting context…', detail, pattern: 'converge' };
		}
		if (queued) return { label: 'Queued', detail: '(database busy)', pattern: 'idle' };
		if (thinking) {
			const estimate = tokens === null ? '' : `${formatTokenCount(tokens)} tokens`;
			return elapsed
				? { label: 'Thinking', detail: [`for ${elapsed}`, estimate].filter(Boolean).join(' · '), pattern: 'pulse', swapsWith: 'Working' }
				: { label: 'Thinking…', detail: estimate, pattern: 'pulse', swapsWith: 'Working…' };
		}
		return elapsed
			? { label: 'Working', detail: `for ${elapsed}`, pattern: 'converge', swapsWith: 'Thinking' }
			: { label: 'Working…', pattern: 'converge', swapsWith: 'Thinking…' };
	});
</script>

<!-- Its clock ticks and its word goes back and forth all turn long: only a
     compaction or a held turn is worth interrupting a screen reader for. -->
<div
	bind:this={root}
	class="turn-activity"
	role="status"
	aria-live={compaction || queued ? 'polite' : 'off'}
	aria-label={compaction ? 'Context compaction' : queued ? 'Waiting for the database' : 'Assistant is working'}
	data-testid="turn-activity"
	tabindex="-1"
>
	{#if compaction?.phase === 'failed'}
		<!-- A notice, not activity: no pill, and a long reason may wrap. -->
		<span class="failed-mark"><StateIcon state="failed" size={14} /></span>
		<span>Compaction failed{compaction.error ? `: ${compaction.error}` : ''}</span>
	{:else}
		<LivePill {...pill} open={openable ? !!thought?.open : undefined}>
			{#snippet control()}
				{#if pressable && thought}
					<button
						bind:this={button}
						type="button"
						class="open-thought"
						onclick={onToggleThought}
						aria-expanded={thought.open}
						aria-controls={thought.open ? thought.textId : undefined}
						aria-label={thought.summary ? "Thinking: the provider's reasoning summary" : 'Thinking: the live thought'}
					></button>
				{/if}
			{/snippet}
		</LivePill>
	{/if}
</div>

<style>
	/* Laid over the whole pill, whose text it leaves alone. */
	.open-thought {
		position: absolute;
		inset: -1px;
		padding: 0;
		border: none;
		border-radius: var(--radius-card);
		background: transparent;
		cursor: pointer;
		/* The room under the transcript, where the pill may stand, takes no input. */
		pointer-events: auto;
	}

	.open-thought:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}

	/* A finger gets 44px of the 30px pill. */
	@media (pointer: coarse) {
		.open-thought::after {
			content: '';
			position: absolute;
			inset: -6px 0;
		}
	}

	.turn-activity:focus { outline: none; }

	.turn-activity {
		display: flex;
		align-items: center;
		gap: 8px;
		min-width: 0;
		min-height: 30px;
		font-size: 12.5px;
		line-height: 1.5;
		color: var(--muted-foreground);
		animation: activity-enter 180ms ease-out both;
	}

	.failed-mark {
		flex: none;
		display: inline-flex;
		margin-left: 8px;
	}

	@keyframes activity-enter {
		from { opacity: 0; transform: translateY(2px); }
		to { opacity: 1; transform: translateY(0); }
	}

	@media (prefers-reduced-motion: reduce) {
		.turn-activity { animation: none; }
	}
</style>
