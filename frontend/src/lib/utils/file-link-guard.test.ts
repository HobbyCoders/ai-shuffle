import { cleanup, render, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ banner: vi.fn(() => 'banner-id'), dismissLive: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: { banner: mocks.banner, dismissLive: mocks.dismissLive } }));

import AssistantMessage from '$lib/components/chat/AssistantMessage.svelte';
import { installFileLinkGuard, workerApiUrl, workerSignInPage } from './file-link-guard';

const REFUSED = '/api/files/by-path?path=%2Fhome%2Fowner%2Fnotes.txt';
const REPORT = '/api/files/by-path?path=%2Fwork%2Freport.zip';

let teardown: () => void = () => {};
let fetchMock: ReturnType<typeof vi.fn>;
let saved: { href: string; download: string }[];
let createObjectURL: ReturnType<typeof vi.fn>;
const realClick = HTMLAnchorElement.prototype.click;

function jsonResponse(status: number, body: unknown): Response {
	return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}

/** A primary click, as a user's mouse would send it; returns the event to inspect. */
function click(target: Element, init: MouseEventInit = {}): MouseEvent {
	const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0, ...init });
	target.dispatchEvent(event);
	return event;
}

/** Stop jsdom from "navigating" for clicks the guard leaves alone. */
function swallowNavigation(event: Event): void {
	event.preventDefault();
}

beforeEach(() => {
	fetchMock = vi.fn();
	vi.stubGlobal('fetch', fetchMock);
	createObjectURL = vi.fn(() => 'blob:http://localhost/1');
	URL.createObjectURL = createObjectURL as unknown as typeof URL.createObjectURL;
	URL.revokeObjectURL = vi.fn() as unknown as typeof URL.revokeObjectURL;
	saved = [];
	// The blob anchor the guard clicks to save the file: record instead of downloading.
	HTMLAnchorElement.prototype.click = function (this: HTMLAnchorElement) {
		saved.push({ href: this.href, download: this.download });
	};
	mocks.banner.mockClear();
	mocks.dismissLive.mockClear();
	teardown = installFileLinkGuard();
});

afterEach(() => {
	teardown();
	document.removeEventListener('click', swallowNavigation);
	HTMLAnchorElement.prototype.click = realClick;
	vi.unstubAllGlobals();
	cleanup();
});

async function renderLink(markdown: string): Promise<HTMLAnchorElement> {
	const view = render(AssistantMessage, { content: markdown, streaming: false, sessionId: null });
	return (await waitFor(() => view.getByRole('link'))) as HTMLAnchorElement;
}

describe('chat file links never navigate the app away', () => {
	it('a refused link shows an in-app error and the page stays where it was', async () => {
		fetchMock.mockResolvedValue(jsonResponse(403, { detail: 'Access denied: file is outside workspace' }));
		const link = await renderLink(`[notes.txt](${REFUSED})`);
		const before = location.href;

		const event = click(link);

		expect(event.defaultPrevented).toBe(true);
		await waitFor(() => expect(mocks.banner).toHaveBeenCalledTimes(1));
		expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining('/api/files/by-path?path=%2Fhome%2Fowner%2Fnotes.txt'), expect.any(Object));
		const [message, options] = mocks.banner.mock.calls[0] as unknown as [string, Record<string, unknown>];
		expect(message).toMatch(/outside the folders AI Shuffle may share/);
		expect(options).toMatchObject({ severity: 'error', title: 'Download failed', persist: false });
		expect(saved).toEqual([]);
		expect(location.href).toBe(before);
	});

	it('a good link downloads the file under its served name', async () => {
		fetchMock.mockResolvedValue(new Response(new Blob(['zip bytes']), {
			status: 200,
			headers: { 'content-disposition': 'attachment; filename="report.zip"' }
		}));
		const link = await renderLink(`[Report](${REPORT})`);

		const event = click(link);

		expect(event.defaultPrevented).toBe(true);
		await waitFor(() => expect(saved).toHaveLength(1));
		expect(saved[0]).toEqual({ href: 'blob:http://localhost/1', download: 'report.zip' });
		expect(createObjectURL).toHaveBeenCalledTimes(1);
		expect(mocks.banner).not.toHaveBeenCalled();
	});

	it('gets the click before the router on the app root, which would navigate the window itself', async () => {
		fetchMock.mockResolvedValue(jsonResponse(403, { detail: 'Access denied: file is outside workspace' }));
		const link = await renderLink(`[notes.txt](${REFUSED})`);
		// SvelteKit's router listens on the app root (below the document), prevents
		// default on same-origin links and then sets location itself, unless the
		// click was already handled.
		const routed: string[] = [];
		const router = (event: MouseEvent) => {
			if (event.defaultPrevented) return;
			event.preventDefault();
			routed.push((event.target as Element).closest('a')!.href);
		};
		document.body.addEventListener('click', router);
		try {
			click(link);
			await waitFor(() => expect(mocks.banner).toHaveBeenCalledTimes(1));
			expect(routed).toEqual([]);
		} finally {
			document.body.removeEventListener('click', router);
		}
	});

	it('leaves other links, new-tab clicks and clicks another handler took alone', async () => {
		document.addEventListener('click', swallowNavigation);
		const external = await renderLink('[docs](https://example.com/api/x)');
		click(external);
		const appRoute = document.createElement('a');
		appRoute.href = '/settings';
		document.body.appendChild(appRoute);
		click(appRoute);
		const file = document.createElement('a');
		file.href = REPORT;
		document.body.appendChild(file);
		click(file, { ctrlKey: true });
		file.target = '_blank';
		click(file);
		file.removeAttribute('target');
		// The Android shell's capture listener runs first and prevents default.
		const taken = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 });
		taken.preventDefault();
		file.dispatchEvent(taken);
		await Promise.resolve();
		expect(fetchMock).not.toHaveBeenCalled();
		appRoute.remove();
		file.remove();
	});
});

