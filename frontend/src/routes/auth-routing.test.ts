import { afterEach, beforeAll, beforeEach, expect, it, vi, type Mock } from 'vitest';
import { writable, get } from 'svelte/store';
import type { Component } from 'svelte';

const mocks = vi.hoisted(() => ({ goto: vi.fn(), init: vi.fn(), destroy: vi.fn(), hydrate: vi.fn(), history: vi.fn() }));
vi.mock('$app/navigation', () => ({ goto: mocks.goto }));
vi.mock('$lib/stores/theme.svelte', () => ({ theme: { init: vi.fn() } }));
vi.mock('$lib/stores/pwa.svelte', () => ({ pwa: { init: vi.fn(), removeAppServiceWorkers: vi.fn(async () => {}), current: { updateReady: false } } }));
vi.mock('$lib/constants/models', () => ({ ensureModelRegistryHydrated: mocks.hydrate, setReadyProviders: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: { loadHistory: mocks.history, banner: vi.fn(), setHistoryActions: vi.fn() } }));
vi.mock('$lib/services/error-reporter', () => ({ installGlobalErrorHandlers: () => () => {} }));
vi.mock('$lib/utils/visual-viewport', () => ({ bindVisualViewport: () => () => {} }));
vi.mock('$lib/services/live-sync', () => ({ startLiveSync: () => () => {} }));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));
vi.mock('$lib/services/session-navigation', () => ({ openSession: vi.fn(), openSessionFromList: vi.fn() }));
vi.mock('$lib/navigation/overlay-history.svelte', () => ({ installOverlayHistory: () => () => {}, openSettingsAddress: vi.fn() }));
vi.mock('$lib/services/globalStt', () => ({ initGlobalStt: () => () => {} }));
vi.mock('$lib/services/keyboard', () => ({ registerShortcut: () => ({ unregister() {} }) }));
vi.mock('$lib/stores/sessionMode.svelte', () => ({ appMode: { set: vi.fn() } }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: {
	...writable({ sessionId: null }), init: mocks.init, destroy: mocks.destroy, newChat: vi.fn(), resolveComposerDefaultsAfterCatalog: vi.fn(),
	reconcileDraftAgent: vi.fn(), reconcileSessionMode: vi.fn()
} }));
vi.mock('$lib/stores/app-data.svelte', () => ({
	appData: { current: { profiles: [], sessions: [] }, loadProfiles: vi.fn(), loadSessions: vi.fn(), prefetchSessions: vi.fn(),
		loadProjects: vi.fn(), loadClusterProjects: vi.fn(), loadApiUserSessions: vi.fn(), loadRestoredApiUserSession: vi.fn() },
	profiles: writable([]), projects: writable([]), sessions: writable([]), sessionsTagFilter: writable(null)
}));
vi.mock('$lib/stores/layout.svelte', () => ({ layout: { openChat: vi.fn() },
	activeView: writable({ type: 'session', sessionId: null }), sidebarCollapsed: writable(false), sidebarOverlay: writable(false) }));
