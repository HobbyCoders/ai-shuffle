/**
 * Derived-store equality short-circuit (finding W10 / R1).
 *
 * `activeSession` notifies every subscriber on every write — many times a second
 * while a turn streams, with 17 components subscribed. A derived store must
 * re-invoke its own subscriber ONLY when the value it selects actually changed,
 * so a component that needs one field does no work while another field churns.
 */

import { describe, it, expect, vi } from 'vitest';
import { createStore } from './store-utils';

interface S {
	messages: string[];
	isStreaming: boolean;
	title: string;
	tokens: number;
}

function makeStore() {
	return createStore<S>({ messages: [], isStreaming: false, title: 'New Chat', tokens: 0 });
}

describe('createDerived equality short-circuit', () => {
	it('does not notify when the derived value is unchanged', () => {
		const store = makeStore();
		const streaming = store.createDerived((s) => s.isStreaming);
		const seen = vi.fn();
		streaming.subscribe(seen);
		expect(seen).toHaveBeenCalledTimes(1); // initial value on subscribe

		// A streaming fold: messages churn, the flag does not.
		for (let i = 0; i < 20; i++) {
			store.update((s) => ({ ...s, messages: [...s.messages, `tok${i}`] }));
		}
		expect(seen).toHaveBeenCalledTimes(1);

		// …and a real change still lands, exactly once.
		store.update((s) => ({ ...s, isStreaming: true }));
		expect(seen).toHaveBeenCalledTimes(2);
		expect(seen).toHaveBeenLastCalledWith(true);

		store.update((s) => ({ ...s, isStreaming: true, title: 'again' }));
		expect(seen).toHaveBeenCalledTimes(2);
	});

	it('a getter that BUILDS an object notifies on every update (identity check)', () => {
		const store = makeStore();
		const seen = vi.fn();
		store.createDerived((s: S) => ({ title: s.title, streaming: s.isStreaming })).subscribe(seen);

		for (let i = 0; i < 10; i++) {
			store.update((s) => ({ ...s, tokens: s.tokens + 1 }));
		}
		// A fresh object is never Object.is-equal, so every update notifies.
		expect(seen).toHaveBeenCalledTimes(11);
	});
});
