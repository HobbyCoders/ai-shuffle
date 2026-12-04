/**
 * Effort pins a dispatched send advanced before the worker answered (#1609).
 *
 * A send that carries an effort moves the composer's pin to it as it goes out,
 * so the next send states the base the worker will have saved. A worker can
 * still refuse the send (an attachment no longer there, say): it saved
 * nothing, so the pin goes back to what it was, or a retry would state a base
 * the worker never had and lose its effort.
 */

export interface SentEffortPin {
	sessionId: string;
	before: string | null | undefined;
	after: string | null;
}

const LIMIT = 64;
const sent = new Map<string, SentEffortPin>();

/** Remember that the send `commandId` moved the chat's pin from `before` to `after`. */
export function noteSentEffortPin(commandId: string, pin: SentEffortPin): void {
	sent.delete(commandId);
	sent.set(commandId, pin);
	// Answered sends are never looked up again: keep only the latest few.
	while (sent.size > LIMIT) sent.delete(sent.keys().next().value as string);
}

/** The pin move of a refused send, once (undefined: it moved none). A later
 *  send that moved the pin on from this one's level now moves it on from the
 *  level before it, so refusing that one too gives back the saved level. */
export function takeSentEffortPin(commandId: string): SentEffortPin | undefined {
	const pin = sent.get(commandId);
	sent.delete(commandId);
	if (pin) {
		for (const [key, later] of sent) {
			if (later.sessionId === pin.sessionId && later.before === pin.after) {
				sent.set(key, { ...later, before: pin.before });
			}
		}
	}
	return pin;
}

/** Test seam. */
export function resetSentEffortPins(): void {
	sent.clear();
}
