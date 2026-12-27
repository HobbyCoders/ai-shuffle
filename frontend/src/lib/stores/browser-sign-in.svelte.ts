/**
 * This browser's account sign-in at the remote access address.
 *
 * One instance per page, not per component: returning to this tab re-checks
 * the connection, which unmounts the sign-in page for a moment, and the
 * account tab's message must not get lost then. After a reload `resume()`
 * picks the sign-in up again from its cookie.
 */
import { getErrorMessage } from '$lib/api/client';
import {
	cancelBrowserSignIn,
	pollBrowserSignIn,
	startBrowserSignIn,
	type BrowserSignInReply
} from '$lib/api/browser-sign-in';

export const POLL_MS = 3000;
const RETRY_MS = 6000;
const COMPLETION = /^[A-Za-z0-9_-]{43}$/;

export type BrowserSignInState = 'idle' | 'signing_in' | 'waiting' | 'denied' | 'expired' | 'failed' | 'signed_in';

function statusOf(e: unknown): number {
	return e && typeof e === 'object' && 'status' in e ? Number((e as { status: unknown }).status) : 0;
}

export class BrowserSignIn {
	state = $state<BrowserSignInState>('idle');
	/** Starting or cancelling. */
	busy = $state(false);
	error = $state('');
	/** The account page, for when the browser blocked the new tab. */
	authorizationUrl = $state('');
	matchCode = $state('');
	browserName = $state('');
	expiresAt = $state('');
	/** The account confirmed the sign-in; the worker is checking it. */
	confirming = $state(false);

	#requestId = '';
	#accountOrigin = '';
	#completion = '';
	#tab: Window | null = null;
	#timer: ReturnType<typeof setTimeout> | undefined;
	#epoch = 0;
	#listening = false;

	#onMessage = (event: MessageEvent) => {
		const data = event.data;
		if (
			this.state !== 'signing_in' ||
			event.origin !== this.#accountOrigin ||
			data?.type !== 'shuffle.browser.complete' ||
			data.request_id !== this.#requestId
		)
			return;
		this.complete(data.completion_secret);
	};

	#next(delay: number) {
		clearTimeout(this.#timer);
		const mine = this.#epoch;
		this.#timer = setTimeout(() => void this.#poll(mine), delay);
	}

	#apply(reply: BrowserSignInReply) {
		if (reply.status === 'signing_in') {
			this.#requestId = reply.request_id;
			this.#accountOrigin = reply.account_origin;
			this.expiresAt = reply.expires_at;
			if (reply.authorization_url) this.authorizationUrl = reply.authorization_url;
			if (!this.#listening) {
				this.#listening = true;
				window.addEventListener('message', this.#onMessage);
			}
			this.state = 'signing_in';
			this.#next(POLL_MS);
			return;
		}
		this.#stop();
		if (reply.status === 'waiting') {
			this.matchCode = reply.match_code;
			this.browserName = reply.browser_name;
			this.expiresAt = reply.expires_at;
			this.state = 'waiting';
			this.#next(POLL_MS);
		} else {
			this.state = reply.status === 'none' ? 'idle' : reply.status;
			if (reply.status === 'failed') this.error = reply.detail;
		}
	}

	#stop() {
		clearTimeout(this.#timer);
		if (this.#listening) window.removeEventListener('message', this.#onMessage);
		this.#listening = false;
		this.#completion = '';
		this.confirming = false;
		this.authorizationUrl = '';
		this.#tab?.close();
		this.#tab = null;
	}

	async #poll(mine: number) {
		const completion = this.#completion;
		try {
			const reply = await pollBrowserSignIn(completion || undefined);
			if (mine !== this.#epoch) return;
			this.error = '';
			this.#apply(reply);
		} catch (e) {
			if (mine !== this.#epoch) return;
			this.error = getErrorMessage(e, 'The worker did not answer. Trying again.');
			// The account page's proof was refused: another try needs a new one.
			if (completion && statusOf(e) === 409) {
				this.#completion = '';
				this.confirming = false;
			}
			this.#next(RETRY_MS);
		}
	}

	/** Pick up a sign-in this browser already started, if any. */
	async resume(): Promise<void> {
		if (this.state !== 'idle' || this.busy) return;
		const mine = this.#epoch;
		try {
			const reply = await pollBrowserSignIn();
			if (mine === this.#epoch && this.state === 'idle' && !this.busy) this.#apply(reply);
		} catch {
			/* Nothing to resume: the button starts a new sign-in. */
		}
	}

	/** Call from a click: the new tab must open before anything is awaited. */
	async start(): Promise<void> {
		if (this.busy) return;
		this.reset();
		this.busy = true;
		const mine = this.#epoch;
		this.#tab = window.open('about:blank', '_blank');
		try {
			const reply = await startBrowserSignIn();
			if (mine !== this.#epoch) return;
			this.#apply(reply);
			if (this.#tab && this.authorizationUrl) this.#tab.location.replace(this.authorizationUrl);
		} catch (e) {
			if (mine !== this.#epoch) return;
			this.#stop();
			this.error = getErrorMessage(e, 'Sign-in could not start. Try again.');
		} finally {
			if (mine === this.#epoch) this.busy = false;
		}
	}

	/** The one-time code from the account page. False when it cannot be one. */
	complete(code: unknown): boolean {
		if (typeof code !== 'string' || !COMPLETION.test(code.trim())) return false;
		this.#completion = code.trim();
		this.confirming = true;
		this.error = '';
		this.#next(0);
		return true;
	}

	async cancel(): Promise<void> {
		this.reset();
		this.busy = true;
		const mine = this.#epoch;
		try {
			await cancelBrowserSignIn();
		} catch {
			/* The request also runs out by itself. */
		} finally {
			if (mine === this.#epoch) this.busy = false;
		}
	}

	reset(): void {
		this.#epoch += 1;
		this.#stop();
		this.state = 'idle';
		this.busy = false;
		this.error = '';
		this.matchCode = '';
		this.browserName = '';
		this.expiresAt = '';
	}
}

export const browserSignIn = new BrowserSignIn();