vi.mock('$lib/components/InstallPrompt.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/BannerHost.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/ComputerUseBanner.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/layout/AppLayout.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/voice/VoiceIsland.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/KeyboardShortcutsModal.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/ImportSessionModal.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/TagManager.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/SpotlightSearch.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/Banner.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte', async () => {
	const { default: icon } = await import('$lib/test-stubs/EmptyRouteDependency.svelte');
	return { Link2: icon, ShieldCheck: icon, Smartphone: icon, KeyRound: icon, Loader2: icon,
		Check: icon, ExternalLink: icon, RefreshCw: icon, Wallet: icon };
});
// Unit tests load lucide icons from their own entries (scripts/vitest-lucide-icons.js), so each stub is mocked there too.
vi.mock('lucide-svelte/icons/link-2', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/shield-check', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/smartphone', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/key-round', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/loader-2', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/check', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/external-link', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/refresh-cw', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('lucide-svelte/icons/wallet', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));

let Harness: Component;
let render: typeof import('@testing-library/svelte')['render'];
let cleanup: typeof import('@testing-library/svelte')['cleanup'];
let fireEvent: typeof import('@testing-library/svelte')['fireEvent'];
let waitFor: typeof import('@testing-library/svelte')['waitFor'];
let auth: (typeof import('$lib/stores/auth.svelte'))['auth'];
let router: typeof import('$lib/test-stubs/app-state.svelte');
let statusRequests: Mock<() => Promise<Response>>;
const signedIn = { authenticated: true, setup_required: false, onboarding_complete: true };
const anonymous = { authenticated: false, setup_required: false, onboarding_complete: true };
// A browser that cannot sign in from where it is (no owner status) sees this notice in place.
const DENIED = 'This browser cannot sign in to AI Shuffle at this address.';
const ownerStatus = { password_set: true, setup_allowed: false, required: false, trusted_lan: false,
	login_available: true, desktop_handoff: false, min_length: 12 };
function deferred() {
	let resolve!: (value: Response) => void;
	const promise = new Promise<Response>((done) => { resolve = done; });
	return { promise, resolve };
}
function navigate(path: string) { router.page.url = new URL(path, 'http://localhost'); }
function resume() { document.dispatchEvent(new Event('visibilitychange')); }

// The first load compiles the app's root, which a busy machine takes longer over than one test may last.
// All that beforeEach loads again is here: its own first load would have only the 10 seconds of a hook.
beforeAll(async () => {
	await import('@testing-library/svelte');
	await import('$lib/test-stubs/AuthRouteHarness.svelte');
	await import('$lib/test-stubs/MobileAuthHarness.svelte');
}, 60_000);
beforeEach(async () => {
	vi.resetModules(); vi.clearAllMocks();
	({ render, cleanup, fireEvent, waitFor } = await import('@testing-library/svelte'));
	Object.defineProperty(document, 'hidden', { configurable: true, value: false });
	Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
	statusRequests = vi.fn();
	vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/v1/auth/status'
		? statusRequests() : Promise.resolve(Response.json([]))));
	mocks.init.mockResolvedValue(undefined); mocks.hydrate.mockResolvedValue(undefined); mocks.history.mockResolvedValue(undefined);
	router = await import('$lib/test-stubs/app-state.svelte');
	mocks.goto.mockImplementation(async (path: string) => navigate(path));
	auth = (await import('$lib/stores/auth.svelte')).auth;
	Harness = (await import('$lib/test-stubs/AuthRouteHarness.svelte')).default;
});
afterEach(() => {
	// The icon stubs render nothing: a real lucide icon here means an icon mock stopped applying.
	const realIcons = document.querySelectorAll('svg.lucide-icon').length;
	cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks();
	expect(realIcons, 'a real lucide icon rendered in place of its stub').toBe(0);
});

it.each(['503', 'network', 'empty-json', 'invalid-boolean', 'html'])('keeps a failed fresh bootstrap out of the local-network notice, then recovers on resume (%s)', async failure => {
	if (failure === '503') statusRequests.mockResolvedValueOnce(Response.json({ detail: 'Unavailable' }, { status: 503 }));
	else if (failure === 'network') statusRequests.mockRejectedValueOnce(new TypeError('Failed to fetch'));
	else if (failure === 'empty-json') statusRequests.mockResolvedValueOnce(Response.json({}));
	else if (failure === 'invalid-boolean') statusRequests.mockResolvedValueOnce(Response.json({ authenticated: 'false' }));
	else statusRequests.mockResolvedValueOnce(new Response('<html>Proxy unavailable</html>', { headers: { 'Content-Type': 'text/html' } }));
	const view = render(Harness);
	await waitFor(() => expect(auth.current.error).not.toBeNull());
	await new Promise(resolve => setTimeout(resolve, 0));
	expect(mocks.goto).not.toHaveBeenCalled();
	expect(mocks.init).not.toHaveBeenCalled();
	expect(view.getByRole('button', { name: 'Try again' })).toBeTruthy();
	statusRequests.mockResolvedValueOnce(Response.json(signedIn));
	resume();
	await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
	expect(router.page.url.pathname).toBe('/');
	expect(mocks.goto).not.toHaveBeenCalled();
});

