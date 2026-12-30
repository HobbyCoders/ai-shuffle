import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cardPrompt, followCard } from './card-motion';

const LINE = 32;
const PROMPT = 200;
let measure: (() => void) | null = null;

/** jsdom has no layout: an element of a set height. */
function box(height: number, className = ''): HTMLElement {
	const node = document.createElement('div');
	node.className = className;
	Object.defineProperty(node, 'offsetHeight', { value: height });
	return node;
}

beforeEach(() => {
	vi.stubGlobal('ResizeObserver', class {
		constructor(callback: () => void) { measure = callback; }
		observe() {}
		disconnect() {}
	});
});
afterEach(() => {
	document.body.replaceChildren();
	vi.unstubAllGlobals();
});

describe('a prompt on the composer card', () => {
	// The status line covered Approve and Deny in a phone-width web window: the
	// prompt came down for a line that had not gone up.
	it('trades places with the status line only while the line stands on top', () => {
		const view = box(800, 'chat-view');
		const island = box(100);
		const line = box(LINE);
		const surface = box(100);
		const prompt = box(PROMPT);
		island.append(surface, line);
		view.append(prompt, island);
		document.body.append(view);
		let wide = true;
		const held = cardPrompt(prompt);
		const stop = followCard({ island, surface, text: () => null, line: () => line, onPage: () => false, lineOnTop: () => wide });
		measure!();
		expect(view.style.getPropertyValue('--prompt-lift')).toBe(`${PROMPT}px`);
		expect(view.style.getPropertyValue('--line-drop')).toBe(`${LINE}px`);
		expect(island.hasAttribute('data-holds-prompt')).toBe(true);

		// The window narrows to the phone's layout with the prompt still open.
		wide = false;
		measure!();
		expect(view.style.getPropertyValue('--prompt-lift')).toBe('0px');
		expect(view.style.getPropertyValue('--line-drop')).toBe('0px');
		expect(island.hasAttribute('data-holds-prompt')).toBe(false);
		// The card holds the prompt and the line below it.
		expect(surface.style.getPropertyValue('--card-lift')).toBe(`${PROMPT}px`);
		stop();
		held.destroy();
	});
});
