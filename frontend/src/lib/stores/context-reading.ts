import { writable } from 'svelte/store';
import type { ContextBreakdown } from '$lib/components/chat/context-usage';

/**
 * The last context breakdown a worker reported for a chat. Every mounted
 * ContextUsageBar reads and writes this one value, so the phone's ring and its
 * Context and usage sheet (two copies) can never show different readings.
 */
export interface ContextReading {
	sessionId: string;
	breakdown: ContextBreakdown;
	/** Measured by the turn that is running now, not left over from the last one. */
	fromRunningTurn: boolean;
}

export const contextReading = writable<ContextReading | null>(null);

let copies = 0;
let claimedSnapshot: object | null = null;

/**
 * Count a mounted copy. `hadPeer` says another copy was already up, so a
 * reading in the store is one that copy keeps fresh. The reading goes with
 * the last copy, so a later mount never starts from a stale one.
 */
export function joinContextReading(): { hadPeer: boolean; leave: () => void } {
	const hadPeer = copies > 0;
	copies += 1;
	let left = false;
	return {
		hadPeer,
		leave() {
			if (left) return;
			left = true;
			copies -= 1;
			if (copies === 0) {
				contextReading.set(null);
				claimedSnapshot = null;
			}
		}
	};
}

/**
 * True the first time any mounted copy sees this pushed snapshot. The last
 * snapshot of a turn stays on the session after the turn-end read replaced
 * it, so a copy mounted later must not put it back over that newer reading.
 */
export function claimSnapshot(snapshot: object): boolean {
	if (snapshot === claimedSnapshot) return false;
	claimedSnapshot = snapshot;
	return true;
}
