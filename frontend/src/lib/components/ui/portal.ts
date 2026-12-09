/**
 * portal — a Svelte action that renders an overlay on <body> when it mounts
 * and removes it with its owner. Inside the page, a clipping, stacking or
 * containing ancestor (overflow, content-visibility, z-index, or a transform,
 * filter or backdrop-filter, which makes `position: fixed` resolve against
 * that ancestor) would trap or cover it. Scoped classes travel with the node.
 */
export function portal(node: HTMLElement) {
	if (typeof document === 'undefined') return;
	document.body.appendChild(node);
	return { destroy() { node.remove(); } };
}