it('retries an unavailable bootstrap only on explicit retry or resume, and still honors denial', async () => {
	statusRequests.mockResolvedValueOnce(Response.json({}, { status: 503 }));
	const view = render(Harness);
	await waitFor(() => expect(auth.current.error).not.toBeNull());
	statusRequests.mockResolvedValueOnce(Response.json(anonymous));
	await fireEvent.click(view.getByRole('button', { name: 'Try again' }));
	await waitFor(() => expect(view.getByText(DENIED)).toBeTruthy());
	expect(statusRequests).toHaveBeenCalledTimes(2);
	expect(mocks.goto).not.toHaveBeenCalled(); expect(mocks.init).not.toHaveBeenCalled();
});

it('does not route on an older status continuation while a newer check is pending', async () => {
	statusRequests.mockResolvedValueOnce(Response.json(signedIn));
	render(Harness);
	await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
	statusRequests.mockResolvedValueOnce(Response.json(anonymous));
	await auth.checkAuth();
	// Keep the protected route visible to isolate the visibility continuation.
	navigate('/'); mocks.goto.mockClear();
	const older = deferred(), newer = deferred();
	statusRequests.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);
	resume();
	const checking = auth.checkAuth();
	older.resolve(Response.json(anonymous));
	await new Promise(resolve => setTimeout(resolve, 0));
	expect(auth.current.loading).toBe(true);
	expect(mocks.goto).not.toHaveBeenCalled();
	newer.resolve(Response.json(signedIn)); await checking;
	await waitFor(() => expect(auth.current.loading).toBe(false));
	expect(mocks.goto).not.toHaveBeenCalled();
});

it.each([
	[signedIn, '/'], [{ ...signedIn, setup_required: true }, '/setup'],
	[{ ...signedIn, onboarding_complete: false }, '/setup'],
	[{ authenticated: true, setup_required: false }, '/']
])('recovers from the local-network notice after a fresh successful check (%j)', async (status, target) => {
	statusRequests.mockResolvedValueOnce(Response.json(anonymous));
	const view = render(Harness);
	await waitFor(() => expect(view.getByText(DENIED)).toBeTruthy());
	expect(mocks.goto).not.toHaveBeenCalled(); expect(mocks.init).not.toHaveBeenCalled();
	statusRequests.mockResolvedValueOnce(Response.json(status));
	resume();
	await waitFor(() => expect(router.page.url.pathname).toBe(target));
	await waitFor(() => expect(view.queryByText(DENIED)).toBeNull());
	if (target === '/') await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
});

it('replaces a previously authenticated route with the local-network notice when the current worker explicitly denies it', async () => {
	statusRequests.mockResolvedValueOnce(Response.json(signedIn));
	const view = render(Harness); await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
	statusRequests.mockResolvedValueOnce(Response.json(anonymous)); resume();
	await waitFor(() => expect(view.getByText(DENIED)).toBeTruthy());
	expect(mocks.goto).not.toHaveBeenCalled();
	expect(router.page.url.pathname).toBe('/');
});

it('keeps the existing authenticated page mounted through a failed refresh', async () => {
	statusRequests.mockResolvedValueOnce(Response.json(signedIn));
	render(Harness); await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
	statusRequests.mockResolvedValueOnce(Response.json({}, { status: 503 })); resume();
	await waitFor(() => expect(auth.current.error).not.toBeNull());
	expect(mocks.goto).not.toHaveBeenCalled(); expect(mocks.destroy).not.toHaveBeenCalled();
	statusRequests.mockResolvedValueOnce(Response.json(signedIn)); resume();
	await waitFor(() => expect(auth.current.error).toBeNull());
	expect(mocks.init).toHaveBeenCalledOnce(); expect(mocks.destroy).not.toHaveBeenCalled();
});

it('keeps the actual pairing form reachable while status is pending or unavailable', async () => {
	navigate('/pair'); const pending = deferred(); statusRequests.mockReturnValueOnce(pending.promise);
	const view = render(Harness);
	await waitFor(() => expect(view.getByRole('heading', { name: 'Connect this device' })).toBeTruthy());
	pending.resolve(Response.json({}, { status: 503 }));
	await waitFor(() => expect(auth.current.error).not.toBeNull());
	expect(view.getByLabelText('Pairing code')).toBeTruthy();
	expect(mocks.goto).not.toHaveBeenCalled(); expect(mocks.init).not.toHaveBeenCalled();
});

