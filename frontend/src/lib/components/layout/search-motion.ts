import { play, settled } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/**
 * Search grows out of the field that opened it and shrinks back into it
 * (desktop). With the chat list hidden there is no field, so it drops in from
 * just above. The dialog is usable from its first frame, and closing plays on a
 * picture of it: the dialog itself, its focus and its keys are gone at once.
 */
const FIELD = '.searchrow .search';
let leaving: HTMLElement | null = null;

function fieldBox(): DOMRect | null {
	const box = document.querySelector(FIELD)?.getBoundingClientRect();
	if (!box?.width) return null;
	// A floating list may be closed: its field is mounted but off screen.
	return box.right > 0 && box.left >= 0 && box.bottom > 0 ? box : null;
}

/** The dialog clipped to the field's size, sitting where the field is. */
function atField(dialog: DOMRect, field: DOMRect): Keyframe {
	return {
		transform: `translate(${field.left - dialog.left}px, ${field.top - dialog.top}px)`,
		clipPath: `inset(0 ${Math.max(0, dialog.width - field.width)}px ${Math.max(0, dialog.height - field.height)}px 0 round 10px)`
	};
}
/** Past the edges, so the dialog's shadow shows. */
const OPEN: Keyframe = { transform: 'none', clipPath: 'inset(-60px round 14px)' };
const ABOVE: Keyframe = { transform: 'translateY(-14px) scale(0.98)', opacity: 0 };

const parts = (overlay: HTMLElement) => ({
	dialog: overlay.querySelector<HTMLElement>('.ui-dialog'),
	scrim: overlay.querySelector<HTMLElement>('.ui-scrim')
});
/** On a phone-width window the dialog is a bottom sheet: it keeps its own entrance. */
const off = (overlay: HTMLElement) => innerWidth <= 600 || reducedMotion() || typeof overlay.animate !== 'function';

export function growFromField(overlay: HTMLElement): void {
	leaving?.remove();
	leaving = null;
	if (off(overlay)) return;
	const { dialog, scrim } = parts(overlay);
	if (!dialog) return;
	dialog.style.animation = 'none';
	const field = fieldBox();
	play(scrim, [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick });
	if (field) play(dialog, [atField(dialog.getBoundingClientRect(), field), OPEN], { spring: springs.move });
	else play(dialog, [ABOVE, { transform: 'none', opacity: 1 }], { spring: springs.move });
}

/** Call while the dialog is still on screen. A picked result only fades: the page it opens is the news. */
export function shrinkToField(overlay: HTMLElement, picked: boolean): void {
	if (off(overlay)) return;
	const box = parts(overlay).dialog?.getBoundingClientRect();
	if (!box) return;
	const scrolled = overlay.querySelector('.spotlight-results')?.scrollTop ?? 0;
	const still = overlay.cloneNode(true) as HTMLElement;
	still.inert = true;
	for (const name of ['role', 'aria-label', 'aria-modal']) still.removeAttribute(name);
	still.setAttribute('aria-hidden', 'true');
	still.style.pointerEvents = 'none';
	document.body.append(still);
	leaving = still;
	const list = still.querySelector('.spotlight-results');
	if (list) list.scrollTop = scrolled;
	const { dialog, scrim } = parts(still);
	if (dialog) dialog.style.animation = 'none';
	const field = picked ? null : fieldBox();
	play(scrim, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, fill: 'both' });
	const move = field
		? play(dialog, [{ ...OPEN, opacity: 1 }, { opacity: 1, offset: 0.4 }, { ...atField(box, field), opacity: 0 }], { spring: springs.move, fill: 'both' })
		: play(dialog, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, fill: 'both' });
	void settled(move).then(() => { still.remove(); if (leaving === still) leaving = null; });
}
