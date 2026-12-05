import { cleanup, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import AssistantMessage from './AssistantMessage.svelte';

afterEach(() => { vi.useRealTimers(); document.getSelection()?.removeAllRanges(); cleanup(); });

function textNodeContaining(root: Element, needle: string): Text {
	const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
	for (let node = walker.nextNode(); node; node = walker.nextNode()) {
		if (node.textContent?.includes(needle)) return node as Text;
	}
	throw new Error(`no text node containing ${needle}`);
}

describe('selection inside a streaming reply (#870)', () => {
	it('shows the settled reply when the stream ends with the selection still held', async () => {
		const first = 'Select from here.\n\nStill streaming';
		const view = render(AssistantMessage, { content: first, streaming: true });
		const prose = view.container.querySelector('.abody') as HTMLElement;
		await vi.waitFor(() => expect(prose.textContent).toContain('Still streaming'));
		const range = document.createRange();
		range.selectNodeContents(textNodeContaining(prose, 'Select from here'));
		document.getSelection()!.removeAllRanges();
		document.getSelection()!.addRange(range);
		document.dispatchEvent(new Event('selectionchange'));
		await tick();
		await view.rerender({ content: first + ' and held', streaming: true });
		await tick();
		expect(prose.textContent).not.toContain('and held');

		// The turn finishes while the reader still has text selected.
		await view.rerender({ content: first + ' and held. Final words.', streaming: false });
		await vi.waitFor(() => expect(prose.textContent).toContain('Final words.'));
	});

	it.each(['reply', 'composer'])('does not hold a reply whose selection is in another %s', async (target) => {
		const otherReply = target === 'reply'
			? render(AssistantMessage, { content: 'Another turn', streaming: false }) : null;
		const outside = otherReply?.container.querySelector('.abody') ?? document.createElement('div');
		if (!otherReply) {
			outside.setAttribute('contenteditable', 'true');
			outside.textContent = 'Unsent composer text';
			document.body.appendChild(outside);
		}
		const view = render(AssistantMessage, { content: 'Streaming start', streaming: true });
		const prose = view.container.querySelector('.abody') as HTMLElement;
		await vi.waitFor(() => expect(prose.textContent).toContain('Streaming start'));
		vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
		const range = document.createRange();
		range.selectNodeContents(outside);
		document.getSelection()!.addRange(range);
		// Check the DOM selection, not an early synthetic selectionchange event.
		await view.rerender({ content: 'Streaming start' + ' and more'.repeat(100), streaming: true });
		expect(prose.textContent).toContain('and more');
		if (!otherReply) outside.remove();
	});
});
