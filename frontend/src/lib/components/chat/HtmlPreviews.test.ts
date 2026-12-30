import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AssistantMessage from './AssistantMessage.svelte';
import HtmlPreview from './HtmlPreview.svelte';
import {
	HTML_PREVIEW_FALLBACK_HEIGHT,
	HTML_PREVIEW_INITIAL_HEIGHT,
	HTML_PREVIEW_METHODS,
	loadHtmlPreview
} from '$lib/utils/htmlPreview';
import { writable } from 'svelte/store';
import { tick } from 'svelte';
import PreviewSession from './test-fixtures/PreviewSession.svelte';

vi.mock('$lib/utils/htmlPreview', async (original) => ({
	...(await original<typeof import('$lib/utils/htmlPreview')>()),
	loadHtmlPreview: vi.fn()
}));
const back = vi.hoisted(() => ({ steps: [] as { isOpen: () => boolean; close: () => void }[] }));
vi.mock('$lib/navigation/close-on-back.svelte', async (original) => ({
	...(await original<typeof import('$lib/navigation/close-on-back.svelte')>()),
	closeOnPhoneBack: (_marker: string, isOpen: () => boolean, close: () => void) => { back.steps.push({ isOpen, close }); }
}));
const load = vi.mocked(loadHtmlPreview);
const href = '/api/files/by-path?path=%2Fwork%2Fdemo.html';
const content = `[Demo](${href})`;
vi.stubGlobal('URL', class extends URL {
	static createObjectURL = vi.fn(() => 'blob:preview-download');
	static revokeObjectURL = vi.fn();
});
beforeEach(() => {
	HTMLDialogElement.prototype.showModal = function () { this.open = true; };
	HTMLDialogElement.prototype.close = function () { this.open = false; this.dispatchEvent(new Event('close')); };
});
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.useRealTimers(); });

let fileCounter = 0;
/** A fresh file per test: fitted sizes are remembered per file. */
function uniqueHref() { return `/api/files/by-path?path=%2Fwork%2Fpage-${++fileCounter}.html`; }

function frameOf(container: HTMLElement) { return container.querySelector('iframe') as HTMLIFrameElement | null; }
function clipOf(container: HTMLElement) { return container.querySelector('.frame-clip') as HTMLElement; }
function send(frame: HTMLIFrameElement, data: unknown, options: { source?: MessageEventSource | null; origin?: string } = {}) {
	window.dispatchEvent(new MessageEvent('message', {
		data,
		origin: options.origin ?? 'null',
		source: options.source === undefined ? frame.contentWindow : options.source
	}));
}
const size = (height: number) => ({ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.sizeChanged, params: { height } });