it('does not leave required setup just because onboarding is complete', async () => {
	navigate('/setup'); statusRequests.mockResolvedValueOnce(Response.json({ ...signedIn, setup_required: true }));
	const view = render(Harness);
	await waitFor(() => expect(view.getByText('Setup fixture')).toBeTruthy());
	expect(mocks.goto).not.toHaveBeenCalled(); expect(mocks.init).not.toHaveBeenCalled();
});

it('does not repeat bootstrap metadata requests when their 401 confirms valid worker auth', async () => {
	const confirmation = deferred();
	statusRequests.mockResolvedValueOnce(Response.json(signedIn)).mockReturnValueOnce(confirmation.promise)
		.mockImplementation(() => new Promise(() => {}));
	const { api } = await import('$lib/api/client');
	mocks.history.mockImplementation(() => api.get('/notifications'));
	vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/v1/auth/status' ? statusRequests()
		: url === '/api/v1/notifications' ? Promise.resolve(Response.json({ detail: 'Unavailable provider' }, { status: 401 }))
		: Promise.resolve(Response.json([]))));
	render(Harness);
	await waitFor(() => expect(statusRequests).toHaveBeenCalledTimes(2));
	confirmation.resolve(Response.json(signedIn));
	await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
	expect(mocks.history).toHaveBeenCalledOnce(); expect(mocks.hydrate).toHaveBeenCalledOnce();
	expect(statusRequests).toHaveBeenCalledTimes(2); expect(mocks.goto).not.toHaveBeenCalled();
});

it.each([['on', true], ['off (VITE_PERF_PARALLEL_AUTH_PROBES=0)', false]])(
	'sends the owner and auth status probes together, applying auth only after owner status (%s)', async (_label, parallel) => {
	if (!parallel) vi.stubEnv('VITE_PERF_PARALLEL_AUTH_PROBES', '0');
	const owner = deferred();
	const order: string[] = [];
	statusRequests.mockResolvedValue(Response.json(signedIn));
	vi.stubGlobal('fetch', vi.fn((url: string) => {
		if (url === '/api/v1/auth/status' || url === '/api/v1/owner/status') order.push(url);
		return url === '/api/v1/auth/status' ? statusRequests()
			: url === '/api/v1/owner/status' ? owner.promise
			: Promise.resolve(Response.json([]));
	}));
	try {
		render(Harness);
		await waitFor(() => expect(order).toContain('/api/v1/owner/status'));
		await new Promise(resolve => setTimeout(resolve, 0));
		if (parallel) expect(order).toEqual(['/api/v1/owner/status', '/api/v1/auth/status']);
		else expect(order).toEqual(['/api/v1/owner/status']);
		// The early auth answer never moves the app ahead of the owner status.
		expect(auth.current.status).toBeNull();
		expect(mocks.init).not.toHaveBeenCalled();
		owner.resolve(Response.json(ownerStatus));
		await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
		expect(statusRequests).toHaveBeenCalledOnce();
	} finally { vi.unstubAllEnvs(); }
});

it('shows the owner-password sign-in to a LAN browser and enters the app after it', async () => {
	let signedInNow = false;
	const login = vi.fn(() => { signedInNow = true; return Promise.resolve(Response.json({ status: 'ok' })); });
	vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/v1/auth/status'
		? Promise.resolve(Response.json(signedInNow ? signedIn : anonymous))
		: url === '/api/v1/owner/status' ? Promise.resolve(Response.json(ownerStatus))
		: url === '/api/v1/owner/login' ? login()
		: Promise.resolve(Response.json([]))));
	const view = render(Harness);
	await waitFor(() => expect(view.getByRole('heading', { name: 'Sign in to AI Shuffle' })).toBeTruthy());
	await fireEvent.input(view.getByLabelText('Owner password'), { target: { value: 'correct horse battery' } });
	await fireEvent.click(view.getByRole('button', { name: 'Sign in' }));
	await waitFor(() => expect(mocks.init).toHaveBeenCalledOnce());
	expect(login).toHaveBeenCalledOnce();
	expect(view.queryByRole('heading', { name: 'Sign in to AI Shuffle' })).toBeNull();
	// The signed-out boot skipped the signed-in preparation; the sign-in runs it.
	expect(mocks.hydrate).toHaveBeenCalledOnce(); expect(mocks.history).toHaveBeenCalledOnce();
});

