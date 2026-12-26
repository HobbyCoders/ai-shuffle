/**
 * What a phone sheet gives the content inside it.
 *
 * Layers: something opened in place ("More") closes before the sheet does, on
 * Android Back and Escape. The sheet asks its top layer first.
 *
 * Growth: after a tap changes what the sheet shows, it springs from the height
 * it had to the height it needs, instead of jumping.
 */
import { getContext, setContext } from 'svelte';
import { growTo } from '$lib/motion/move';

const KEY = Symbol('phone-sheet-layers');

export interface SheetLayers {
	/** Put a layer on top; returns how to take it off again. */
	add(close: () => void): () => void;
	/** Close the top layer. False when there is none. */
	closeTop(): boolean;
}

export function provideSheetLayers(): SheetLayers {
	const layers: { close: () => void }[] = [];
	return setContext<SheetLayers>(KEY, {
		add(close) {
			const layer = { close };
			layers.push(layer);
			return () => {
				const at = layers.indexOf(layer);
				if (at >= 0) layers.splice(at, 1);
			};
		},
		closeTop() {
			const top = layers.at(-1);
			top?.close();
			return !!top;
		}
	});
}

export function sheetLayers(): SheetLayers | undefined {
	return getContext<SheetLayers | undefined>(KEY);
}

/** Svelte action for the sheet element. */
export function growsWithContent(sheet: HTMLElement) {
	let running: Animation | null = null;
	let frame = 0;
	function follow() {
		if (typeof requestAnimationFrame !== 'function') return;
		// Mid-spring this is the height on screen, so a second tap carries on from there.
		const before = sheet.offsetHeight;
		cancelAnimationFrame(frame);
		frame = requestAnimationFrame(() => {
			running?.cancel();
			running = growTo(sheet, before);
		});
	}
	sheet.addEventListener('click', follow, true);
	sheet.addEventListener('keydown', follow, true);
	// Android Back changes the page without touching the sheet.
	window.addEventListener('popstate', follow);
	return {
		destroy() {
			cancelAnimationFrame(frame);
			sheet.removeEventListener('click', follow, true);
			sheet.removeEventListener('keydown', follow, true);
			window.removeEventListener('popstate', follow);
		}
	};
}
