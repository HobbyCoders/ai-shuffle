import { shieldTaps } from './tap-shield';

/**
 * focusTrap — Svelte action for modal dialogs.
 *
 * On mount it remembers the element that had focus (the opener) and moves focus
 * into the node: the first element matching `initial` if given, else the first
 * focusable descendant, else the node itself. While mounted, Tab / Shift+Tab
 * wrap inside the node so keyboard focus cannot wander to the page behind the
 * modal. On destroy it returns focus to the opener if it is still in the page,
 * unless `returnFocus` says the modal closed to open something else. On the
 * phone a modal dialog's destroy also takes away the taps of the next moment (tap-shield).
 *
 * Usage: `<div role="dialog" aria-modal="true" tabindex="-1" use:focusTrap>`
 */

const FOCUSABLE = [
	'a[href]',
	'button:not([disabled])',
	'input:not([disabled]):not([type="hidden"])',
	'select:not([disabled])',
	'textarea:not([disabled])',
	'[contenteditable="true"]',
	// Media with native controls is a Tab stop in every browser.
	'audio[controls]',
	'video[controls]',
	'[tabindex]:not([tabindex="-1"])',
	'summary'
].join(',');

export interface FocusTrapOptions {
	/** Selector (inside the node) for the element to focus first. */
	initial?: string;
	/** Asked on destroy: false when the modal closed to open something else
	 *  (that view takes focus), so focus is not sent back to the opener. */
	returnFocus?: () => boolean;
}

/** The summary that opens and closes `details`: its first `summary` child. */
function summaryOf(details: HTMLDetailsElement): HTMLElement | null {
	return (Array.from(details.children).find((child) => child.tagName === 'SUMMARY') as HTMLElement | undefined) ?? null;
}

/**
 * The elements Tab stops on inside `node`, in document order. Like the
 * browser: a `<details>` element's summary is a stop, and the content of a
 * closed `<details>` (its summary aside) is not.
 */
export function focusableWithin(node: HTMLElement): HTMLElement[] {
	return Array.from(node.querySelectorAll<HTMLElement>(FOCUSABLE)).filter((el) => {
		if (el.getAttribute('tabindex') === '-1' || el.closest('[hidden], [inert]')) return false;
		// The browser never gives focus to an element with no box of its own
		// (display: contents); counting one as the last stop lets Tab leave.
		if (getComputedStyle(el).display === 'contents') return false;
		if (el.tagName === 'SUMMARY') {
			const details = el.parentElement;
			if (!(details instanceof HTMLDetailsElement) || summaryOf(details) !== el) return false;
		}
		for (let d = el.parentElement?.closest('details'); d && node.contains(d); d = d.parentElement?.closest('details')) {
			if (!d.open && !summaryOf(d)?.contains(el)) return false;
		}
		return true;
	});
}

/**
 * Keep a Tab or Shift+Tab press inside `node`: from its last (or first)
 * focusable element focus wraps to the other end. Other keys are ignored. For
 * a modal that stays mounted while closed and so cannot use `focusTrap`.
 */
export function wrapTabWithin(node: HTMLElement, event: KeyboardEvent) {
	if (event.key !== 'Tab') return;
	const focusable = focusableWithin(node);
	if (focusable.length === 0) {
		event.preventDefault();
		node.focus();
		return;
	}
	const first = focusable[0];
	const last = focusable[focusable.length - 1];
	const active = document.activeElement;
	const outside = !node.contains(active);
	if (event.shiftKey && (active === first || active === node || outside)) {
		event.preventDefault();
		last.focus();
	} else if (!event.shiftKey && (active === last || active === node || outside)) {
		event.preventDefault();
		first.focus();
	}
}

/** Mounted traps, in the order they opened. */
const openTraps: HTMLElement[] = [];
/** The open trap that last had focus inside it (the innermost one, if nested). */
let focusOwner: HTMLElement | null = null;

function focusLost() {
	const active = document.activeElement;
	return !active || active === document.body;
}

export function focusTrap(node: HTMLElement, options: FocusTrapOptions = {}) {
	const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
	let initial = options.initial;
	let returnFocus = options.returnFocus;

	function focusInitial() {
		const active = document.activeElement;
		// Focus on the node itself only means the observer below caught a lost
		// opener; still move on to the initial control.
		if (!node.isConnected || (node.contains(active) && active !== node)) return;
		// The `initial` element may be unable to take focus (a disabled field,
		// say); then fall back to the first Tab stop, then the node itself.
		const candidates = [initial ? node.querySelector<HTMLElement>(initial) : null, focusableWithin(node)[0], node];
		for (const target of candidates) {
			target?.focus({ preventScroll: true });
			if (node.contains(document.activeElement)) return;
		}
	}

	function onKeydown(event: KeyboardEvent) {
		wrapTabWithin(node, event);
	}

	function onFocusIn(event: FocusEvent) {
		const target = event.target as Node;
		// A trap nested inside this one claims its own focus.
		if (!openTraps.some((other) => other !== node && node.contains(other) && other.contains(target))) focusOwner = node;
	}

	// Removing the focused control (a "Remove" row button, a toolbar the view
	// swaps out) drops focus to the page body, where neither the Tab wrap nor
	// the dialog's own Escape handler would see the next key. The trap that
	// had that focus puts it back on the dialog itself (whichever trap opened
	// last); Tab from there goes to its first control.
	const observer = new MutationObserver(() => {
		if (focusOwner === node && node.isConnected && focusLost()) node.focus({ preventScroll: true });
	});
	observer.observe(node, { childList: true, subtree: true });

	openTraps.push(node);
	node.addEventListener('focusin', onFocusIn);
	node.addEventListener('keydown', onKeydown);
	// A microtask lets a sibling `use:portal` reparent the node and child
	// components finish mounting before focus moves.
	queueMicrotask(focusInitial);

	return {
		update(next: FocusTrapOptions = {}) {
			initial = next.initial;
			returnFocus = next.returnFocus;
		},
		destroy() {
			observer.disconnect();
			const index = openTraps.lastIndexOf(node);
			if (index !== -1) openTraps.splice(index, 1);
			if (focusOwner === node) focusOwner = null;
			node.removeEventListener('focusin', onFocusIn);
			node.removeEventListener('keydown', onKeydown);
			if (opener?.isConnected && (returnFocus?.() ?? true)) opener.focus({ preventScroll: true });
			// An inert one is a PhoneSheet that already did this as it started to leave.
			if (node.getAttribute('aria-modal') === 'true' && !node.inert) shieldTaps();
		}
	};
}