it('blocks an owner without a password on the set-password step', async () => {
	vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/v1/auth/status'
		? Promise.resolve(Response.json({ ...signedIn, is_admin: true }))
		: url === '/api/v1/owner/status'
			? Promise.resolve(Response.json({ ...ownerStatus, password_set: false, required: true, login_available: false }))
			: Promise.resolve(Response.json([]))));
	const view = render(Harness);
	await waitFor(() => expect(view.getByRole('heading', { name: 'Set an owner password' })).toBeTruthy());
	expect(view.getByLabelText('Repeat it')).toBeTruthy();
});

it('shows a fresh install the wizard welcome, then the owner password step, before anything else', async () => {
	try { sessionStorage.clear(); } catch { /* not available */ }
	let created = false;
	const create = vi.fn(() => { created = true; return Promise.resolve(Response.json({ status: 'ok' })); });
	const fresh = { ...ownerStatus, password_set: false, setup_allowed: true, required: true, login_available: false };
	vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/v1/auth/status'
		? Promise.resolve(Response.json(created ? { ...signedIn, is_admin: true, onboarding_complete: false, setup_required: true }
			: { ...anonymous, onboarding_complete: false, setup_required: true }))
		: url === '/api/v1/owner/status' ? Promise.resolve(Response.json(created ? { ...fresh, password_set: true, setup_allowed: false } : fresh))
		: url === '/api/v1/owner/password' ? create()
		: Promise.resolve(Response.json([]))));
	const view = render(Harness);
	await waitFor(() => expect(view.getByRole('heading', { name: 'Welcome to AI Shuffle' })).toBeTruthy());
	expect(view.getByText('You bring your own AI account')).toBeTruthy();
	expect(view.getByText('Update checks')).toBeTruthy();
	expect(view.getByRole('link', { name: /What is sent/ }).getAttribute('href')).toBe('https://hobbycoders.com/privacy#updates');
	const progress = view.getByRole('navigation', { name: 'Setup progress' });
	for (const label of ['Welcome', 'Password', 'Cloud', 'AI provider', 'Workspace', 'First run', 'Account & GitHub'])
		expect(progress.textContent).toContain(label);
	await fireEvent.click(view.getByRole('button', { name: 'Continue' }));
	await waitFor(() => expect(view.getByRole('heading', { name: 'Set an owner password' })).toBeTruthy());
	await fireEvent.input(view.getByLabelText(/New password/), { target: { value: 'correct horse battery' } });
	await fireEvent.input(view.getByLabelText('Repeat it'), { target: { value: 'correct horse battery' } });
	await fireEvent.click(view.getByRole('button', { name: 'Save password' }));
	await waitFor(() => expect(create).toHaveBeenCalledOnce());
	await waitFor(() => expect(view.queryByRole('heading', { name: 'Set an owner password' })).toBeNull());
	expect(sessionStorage.getItem('ai-shuffle.setup.welcome-seen')).toBe('1');
});

it('keeps the phone UI page unmounted while a signed-out retry is pending, then mounts it signed in', async () => {
	// A page mounted before auth is verified runs its one-shot boot load signed
	// out, and that same instance never reloads the chat list after sign-in.
	const mounts = vi.fn();
	statusRequests.mockResolvedValueOnce(Response.json(anonymous));
	const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
	const view = render(MobileHarness, { mounts });
	await waitFor(() => expect(view.getByText('Your session on this worker has expired.')).toBeTruthy());
	const retry = deferred();
	statusRequests.mockReturnValueOnce(retry.promise);
	await fireEvent.click(view.getByRole('button', { name: 'Try again' }));
	await waitFor(() => expect(auth.current.loading).toBe(true));
	await new Promise(resolve => setTimeout(resolve, 0));
	expect(view.queryByText('Protected page')).toBeNull();
	expect(mounts).not.toHaveBeenCalled();
	retry.resolve(Response.json(signedIn));
	await waitFor(() => expect(mounts).toHaveBeenCalledOnce());
	expect(mounts).toHaveBeenCalledWith(true);
});

