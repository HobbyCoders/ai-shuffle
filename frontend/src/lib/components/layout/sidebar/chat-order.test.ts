import { describe, expect, it } from 'vitest';
import { movedPlaces } from './chat-order';
import { byPlace } from './lanes';
import { landingIndex, reordered } from './row-move.svelte';

const row = (id: string, place: number) => ({ session: { id }, place });
type Row = ReturnType<typeof row>;
/** The order `rows` are listed in once `changed` is saved. */
const after = (rows: Row[], changed: Map<string, number> | null) =>
	rows.map((r) => row(r.session.id, changed?.get(r.session.id) ?? r.place)).sort(byPlace).map((r) => r.session.id).join('');

describe('movedPlaces', () => {
	const rows = [row('a', 1000), row('b', 2000), row('c', 3000)];

	it('gives only the moved chat a place, at the top, in the middle and at the end', () => {
		const top = movedPlaces(rows, 'c', { before: 'a' });
		expect(after(rows, top)).toBe('cab');
		const middle = movedPlaces(rows, 'a', { after: 'b', before: 'c' });
		expect(after(rows, middle)).toBe('bac');
		const end = movedPlaces(rows, 'a', { after: 'c' });
		expect(after(rows, end)).toBe('bca');
		for (const changed of [top, middle, end]) expect(changed?.size).toBe(1);
	});

	it('leaves a chat started later below a chat moved to the end', () => {
		const changed = movedPlaces(rows, 'a', { after: 'c' });
		expect(after([...rows, row('n', 3050)], changed)).toBe('bcan');
	});

	it('sits right after its new neighbour when a hidden chat lies between the two', () => {
		const withHidden = [...rows, row('h', 2500)];
		expect(after(withHidden, movedPlaces(withHidden, 'a', { after: 'b', before: 'c' }))).toBe('bahc');
	});

	it('numbers the group afresh when two chats leave no room, never past the last one', () => {
		const tied = [row('a', 5), row('b', 5), row('c', 5), row('d', 5)];
		const changed = movedPlaces(tied, 'd', { after: 'a', before: 'b' });
		expect(after(tied, changed)).toBe('adbc');
		expect(Math.max(...changed!.values())).toBe(5);
	});

	it('keeps every order it is asked for through many moves into the same gap', () => {
		let now = [row('a', 1.7e12), row('b', 1.7e12 + 1), row('c', 1.7e12 + 2)];
		for (let i = 0; i < 200; i++) {
			const [first, second, third] = [...now].sort(byPlace).map((r) => r.session.id);
			const changed = movedPlaces(now, third, { after: first, before: second });
			expect(after(now, changed)).toBe(first + third + second);
			now = now.map((r) => row(r.session.id, changed?.get(r.session.id) ?? r.place));
		}
	});

	it('changes nothing when neither neighbour is there any more', () => {
		expect(movedPlaces(rows, 'a', { after: 'gone', before: 'gone-too' })).toBeNull();
	});
});

describe('landingIndex', () => {
	const slots = [0, 50, 100, 150].map((top) => ({ top, height: 48 }));

	it('takes a place once the held row covers half of its neighbour, either way', () => {
		expect(landingIndex(slots, 1, 0)).toBe(1);
		expect(landingIndex(slots, 1, 20)).toBe(1);
		expect(landingIndex(slots, 1, 30)).toBe(2);
		expect(landingIndex(slots, 1, 100)).toBe(3);
		expect(landingIndex(slots, 1, -20)).toBe(1);
		expect(landingIndex(slots, 1, -30)).toBe(0);
	});
});

it('reordered moves one entry and keeps the rest in order', () => {
	expect(reordered(['a', 'b', 'c', 'd'], 0, 2)).toEqual(['b', 'c', 'a', 'd']);
	expect(reordered(['a', 'b', 'c', 'd'], 3, 1)).toEqual(['a', 'd', 'b', 'c']);
});
