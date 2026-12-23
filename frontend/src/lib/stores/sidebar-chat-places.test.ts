import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { PreferenceAdapter } from '$lib/services/preference-sync';
import { createChatPlaces, MAX_PLACES } from './sidebar-chat-places';

const KEY = 'ui:sidebar_chat_places';
beforeEach(() => localStorage.clear());
function fixture() {
	const adapters = new Map<string, PreferenceAdapter>();
	const save = vi.fn();
	const places = createChatPlaces({ register: (key, value) => adapters.set(key, value), save }, localStorage);
	return { places, save, adapter: adapters.get(KEY)! };
}

describe('sidebar chat places', () => {
	it('saves a move to the account and reads it back on the next load', () => {
		const { places, save } = fixture();
		places.save(new Map([['a', 1.5]]));
		places.save(new Map([['b', 2]]));
		places.save(new Map([['a', 3]]));
		expect(save).toHaveBeenLastCalledWith(KEY, [['b', 2], ['a', 3]]);
		expect(fixture().places.current).toEqual([['b', 2], ['a', 3]]);
	});

	it('keeps the most recent moves when there are too many', () => {
		const { places } = fixture();
		places.save(new Map(Array.from({ length: MAX_PLACES }, (_, i) => [`c${i}`, i])));
		places.save(new Map([['new', 1]]));
		expect(places.current).toHaveLength(MAX_PLACES);
		expect(places.current[0][0]).toBe('c1');
		expect(places.current.at(-1)).toEqual(['new', 1]);
	});

	it('drops entries it cannot use, and an account reset clears the order', () => {
		const { places, adapter, save } = fixture();
		adapter.apply([['a', 1], ['b', 'x'], 'c', [4, 4], ['d', null]]);
		expect(places.current).toEqual([['a', 1]]);
		adapter.apply({ a: 1 });
		expect(places.current).toEqual([]);
		adapter.apply([['a', 1]]);
		adapter.apply(undefined);
		expect(places.current).toEqual([]);
		expect(save).not.toHaveBeenCalled();
	});
});