describe('HTML artifacts inline in the reply', () => {
	it('renders the page right after the paragraph that links to it, keeping the link', async () => {
		load.mockResolvedValue('<h1>Inline</h1>');
		const view = render(AssistantMessage, {
			content: `Intro paragraph.\n\nHere is the [Demo](${href}) dashboard.\n\nClosing notes.`,
			sessionId: 'chat-1'
		});
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		const figure = view.container.querySelector('figure.html-artifact')!;
		expect(figure.previousElementSibling?.textContent).toBe('Here is the Demo dashboard.');
		expect(figure.previousElementSibling?.querySelector('a')?.getAttribute('href')).toContain('by-path');
		expect(figure.nextElementSibling?.textContent).toBe('Closing notes.');
		expect(figure.classList.contains('not-prose')).toBe(true);
		expect(view.container.textContent).not.toContain('Isolated preview');
	});

	it('does not fetch or mount frames while streaming, and holds the place quietly', () => {
		const view = render(AssistantMessage, { content, streaming: true, sessionId: 'chat-1' });
		expect(frameOf(view.container)).toBeNull();
		expect(load).not.toHaveBeenCalled();
		const pending = view.container.querySelector('.html-artifact-pending') as HTMLElement;
		expect(pending.style.height).toBe(`${HTML_PREVIEW_INITIAL_HEIGHT}px`);
		expect(pending.textContent).toContain('demo.html');
	});

	it('holds the place of a page still being made, then shows it in the same preview', async () => {
		load.mockResolvedValue('<h1>Stored</h1>');
		const view = render(HtmlPreview, { href: null, filename: 'Signups.html', sessionId: 'chat-1' });
		await tick();
		const figure = view.container.querySelector('figure');
		expect(view.container.querySelector('.skeleton')?.textContent).toContain('Signups.html');
		expect(load).not.toHaveBeenCalled();
		const page = `/api/v1/artifacts/${'d'.repeat(64)}`;
		await view.rerender({ href: page, filename: 'Signups.html', sessionId: 'chat-1' });
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		expect(load).toHaveBeenCalledWith(page, expect.any(AbortSignal), 'chat-1');
		expect(view.container.querySelector('figure')).toBe(figure);
		expect(frameOf(view.container)!.getAttribute('sandbox')).toBe('allow-scripts');
		expect(frameOf(view.container)!.hasAttribute('src')).toBe(false);
	});

	it('keeps the loaded frame when scrolling or composing updates the session store', async () => {
		load.mockResolvedValue('<h1>Stable preview</h1>');
		const session = writable({ sessionId: 'preview-chat', inputText: '', scrollTop: 0 });
		const view = render(PreviewSession, { content, session });
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		const frame = frameOf(view.container)!;
		const signal = load.mock.calls[0][1];

		for (const update of [{ scrollTop: 300 }, { inputText: 'Hello' }, { scrollTop: 600 }]) {
			session.update((state) => ({ ...state, ...update }));
			await tick();
			expect(frameOf(view.container)).toBe(frame);
			expect(load).toHaveBeenCalledTimes(1);
			expect(signal.aborted).toBe(false);
		}

		session.update((state) => ({ ...state, sessionId: 'other-chat' }));
		await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
		expect(signal.aborted).toBe(true);
		expect(load).toHaveBeenLastCalledWith(href, expect.any(AbortSignal), 'other-chat');
	});

	it('runs the page in an opaque-origin srcdoc sandbox, hidden until it reports its size', async () => {
		load.mockResolvedValue('<h1>Demo</h1><script>window.demo = true</script>');
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'demo.html', sessionId: 'chat-1' });
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		const frame = frameOf(view.container)!;
		expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
		expect(frame.hasAttribute('src')).toBe(false);
		expect(frame.getAttribute('referrerpolicy')).toBe('no-referrer');
		expect(frame.srcdoc.indexOf('Content-Security-Policy')).toBeLessThan(frame.srcdoc.indexOf('<h1>Demo</h1>'));
		expect(frame.srcdoc).toContain('id="ais-host-theme"');
		expect(view.container.querySelector('script')).toBeNull();
		// Covered by the loading surface (not hidden: a hidden frame is throttled).
		expect(view.getByRole('status', { name: 'Loading demo.html' })).toBeTruthy();
		expect(clipOf(view.container).style.height).toBe(`${HTML_PREVIEW_INITIAL_HEIGHT}px`);

		send(frame, size(612));
		await tick();
		expect(clipOf(view.container).style.height).toBe('612px');
		expect(view.queryByRole('status')).toBeNull();
	});

	it('ignores size reports from any other window or origin', async () => {
		load.mockResolvedValue('<p>x</p>');
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'x.html', sessionId: 'chat-1' });
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		const frame = frameOf(view.container)!;
		send(frame, size(900), { source: window });
		send(frame, size(900), { origin: 'https://evil.example' });
		send(frame, size(900), { source: null });
		await tick();
		expect(clipOf(view.container).style.height).toBe(`${HTML_PREVIEW_INITIAL_HEIGHT}px`);
		expect(view.getByRole('status', { name: 'Loading x.html' })).toBeTruthy();
	});

	it('opens external links only for the focused frame with a live user activation', async () => {
		load.mockResolvedValue('<a href="https://example.com">x</a>');
		const open = vi.spyOn(window, 'open').mockImplementation(() => null);
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'links.html', sessionId: 'chat-1' });
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		const frame = frameOf(view.container)!;
		const link = { jsonrpc: '2.0', id: 'l1', method: HTML_PREVIEW_METHODS.openLink, params: { url: 'https://example.com/docs' } };
		const activation = { isActive: false };
		Object.defineProperty(navigator, 'userActivation', { configurable: true, get: () => activation });
		try {
			send(frame, link); // not focused
			frame.focus();
			expect(document.activeElement).toBe(frame);
			send(frame, link); // focused, but no user activation (script-driven)
			send(frame, { ...link, params: { url: 'javascript:alert(1)' } });
			expect(open).not.toHaveBeenCalled();
			activation.isActive = true;
			send(frame, link, { source: window }); // right moment, wrong sender
			expect(open).not.toHaveBeenCalled();
			send(frame, link);
			expect(open).toHaveBeenCalledExactlyOnceWith('https://example.com/docs', '_blank', 'noopener,noreferrer');
		} finally {
			delete (navigator as { userActivation?: unknown }).userActivation;
		}
	});

	it('shows errors as one quiet line and retries instead of mounting a broken frame', async () => {
		load.mockRejectedValueOnce(new Error('Could not load this HTML file (HTTP 404).')).mockResolvedValueOnce('<p>Recovered</p>');
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'gone.html', sessionId: 'chat-1' });
		await waitFor(() => expect(view.getByRole('alert').textContent).toContain('HTTP 404'));
		expect(view.getByRole('alert').textContent).toContain('gone.html');
		expect(frameOf(view.container)).toBeNull();
		await fireEvent.click(view.getByText('Try again'));
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
	});

	it('expands to a dialog with viewport, source and zoom, and closes', async () => {
		load.mockResolvedValue('<p>Dialog preview</p><script>1</script>');
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'demo.html', sessionId: 'chat-1' });
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		await fireEvent.click(view.getByRole('button', { name: 'Expand HTML preview' }));
		const dialog = view.getByRole('dialog') as HTMLDialogElement;
		expect(dialog.open).toBe(true);
		const inside = within(dialog);
		const mobile = inside.getByRole('button', { name: 'Mobile' });
		await fireEvent.click(mobile);
		expect(mobile.getAttribute('aria-pressed')).toBe('true');
		expect(dialog.querySelector('.zoom-box')!.classList.contains('mobile')).toBe(true);
		await fireEvent.click(inside.getByRole('button', { name: 'Zoom in' }));
		expect(inside.getByRole('button', { name: 'Reset zoom' }).textContent).toBe('110%');
		await fireEvent.click(inside.getByRole('button', { name: 'Source' }));
		expect(inside.getByLabelText('HTML source').textContent).toContain('<script>1</script>');
		expect(inside.getByRole('button', { name: 'Mobile' }).hasAttribute('disabled')).toBe(true);
		await fireEvent.click(inside.getByRole('button', { name: 'Close HTML preview' }));
		expect(dialog.open).toBe(false);
		expect(view.container.querySelectorAll('iframe')).toHaveLength(1);
	});

	it('closes the expanded page on the phone\'s Back', async () => {
		load.mockResolvedValue('<p>Dialog preview</p>');
		back.steps.length = 0;
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'demo.html', sessionId: 'chat-1' });
		await waitFor(() => expect(frameOf(view.container)).not.toBeNull());
		const [step] = back.steps;
		expect(step.isOpen()).toBe(false);
		await fireEvent.click(view.getByRole('button', { name: 'Expand HTML preview' }));
		expect(step.isOpen()).toBe(true);
		step.close();
		expect(step.isOpen()).toBe(false);
		expect((view.container.querySelector('dialog') as HTMLDialogElement).open).toBe(false);
	});

	it('fits a page whose size arrives after the loading time ran out', async () => {
		vi.useFakeTimers();
		load.mockResolvedValue('<p>Slow</p>');
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'slow.html', sessionId: 'chat-1' });
		await vi.advanceTimersByTimeAsync(10);
		const frame = frameOf(view.container)!;
		await fireEvent.load(frame);
		await vi.advanceTimersByTimeAsync(2000);
		expect(clipOf(view.container).style.height).toBe(`${HTML_PREVIEW_FALLBACK_HEIGHT}px`);
		send(frame, size(180));
		await tick();
		expect(clipOf(view.container).style.height).toBe('180px');
		expect(view.container.querySelector('figure')!.classList.contains('fixed')).toBe(false);
	});

	it('aborts pending loads on unmount', () => {
		load.mockImplementation(() => new Promise(() => {}));
		const view = render(HtmlPreview, { href: uniqueHref(), filename: 'slow.html', sessionId: 'chat-1' });
		const signal = load.mock.calls[0][1];
		view.unmount();
		expect(signal.aborted).toBe(true);
	});
});
