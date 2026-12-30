import { afterEach, describe, expect, it, vi } from 'vitest';
import {
	acceptHtmlPreviewMessage,
	buildHtmlPreviewDocument,
	extractHtmlPreviews,
	hostContextMessage,
	HTML_PREVIEW_FALLBACK_HEIGHT,
	HTML_PREVIEW_INITIAL_HEIGHT,
	HTML_PREVIEW_MAX_HEIGHT,
	HTML_PREVIEW_METHODS,
	HTML_PREVIEW_MIN_HEIGHT,
	HTML_PREVIEW_PROBE_MS,
	HTML_PREVIEW_SANDBOX,
	HtmlPreviewSizer,
	loadHtmlPreview,
	storedPageHref,
	placeHtmlPreviews,
	previewHasUserIntent,
	readHtmlPreviewMessage,
	retryHtmlPreview,
	safeExternalUrl,
	MAX_HTML_PREVIEW_BYTES
} from './htmlPreview';

const href = '/api/files/by-path?path=%2Fwork%2Fdemo.html';
const link = `[Open demo](${href})`;
const fetchMock = vi.fn();
const theme = { appearance: 'dark' as const, variables: { '--background': 'oklch(0.1 0 0)', '--foreground': 'white' } };

afterEach(() => {
	retryHtmlPreview(href);
	vi.unstubAllGlobals();
	vi.clearAllMocks();
	delete window.__SHUFFLE_MOBILE__;
});

describe('HTML preview markdown links', () => {
	it('recognizes HTML/HTM files, nested labels, references, tables and lists', () => {
		const source = `- [**Demo**](${href})

[Other][other]

[other]: /api/files/by-path?path=C%3A%5Cwork%5Cother.HTM "Page"

| Site |
| --- |
| [Table](/api/files/by-path?path=/work/table.html) |`;
		expect(extractHtmlPreviews(source)).toEqual([
			{ href, path: '/work/demo.html', filename: 'demo.html' },
			{ href: '/api/files/by-path?path=C%3A%5Cwork%5Cother.HTM', path: 'C:\\work\\other.HTM', filename: 'other.HTM' },
			{ href: '/api/files/by-path?path=%2Fwork%2Ftable.html', path: '/work/table.html', filename: 'table.html' }
		]);
	});

	it('deduplicates decoded paths, removes fragments and preserves source order', () => {
		expect(extractHtmlPreviews(`${link} [Again](/api/files/by-path?path=/work/demo.html#demo) ${link}`)).toHaveLength(1);
	});

	it('decodes spaces, parentheses and Unicode in filenames', () => {
		const path = '/work/mock up (新).html';
		expect(extractHtmlPreviews(`[mock](/api/files/by-path?path=${encodeURIComponent(path)})`)[0].filename).toBe('mock up (新).html');
	});

	it('accepts literal Windows paths and spaces inside angle-bracket destinations', () => {
		const path = String.raw`C:\work\my demo.html`;
		expect(extractHtmlPreviews(`[mock](</api/files/by-path?path=${path}>)`)[0]).toEqual({
			href: `/api/files/by-path?path=${encodeURIComponent(path)}`, path, filename: 'my demo.html'
		});
	});

	it('ignores fenced/indented/inline code, images, raw HTML and unused references', () => {
		const source = '```md\n' + link + '\n```\n\n    ' + link + '\n\n`' + link + '`\n\n!' + link +
			`\n\n<a href="${href}">Raw HTML</a>\n\n[unused]: ${href}`;
		expect(extractHtmlPreviews(source)).toEqual([]);
	});

	it('does not extract partial or unsettled streaming links', () => {
		expect(extractHtmlPreviews(link, false)).toEqual([]);
		expect(extractHtmlPreviews(`[Open](${href}`)).toEqual([]);
	});

	it.each([
		'https://example.com/api/files/by-path?path=/work/demo.html',
		'//example.com/api/files/by-path?path=/work/demo.html',
		'javascript:alert(1)',
		'/api/files/../files/by-path?path=/work/demo.html',
		'/api/files/by-path/extra?path=/work/demo.html',
		'/api/files/by-path?path=/work/demo.pdf',
		'/api/files/by-path?path=/work/demo.html.txt',
		'/api/files/by-path?path=/work/demo.html&path=/work/other.html',
		'/api/files/by-path?path=/work/demo.html&redirect=https://example.com',
		'/api/files/by-path?path=/work/%00demo.html',
		'/api/files/by-path?path=/work/%ZZdemo.html',
		'/api/files/by-path?path=/work/demo.html%0A',
		'/api/generated-images/by-path?path=/work/demo.html',
		'/work/demo.html'
	])('rejects non-local/non-HTML/ambiguous destination %s', (url) => {
		expect(extractHtmlPreviews(`[File](<${url}>)`)).toEqual([]);
	});
});

