import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
const m = vi.hoisted(() => ({ startSignIn: vi.fn() }));
vi.mock('$lib/api/plugin-oauth', () => ({ startSignIn: m.startSignIn }));
import {
	SignInFlow,
	relayHost,
	relayLine,
	relayStartFailed,
	relayWaitText,
	returnAddressUsable,
	signInView
} from './plugin-sign-in.svelte';

describe('signInView', () => {
	it.each([
		// state, client_configured, client_source, enabled → step, manual
		['signed_out', true, undefined, true, 'sign_in', 'available'],
		['signed_out', true, 'owner', true, 'sign_in', 'available'],
		['signed_out', false, 'plugin', true, 'sign_in', 'none'],
		['signed_out', false, 'registered', true, 'sign_in', 'none'],
		['signed_out', false, 'none', true, 'setup', 'needed'],
		['not_configured', false, undefined, true, 'setup', 'needed'],
		['not_configured', false, 'none', true, 'setup', 'needed'],
		['not_configured', false, 'plugin', true, 'setup', 'needed'],
		['signed_in', true, undefined, true, 'signed_in', 'available'],
		['signed_in', false, 'plugin', true, 'signed_in', 'none'],
		['signed_out', true, undefined, false, 'plugin_off', 'available'],
		['not_configured', false, undefined, false, 'setup', 'needed'],
		['invalid', false, undefined, true, 'invalid', 'none'],
		['invalid', true, 'owner', true, 'invalid', 'none']
	] as const)('%s with client %s / source %s, on=%s → %s, manual %s', (state, configured, source, enabled, step, manual) => {
		const view = signInView({ state, client_configured: configured, client_source: source }, enabled);
		expect(view.step).toBe(step);
		expect(view.manual).toBe(manual);
		expect(view.again).toBe(false);
	});

	it('asks to sign in again with a client, or for setup without one', () => {
		expect(signInView({ state: 'needs_sign_in', client_configured: true }, true)).toEqual({ step: 'sign_in', again: true, manual: 'available' });
		expect(signInView({ state: 'needs_sign_in', client_configured: false, client_source: 'none' }, true)).toEqual({ step: 'setup', again: true, manual: 'needed' });
	});

	it('accepts only return addresses the worker accepts', () => {
		expect(returnAddressUsable('https://shuffle.example.com/api/v1/plugins/oauth/callback')).toBe(true);
		expect(returnAddressUsable('http://localhost:8000/api/v1/plugins/oauth/callback')).toBe(true);
		expect(returnAddressUsable('http://127.0.0.1:8000/x')).toBe(true);
		expect(returnAddressUsable('http://192.168.1.4:8000/x')).toBe(false);
		expect(returnAddressUsable('nonsense')).toBe(false);
	});
});

describe('the account hub relay', () => {
	const shipped = { client_configured: false, client_source: 'plugin', client_id: '', plugin_client_id: 'shipped' } as const;

	it.each([
		// state, relay → step, manual
		['signed_out', 'used', 'sign_in', 'none'],
		['signed_out', 'unavailable', 'setup', 'needed'],
		['needs_sign_in', 'unavailable', 'setup', 'needed'],
		['signed_in', 'unavailable', 'signed_in', 'none'],
		['signed_in', 'used', 'signed_in', 'none'],
		['signed_out', undefined, 'sign_in', 'none']
	] as const)('a shipped client, %s with relay %s → %s, manual %s', (state, relay, step, manual) => {
		const view = signInView({ ...shipped, state, relay }, true);
		expect(view.step).toBe(step);
		expect(view.manual).toBe(manual);
	});

	it('names the host a relayed sign-in returns through', () => {
		const relay_uri = 'https://hobbycoders.com/browser/plugin-oauth/callback';
		expect(relayHost({ relay_uri }, { relay: 'used' })).toBe('hobbycoders.com');
		expect(relayHost({}, { relay: 'used', return_address: relay_uri })).toBe('hobbycoders.com');
		expect(relayHost({ relay_uri }, { relay: 'not_used', return_address: 'https://w.example/cb' })).toBe('');
		expect(relayHost({ relay_uri }, { relay: 'unavailable' })).toBe('');
		expect(relayHost({ relay_uri }, undefined)).toBe('');
		expect(relayLine('hobbycoders.com')).toBe('Returns through hobbycoders.com');
		expect(relayWaitText('hobbycoders.com')).toBe('Finish in the sign-in window. AI Shuffle asks you to confirm once on hobbycoders.com.');
	});

	it('offers the manual setup after the account service refused or failed a relayed start', () => {
		const failed = (failedStatus: number) => ({ phase: 'error' as const, failedStatus });
		expect(relayStartFailed({ relay: 'used' }, failed(502))).toBe(true);
		expect(relayStartFailed({ relay: 'used' }, failed(409))).toBe(true);
		expect(relayStartFailed({ relay: 'used' }, failed(429))).toBe(false);
		expect(relayStartFailed({ relay: 'not_used' }, failed(502))).toBe(false);
		expect(relayStartFailed({ relay: 'used' }, { phase: 'waiting', failedStatus: 0 })).toBe(false);
		expect(relayStartFailed(undefined, failed(502))).toBe(false);
	});
});

