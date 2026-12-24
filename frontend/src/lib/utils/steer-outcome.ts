import type { ChatMessage } from '$lib/stores/types';

/**
 * What the user's own mid-turn message did to a tool call. Neither is a
 * failure, so neither may read as one: the call was skipped so the agent could
 * read the message first, or "Send now" stopped it part way.
 *
 * Mirrors the opening words of `STEER_SKIP_TEXT` and `STEER_CUT_TEXT`
 * (fluid/fluid/context/steering.py). The result text is the only marker every
 * path carries (live events, reload, backfill), as with a dismissed question.
 */
const SKIPPED = 'Not run: the user sent a message before this call started.';
const CUT = 'Stopped before it finished: the user chose to send a message now.';

export type SteerOutcome = 'Not run' | 'Stopped';

export function steerOutcome(result: string | undefined): SteerOutcome | null {
	if (result?.startsWith(SKIPPED)) return 'Not run';
	if (result?.startsWith(CUT)) return 'Stopped';
	return null;
}

/** The same for a transcript card: a subagent keeps its result as its report. */
export function cardSteerOutcome(card: ChatMessage): SteerOutcome | null {
	return steerOutcome(card.type === 'subagent' ? card.content : card.toolResult);
}