describe('HTML preview source loading', () => {
	function respond(response: Response) {
		vi.stubGlobal('fetch', fetchMock);
		fetchMock.mockResolvedValueOnce(response);
	}

	it('uses authenticated API fetching with cancellation, no cache and no redirects', async () => {
		const controller = new AbortController();
		respond(new Response('<h1>Demo</h1>', { headers: { 'content-type': 'text/html; charset=utf-8' } }));
		await expect(loadHtmlPreview(href, controller.signal)).resolves.toBe('<h1>Demo</h1>');
		expect(fetchMock).toHaveBeenCalledWith(href, {
			signal: controller.signal, redirect: 'error', cache: 'no-store', credentials: 'include'
		});
	});

	it('routes preview source to its owning session', async () => {
		respond(new Response('<h1>Remote</h1>'));
		await loadHtmlPreview(href, new AbortController().signal, 'remote-chat');
		expect(fetchMock.mock.calls[0][0]).toContain('session_id=remote-chat');
	});

	it('uses the configured worker and bearer auth in the bundled runtime', async () => {
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://worker.example', token: 'test-preview-token' };
		respond(new Response('demo'));
		await loadHtmlPreview(href, new AbortController().signal);
		expect(fetchMock).toHaveBeenCalledWith(`https://worker.example${href}`, expect.objectContaining({
			credentials: 'omit', headers: { Authorization: 'Bearer test-preview-token' }
		}));
	});

	it('revalidates destinations before fetching', async () => {
		vi.stubGlobal('fetch', fetchMock);
		await expect(loadHtmlPreview('https://example.com/demo.html', new AbortController().signal)).rejects.toThrow('Only local');
		expect(fetchMock).not.toHaveBeenCalled();
	});

	it.each([401, 403, 404, 500])('reports HTTP %s without showing server response HTML', async (status) => {
		respond(new Response('<script>serverError()</script>', { status }));
		await expect(loadHtmlPreview(href, new AbortController().signal)).rejects.toThrow(`HTTP ${status}`);
	});

	it('does not retry a missing embed on remount, but allows explicit refresh', async () => {
		const missing = '/api/files/by-path?path=%2Fwork%2Fmissing.html';
		respond(new Response('missing', { status: 404 }));
		await expect(loadHtmlPreview(missing, new AbortController().signal, 'chat')).rejects.toThrow('HTTP 404');
		await expect(loadHtmlPreview(missing, new AbortController().signal, 'chat')).rejects.toThrow('HTTP 404');
		expect(fetchMock).toHaveBeenCalledTimes(1);
		respond(new Response('new owner file'));
		await expect(loadHtmlPreview(missing, new AbortController().signal, 'other-chat')).resolves.toBe('new owner file');
		retryHtmlPreview(missing, 'chat');
		respond(new Response('restored'));
		await expect(loadHtmlPreview(missing, new AbortController().signal, 'chat')).resolves.toBe('restored');
		expect(fetchMock).toHaveBeenCalledTimes(3);
	});

	it('loads a stored page as the chat it is shown in, and only from that route', async () => {
		const page = storedPageHref('b'.repeat(64));
		respond(new Response('<h1>Kept</h1>', { headers: { 'content-type': 'text/html' } }));
		await expect(loadHtmlPreview(page, new AbortController().signal, 'fork chat')).resolves.toBe('<h1>Kept</h1>');
		expect(fetchMock.mock.calls[0][0]).toBe(`${page}?session_id=fork%20chat`);
		for (const other of [`${page}/video.mp4`, `https://example.com${page}`, '/api/v1/artifacts/short']) {
			await expect(loadHtmlPreview(other, new AbortController().signal)).rejects.toThrow('Only local');
		}
	});

	it('asks again for a stored page whose record has not reached this worker', async () => {
		vi.useFakeTimers();
		try {
			const page = storedPageHref('c'.repeat(64));
			respond(new Response('no', { status: 404 }));
			fetchMock.mockResolvedValueOnce(new Response('no', { status: 404 }));
			fetchMock.mockResolvedValueOnce(new Response('<p>here</p>'));
			const loading = loadHtmlPreview(page, new AbortController().signal, 'chat');
			await vi.advanceTimersByTimeAsync(2000);
			await expect(loading).resolves.toBe('<p>here</p>');
			expect(fetchMock).toHaveBeenCalledTimes(3);
		} finally {
			vi.useRealTimers();
		}
	});

	it('rejects a non-HTML response type', async () => {
		respond(new Response('{}', { headers: { 'content-type': 'application/json' } }));
		await expect(loadHtmlPreview(href, new AbortController().signal)).rejects.toThrow('not HTML');
	});

	it('enforces the streamed byte limit even when content-length lies', async () => {
		const cancel = vi.fn();
		const body = new ReadableStream({
			start(controller) { controller.enqueue(new Uint8Array(MAX_HTML_PREVIEW_BYTES + 1)); }, cancel
		});
		respond(new Response(body, { headers: { 'content-length': '1' } }));
		await expect(loadHtmlPreview(href, new AbortController().signal)).rejects.toThrow('2 MiB');
		expect(cancel).toHaveBeenCalled();
	});

	it('accepts exactly the byte limit and decodes UTF-8 across chunks', async () => {
		const bytes = new TextEncoder().encode('新' + 'a'.repeat(MAX_HTML_PREVIEW_BYTES - 3));
		const body = new ReadableStream({ start(controller) {
			controller.enqueue(bytes.slice(0, 1));
			controller.enqueue(bytes.slice(1));
			controller.close();
		} });
		respond(new Response(body));
		await expect(loadHtmlPreview(href, new AbortController().signal)).resolves.toBe('新' + 'a'.repeat(MAX_HTML_PREVIEW_BYTES - 3));
	});

	it('cancels a pending body read on abort', async () => {
		const cancel = vi.fn();
		const controller = new AbortController();
		let started!: () => void;
		const reading = new Promise<void>((resolve) => { started = resolve; });
		const body = new ReadableStream({ pull() { started(); }, cancel }, { highWaterMark: 0 });
		respond(new Response(body));
		const loading = loadHtmlPreview(href, controller.signal);
		await reading;
		controller.abort();
		await expect(loading).rejects.toMatchObject({ name: 'AbortError' });
		expect(cancel).toHaveBeenCalled();
	});
});

