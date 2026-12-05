/**
 * Generated media in chat (players, inline downloads, gallery/lightbox and tool
 * screenshots) must be fetched through the session that produced it, so a
 * viewer worker forwards the request to the owning worker instead of serving
 * its own filesystem — on the web UI and on the app-bundled mobile UI.
 */
import { cleanup, render, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { afterEach, describe, expect, it, vi } from 'vitest';
import AssistantMessage from './AssistantMessage.svelte';
import { closeLightbox, lightbox, openMediaGallery } from '$lib/stores/lightbox';
import { filenameFromMediaUrl } from '$lib/utils/media';
import { galleryMediaForTurn } from '$lib/utils/media-gallery';

afterEach(() => {
	cleanup();
	closeLightbox();
	delete window.__SHUFFLE_MOBILE__;
});

const name = 'sunset & sea #1.png';
const image = `/api/generated-images/by-path?path=${encodeURIComponent(`/work/generated-images/${name}`)}`;
const video = '/api/generated-videos/clip.mp4';
const audio = `/api/generated-audio/by-path?path=${encodeURIComponent('/work/generated-audio/voice over.wav')}`;
const content = `Here you go.\n\n![Sunset](${image})\n\n[Clip](${video})\n\n[Voice](${audio})`;

function routedTo(url: string | null, origin: string): URL {
	expect(url).toBeTruthy();
	const parsed = new URL(url!, window.location.origin);
	expect(parsed.origin).toBe(origin);
	expect(parsed.searchParams.getAll('session_id')).toEqual(['remote-chat']);
	return parsed;
}

describe.each([
	['web', undefined],
	['bundled mobile', 'https://worker.example']
])('generated media on the %s UI', (_label, apiOrigin) => {
	const origin = () => apiOrigin ?? window.location.origin;
	function setRuntime() {
		if (apiOrigin) window.__SHUFFLE_MOBILE__ = { apiOrigin, token: 'test' };
	}

	it.each([false, true])('routes every player and download through the owning session (streaming=%s)', async (streaming) => {
		setRuntime();
		const view = render(AssistantMessage, { content, streaming, sessionId: 'remote-chat' });
		const root = view.container;
		await waitFor(() => expect(root.querySelector('audio')).toBeTruthy());
		const img = root.querySelector('img')!;
		const player = root.querySelector('video')!;
		const sound = root.querySelector('audio')!;
		expect(routedTo(img.getAttribute('src'), origin()).searchParams.get('path')).toBe(`/work/generated-images/${name}`);
		expect(routedTo(player.getAttribute('src'), origin()).pathname).toBe(video);
		expect(routedTo(sound.getAttribute('src'), origin()).searchParams.get('path')).toBe('/work/generated-audio/voice over.wav');
		const downloads = [...root.querySelectorAll('a.media-download-btn')];
		expect(downloads).toHaveLength(3);
		for (const link of downloads) routedTo(link.getAttribute('href'), origin());
		expect(downloads.map(link => link.getAttribute('download'))).toEqual([name, 'clip.mp4', 'voice over.wav']);
	});

	it('keeps a multi-media gallery and its lightbox download on the owning session', () => {
		setRuntime();
		const second = '/api/generated-images/second.png';
		const gallery = galleryMediaForTurn([
			{ id: 'a', role: 'assistant', type: 'text', content: `![One](${image})\n\n![Two](${second})` }
		], 'remote-chat');
		expect(gallery).toHaveLength(2);
		openMediaGallery(gallery, 0);
		const state = get(lightbox);
		expect(state.items).toHaveLength(2);
		for (const item of state.items) routedTo(item.src, origin());
		expect(filenameFromMediaUrl(state.src)).toBe(name);
		expect(filenameFromMediaUrl(state.items[1].src)).toBe('second.png');
	});
});

it('leaves external and inline media untouched', async () => {
	const view = render(AssistantMessage, {
		content: '![Remote](https://cdn.example/a.png)\n\n![Inline](data:image/png;base64,AAAA)',
		streaming: false,
		sessionId: 'remote-chat'
	});
	await waitFor(() => expect(view.container.querySelectorAll('img')).toHaveLength(2));
	const sources = [...view.container.querySelectorAll('img')].map(img => img.getAttribute('src'));
	expect(sources).toEqual(['https://cdn.example/a.png', 'data:image/png;base64,AAAA']);
});

describe('media markdown while a reply streams (#1619)', () => {
	const art = '/api/v1/artifacts/abc123?session_id=remote-chat';
	const players = (root: HTMLElement) => root.querySelectorAll('.generated-media-container img');

	async function stream(deltas: string[], marker = deltas[deltas.length - 1].trim().slice(-4)) {
		let text = deltas[0];
		const view = render(AssistantMessage, { content: text, streaming: true, sessionId: 'remote-chat' });
		for (const delta of deltas.slice(1)) {
			text += delta;
			await view.rerender({ content: text, streaming: true, sessionId: 'remote-chat' });
		}
		await waitFor(() => expect(view.container.textContent).toContain(marker));
		return view;
	}

	// An HTML block that holds blank lines runs to its closing tag, or to the
	// end of a reply that has not closed it yet: nothing in it is markdown,
	// while it streams or once it settles (#1622 review). Reduced motion hands
	// each delta through whole, so the checks see the complete text.
	const reducedMotion = () =>
		vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('reduce'), addEventListener() {}, removeEventListener() {} }));
	afterEach(() => vi.unstubAllGlobals());

	it.each([art, image])('keeps an image written in a raw <pre> block as text, streaming and settled (%s)', async (url) => {
		reducedMotion();
		const view = await stream(['Intro.\n\n<pre>\nfirst\n', '\n', `![x](${url})\n`], '![x]');
		expect(view.container.querySelector('img')).toBeNull();
		expect(view.container.querySelector('pre')?.textContent).toContain(`![x](${url})`);
		// A reply that ends inside the block settles to the same reading.
		await view.rerender({ content: `Intro.\n\n<pre>\nfirst\n\n![x](${url})\n`, streaming: false, sessionId: 'remote-chat' });
		expect(view.container.querySelector('img')).toBeNull();
		await view.rerender({ content: `Intro.\n\n<pre>\nfirst\n\n![x](${url})\n</pre>\n\nAfter.`, streaming: false, sessionId: 'remote-chat' });
		await waitFor(() => expect(view.container.textContent).toContain('After.'));
		expect(view.container.querySelector('img')).toBeNull();
		expect(view.container.querySelector('pre')?.textContent).toContain(`![x](${url})`);
	});

	it.each([art, image])('keeps an image written in a fence that is still open as code (%s)', async (url) => {
		// The blank line inside the fence is where the streaming render splits.
		const view = await stream(['Intro.\n\n```md\n', 'x\n', '\n', `![B](${url}) end`]);
		expect(view.container.querySelector('img')).toBeNull();
		expect(view.container.querySelector('pre')?.textContent).toContain(`![B](${url})`);
		await view.rerender({ content: `Intro.\n\n\`\`\`md\nx\n\n![B](${url}) end\n\`\`\`\n\n![C](${url})`, streaming: true, sessionId: 'remote-chat' });
		await waitFor(() => expect(players(view.container)).toHaveLength(1));
	});

	it.each([art, image])('shows an image in a list item continued after a blank line (%s)', async (url) => {
		const view = await stream(['- item', '\n\n', `    ![A](${url}) done`]);
		await waitFor(() => expect(view.container.querySelector('li .generated-media-container img')).toBeTruthy());
		expect(view.container.querySelector('pre')).toBeNull();
	});

	// Text added later can reach back into blocks that were already drawn: a
	// reference definition, or a setext underline that turns the lines above
	// into a heading. The streamed render still shows what the full one does.
	it.each([art, image])('draws a reference image defined after a later block (%s)', async (url) => {
		reducedMotion();
		const view = await stream(['![x][r]', '\n# Heading', `\n[r]: ${url}`], 'Heading');
		await waitFor(() => expect(players(view.container)).toHaveLength(1));
		expect(view.container.textContent).not.toContain('![x][r]');
	});

	// Raw HTML that has not closed keeps the next paragraph's URL out of the
	// settled render (as text, or swallowed and dropped by the sanitizer); the
	// streaming render must not draw a player for it either (#1627).
	it.each(['<a href="/docs">', '<style>', '<STYLE>', '<textarea>', '<iframe>', '<xmp>', '<template>'])(
		'draws no player for a URL after an unclosed raw %s, streaming and settled',
		async (tag) => {
			reducedMotion();
			const head = `Intro.\n\nMore ${tag}label`;
			const view = await stream([head, '\n\nhttps://example.com/clip.mp4\n\nTail words.'], 'Intro.');
			expect(view.container.querySelector('video')).toBeNull();
			await view.rerender({ content: `${head}\n\nhttps://example.com/clip.mp4\n\nTail words.`, streaming: false, sessionId: 'remote-chat' });
			expect(view.container.querySelector('video')).toBeNull();
		}
	);

	it('draws the player once the raw <a> before it has closed', async () => {
		reducedMotion();
		const view = await stream(['Intro <a href="/docs">label</a>', '\n\nhttps://example.com/clip.mp4'], 'Intro');
		await waitFor(() => expect(view.container.querySelector('video')).toBeTruthy());
	});

	// A player the reader started must not be replaced on every later delta,
	// with closed inline HTML before it too (#1627 review).
	it.each([
		['plain text', 'Intro important.'],
		['a closed <b>', 'Intro <b>important</b>.'],
		['a closed raw <a>', 'Intro <a href="/docs">label</a>.'],
		['a closed raw <a> with > in a quoted attribute', 'Intro <a href="/docs" title="x>y">label</a>.'],
		['a <br>', 'Intro<br>important.'],
		['HTML in image alt text', 'Intro ![<a href="/docs">](/a.png).'],
		['a <b> in image alt text', 'Intro ![<b>](/a.png).'],
		['HTML in a media link label', '[<style>](/movie.mp4)']
	])('keeps a playing video and its time while later words stream after %s', async (_case, intro) => {
		reducedMotion();
		// The first streamed render is all tail; from the next delta the split holds.
		let text = `${intro}\n\nhttps://example.com/clip.mp4\n\nOne\n\nTwo two`;
		const view = await stream([text.slice(0, -4), ' two'], 'two');
		const video = view.container.querySelector('video[src="https://example.com/clip.mp4"]') as HTMLVideoElement;
		expect(video).toBeTruthy();
		video.currentTime = 7;
		for (const word of [' three', ' four', ' five', ' six']) {
			text += word;
			await view.rerender({ content: text, streaming: true, sessionId: 'remote-chat' });
		}
		await waitFor(() => expect(view.container.textContent).toContain('six'));
		expect(view.container.querySelector('video[src="https://example.com/clip.mp4"]')).toBe(video);
		expect(video.isConnected).toBe(true);
		expect(video.currentTime).toBe(7);
	});
});
