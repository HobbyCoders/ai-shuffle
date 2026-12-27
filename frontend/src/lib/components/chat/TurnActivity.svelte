<script lang="ts" module>
	import type { LiveCompaction } from '$lib/stores/session/v2/reducer';

	/** How long a thinking estimate counts as live: past this it says Working again. */
	export const THINKING_FRESH_MS = 15000;

	/** How long a failed compaction's reason stays on the activity line. */
	export const COMPACTION_FAILURE_VISIBLE_MS = 8000;

	/** Why the compaction is running, when known: who asked, else the trigger. */
	export function compactionReason(c: LiveCompaction): string | null {
		if (c.requestedBy === 'app') return 'requested by AI Shuffle';
		if (c.requestedBy === 'user' || c.trigger === 'manual') return 'manual';
		if (c.trigger === 'auto') return 'auto';
		return null;
	}

	/** True while the compaction line should show instead of (or without) "Working". */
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
	 * so a think gap can never make the transcript appear frozen. While the
	 * conversation is being compacted it says so instead of "Working". */
	import { onDestroy, onMount } from 'svelte';
	import { formatDuration } from '$lib/utils/work-log';
	import { formatTokenCount } from './context-usage';
	import type { MatrixPattern } from './dot-matrix';
	import type { TurnElapsed } from './turn-clock';
	import LivePill from './LivePill.svelte';
	import StateIcon from '$lib/components/ui/StateIcon.svelte';

	interface Props {
		/** The turn's reading at a given moment (turn-clock.ts). */
		elapsedAt?: TurnElapsed | null;
		compaction?: LiveCompaction | null;
		/** False when only a compaction may show: with nothing to report the
		 *  line renders nothing instead of "Working…". */
		working?: boolean;
		/** The turn is held until the database has room, so nothing is working yet. */
		queued?: boolean;
		/** The model's latest live thinking estimate and when it arrived. */
		thinking?: { tokens: number; at: number } | null;
	}

	let { elapsedAt = null, compaction = null, working = true, queued = false, thinking = null }: Props = $props();
	let now = $state(Date.now());
	let timer: ReturnType<typeof setInterval> | null = null;

	onMount(() => {
		timer = setInterval(() => { now = Date.now(); }, 1000);
	});

	onDestroy(() => {
		if (timer) clearInterval(timer);
	});

	function since(iso: string | null): string | null {
		if (!iso) return null;
		const start = Date.parse(iso);
		if (!Number.isFinite(start)) return null;
		return formatDuration(Math.max(0, now - start));
	}

	const elapsedMs = $derived(elapsedAt?.(now) ?? null);
	const elapsed = $derived(elapsedMs === null ? null : formatDuration(elapsedMs));
	const shownCompaction = $derived(compactionVisible(compaction, now) ? compaction : null);
	/** The pill: what is happening, then the quiet rest of the line. */
	const pill = $derived.by((): { label: string; detail?: string; pattern: MatrixPattern } => {
		const c = shownCompaction;
		if (c) {
			const reason = compactionReason(c);
			const detail = [reason && `(${reason})`, since(c.at)].filter(Boolean).join(' ');
			return { label: 'Compacting context…', detail, pattern: 'converge' };
		}
		if (queued) return { label: 'Queued', detail: '(database busy)', pattern: 'idle' };
		if (thinking && now - thinking.at < THINKING_FRESH_MS) {
			const tokens = `${formatTokenCount(thinking.tokens)} tokens`;
			return elapsed
				? { label: 'Thinking', detail: `for ${elapsed} · ${tokens}`, pattern: 'pulse' }
				: { label: 'Thinking…', detail: tokens, pattern: 'pulse' };
		}
		return elapsed
			? { label: 'Working', detail: `for ${elapsed}`, pattern: 'converge' }
			: { label: 'Working…', pattern: 'converge' };
	});
</script>

{#if shownCompaction || working}
<div
	class="turn-activity"
	role="status"
	aria-label={shownCompaction ? 'Context compaction' : queued ? 'Waiting for the database' : 'Assistant is working'}
	data-testid="turn-activity"
>
	{#if shownCompaction?.phase === 'failed'}
		<!-- A notice, not activity: no pill, and a long reason may wrap. -->
		<span class="failed-mark"><StateIcon state="failed" size={14} /></span>
		<span>Compaction failed{shownCompaction.error ? `: ${shownCompaction.error}` : ''}</span>
	{:else}
		<LivePill {...pill} />
	{/if}
</div>
{/if}

<style>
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
