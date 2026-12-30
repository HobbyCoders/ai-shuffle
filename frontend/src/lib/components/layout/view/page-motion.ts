/**
 * What moves when a page's item opens or closes. The rows go from where they
 * were to where the list has them now, and the name of the item goes between its
 * row and its title. Both are paint only, over a layout that is already final.
 */
import { tick } from 'svelte';
import { flyText, play } from '$lib/motion/move';
import { springs } from '$lib/motion/spring';

/** More rows in sight than this is a wall of them, not a few that move. */
const MOST = 40;

const rowsOf = (shell: HTMLElement) => [...shell.querySelectorAll<HTMLElement>(':scope > .inline-panel [data-settings-item]')];
const nameOf = (row: HTMLElement | null | undefined) => row?.querySelector<HTMLElement>('.nm') ?? null;
const keyOf = (row: HTMLElement) => row.dataset.settingsItem ?? '';
/** The page scrolls as a whole; beside an open item only the rows do. */
const scrollerOf = (shell: HTMLElement) => {
	const panel = shell.querySelector<HTMLElement>(':scope > .inline-panel > .view-panel');
	return panel?.classList.contains('index') ? panel : panel?.querySelector<HTMLElement>('.panel-body') ?? null;
};

/** The open item's title. */
export function itemTitle(shell: HTMLElement): HTMLElement | null {
	return shell.querySelector<HTMLElement>(':scope > .view-main-slot :is([data-settings-heading="detail"], [data-item-title])');
}

export interface ListPlace {
	/** How far the list is scrolled. */
	top: number;
	/** Where the names in sight are drawn. */
	names: Map<string, { left: number; top: number }>;
	/** The open item's row. */
	current: string | null;
}

/** Read before the layout changes. */
export function listPlace(shell: HTMLElement): ListPlace {
	const names: ListPlace['names'] = new Map();
	for (const row of rowsOf(shell)) {
		const box = nameOf(row)?.getBoundingClientRect();
		if (box?.width && box.bottom > 0 && box.top < innerHeight) names.set(keyOf(row), { left: box.left, top: box.top });
	}
	return {
		top: scrollerOf(shell)?.scrollTop ?? 0,
		names,
		current: shell.querySelector<HTMLElement>(':scope > .inline-panel [data-settings-item][aria-current]')?.dataset.settingsItem ?? null
	};
}

function glide(shell: HTMLElement, before: ListPlace) {
	if (before.names.size > MOST) return;
	for (const row of rowsOf(shell)) {
		const from = before.names.get(keyOf(row));
		const name = nameOf(row);
		const to = from && name?.getBoundingClientRect();
		if (!from || !to || !to.width) continue;
		play(row, [{ transform: `translate(${from.left - to.left}px, ${from.top - to.top}px)` }, { transform: 'none' }]);
	}
}

/** What stands under a title comes once the name has passed over its place. */
export function arriveUnder(title: HTMLElement | null) {
	if (!title) return;
	const bottom = title.getBoundingClientRect().bottom;
	for (let el: Element | null = title; el && !el.matches('.view-main-slot'); el = el.parentElement) {
		for (let next = el.nextElementSibling; next; next = next.nextElementSibling) {
			const box = next.getBoundingClientRect();
			if (!box.height || box.top < bottom - 4) continue;
			play(next, [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick, delay: 160 });
			return;
		}
	}
}

/** From the list to an item. Returns where its title is once it is there. */
export function openFromList(shell: HTMLElement, before: ListPlace, pressed: HTMLElement | null): () => HTMLElement | null {
	const title = () => itemTitle(shell);
	const name = nameOf(pressed);
	if (name) void flyText(name, title, { rise: true });
	void tick().then(() => {
		shell.querySelector(':scope > .inline-panel [data-settings-item][aria-current]')?.scrollIntoView?.({ block: 'nearest' });
		glide(shell, before);
		play(shell.querySelector(':scope > .view-main-slot'), [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick });
		// The row's own name comes back once the copy has lifted off it.
		play(name, [{ opacity: 0 }, { opacity: 0, offset: 0.25 }, { opacity: 1 }], { spring: springs.move });
		if (name) arriveUnder(title());
	});
	return title;
}

/** From an item back to the list, scrolled to where it was. Returns the item's row. */
export function returnToList(shell: HTMLElement, before: ListPlace, top: number): () => HTMLElement | null {
	const row = () => rowsOf(shell).find((el) => keyOf(el) === before.current) ?? null;
	const title = itemTitle(shell);
	if (title && before.current) {
		const text = title instanceof HTMLTextAreaElement || title instanceof HTMLInputElement ? title.value : undefined;
		void flyText(title, () => nameOf(row()), { text });
	}
	void tick().then(() => {
		scrollerOf(shell)?.scrollTo?.({ top });
		glide(shell, before);
	});
	return row;
}
