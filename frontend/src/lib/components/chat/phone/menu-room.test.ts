import { describe, expect, it } from 'vitest';
import { placeMenu, type MenuSpace } from './menu-room';

const page = (over: Partial<MenuSpace>): MenuSpace => ({ top: 0, bottom: 844, textTop: 494, textBottom: 566, below: true, ...over });
/** From the menu's first pixel to its last. */
const span = (space: MenuSpace) => {
	const { side, edge, room } = placeMenu(space);
	return side === 'above' ? [edge - room, edge] : [edge, edge + room];
};

describe("where a new chat's menus open", () => {
	it('opens above the words, where the free room is', () => {
		expect(placeMenu(page({}))).toEqual({ side: 'above', edge: 486, room: 478 });
	});
	it('opens under them once the keyboard has taken the room above', () => {
		expect(placeMenu(page({ bottom: 390, textTop: 72, textBottom: 144 }))).toEqual({ side: 'below', edge: 152, room: 230 });
		// A draft of several lines still leaves a list to read.
		expect(placeMenu(page({ bottom: 390, textTop: 72, textBottom: 180 }))).toEqual({ side: 'below', edge: 188, room: 194 });
	});
});

describe('where the menus open in a chat under way', () => {
	const chat = (over: Partial<MenuSpace>) => page({ textTop: 324, textBottom: 382, lineTop: 272, below: false, bottom: 390, ...over });
	it('stands on the status line while there is room', () => {
		expect(placeMenu(chat({}))).toEqual({ side: 'above', edge: 264, room: 256 });
	});
	it('takes the line\'s place over a long draft, and never opens under the composer', () => {
		expect(placeMenu(chat({ textTop: 166, lineTop: 114 }))).toEqual({ side: 'above', edge: 158, room: 150 });
	});
});

it.each([
	['a new chat', { below: true, textTop: 60, textBottom: 170 }],
	['a chat under way', { below: false, textTop: 60, textBottom: 170, lineTop: 8 }]
])('in %s on a very low screen it covers words rather than leave the screen', (_name, over) => {
	for (const bottom of [120, 200, 260]) {
		const [from, to] = span(page({ bottom, ...over }));
		expect(from).toBeGreaterThanOrEqual(8);
		expect(to).toBeLessThanOrEqual(bottom - 8);
		expect(to - from).toBeGreaterThanOrEqual(Math.min(144, bottom - 16) - 0.01);
	}
});
