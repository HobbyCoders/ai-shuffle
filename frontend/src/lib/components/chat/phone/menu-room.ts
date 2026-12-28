/**
 * Where the phone's slash and @ menus open (docs/specs/phone-chat-controls.md).
 * The keyboard, a long draft or large text can leave little room above the
 * words, and what is above the chat's own top edge cannot be scrolled to. So
 * the room is measured, and the menu is never taller than what is free.
 */

/** Between a menu and what it stands beside. */
const GAP = 8;
/** Room for a few rows: with this much, the menu stays where it always is. */
const ROOMY = 200;
/** Two rows under the heading. With less on either side, the menu covers the words instead. */
const LEAST = 144;

export interface MenuSpace {
	/** What can be seen of the chat. */
	top: number;
	bottom: number;
	/** The words, with their own margins. */
	textTop: number;
	textBottom: number;
	/** The status line's top, where it stands above the words. */
	lineTop?: number;
	/** Whether the page has anything under the words to open over (a new chat). */
	below: boolean;
}

export interface MenuPlace {
	side: 'above' | 'below';
	/** The menu's edge nearest the words. */
	edge: number;
	room: number;
}

export function placeMenu({ top, bottom, textTop, textBottom, lineTop, below }: MenuSpace): MenuPlace {
	const highest = top + GAP;
	const lowest = bottom - GAP;
	const least = Math.max(0, Math.min(LEAST, lowest - highest));
	// Clear of the status line while that leaves room, else over it.
	const clear = (lineTop ?? textTop) - GAP;
	if (clear - highest >= ROOMY) return { side: 'above', edge: clear, room: clear - highest };
	const above = textTop - GAP - highest;
	const under = below ? lowest - textBottom - GAP : -Infinity;
	if (above >= ROOMY || above >= under) {
		const room = Math.max(above, least);
		return { side: 'above', edge: highest + room, room };
	}
	const room = Math.max(under, least);
	return { side: 'below', edge: lowest - room, room };
}

/**
 * Keep the open menu in its place while the draft grows, the keyboard comes up
 * or the screen turns. `area` holds the words (ChatInput's `.input-area`);
 * phone-composer.css reads the three properties and `data-menu` from it.
 */
export function followMenuRoom(area: HTMLElement, newPage: boolean): () => void {
	const words = area.querySelector<HTMLElement>('.textarea-wrapper');
	const chat = area.closest<HTMLElement>('.chat-view');
	const island = area.closest<HTMLElement>('.chat-island');
	// What stands over the chat's top: the desktop window's header bar, and a new page's notices.
	const bar = chat?.closest('.main-content')?.querySelector<HTMLElement>('.edge-drag') ?? null;
	const notices = newPage ? area.closest('.chat-input-container')?.querySelector<HTMLElement>('.page-notices') ?? null : null;
	if (!words || !chat || !island || typeof ResizeObserver === 'undefined') return () => {};
	const place = () => {
		// A new chat's words may still be on their way up from the keyboard: measure where they come to rest.
		const drift = newPage ? new DOMMatrixReadOnly(getComputedStyle(words).transform).m42 : 0;
		const rest = (node: Element) => { const { x, y, width, height } = node.getBoundingClientRect(); return new DOMRect(x, y - drift, width, height); };
		const box = rest(words);
		// There the words stand at the foot of their space, between the project names and the buttons.
		const text = newPage ? rest(words.querySelector('.tiptap-editor') ?? words) : box;
		const seen = (newPage ? island : chat).getBoundingClientRect();
		const buttons = newPage ? area.querySelector('.send-cluster')?.getBoundingClientRect().top : undefined;
		const line = newPage ? undefined : area.querySelector('.composer-line')?.getBoundingClientRect().top;
		const { side, edge, room } = placeMenu({
			top: Math.max(0, seen.top, ...[bar, notices].map((node) => (node?.offsetHeight ? node.getBoundingClientRect().bottom : 0))), bottom: buttons ?? seen.bottom, textTop: text.top, textBottom: text.bottom, lineTop: line, below: newPage
		});
		// What the menu is positioned in: the words on a new chat's page, else the box.
		const within = newPage ? box : island.getBoundingClientRect();
		area.dataset.menu = side;
		area.toggleAttribute('data-menu-tight', room < ROOMY);
		area.style.setProperty('--menu-at', `${side === 'above' ? within.bottom - edge : edge - within.top}px`);
		area.style.setProperty('--menu-room', `${room}px`);
	};
	place();
	const observer = new ResizeObserver(place);
	for (const node of [chat, island, words, bar, notices, ...area.children]) if (node) observer.observe(node);
	return () => {
		observer.disconnect();
		delete area.dataset.menu;
		area.removeAttribute('data-menu-tight');
		for (const name of ['--menu-at', '--menu-room']) area.style.removeProperty(name);
	};
}