describe('SignInFlow', () => {
	let popup: { location: { href: string }; close: ReturnType<typeof vi.fn>; closed: boolean };
	let open: ReturnType<typeof vi.fn>;
	const started = { authorization_url: 'https://auth.example.com/authorize?state=abc', flow_id: 'flow-1', redirect_uri: 'https://w/cb', expires_in: 600 };
	const post = (data: Record<string, unknown>, origin = window.location.origin) =>
		window.dispatchEvent(new MessageEvent('message', { data: { type: 'plugin-oauth', plugin_id: 'p@m', service: 'svc', state: null, error: null, ...data }, origin }));

	beforeEach(() => {
		popup = { location: { href: 'about:blank' }, close: vi.fn(), closed: false };
		open = vi.fn(() => popup);
		vi.stubGlobal('open', open);
		m.startSignIn.mockResolvedValue(started);
	});
	afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); vi.clearAllMocks(); });

	it('opens the window from the click, keeps the opener and navigates it to the provider', async () => {
		const flow = new SignInFlow('p@m', 'svc', vi.fn());
		const pending = flow.begin();
		expect(open).toHaveBeenCalledWith('about:blank', '_blank', expect.not.stringContaining('noopener'));
		expect(flow.phase).toBe('waiting');
		await pending;
		expect(m.startSignIn).toHaveBeenCalledWith('p@m', 'svc');
		expect(popup.location.href).toBe(started.authorization_url);
		flow.dispose();
	});

	it('reports a blocked window without calling the worker', async () => {
		open.mockReturnValue(null);
		const flow = new SignInFlow('p@m', 'svc', vi.fn());
		await flow.begin();
		expect(flow.phase).toBe('error');
		expect(flow.error).toMatch(/Allow pop-ups/);
		expect(m.startSignIn).not.toHaveBeenCalled();
	});

	it('shows the worker refusal and closes the window when start fails', async () => {
		m.startSignIn.mockRejectedValue({ status: 409, detail: 'Turn this plugin on in Settings > Plugins before signing in to its services.' });
		const flow = new SignInFlow('p@m', 'svc', vi.fn());
		await flow.begin();
		expect(flow.phase).toBe('error');
		expect(flow.error).toMatch(/Turn this plugin on/);
		expect(popup.close).toHaveBeenCalled();
	});

	it('accepts only its own flow message from this origin, then re-reads status', async () => {
		const check = vi.fn().mockResolvedValue('signed_in');
		const flow = new SignInFlow('p@m', 'svc', check);
		await flow.begin();
		post({ flow_id: 'flow-1', state: 'signed_in' }, 'https://evil.example');
		post({ flow_id: 'other', state: 'signed_in' });
		expect(flow.phase).toBe('waiting');
		post({ flow_id: 'flow-1', state: 'signed_in' });
		expect(flow.phase).toBe('done');
		expect(check).toHaveBeenCalledOnce();
		expect(popup.close).toHaveBeenCalled();
	});

	it('cancel closes the window and stops listening', async () => {
		const check = vi.fn();
		const flow = new SignInFlow('p@m', 'svc', check);
		await flow.begin();
		flow.cancel();
		expect(flow.phase).toBe('idle');
		expect(popup.close).toHaveBeenCalled();
		post({ flow_id: 'flow-1', state: 'signed_in' });
		window.dispatchEvent(new Event('focus'));
		expect(check).not.toHaveBeenCalled();
	});
});