describe('HTML preview sandbox document', () => {
	it('requires an opaque-origin scripts-only sandbox', () => {
		expect(HTML_PREVIEW_SANDBOX).toBe('allow-scripts');
		expect(HTML_PREVIEW_SANDBOX).not.toContain('allow-same-origin');
	});

	it('places restrictive CSP before any source, without stripping inline scripts/styles', () => {
		const source = '<!doctype html><html lang="en"><head><style>body { color: red }</style></head><body class="demo"><script>window.test = true</script></body></html>';
		const srcdoc = buildHtmlPreviewDocument(source);
		expect(srcdoc.endsWith(source)).toBe(true);
		const doc = new DOMParser().parseFromString(srcdoc, 'text/html');
		const csp = doc.querySelector('meta[http-equiv="Content-Security-Policy"]')!;
		for (const rule of ["default-src 'none'", "script-src 'unsafe-inline'", "style-src 'unsafe-inline'", 'img-src data: blob:', "connect-src 'none'", "form-action 'none'", "frame-src 'none'", "base-uri 'none'", "navigate-to 'none'"]) {
			expect(csp.getAttribute('content')).toContain(rule);
		}
		expect(srcdoc.indexOf('Content-Security-Policy')).toBeLessThan(srcdoc.indexOf('<script>'));
		expect(doc.documentElement.lang).toBe('en');
		expect(doc.body.className).toBe('demo');
		expect([...doc.querySelectorAll('style')].at(-1)?.textContent).toContain('color: red');
	});

	it('cannot be broken out of by a hostile theme value', () => {
		const srcdoc = buildHtmlPreviewDocument('<p>x</p>', {
			theme: { appearance: 'light', variables: { '--primary': 'red;}</style><script>alert(1)</script>', 'bad name': 'x', '--ok': 'blue' } }
		});
		const doc = new DOMParser().parseFromString(srcdoc, 'text/html');
		const css = doc.getElementById('ais-host-theme')!.textContent!;
		expect(css).not.toMatch(/[<>]/);
		expect(css).toContain('color-scheme:light;');
		expect(css).toContain('--ok:blue;');
		expect(css).not.toContain('bad name');
		expect(doc.querySelectorAll('script')).toHaveLength(1);
	});

	it('builds the live theme message', () => {
		expect(hostContextMessage(theme, true)).toEqual({
			jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.hostContextChanged,
			params: { theme: 'dark', styles: { variables: theme.variables }, scrollable: true }
		});
		expect('scrollable' in hostContextMessage(theme).params).toBe(false);
	});

	it('keeps its policy first even when source attempts to supply a permissive policy', () => {
		const source = '<meta http-equiv="Content-Security-Policy" content="default-src *"><script>malicious()</script>';
		const doc = new DOMParser().parseFromString(buildHtmlPreviewDocument(source), 'text/html');
		expect(doc.querySelector('meta[http-equiv="Content-Security-Policy"]')?.getAttribute('content')).toContain("default-src 'none'");
		expect(doc.querySelector('meta[name="referrer"]')?.getAttribute('content')).toBe('no-referrer');
	});
});

