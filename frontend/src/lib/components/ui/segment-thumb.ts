/**
 * The sliding thumb of a segmented control. Put it on the container of the
 * choices: it finds the chosen one by its own state (`aria-pressed`,
 * `aria-checked`, `.selected`, `.on` or a checked input), measures it, and moves
 * the thumb that styles/controls.css draws as the container's `::before`.
 *
 * Nothing to pass and nothing to update: it watches the choices itself, so a
 * refused pick that goes back, a renamed label or a wrapped row all follow.
 */
const CHOSEN = '[aria-pressed="true"], [aria-checked="true"], .selected, .on';

function chosenIn(node: HTMLElement): HTMLElement | null {
	for (const child of node.children) {
		if (!(child instanceof HTMLElement)) continue;
		if (child.matches(CHOSEN) || child.querySelector(':scope > input:checked')) return child;
	}
	return null;
}

export function segmentThumb(node: HTMLElement) {
	let live = 0;

	function place() {
		const chosen = chosenIn(node);
		// Marked here, not matched with `:has()` in the stylesheet: that rule had the
		// browser restyle the whole page whenever a chat row was added.
		for (const child of node.children) child.toggleAttribute('data-seg-on', child === chosen);
		// Hidden (a closed sheet, a background tab) measures as nothing: let the
		// segment paint itself, and start without a slide when it comes back.
		if (!chosen || !chosen.offsetWidth) {
			cancelAnimationFrame(live);
			node.removeAttribute('data-seg-thumb');
			return;
		}
		node.style.setProperty('--seg-x', `${chosen.offsetLeft}px`);
		node.style.setProperty('--seg-y', `${chosen.offsetTop}px`);
		node.style.setProperty('--seg-w', `${chosen.offsetWidth}px`);
		node.style.setProperty('--seg-h', `${chosen.offsetHeight}px`);
		if (node.hasAttribute('data-seg-thumb')) return;
		// The first placement appears where it belongs; only later ones slide.
		node.setAttribute('data-seg-thumb', '');
		live = requestAnimationFrame(() => {
			live = requestAnimationFrame(() => {
				if (node.hasAttribute('data-seg-thumb')) node.setAttribute('data-seg-thumb', 'live');
			});
		});
	}

	const sizes = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(place);
	function watchSizes() {
		sizes?.disconnect();
		sizes?.observe(node);
		for (const child of node.children) sizes?.observe(child);
	}
	const changes = new MutationObserver((records) => {
		if (records.some((record) => record.type === 'childList')) watchSizes();
		place();
	});
	changes.observe(node, {
		subtree: true, childList: true, attributes: true,
		attributeFilter: ['aria-pressed', 'aria-checked', 'class']
	});
	// A native radio's own `checked` is not an attribute.
	node.addEventListener('change', place);
	watchSizes();
	place();

	return {
		destroy() {
			cancelAnimationFrame(live);
			sizes?.disconnect();
			changes.disconnect();
			node.removeEventListener('change', place);
		}
	};
}