describe('the Google sign-in link the agent gives opens a sign-in window', () => {
	function fakePopup() {
		const popup = { opener: {} as unknown, location: { href: 'about:blank' } };
		const open = vi.fn(() => popup as unknown as Window);
		vi.stubGlobal('open', open);
		return { popup, open };
	}

	it('opens blank first, then the sign-in page, with no handle back to the app', async () => {
		const { popup, open } = fakePopup();
		const link = await renderLink('[Sign in to Google](/api/v1/google/sign-in)');
		const before = location.href;

		const event = click(link);

		expect(event.defaultPrevented).toBe(true);
		expect(open).toHaveBeenCalledWith('about:blank', '_blank', expect.stringContaining('popup'));
		expect(popup.location.href).toBe(new URL('/api/v1/google/sign-in', location.href).href);
		expect(popup.opener).toBeNull();
		expect(fetchMock).not.toHaveBeenCalled();
		expect(saved).toEqual([]);
		expect(location.href).toBe(before);
	});

	it('a blocked pop-up says so in the app and nothing downloads', async () => {
		const open = vi.fn(() => null);
		vi.stubGlobal('open', open);
		const link = await renderLink('[Sign in to Google](/api/v1/google/sign-in)');

		click(link);

		expect(mocks.banner).toHaveBeenCalledWith('Allow pop-ups for this app, then try again.', expect.objectContaining({ severity: 'error' }));
		expect(fetchMock).not.toHaveBeenCalled();
	});

	it('only that exact path: a query, a fragment or a neighbouring path is still a file', async () => {
		const { open } = fakePopup();
		fetchMock.mockResolvedValue(jsonResponse(404, { detail: 'Not found' }));
		for (const href of ['/api/v1/google/sign-in?next=https://example.com', '/api/v1/google/sign-in#x', '/api/v1/google/sign-in/', '/api/v1/google/callback']) {
			const anchor = document.createElement('a');
			anchor.href = href;
			document.body.appendChild(anchor);
			click(anchor);
			anchor.remove();
		}
		expect(open).not.toHaveBeenCalled();
		await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
	});
});

describe('file link helpers', () => {
	it('only the bare sign-in path counts as a sign-in page', () => {
		const base = 'http://worker.lan:8000/chat';
		const page = (href: string) => workerSignInPage(new URL(href, base));
		expect(page('/api/v1/google/sign-in')).toBe(true);
		expect(page('/api/v1/google/sign-in?x=1')).toBe(false);
		expect(page('/api/v1/google/sign-in#a')).toBe(false);
		expect(page('/api/v1/google/status')).toBe(false);
		expect(page('/api/files/by-path?path=x')).toBe(false);
	});

	it('only worker /api/ URLs on this page or the API origin count', () => {
		const base = 'http://worker.lan:8000/chat';
		expect(workerApiUrl('/api/files/by-path?path=x', base)?.pathname).toBe('/api/files/by-path');
		expect(workerApiUrl('http://worker.lan:8000/api/generated-images/a.png', base)).not.toBeNull();
		expect(workerApiUrl('/settings', base)).toBeNull();
		expect(workerApiUrl('/apis', base)).toBeNull();
		expect(workerApiUrl('https://example.com/api/x', base)).toBeNull();
		expect(workerApiUrl('blob:http://worker.lan:8000/1', base)).toBeNull();
		expect(workerApiUrl('javascript:alert(1)', base)).toBeNull();
	});
});
