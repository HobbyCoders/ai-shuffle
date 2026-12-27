/**
 * Sign this browser in as the owner at the worker's remote access address
 * (backend: app/api/browser_signin.py). The proof stays in an HttpOnly cookie.
 */
import { api } from './client';

export type BrowserSignInReply =
	| { status: 'none' | 'expired' | 'denied' | 'signed_in' }
	/** Over before approval, with the reason to show. */
	| { status: 'failed'; detail: string }
	| {
			status: 'signing_in';
			request_id: string;
			account_origin: string;
			expires_at: string;
			/** Only in the reply to start. */
			authorization_url?: string;
	  }
	| { status: 'waiting'; match_code: string; browser_name: string; expires_at: string };

export function startBrowserSignIn(): Promise<BrowserSignInReply> {
	return api.post('/auth/browser/start', {});
}

export function pollBrowserSignIn(completion?: string): Promise<BrowserSignInReply> {
	return api.post('/auth/browser/poll', completion ? { completion_secret: completion } : {});
}

export function cancelBrowserSignIn(): Promise<BrowserSignInReply> {
	return api.post('/auth/browser/cancel', {});
}