describe('HTML preview frame messages', () => {
	const size = (height: unknown) => ({ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.sizeChanged, params: { height } });
	const link = (url: unknown) => ({ jsonrpc: '2.0', id: 'l1', method: HTML_PREVIEW_METHODS.openLink, params: { url } });

	it('reads exactly the known shapes', () => {
		expect(readHtmlPreviewMessage(size(420.5))).toEqual({ kind: 'size', height: 420.5 });
		expect(readHtmlPreviewMessage({ ...size(400), params: { height: 400, viewport: 320 } })).toEqual({ kind: 'size', height: 400, viewport: 320 });
		expect(readHtmlPreviewMessage({ ...size(400), params: { height: 400, viewport: 'x' } })).toEqual({ kind: 'size', height: 400 });
		expect(readHtmlPreviewMessage(link('https://example.com/a?b#c'))).toEqual({ kind: 'link', url: 'https://example.com/a?b#c' });
		expect(readHtmlPreviewMessage({ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.escape })).toEqual({ kind: 'escape' });
		expect(readHtmlPreviewMessage({ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.scrollUp })).toEqual({ kind: 'scroll-up' });
		expect(readHtmlPreviewMessage({ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.openImage, params: { src: 'data:image/png;base64,AAAA', name: ' Chart ' } }))
			.toEqual({ kind: 'image', src: 'data:image/png;base64,AAAA', name: 'Chart' });
	});

	it('rejects malformed, unknown and unsafe requests', () => {
		for (const data of [
			null, 'size', 42, { method: HTML_PREVIEW_METHODS.sizeChanged, params: { height: 1 } },
			{ jsonrpc: '2.0', method: 'ui/unknown' }, size(-1), size(Number.NaN), size('300'), size(Infinity),
			link('javascript:alert(1)'), link('data:text/html,hi'), link('/relative'), link('https://user:pw@example.com'),
			link('https://exa\nmple.com'), link(42), link(`https://example.com/${'a'.repeat(9000)}`),
			{ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.openImage, params: { src: 'https://example.com/x.png' } },
			{ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.openImage, params: { src: 'data:text/html,<script>' } },
			{ jsonrpc: '2.0', method: HTML_PREVIEW_METHODS.hostContextChanged, params: {} }
		]) {
			expect(readHtmlPreviewMessage(data)).toBeNull();
		}
	});

	it('accepts messages only from the frame itself, with the opaque origin', () => {
		const frame = document.createElement('iframe');
		document.body.append(frame);
		const own = frame.contentWindow!;
		const event = (source: unknown, origin: string) => ({ source, origin, data: size(300) }) as unknown as MessageEvent;
		expect(acceptHtmlPreviewMessage(event(own, 'null'), frame)).toEqual({ kind: 'size', height: 300 });
		expect(acceptHtmlPreviewMessage(event(window, 'null'), frame)).toBeNull();
		expect(acceptHtmlPreviewMessage(event(null, 'null'), frame)).toBeNull();
		expect(acceptHtmlPreviewMessage(event(own, 'https://app.example'), frame)).toBeNull();
		expect(acceptHtmlPreviewMessage(event(own, 'null'), null)).toBeNull();
		frame.remove();
	});

	it('gates links on frame focus and a live user activation', () => {
		const frame = document.createElement('iframe');
		const focused = { activeElement: frame } as unknown as Document;
		const elsewhere = { activeElement: document.body } as unknown as Document;
		const active = { userActivation: { isActive: true } } as unknown as Navigator;
		const stale = { userActivation: { isActive: false } } as unknown as Navigator;
		const unsupported = {} as Navigator;
		expect(previewHasUserIntent(frame, focused, active)).toBe(true);
		expect(previewHasUserIntent(frame, focused, stale)).toBe(false);
		expect(previewHasUserIntent(frame, elsewhere, active)).toBe(false);
		expect(previewHasUserIntent(null, focused, active)).toBe(false);
		// Without the API, focus alone (as in browsers that predate it).
		expect(previewHasUserIntent(frame, focused, unsupported)).toBe(true);
	});

	it('only lets http(s) URLs leave the frame', () => {
		expect(safeExternalUrl('https://example.com')).toBe('https://example.com/');
		expect(safeExternalUrl('HTTP://Example.com/x')).toBe('http://example.com/x');
		for (const url of ['javascript:void(0)', 'file:///etc/passwd', 'blob:null/1', 'about:blank', 'mailto:a@b.c', 'not a url']) {
			expect(safeExternalUrl(url)).toBeNull();
		}
	});
});