it('loads the model registry and notifications once when the phone UI signs in after a signed-out boot', async () => {
	// The signed-out boot owes nothing; the sign-in owes the signed-in boot's
	// preparation, and the page waits for it as on a signed-in boot.
	const mounts = vi.fn();
	statusRequests.mockResolvedValueOnce(Response.json(anonymous));
	const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
	const view = render(MobileHarness, { mounts });
	await waitFor(() => expect(view.getByText('Your session on this worker has expired.')).toBeTruthy());
	expect(mocks.hydrate).not.toHaveBeenCalled(); expect(mocks.history).not.toHaveBeenCalled();
	let finishRegistry!: () => void;
	const registry = new Promise<void>((done) => { finishRegistry = done; });
	mocks.hydrate.mockImplementation(() => registry);
	statusRequests.mockResolvedValueOnce(Response.json(signedIn));
	await fireEvent.click(view.getByRole('button', { name: 'Try again' }));
	await waitFor(() => expect(mocks.hydrate).toHaveBeenCalledOnce());
	expect(mocks.history).toHaveBeenCalledOnce();
	await new Promise(resolve => setTimeout(resolve, 0));
	expect(mounts).not.toHaveBeenCalled();
	finishRegistry();
	await waitFor(() => expect(mounts).toHaveBeenCalledOnce());
	expect(mounts).toHaveBeenCalledWith(true);
	// Later auth checks while signed in do not run it again.
	statusRequests.mockResolvedValueOnce(Response.json(signedIn)); resume();
	await waitFor(() => expect(statusRequests).toHaveBeenCalledTimes(3));
	await waitFor(() => expect(auth.current.loading).toBe(false));
	expect(mocks.hydrate).toHaveBeenCalledOnce(); expect(mocks.history).toHaveBeenCalledOnce();
});

it.each([
	['a check that fails', () => Promise.reject(new TypeError('Failed to fetch')), 'Could not verify your connection to this worker.'],
	['an expired session', async () => Response.json(anonymous), 'Your session on this worker has expired.']
])('keeps the phone app\'s own bar, its way back in, on %s', async (_, answer, said) => {
	const postMessage = vi.fn();
	Object.assign(window, { shuffleShell: { postMessage }, __SHUFFLE_MOBILE__: {
		apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities: ['worker-list'] } } });
	try {
		vi.stubGlobal('fetch', vi.fn((url: string) => url.endsWith('/auth/status') ? answer() : Promise.resolve(Response.json([]))));
		const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
		const view = render(MobileHarness, { mounts: vi.fn() });
		await waitFor(() => expect(view.getByText(said)).toBeTruthy());
		await waitFor(() => expect(postMessage.mock.calls.map(([raw]) => JSON.parse(raw)))
			.toEqual([{ type: 'worker-bar', shown: false }, { type: 'ui-ready' }]));
	} finally {
		delete (window as { shuffleShell?: unknown }).shuffleShell;
		delete window.__SHUFFLE_MOBILE__;
	}
});

it('mounts the phone UI page after a sign-in even if the model registry never answers', async () => {
	const mounts = vi.fn();
	statusRequests.mockResolvedValueOnce(Response.json(anonymous));
	const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
	const view = render(MobileHarness, { mounts });
	await waitFor(() => expect(view.getByText('Your session on this worker has expired.')).toBeTruthy());
	mocks.hydrate.mockImplementation(() => new Promise(() => {}));
	vi.useFakeTimers({ shouldAdvanceTime: true });
	try {
		statusRequests.mockResolvedValueOnce(Response.json(signedIn));
		await fireEvent.click(view.getByRole('button', { name: 'Try again' }));
		await waitFor(() => expect(mocks.hydrate).toHaveBeenCalledOnce());
		expect(mounts).not.toHaveBeenCalled();
		// The page stops waiting; the registry read goes on in the background.
		await vi.advanceTimersByTimeAsync(10_000);
		await waitFor(() => expect(mounts).toHaveBeenCalledOnce());
		expect(mounts).toHaveBeenCalledWith(true);
		expect(mocks.hydrate).toHaveBeenCalledOnce();
	} finally { vi.useRealTimers(); }
});

