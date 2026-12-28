/**
 * An approval or a question stands on the composer while the message box stays
 * in use under it. What the person types is for the message: a prompt may take
 * the keyboard only when nobody is using it, and gives back a key it took by
 * mistake.
 */
import { dictatingIntoComposer } from '$lib/services/composerDictation';

/** This long after the last key in the message box, the person is still typing. */
export const TYPING_PAUSE_MS = 1000;
const IDLE_CHECK_MS = 200;

let typedAt = -Infinity;
/** The person typed in the message box. */
export function noteComposerTyping() { typedAt = performance.now(); }
export const justTyped = () => performance.now() - typedAt < TYPING_PAUSE_MS;

export const composerEditor = () => document.querySelector<HTMLElement>('[data-composer-editor], .ProseMirror');

let focusEditor: (() => void) | null = null;
/** The composer's own way to take the focus at once, with its caret where it was. */
export function ownsComposerFocus(focus: () => void): () => void {
	focusEditor = focus;
	return () => { if (focusEditor === focus) focusEditor = null; };
}
export function focusComposer() {
	if (focusEditor) focusEditor();
	else composerEditor()?.focus({ preventScroll: true });
}
/**
 * The control the person used is done or gone: they go on writing. Where text
 * is typed on a screen keyboard, focus would raise it, so there it stays put.
 */
export function returnToMessage() {
	if (window.matchMedia?.('(pointer: fine)').matches && !document.querySelector('[aria-modal="true"]:not([inert], [aria-hidden="true"])')) focusComposer();
}

export function isTextEntry(target: Element): boolean {
	if ((target as HTMLElement).isContentEditable || target.closest('textarea, select, [contenteditable="true"], [role="textbox"]')) return true;
	return target instanceof HTMLInputElement && !['checkbox', 'radio', 'button', 'submit', 'reset'].includes(target.type);
}

export function nothingFocused(): boolean {
	const active = document.activeElement;
	return !active || active === document.body || !active.isConnected;
}

/** Nothing in the message box, and nothing on its way there. */
function composerIdle(): boolean {
	const editor = composerEditor();
	const holds = editor instanceof HTMLTextAreaElement ? editor.value : editor?.textContent ?? '';
	return !justTyped() && !dictatingIntoComposer() && !holds.trim() && !editor?.querySelector('[data-file-chip], .file-chip, img');
}

const inComposer = () => !!composerEditor()?.contains(document.activeElement);

/** Whether a prompt that arrives now may take the focus. */
function mayTakeFocus(): boolean {
	if (!composerIdle()) return false;
	const active = document.activeElement;
	if (nothingFocused() || inComposer()) return true;
	// Never out of another field or something open, nor off a control reached by
	// keyboard. One that was only clicked shows no focus and gives way.
	return !!active && !isTextEntry(active) && !active.matches(':focus-visible') && !active.closest('[role="dialog"], [role="menu"], [role="listbox"]');
}

/**
 * Focus for a prompt that asks for an answer by keyboard. It goes to `target`
 * as the prompt named by `id` arrives, or once the message box is empty and
 * quiet, and back to where it was when the prompt goes.
 */
export function promptFocus(node: HTMLElement, options: { id: string; target: string }) {
	const opener = document.activeElement instanceof HTMLElement && !nothingFocused() ? document.activeElement : null;
	let { id, target } = options;
	let holds = false;
	let waiting: ReturnType<typeof setInterval> | undefined;

	const stopWaiting = () => clearInterval(waiting);
	const take = () => node.querySelector<HTMLElement>(target)?.focus({ preventScroll: true });
	function wait() {
		stopWaiting();
		waiting = setInterval(() => {
			// Later, only from the message box: a control the person went to keeps it.
			if ((nothingFocused() || inComposer()) && composerIdle()) { stopWaiting(); take(); }
		}, IDLE_CHECK_MS);
	}
	function arrive() {
		stopWaiting();
		if (node.contains(document.activeElement)) return;
		if (mayTakeFocus()) take();
		else wait();
	}
	function onFocusIn(event: FocusEvent) {
		holds = node.contains(event.target as Node);
		if (holds) stopWaiting();
		// Typing on the prompt took it there: it comes back once that is sent.
		else if (inComposer() && justTyped()) wait();
	}
	function onPointerDown(event: PointerEvent) {
		// They chose the message box while it was empty: it keeps the focus.
		if (composerEditor()?.contains(event.target as Node)) stopWaiting();
	}
	document.addEventListener('focusin', onFocusIn);
	document.addEventListener('pointerdown', onPointerDown, true);
	arrive();

	return {
		update(next: { id: string; target: string }) {
			target = next.target;
			if (next.id === id) return;
			id = next.id;
			arrive();
		},
		destroy() {
			stopWaiting();
			document.removeEventListener('focusin', onFocusIn);
			document.removeEventListener('pointerdown', onPointerDown, true);
			if (!holds && !nothingFocused()) return;
			if (!opener?.isConnected) returnToMessage();
			else if (composerEditor()?.contains(opener)) focusComposer();
			else opener.focus({ preventScroll: true });
		}
	};
}

/**
 * A character typed on a prompt's buttons is the start of a message: the focus
 * goes to the message box before the browser inserts it, so the character
 * lands there. So does a paste. Space, Enter and Escape are the prompt's own.
 */
export function typingGoesToMessage(node: HTMLElement) {
	function onKeydown(event: KeyboardEvent) {
		if (event.defaultPrevented || !(event.target instanceof Element) || isTextEntry(event.target)) return;
		if (event.target.closest('[role="listbox"]')) return;
		const altGraph = event.getModifierState?.('AltGraph');
		const plain = altGraph || !(event.ctrlKey || event.metaKey || event.altKey);
		const character = plain && ((event.key.length === 1 && event.key !== ' ') || event.key === 'Dead' || event.key === 'Process');
		const paste = (event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 'v';
		if (!character && !paste) return;
		const editor = composerEditor();
		if (!editor || editor.closest('[inert]')) return;
		if (character) noteComposerTyping();
		focusComposer();
	}
	node.addEventListener('keydown', onKeydown);
	return { destroy: () => node.removeEventListener('keydown', onKeydown) };
}