describe('HTML preview fit to content', () => {
	const sizer = (initial = {}) => new HtmlPreviewSizer(initial);

	it('fits the first report and keeps following content changes, clamped', () => {
		const s = sizer();
		expect(s.mode).toBe('measuring');
		expect(s.height).toBe(HTML_PREVIEW_INITIAL_HEIGHT);
		expect(s.settled).toBe(false);
		expect(s.report(480.2)).toBe('resize');
		expect([s.mode, s.height, s.settled]).toEqual(['fit', 481, true]);
		expect(s.report(200)).toBe('resize');
		expect(s.height).toBe(200);
		expect(s.report(200.4)).toBe('none');
		s.report(3);
		expect(s.height).toBe(HTML_PREVIEW_MIN_HEIGHT);
	});

	it('detects runaway growth from min-height:100vh plus padding and falls back', () => {
		const s = sizer();
		let reported = HTML_PREVIEW_INITIAL_HEIGHT + 40;
		let action = s.report(reported);
		let steps = 0;
		while (action === 'resize' && steps++ < 50) {
			reported = s.height + 40; // the page is always 40px taller than its frame
			action = s.report(reported);
		}
		expect(action).toBe('probe');
		expect(steps).toBeLessThanOrEqual(3);
		expect(s.report(s.height + 40)).toBe('fixed');
		expect(s.height).toBe(HTML_PREVIEW_FALLBACK_HEIGHT);
	});

	it('pins a page that shrinks with its frame (calc(100vh - 16px)) instead of collapsing it', () => {
		const s = sizer();
		let viewport = HTML_PREVIEW_INITIAL_HEIGHT;
		let action = s.report(viewport - 16, viewport);
		let trips = 1;
		for (; action === 'resize' && trips < 20; trips++) {
			viewport = s.height;
			action = s.report(viewport - 16, viewport);
		}
		expect(action).toBe('probe');
		expect(trips).toBeLessThanOrEqual(4);
		expect(s.steady).toBe(false);
		expect(s.height).toBeGreaterThan(HTML_PREVIEW_INITIAL_HEIGHT - 16 * 4);
		expect(s.report(s.height - 16, s.height)).toBe('fixed');
		expect([s.mode, s.height, s.steady]).toEqual(['fixed', HTML_PREVIEW_FALLBACK_HEIGHT, true]);
	});

	it('grows to the full height of a long report instead of scrolling inside', () => {
		// A real nightly report: 41k px on desktop, 82k px on a phone.
		for (const tall of [41_012, 81_686]) {
			const s = sizer();
			expect(s.report(tall, s.height)).toBe('probe');
			expect(s.report(tall, s.height)).toBe('resize');
			expect(s.report(tall, s.height)).toBe('none');
			expect([s.mode, s.height]).toEqual(['fit', tall]);
		}
	});

	it('fits a long report that grows after it is shown, without probing or pinning', () => {
		const s = sizer({ height: 41_012 });
		// A section opening, then late images arriving in one report.
		for (const next of [41_812, 42_412, 43_612, 44_412]) {
			expect(s.report(next, s.height)).toBe('resize');
			expect(s.report(next, s.height)).toBe('none');
			expect([s.mode, s.height]).toEqual(['fit', next]);
		}
		// Growing past a stale frame several times (offscreen): never pinned.
		for (const next of [45_000, 46_000, 47_000]) s.report(next, s.height);
		expect(s.mode).not.toBe('fixed');
	});

	it('re-measures a page pinned by an older build at its full height, not clipped', () => {
		const s = sizer({ height: HTML_PREVIEW_FALLBACK_HEIGHT, fixed: true });
		expect(s.report(41_012, HTML_PREVIEW_FALLBACK_HEIGHT)).toBe('probe');
		expect(s.report(41_012, s.height)).toBe('resize');
		expect(s.report(41_012, s.height)).toBe('none');
		expect([s.mode, s.height]).toEqual(['fit', 41_012]);
	});

	/** A page that had not reported when the loading time ran out, or `initial` one. */
	const late = (initial = {}) => {
		const s = sizer(initial);
		expect(s.giveUp()).toBe('resize');
		expect([s.height, s.settled, s.scrollable, s.steady]).toEqual([HTML_PREVIEW_FALLBACK_HEIGHT, true, true, false]);
		return s;
	};
	const pinned = ['fixed', HTML_PREVIEW_FALLBACK_HEIGHT, true];
	const state = (s: HtmlPreviewSizer) => [s.mode, s.height, s.scrollable];

	it('fits a page whose first size arrives after the loading time, and follows it from there', () => {
		for (const [page, fitted] of [[40, HTML_PREVIEW_MIN_HEIGHT], [180, 180], [6000, 6000]]) {
			const s = late();
			expect(s.report(page, HTML_PREVIEW_INITIAL_HEIGHT)).toBe('none'); // Measured before the fallback.
			expect(s.report(page, s.height)).toBe('resize');
			expect(state(s)).toEqual(['fit', fitted, false]);
			expect(s.report(page + 700, s.height)).toBe('resize');
			expect(state(s)).toEqual(['fit', page + 700, false]);
		}
	});

	it('takes a late page that has grown since its stale report for what it is', () => {
		const s = late();
		expect(s.report(80, HTML_PREVIEW_INITIAL_HEIGHT)).toBe('none');
		expect(s.report(800, 540)).toBe('resize');
		expect(state(s)).toEqual(['fit', 800, false]);
	});

	it('fits a late page over the tall limit, however long its probe takes', () => {
		for (const slow of [false, true]) {
			const s = late();
			expect(s.report(41_012, HTML_PREVIEW_INITIAL_HEIGHT)).toBe('none');
			expect(s.report(41_012, s.height)).toBe('probe');
			if (slow) expect(s.probeExpired()).toBe('resize');
			expect(s.report(41_012, s.height)).toBe('resize');
			expect(state(s)).toEqual(['fit', 41_012, false]);
		}
	});

	it('pins a late page that fills its window, however long its probe takes', () => {
		for (const slow of [false, true]) {
			const s = late();
			expect(s.report(320, HTML_PREVIEW_INITIAL_HEIGHT)).toBe('none');
			expect(s.report(540, 540)).toBe('probe');
			if (slow) s.probeExpired();
			expect(s.report(636, 636)).toBe('fixed');
			expect(s.report(540, 540)).toBe('none');
			expect(state(s)).toEqual(pinned);
		}
	});

	it('waits for a slow probe instead of letting calc(100vh - 80px) collapse', () => {
		const s = late({ fixed: true });
		expect(s.report(460, 540)).toBe('probe');
		expect(s.height).toBe(636);
		s.probeExpired();
		expect([...state(s), s.steady]).toEqual(['holding', 636, true, false]);
		expect(s.report(556, 636)).toBe('fixed');
		expect(s.report(460, 540)).toBe('none');
		expect(state(s)).toEqual(pinned);
	});

	it('holds a page that never answers its probe, or never reports, open and scrollable', () => {
		const probed = late();
		probed.report(540, 540);
		probed.probeExpired();
		expect([probed.probeExpired(), probed.giveUp()]).toEqual(['none', 'none']);
		expect([...state(probed), probed.settled, probed.steady]).toEqual(['holding', 636, true, true, false]);

		const silent = late();
		expect(silent.giveUp()).toBe('none');
		expect(state(silent)).toEqual(['holding', HTML_PREVIEW_FALLBACK_HEIGHT, true]);
	});

	it('leaves a probe its own time when the loading time runs out', () => {
		const s = sizer();
		expect(s.report(320, 320)).toBe('probe');
		expect(s.giveUp()).toBe('none');
		expect(s.report(416, 416)).toBe('fixed');
	});

	it('keeps a remembered size until a late report corrects it', () => {
		const s = sizer({ height: 480 });
		expect(s.giveUp()).toBe('none');
		expect(state(s)).toEqual(['fit', 480, false]);
		expect(s.report(300, 480)).toBe('resize');
		expect(state(s)).toEqual(['fit', 300, false]);
	});

	it('pins a page that is a viewport minimum plus more content, and never moves it again', () => {
		const s = sizer();
		const page = (viewport: number) => Math.max(viewport, 3000) + 5000;
		const frames: number[] = [];
		for (let turn = 0; turn < 30; turn++) {
			if (s.report(page(s.height), s.height) !== 'none') frames.push(s.height);
		}
		expect(frames).toEqual([8000, 13096, HTML_PREVIEW_FALLBACK_HEIGHT]);
		expect(state(s)).toEqual(pinned);
		expect(s.report(8000, 540)).toBe('none');
	});

	/** A page whose layout answers its frame's shape: 260px tall in portrait, 440px in landscape, 360px wide. */
	const orientation = (viewport: number) => (viewport >= 360 ? 260 : 440);
	it.each([['on time', false], ['late', true]])('pins a page that flips layout with its frame (%s)', (_when, late) => {
		const s = sizer();
		const frames: number[] = [];
		if (late) s.giveUp();
		for (let turn = 0; turn < 60; turn++) {
			if (s.report(orientation(s.height), s.height, 360) !== 'none') frames.push(s.height);
		}
		expect(frames).toEqual(late ? [260, 440, 260, 440, 260, 440, 540] : [440, 260, 440, 260, 440, 260, 540]);
		expect(state(s)).toEqual(pinned);
	});

	// A grid of squares beside a panel moved in steps, then more of the same.
	const reflows = [1792, 1144, 1232, 1320, 922, 980, 1037, 710, 747, 1320, 747, 1320, 747, 1320, 747];
	it('never pins a page that agrees with each new width it is given', () => {
		const s = sizer();
		reflows.forEach((height, i) => {
			s.report(height, s.height, 720 - 32 * i);
			while (s.mode === 'probing') s.report(height, s.height, 720 - 32 * i);
			s.report(height, s.height, 720 - 32 * i);
			expect(state(s)).toEqual(['fit', height, false]);
		});
	});

	it('never pins a page dragged to a new width on every report', () => {
		const s = sizer({ height: 1792 });
		let width = 720;
		for (let i = 0; i < 60; i++) {
			s.report(reflows[i % reflows.length], s.height, --width);
			expect(s.mode).not.toBe('fixed');
		}
		for (let i = 0; i < 3; i++) s.report(1144, s.height, width);
		expect(state(s)).toEqual(['fit', 1144, false]);
	});

	it('never pins a page that animates one way', () => {
		for (const step of [10, -10, 35]) {
			const s = sizer(), from = step < 0 ? 900 : 200;
			// Each report is in a frame one step behind, so the sizer keeps probing.
			let probes = 0;
			for (let i = 0; i <= 60; i++) if (s.report(from + step * i, s.height, 720) === 'probe') probes++;
			s.report(from + step * 60, s.height, 720);
			expect(probes, `step ${step}`).toBeGreaterThan(step > 0 ? 2 : 0);
			expect(state(s), `step ${step}`).toEqual(['fit', from + step * 60, false]);
		}
	});

	it.each([[620, 300], [300.4, 20]])('never pins a page whose section opens and closes (%d, %d)', (open, closed) => {
		// No clock here: only that each size is confirmed before the next.
		const s = sizer();
		for (let turn = 0; turn < 60; turn++) {
			const height = turn % 2 ? open : closed;
			s.report(height, s.height, 720);
			s.report(height, s.height, 720);
			expect(state(s)).toEqual(['fit', Math.max(HTML_PREVIEW_MIN_HEIGHT, Math.ceil(height)), false]);
		}
	});

	it('ends every page at its own height or a pin, whenever its reports arrive', () => {
		// Seeded, so a failure repeats: the seed is in the message.
		const random = (seed: number) => () => {
			seed = (seed + 0x6d2b79f5) | 0;
			let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
			t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
			return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32;
		};
		type Page = { at: (viewport: number, now: number) => number; grows?: number[]; ends: number | 'pinned'; mayPin?: boolean; };
		const kinds: Record<string, (r: () => number) => Page> = {
			fixed: (r) => { const h = 20 + Math.floor(r() * (r() < 0.1 ? 40_000 : 3000)); return { at: () => h, ends: h }; },
			'100vh': () => ({ at: (viewport) => viewport, ends: 'pinned' }),
			'calc(100vh - N)': (r) => { const n = 10 + Math.floor(r() * 150); return { at: (viewport) => viewport - n, ends: 'pinned' }; },
			'100vh minimum plus content': (r) => {
				const floor = Math.floor(r() * 4000), more = 20 + Math.floor(r() * 6000);
				return { at: (viewport) => Math.max(viewport, floor) + more, ends: 'pinned' };
			},
			'flips with its frame': (r) => {
				const width = 330 + Math.floor(r() * 700), low = 40 + Math.floor(r() * (width - 41)), high = width + Math.floor(r() * 1500);
				return { at: (viewport) => (viewport >= width ? low : high), ends: 'pinned' };
			},
			growing: (r) => {
				const from = 40 + Math.floor(r() * 400);
				const steps = Array.from({ length: 1 + Math.floor(r() * 5) }, () => ({ when: r() * 4000, by: 20 + Math.floor(r() * 500) }));
				const at = (_viewport: number, now: number) => steps.reduce((h, step) => h + (step.when <= now ? step.by : 0), from);
				return { at, grows: steps.map((step) => step.when), ends: at(0, Infinity), mayPin: true };
			}
		};
		for (let seed = 1; seed <= 1000; seed++) for (const [kind, make] of Object.entries(kinds)) {
			const r = random(seed), page = make(r), s = sizer(seed % 5 ? {} : { fixed: true });
			const queue: { when: number; run: () => void }[] = [];
			let now = 0, frame = s.height, reported = '', moves = 0;
			const later = (wait: number, run: () => void) => queue.push({ when: now + wait, run });
			// As the bootstrap does: measure when the frame or the content changed (at
			// once, or late in a throttled frame), and report only what is new.
			const measure = () => later(r() < 0.4 ? r() * 40 : r() * 2500, () => {
				const viewport = frame, height = page.at(viewport, now);
				if (height <= 0 || reported === `${height}/${viewport}`) return;
				reported = `${height}/${viewport}`;
				later(r() * 30, () => apply(s.report(height, viewport, 720)));
			});
			const apply = (action: string) => {
				if (s.height !== frame) { frame = s.height; moves++; measure(); }
				if (action === 'probe') { const probe = s.height; later(HTML_PREVIEW_PROBE_MS, () => { if (s.height === probe) apply(s.probeExpired()); }); }
			};
			measure();
			for (const when of page.grows ?? []) later(when, measure);
			later(1500, () => apply(s.giveUp()));
			for (let turns = 0; queue.length; turns++) {
				expect(turns, `${kind}, seed ${seed}: settles`).toBeLessThan(500);
				queue.sort((x, y) => x.when - y.when);
				const next = queue.shift()!;
				now = next.when;
				next.run();
			}
			expect(moves, `${kind}, seed ${seed}: frame moves`).toBeLessThanOrEqual(kind.startsWith('flips') ? 9 : 8);
			// Content that grows while its probe is unanswered looks like a page that
			// follows its frame: it may end in the scrollable pin, never cut short.
			if (page.mayPin && s.mode === 'fixed') continue;
			expect(state(s), `${kind}, seed ${seed}`).toEqual(page.ends === 'pinned' ? pinned : ['fit', Math.max(HTML_PREVIEW_MIN_HEIGHT, page.ends), false]);
		}
	});

	it('falls back when a page reports more than the maximum height', () => {
		const s = sizer();
		s.report(400);
		expect(s.report(HTML_PREVIEW_MAX_HEIGHT + 500)).toBe('probe');
		expect(s.report(HTML_PREVIEW_MAX_HEIGHT + 500)).toBe('fixed');
		expect(s.height).toBe(HTML_PREVIEW_FALLBACK_HEIGHT);
	});
});