it('mounts a signed-in phone UI boot even if the model registry never answers', async () => {
	const mounts = vi.fn();
	mocks.hydrate.mockImplementation(() => new Promise(() => {}));
	statusRequests.mockResolvedValueOnce(Response.json(signedIn));
	vi.useFakeTimers({ shouldAdvanceTime: true });
	try {
		const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
		render(MobileHarness, { mounts });
		await waitFor(() => expect(mocks.hydrate).toHaveBeenCalledOnce());
		expect(mounts).not.toHaveBeenCalled();
		await vi.advanceTimersByTimeAsync(10_000);
		await waitFor(() => expect(mounts).toHaveBeenCalledOnce());
	} finally { vi.useRealTimers(); }
});

it('opens setup after a sign-in even if the model registry never answers', async () => {
	statusRequests.mockResolvedValueOnce(Response.json(anonymous));
	const view = render(Harness);
	await waitFor(() => expect(view.getByText(DENIED)).toBeTruthy());
	mocks.hydrate.mockImplementation(() => new Promise(() => {}));
	vi.useFakeTimers({ shouldAdvanceTime: true });
	try {
		statusRequests.mockResolvedValueOnce(Response.json({ ...signedIn, setup_required: true }));
		resume();
		await waitFor(() => expect(router.page.url.pathname).toBe('/setup'));
		await vi.advanceTimersByTimeAsync(10_000);
		await waitFor(() => expect(view.getByText('Setup fixture')).toBeTruthy());
		expect(mocks.hydrate).toHaveBeenCalledOnce();
	} finally { vi.useRealTimers(); }
});

it('shows the phone page once the models are known, with its chat list already asked for and notifications still pending', async () => {
	const mounts = vi.fn();
	let finishRegistry!: () => void;
	mocks.hydrate.mockImplementation(() => new Promise<void>((done) => { finishRegistry = done; }));
	mocks.history.mockImplementation(() => new Promise(() => {}));
	statusRequests.mockImplementation(async () => Response.json(signedIn));
	const { appData } = await import('$lib/stores/app-data.svelte');
	const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
	navigate('/mobile/');
	render(MobileHarness, { mounts });
	await waitFor(() => expect(mocks.hydrate).toHaveBeenCalledOnce());
	expect(appData.prefetchSessions).toHaveBeenCalled();
	await new Promise(resolve => setTimeout(resolve, 0));
	expect(mounts).not.toHaveBeenCalled();
	finishRegistry();
	await waitFor(() => expect(mounts).toHaveBeenCalledOnce());
});

it('does not ask for the phone chat list before the worker confirms the sign-in', async () => {
	const status = deferred();
	statusRequests.mockReturnValueOnce(status.promise);
	const { appData } = await import('$lib/stores/app-data.svelte');
	const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
	navigate('/mobile/');
	const view = render(MobileHarness, { mounts: vi.fn() });
	await waitFor(() => expect(statusRequests).toHaveBeenCalledOnce());
	status.resolve(Response.json(anonymous));
	await waitFor(() => expect(view.getByText('Your session on this worker has expired.')).toBeTruthy());
	expect(appData.prefetchSessions).not.toHaveBeenCalled();
	// The sign-in itself is settled only by its own answer.
	const again = deferred();
	statusRequests.mockReturnValueOnce(again.promise);
	await fireEvent.click(view.getByRole('button', { name: 'Try again' }));
	expect(appData.prefetchSessions).not.toHaveBeenCalled();
	again.resolve(Response.json(signedIn));
	await waitFor(() => expect(appData.prefetchSessions).toHaveBeenCalledOnce());
});

it('prepares a signed-in phone UI boot once, not again on later auth checks', async () => {
	const mounts = vi.fn();
	statusRequests.mockImplementation(async () => Response.json(signedIn));
	const MobileHarness = (await import('$lib/test-stubs/MobileAuthHarness.svelte')).default;
	render(MobileHarness, { mounts });
	await waitFor(() => expect(mounts).toHaveBeenCalledOnce());
	resume();
	await waitFor(() => expect(statusRequests).toHaveBeenCalledTimes(2));
	await waitFor(() => expect(auth.current.loading).toBe(false));
	await new Promise(resolve => setTimeout(resolve, 0));
	expect(mocks.hydrate).toHaveBeenCalledOnce(); expect(mocks.history).toHaveBeenCalledOnce();
	expect(mounts).toHaveBeenCalledOnce();
});
