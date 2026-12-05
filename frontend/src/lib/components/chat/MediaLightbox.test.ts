/**
 * Behavior tests for MediaLightbox — the fullscreen chat image/video overlay.
 *
 * Covers the mobile fixes: the overlay is PORTALED to document.body (so it
 * escapes the message area's containment and renders front-of-everything), sits
 * at a high z-index, and the media goes edge-to-edge fullscreen on mobile.
 */
import { describe, it, expect, afterEach, vi } from 'vitest';
import { tick } from 'svelte';
import { render, cleanup } from '@testing-library/svelte';
import MediaLightbox from './MediaLightbox.svelte';
import { openLightbox, openMediaGallery, closeLightbox } from '$lib/stores/lightbox';
import { IMAGE_RETRY_DELAYS_MS } from '$lib/utils/media';
import { focusableWithin } from '$lib/components/ui/focus-trap';

const PNG = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==';

function dialog(): HTMLElement | null {
	return document.querySelector('[role="dialog"][aria-label="Media preview"]');
}

afterEach(() => {
	closeLightbox();
	cleanup();
});

describe('MediaLightbox', () => {
	// Zoom is pointer-driven (pinch/drag/tap on a single CSS transform); a tap is
	// a pointerdown+pointerup with no movement in between. jsdom has no
	// PointerEvent or pointer capture, so synthesize with MouseEvent and stub the
	// capture methods the handlers call.
	function tap(img: HTMLImageElement, x = 100, y = 100) {
		(img as any).setPointerCapture = () => {};
		(img as any).releasePointerCapture = () => {};
		img.dispatchEvent(new MouseEvent('pointerdown', { clientX: x, clientY: y, bubbles: true }));
		img.dispatchEvent(new MouseEvent('pointerup', { clientX: x, clientY: y, bubbles: true }));
	}

	it('resets zoom when the media source changes', async () => {
		render(MediaLightbox);
		openLightbox('image', PNG);
		await tick();

		const img = dialog()!.querySelector('img') as HTMLImageElement;
		tap(img);
		await tick();
		expect(img.style.transform).toContain('scale(2)');

		// Opening a different image should start unzoomed again.
		openLightbox('image', PNG + '#second');
		await tick();
		const img2 = dialog()!.querySelector('img') as HTMLImageElement;
		expect(img2.style.transform).toContain('scale(1)');
		expect(img2.className).toContain('cursor-zoom-in');
	});
});

describe('an image that is not on this worker yet (#1850)', () => {
	afterEach(() => vi.useRealTimers());
	const served = '/api/generated-images/late.png';

	function failThenLoad(img: HTMLImageElement, source: string) {
		img.dispatchEvent(new Event('error'));
		vi.advanceTimersByTime(IMAGE_RETRY_DELAYS_MS[0]);
		expect(img.getAttribute('src')).toBe(`${source}?retry=1`);
		img.dispatchEvent(new Event('load'));
		vi.runAllTimers();
		expect(img.getAttribute('src')).toBe(`${source}?retry=1`);
	}

	it('opens a reply image that recovered on a retry under its real address', async () => {
		render(MediaLightbox);
		const host = document.createElement('div');
		host.innerHTML = `<div class="generated-media-container"><img class="media-zoomable" src="${served}?retry=2" alt="Late" /><button class="media-expand-btn">Expand</button></div>`;
		document.body.append(host);
		try {
			(host.querySelector('img') as HTMLImageElement).click();
			await tick();
			expect(dialog()!.querySelector('img')!.getAttribute('src')).toBe(new URL(served, location.href).href);
			closeLightbox();
			await tick();
			(host.querySelector('.media-expand-btn') as HTMLButtonElement).click();
			await tick();
			expect(dialog()!.querySelector('img')!.getAttribute('src')).toBe(new URL(served, location.href).href);
		} finally {
			host.remove();
		}
	});
});

describe('keyboard focus in the lightbox', () => {
	function press(key: string, shiftKey = false) {
		const target = (document.activeElement as HTMLElement) ?? document.body;
		const event = new KeyboardEvent('keydown', { key, shiftKey, bubbles: true, cancelable: true });
		target.dispatchEvent(event);
		return event;
	}

	async function openFrom(open: () => void) {
		const opener = document.createElement('button');
		opener.textContent = 'Expand';
		document.body.append(opener);
		opener.focus();
		render(MediaLightbox);
		open();
		await tick();
		await Promise.resolve();
		return opener;
	}

	afterEach(() => {
		document.querySelectorAll('body > button').forEach((el) => el.remove());
	});

	it('moves focus onto Close, keeps Tab inside, and Escape gives focus back', async () => {
		const opener = await openFrom(() => openLightbox('image', PNG));
		const overlay = dialog()!;
		expect(document.activeElement).toBe(overlay.querySelector('[aria-label="Close"]'));

		const stops = focusableWithin(overlay);
		stops.at(-1)!.focus();
		expect(press('Tab').defaultPrevented).toBe(true);
		expect(document.activeElement).toBe(stops[0]);
		expect(press('Tab', true).defaultPrevented).toBe(true);
		expect(document.activeElement).toBe(stops.at(-1));

		press('Escape');
		await tick();
		expect(dialog()).toBeNull();
		expect(document.activeElement).toBe(opener);
	});

	it('keeps Tab in the gallery when moving to a video removes the focused zoom toolbar', async () => {
		await openFrom(() => openMediaGallery([
			{ kind: 'image', src: '/api/generated-images/one.png', label: 'One' },
			{ kind: 'video', src: '/api/generated-videos/two.mp4', label: 'Two' }
		]));
		const gallery = document.querySelector<HTMLElement>('[role="dialog"][aria-label="Media gallery"]')!;
		const fit = [...gallery.querySelectorAll('button')].find((el) => el.textContent?.trim() === 'Fit')!;
		fit.focus();
		press('ArrowRight');
		await tick();
		await Promise.resolve();
		expect(fit.isConnected).toBe(false);
		expect(gallery.querySelector('video')).not.toBeNull();
		expect(document.activeElement).toBe(gallery);
		expect(press('Tab').defaultPrevented).toBe(true);
		expect(document.activeElement).toBe(focusableWithin(gallery)[0]);
	});
});