describe('HTML preview placement in the reply', () => {
	const preview = (path: string) => ({ href: `/api/files/by-path?path=${encodeURIComponent(path)}`, path, filename: path.split('/').pop()! });
	const a = preview('/work/a.html');
	const b = preview('/work/b.html');
	const routed = (path: string) => `https://worker.example/api/files/by-path?path=${encodeURIComponent(path)}&amp;session_id=s1`;
	const same = (html: string) => html;

	it('sanitizes every markup piece again after splitting', () => {
		const sanitize = vi.fn((html: string) => `[clean]${html}`);
		const html = `<p>See <a href="${a.href}">A</a></p><p>End</p>`;
		const segments = placeHtmlPreviews(html, [a], sanitize);
		expect(sanitize.mock.calls.map(([piece]) => piece)).toEqual([`<p>See <a href="${a.href}">A</a></p>`, '<p>End</p>']);
		expect(segments.filter((s) => s.kind === 'html').every((s) => s.kind === 'html' && s.html.startsWith('[clean]'))).toBe(true);
	});

	it('puts each preview right after the top-level block that links to it', () => {
		const html = `<p>Intro</p><p>See <a href="${routed(a.path)}">A</a> here.</p><ul><li><a href="${routed(b.path)}">B</a></li></ul><p>End</p>`;
		const segments = placeHtmlPreviews(html, [a, b], same);
		expect(segments.map((s) => s.kind === 'html' ? s.html : `[${s.preview.filename}]`)).toEqual([
			`<p>Intro</p><p>See <a href="${routed(a.path)}">A</a> here.</p>`,
			'[a.html]',
			`<ul><li><a href="${routed(b.path)}">B</a></li></ul>`,
			'[b.html]',
			'<p>End</p>'
		]);
		expect(new Set(segments.map((s) => s.key)).size).toBe(segments.length);
	});

	it('keeps two previews linked from one paragraph in order and appends unmatched ones', () => {
		const c = preview('/work/c.html');
		const html = `<p><a href="${b.href}">B</a> and <a href="${a.href}">A</a></p>\n<p>tail &amp; &lt;escaped&gt;</p>`;
		const segments = placeHtmlPreviews(html, [a, b, c], same);
		expect(segments.map((s) => s.kind === 'html' ? 'html' : s.preview.filename)).toEqual(['html', 'b.html', 'a.html', 'html', 'c.html']);
		expect((segments[3] as { html: string }).html).toBe('\n<p>tail &amp; &lt;escaped&gt;</p>');
	});
});

