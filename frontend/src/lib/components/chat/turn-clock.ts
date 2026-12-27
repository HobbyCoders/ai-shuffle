import type { Session } from '$lib/api/client';
import type { ChatMessage } from '$lib/stores/types';
import { sessionWorkMs } from '$lib/components/layout/session-card-data';
import { isNavigableUserTurn, resolveLiveTurnStartedAt } from '$lib/utils/transcript-navigation';

/** The live turn's reading at `now` in ms; null when there is nothing to count from. */
export type TurnElapsed = (now: number) => number | null;

const since = (iso: string | null | undefined): TurnElapsed => {
	const start = iso ? Date.parse(iso) : NaN;
	return (now) => (Number.isFinite(start) ? Math.max(0, now - start) : null);
};

/** An echo of a send the server has not confirmed yet. A send into a running
 *  turn waits in the queue instead, so such a row always opens work. */
const isUnconfirmed = (m: ChatMessage) => m.id.startsWith('user-') && !m.serverId && m.seq == null;

/**
 * The chat's own timer: working time since the owner's last message.
 *
 * It is the side panel's total (`sessionWorkMs`) minus `work_baseline_ms`, the
 * total when the message that started this work was taken. The server moves the
 * baseline only for such a message, so a wake or a message folded into the
 * running turn leaves the timer going, and time stopped or waiting on the
 * owner never counts.
 *
 * A message just sent from this page reads 0s until the row answers with its
 * new baseline. If its confirmation comes first, the time since the message
 * bridges the gap: the row still counts from the message before it. When a wake
 * won the race instead (the row opens a new stretch on the same baseline, or
 * the message comes back folded into a running turn), the row is right as it is.
 *
 * With no baseline (a chat with no message since the column exists, or a row
 * from an older worker) it is the time since the prompt that opened the turn.
 *
 * Holds the one send it waits on, so each chat view makes its own.
 */
export function createTurnClock() {
	let sent: { id: string; baseline: number | null; stretch: string | null } | null = null;

	return (
		messages: ChatMessage[],
		row: Session | null | undefined,
		liveTurnId: string | null | undefined
	): TurnElapsed => {
		const baseline = row?.work_baseline_ms ?? null;
		const stretch = row?.work_started_at ?? null;
		const last = messages.findLast(isNavigableUserTurn);

		if (last && isUnconfirmed(last)) {
			if (sent?.id !== last.id) sent = { id: last.id, baseline, stretch };
		} else if (sent && (last?.id !== sent.id || last.checkpointBacked === false)) {
			sent = null;
		}
		if (last && sent && baseline === sent.baseline) {
			if (!isUnconfirmed(last)) return since(last.timestamp);
			const anotherTurnRuns = baseline !== null && stretch !== null && stretch !== sent.stretch;
			if (!anotherTurnRuns) return () => 0;
		}

		if (row && baseline !== null) {
			return (now) => Math.max(0, sessionWorkMs(row, now, true) - baseline);
		}
		return since(resolveLiveTurnStartedAt(messages, liveTurnId));
	};
}
