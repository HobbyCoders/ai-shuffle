/**
 * The camera for voice calls, approved by the user in a native prompt every
 * time the page asks.
 *
 * The web UI asks with the plain web API, `getUserMedia({ video })` with no
 * audio. Nothing is granted ahead of time and nothing is remembered: the
 * permission check handler keeps answering "no" for the camera, so each
 * request reaches the prompt here.
 *
 * Who may ask: only the main window's own top frame, showing the connected
 * worker's app (not one of its `/api/` or `/ws/` endpoints), while that window
 * is visible and in front. Pop-ups (even worker-origin ones in the app's
 * session), iframes, other origins, a window in the background and a page
 * that is no longer the window's page are refused without a prompt. One
 * prompt at a time; a second request while one is open is refused.
 *
 * The prompt is a native dialog ("Turn on camera" or "Cancel", Cancel being
 * the default). The operating system's own setting still decides: on Windows
 * and macOS a camera the OS blocks for apps is refused without asking, and
 * macOS asks its own question the first time. After the prompt the request is
 * checked again: the same window, the same page (a navigation, reload or
 * crash since the request refuses it and closes the open prompt) and the same
 * worker, still visible.
 *
 * A camera request is unambiguous: Electron lists `video` only for a real
 * camera, and Chromium itself refuses a request that mixes a device with the
 * desktop or tab sources before any handler sees it.
 *
 * Screen sharing is not offered (see `CALL_VIDEO_SOURCES`): Electron reports
 * `getDisplayMedia` and the legacy desktop/tab `getUserMedia` constraints to
 * the permission handler in exactly the same way, and a grant there would let
 * the legacy path capture whatever the page named, system audio included.
 * navigation.ts refuses those requests before anything is granted. Ordinary
 * browsers keep their own screen-sharing picker.
 */
import { dialog, systemPreferences, type BrowserWindow, type WebContents } from 'electron';
import { originOf, trustedPage } from './pages';
import { workerEndpoint } from './navigation';

/**
 * The live video sources a voice call can use in this shell, as the preload
 * advertises them to the web UI (`window.shuffleDesktop.callVideo`).
 */
export const CALL_VIDEO_SOURCES = ['camera'] as const;

/** What the policy needs from the main window. */
export interface CaptureHost {
	/** The main window, or null when it is closed. */
	window(): BrowserWindow | null;
	/** The worker origin the main window shows, or null on a bundled page. */
	origin(): string | null;
}

/** The parts of a permission request's details the policy reads. */
export interface CaptureRequestDetails {
	requestingUrl?: string;
	isMainFrame?: boolean;
}

/**
 * Whether `url` is the worker's app (any page of its origin that is not an
 * API or WebSocket endpoint).
 */
export function workerAppPage(url: string, workerOrigin: string | null): boolean {
	return trustedPage(url, workerOrigin, '') === 'worker' && !workerEndpoint(url, workerOrigin);
}

/** False when the OS blocks the camera for apps (Windows and macOS report it). */
function osAllowsCamera(platform: NodeJS.Platform): boolean {
	if (platform !== 'win32' && platform !== 'darwin') return true;
	try {
		const status = systemPreferences.getMediaAccessStatus('camera');
		return status !== 'denied' && status !== 'restricted';
	} catch {
		return true;
	}
}

interface Prompt {
	contents: WebContents;
	controller: AbortController;
}

export class CapturePolicy {
	private prompt: Prompt | null = null;
	private readonly documents = new WeakMap<WebContents, { generation: number }>();

	constructor(
		private readonly host: CaptureHost,
		private readonly platform: NodeJS.Platform = process.platform
	) {}

	/**
	 * The main window when `contents` is its page, showing the worker's app in
	 * its top frame, and the window is visible; null otherwise. `foreground`
	 * also requires it to have focus (the user is looking at it).
	 */
	trustedWindow(contents: WebContents | null, requestingUrl: string | undefined, foreground: boolean): BrowserWindow | null {
		const win = this.host.window();
		const origin = this.host.origin();
		if (!win || !contents || !origin || win.isDestroyed() || contents.isDestroyed()) return null;
		if (win.webContents !== contents) return null;
		if (!workerAppPage(contents.getURL(), origin)) return null;
		if (!requestingUrl || originOf(requestingUrl) !== originOf(origin)) return null;
		if (!win.isVisible() || win.isMinimized()) return null;
		if (foreground && !win.isFocused()) return null;
		return win;
	}

	/** Answers a camera request. `callback` is always called exactly once. */
	camera(contents: WebContents | null, details: CaptureRequestDetails, callback: (granted: boolean) => void): void {
		let answered = false;
		const answer = (granted: boolean) => {
			if (answered) return;
			answered = true;
			callback(granted);
		};
		const requestingUrl = details.requestingUrl || contents?.getURL();
		const win = details.isMainFrame === true ? this.trustedWindow(contents, requestingUrl, true) : null;
		if (!win || !contents || this.prompt || !osAllowsCamera(this.platform)) {
			answer(false);
			return;
		}
		const origin = this.host.origin()!;
		const generation = this.generation(contents);
		const prompt: Prompt = { contents, controller: new AbortController() };
		this.prompt = prompt;
		const still = () =>
			!prompt.controller.signal.aborted &&
			this.generation(contents) === generation &&
			this.host.origin() === origin &&
			this.trustedWindow(contents, requestingUrl, false) === win;
		// The prompt is over before the page hears the answer, so its next request is not refused as concurrent.
		const done = (granted: boolean) => {
			const valid = granted && still();
			if (this.prompt === prompt) this.prompt = null;
			answer(valid);
		};
		this.ask(win, prompt.controller.signal, still).then(done, (error) => {
			console.warn('[desktop] Camera prompt failed:', error);
			done(false);
		});
	}

	private async ask(win: BrowserWindow, signal: AbortSignal, still: () => boolean): Promise<boolean> {
		const { response } = await dialog.showMessageBox(win, {
			type: 'question',
			title: 'Camera',
			message: 'Turn on your camera for this voice call?',
			detail: 'The voice agent will see your camera live until you turn it off or the call ends. AI Shuffle asks every time.',
			buttons: ['Turn on camera', 'Cancel'],
			defaultId: 1,
			cancelId: 1,
			noLink: true,
			signal
		});
		if (response !== 0 || !still()) return false;
		// macOS asks its own question the first time an app uses the camera.
		if (this.platform === 'darwin' && systemPreferences.getMediaAccessStatus('camera') === 'not-determined') {
			return await systemPreferences.askForMediaAccess('camera');
		}
		return true;
	}

	/**
	 * How many times `contents` has started another document (or lost its
	 * renderer) since the policy first saw it. A change closes an open prompt.
	 */
	private generation(contents: WebContents): number {
		let entry = this.documents.get(contents);
		if (!entry) {
			const created = { generation: 0 };
			entry = created;
			const bump = () => {
				created.generation += 1;
				if (this.prompt?.contents === contents) this.prompt.controller.abort();
			};
			contents.on('did-start-navigation', (_event: unknown, _url: string, inPlace: boolean, mainFrame: boolean) => {
				if (mainFrame && !inPlace) bump();
			});
			contents.on('render-process-gone', bump);
			contents.on('destroyed', bump);
			this.documents.set(contents, created);
		}
		return entry.generation;
	}
}
