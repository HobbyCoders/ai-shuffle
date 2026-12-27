import { fireEvent, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ThinkingBlock from './ThinkingBlock.svelte';

describe('ThinkingBlock while it streams', () => {
	// Reduced motion hands each delta through whole, so checks see the full text.
	beforeEach(() => {
		vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('reduce'), addEventListener() {}, removeEventListener() {} }));
	});
	afterEach(() => vi.unstubAllGlobals());

	/** Opened from the pill under the transcript, delta by delta. */
	async function stream(deltas: string[], extra: { subtype?: string; onToggle?: () => void } = {}) {
		let text = deltas[0];
		const props = () => ({ content: text, streaming: true, live: true, expanded: true, boxed: true, ...extra });
		const view = render(ThinkingBlock, { props: props() });
		for (const delta of deltas.slice(1)) {
			text += delta;
			await view.rerender(props());
		}
		const content = () => view.container.querySelector<HTMLElement>('.thinking-content')!;
		const header = () => view.container.querySelector<HTMLElement>('.thinking-header');
		await waitFor(() => expect(content().textContent).toContain(deltas.at(-1)!.trim().slice(-6)));
		const end = () => view.rerender({ ...props(), streaming: false, live: false });
		return { view, content, header, end };
	}

	it('keeps an image in a fence that is still open as code (#1627)', async () => {
		const { content } = await stream(['Plan.\n\n```md\n', 'x\n', '\n', '![plan](/api/generated-images/plan.png) end']);
		expect(content().querySelector('img')).toBeNull();
		expect(content().querySelector('pre')?.textContent).toContain('![plan]');
	});

	it('streams what the full render shows after an unclosed raw <a> (#1627)', async () => {
		const { content, end } = await stream(['Intro <a href="/docs">label', '\n\nhttps://example.com/page']);
		const streamed = content().innerHTML;
		await end();
		await waitFor(() => expect(content().innerHTML).toBe(streamed));
		expect(content().querySelector('a[href^="https://example.com"]')).toBeNull();
	});

	it('is text alone while the pill heads it, and an open row in the same box once it ends', async () => {
		const { view, content, header, end } = await stream(['Plan the', ' work now']);
		expect(header()).toBeNull();
		expect(view.container.querySelector('.live-pill')).toBeNull();
		const box = content();
		expect(box.classList.contains('boxed')).toBe(true);
		await end();
		// The same element: whatever the reader had scrolled to is still there.
		expect(content()).toBe(box);
		expect(box.classList.contains('boxed')).toBe(true);
		expect(header()!.getAttribute('aria-expanded')).toBe('true');
		expect(header()!.textContent!.replace(/\s+/g, ' ').trim()).toBe('Thinking Assistant');
	});

	it('is open or closed only as it is told, and reports its header', async () => {
		const onToggle = vi.fn();
		const { view, content, header, end } = await stream(['Plan the', ' work now'], { onToggle });
		await end();
		await fireEvent.click(header()!);
		expect(onToggle).toHaveBeenCalledOnce();
		expect(content()).not.toBeNull();
		await view.rerender({ expanded: false, boxed: false });
		expect(content()).toBeNull();
		await view.rerender({ expanded: true });
		expect(content().classList.contains('boxed')).toBe(false);
	});

	it("says it is the provider's summary while it streams, not only afterwards", async () => {
		const { view, header, end } = await stream(['You asked', ' for a plan'], { subtype: 'reasoning_summary' });
		expect(view.container.querySelector('.thinking-caption')!.textContent).toBe('Reasoning summary');
		await end();
		expect(view.container.querySelector('.thinking-caption')).toBeNull();
		expect(header()!.textContent).toContain('Reasoning summary');
	});

	it('follows its newest line until the reader scrolls up in it', async () => {
		const { view, content } = await stream(['One', ' two']);
		const box = content();
		let height = 500;
		Object.defineProperty(box, 'scrollHeight', { get: () => height });
		Object.defineProperty(box, 'clientHeight', { get: () => 100 });
		const grow = async (text: string) => {
			height += 100;
			await view.rerender({ content: text });
		};
		await grow('One two three');
		expect(box.scrollTop).toBe(600);
		box.scrollTop = 200;
		await fireEvent.scroll(box);
		await grow('One two three four');
		expect(box.scrollTop).toBe(200);
		box.scrollTop = 590;
		await fireEvent.scroll(box);
		await grow('One two three four five');
		expect(box.scrollTop).toBe(800);
	});

	it('is an ordinary closed row while it streams with no pill to head it', () => {
		const view = render(ThinkingBlock, { props: { content: 'Plan', streaming: true } });
		expect(view.container.querySelector('.thinking-header')!.getAttribute('aria-expanded')).toBe('false');
		expect(view.container.querySelector('.live-pill')).toBeNull();
	});
});
