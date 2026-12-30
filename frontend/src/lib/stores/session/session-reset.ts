import type { ActiveSessionState } from '../active-session';

/**
 * The per-session runtime state a fresh surface starts from: no live turn, no
 * live model, zero usage and no approvals. defaultState(), switchSession() and
 * newChat() all spread it, so a leaving session's turn id (#585), reroute
 * note, token totals or approval modal never bleed into the next one. Spread
 * it first, after `...s`: any field the caller sets explicitly still wins.
 *
 * Fresh arrays on every call, so no two states share one.
 */
export function sessionRuntimeReset(): Pick<
	ActiveSessionState,
	| 'isStreaming' | 'liveTurnId' | 'liveThoughtId' | 'stopRequestedTurnId' | 'stopTimedOutTurnId' | 'turnParked' | 'ultrafastRefusedBy'
	| 'liveModel' | 'liveRequestedModel' | 'liveProvider' | 'liveRerouted' | 'liveRerouteReason' | 'liveCompaction'
	| 'totalTokensIn' | 'totalTokensOut' | 'totalCacheCreationTokens' | 'totalCacheReadTokens'
	| 'contextUsed' | 'contextMax' | 'liveContextUsage'
	| 'pendingPermissions' | 'deferredPermissions' | 'pendingQuestions'
> {
	return {
		isStreaming: false,
		liveTurnId: null,
		liveThoughtId: null,
		stopRequestedTurnId: null,
		stopTimedOutTurnId: null,
		turnParked: false,
		ultrafastRefusedBy: null,
		liveModel: null,
		liveRequestedModel: null,
		liveProvider: null,
		liveRerouted: null,
		liveRerouteReason: null,
		liveCompaction: null,
		totalTokensIn: 0,
		totalTokensOut: 0,
		totalCacheCreationTokens: 0,
		totalCacheReadTokens: 0,
		// null = not loaded yet: the context bar holds its last value instead of
		// flashing to 0% until the feed or /live snapshot fills it in.
		contextUsed: null,
		contextMax: 200_000,
		liveContextUsage: null,
		pendingPermissions: [],
		deferredPermissions: [],
		pendingQuestions: [],
	};
}
