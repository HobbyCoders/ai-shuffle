<script lang="ts">
	/**
	 * RootLayout — bootstrap shared by the worker web UI and the mobile app:
	 * theme, live sync, error reporting, the auth poll and the loading gate.
	 *
	 * `mobileApp` marks the phone UI build (`mobile/`, served at /mobile/ and
	 * shown by the Android and iOS apps): there are no /setup or /pair
	 * routes there (the app owns the session and passes a Bearer token), there
	 * is no service worker, and an expired session shows a reconnect message.
	 *
	 * A browser the worker does not recognise sees the owner-password sign-in
	 * (or, before any password exists, the step that creates it), or a notice
	 * when it cannot sign in from where it is. An owner whose install has no
	 * password yet sees the blocking "set an owner password" step first.
	 */
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { agentGate, auth, isAuthenticated } from '$lib/stores/auth.svelte';
	import { theme } from '$lib/stores/theme.svelte';
	import { pwa } from '$lib/stores/pwa.svelte';
	import { ensureModelRegistryHydrated, setReadyProviders } from '$lib/constants/models';
	import { onDestroy } from 'svelte';
	import type { Snippet } from 'svelte';
	import InstallPrompt from '$lib/components/InstallPrompt.svelte';
	import BannerHost from '$lib/components/BannerHost.svelte';
	import ComputerUseBanner from '$lib/components/ComputerUseBanner.svelte';
	import AwayAllChatsEdge from '$lib/components/layout/AwayAllChatsEdge.svelte';
	import SupportReportHost from '$lib/components/support/SupportReportHost.svelte';
	import OwnerAccessGate from '$lib/components/OwnerAccessGate.svelte';
	import { ownerAccess } from '$lib/stores/owner-access.svelte';
	import { parallelAuthProbesEnabled, prefetchAuthStatus } from '$lib/api/auth';
	import { announceUiReady, announceWorkerBar } from '$lib/api/native-shell';
	import { notify } from '$lib/stores/notifications';
	import { historyNotificationActions } from '$lib/services/error-actions';
	import { installGlobalErrorHandlers } from '$lib/services/error-reporter';
	import { bindVisualViewport } from '$lib/utils/visual-viewport';
	import { startLiveSync } from '$lib/services/live-sync';
	import { activeSession } from '$lib/stores/active-session';
	import { takeParkedDrafts } from '$lib/stores/session/parked-drafts';
	import { appData } from '$lib/stores/app-data.svelte';
	import { initDesktop } from '$lib/services/desktop';
	import { installFileLinkGuard } from '$lib/utils/file-link-guard';
	import { appUpdateMonitor, installAppUpdateWatch } from '$lib/services/app-update-watch';
	import { installCliUpdateNotice } from '$lib/services/cli-update-notice';
	let teardownLiveSync: (() => void) | undefined;
	let teardownDesktop: (() => void) | null = null;

	interface Props {
		children: Snippet;
		/** True in the mobile app's bundle (see mobile/). */
		mobileApp?: boolean;
	}
	let { children, mobileApp = false }: Props = $props();

	let initialized = $state(false);
	const currentPath = $derived<string>(page.url.pathname);
	let mounted = $state(false);
	// The signed-in preparation: runs once, at boot or at the first sign-in
	// after a signed-out boot. The page waits for the model registry, because a
	// new chat's model, effort and context window come from it, at most
	// PREPARATION_DEADLINE_MS; a read still pending then finishes in the
	// background and its store updates the page. The notification history
	// decides nothing about a send, so the page never waits for it.
	const PREPARATION_DEADLINE_MS = 4_000;
	let bootstrapPreparation: Promise<unknown> | undefined;
	let prepared = $state(false);
	function prepareSignedIn(): Promise<void> {
		let deadline: ReturnType<typeof setTimeout> | undefined;
		void Promise.resolve(notify.loadHistory()).catch(() => {});
		const registry = Promise.race([
			ensureModelRegistryHydrated().catch(() => {}),
			new Promise((done) => { deadline = setTimeout(done, PREPARATION_DEADLINE_MS); })
		]);
		// A composer reads its draft when it mounts, so the drafts come first.
		return Promise.all([registry, takeParkedDrafts().then((back) => { if (back) activeSession.expectTabRestore(); })]).then(() => { clearTimeout(deadline); prepared = true; });
	}
	// Notifications loaded after a reload get their buttons back
	// ("Send report to support" on an error).
	notify.setHistoryActions(historyNotificationActions);
	let teardownErrorHandlers: (() => void) | null = null;
	let teardownVisualViewport: (() => void) | null = null;
	let teardownFileLinks: (() => void) | null = null;
	let teardownAppUpdates: (() => void) | null = null;

	// The composer's default model follows which providers can run (see getDefaultModel).
	$effect(() => { setReadyProviders($agentGate?.ready_providers ?? null); });

	// When a new build activates while THIS tab is visible, the PWA store defers
	// the reload (so it can't wipe an in-progress composer draft) and flips
	// `updateReady`. The app-update watcher owns the one "App updated — Reload"
	// banner every client shows (the phone UI has no service worker and finds
	// a new build through its version check), so hand it the news.
	$effect(() => {
		if (pwa.current.updateReady) appUpdateMonitor()?.markStale();
	});

	// Auth poll: detects gh login/logout happening in a terminal.
	// Auth changes are rare, so 2-minute polling is plenty.
	// Pauses entirely when tab is hidden; checks immediately on tab return.
	const AUTH_POLL_INTERVAL_MS = 120_000;
	let authPollTimer: ReturnType<typeof setInterval> | null = null;

	// Unknown/loading/error states cannot substitute for a confirmed denial.
	// An owner on an install without a password (typically after an upgrade)
	// must set one before anything else. Desktop installs never require it.
	const ownerPasswordBlocking = $derived(
		!mobileApp && currentPath !== '/pair' && $auth.status?.authenticated === true
			&& $auth.status?.is_admin === true && ownerAccess.status?.required === true
			&& ownerAccess.status?.password_set === false
	);

	const authDestination = $derived.by(() => {
		const { status, loading, error } = $auth;
		// Widened: SvelteKit types the pathname per app, and the mobile app has
		// only the root route.
		const path: string = page.url.pathname;
		// The mobile app has no auth routes: a lost session is reported below.
		if (mobileApp) return null;
		if (!initialized || loading || error || !status || path === '/pair') return null;
		// A denied browser stays where it is and sees the local-network notice below.
		if (status.authenticated !== true) return null;
		if (status.setup_required || status.onboarding_complete === false) return path === '/setup' ? null : '/setup';
		return path === '/setup' ? '/' : null;
	});
	$effect(() => {
		if (authDestination) void goto(authDestination);
	});

	// A newer Claude Code or Antigravity the worker found when it started: the
	// owner gets a small banner with Update. The worker itself never installs one.
	const cliUpdateNotice = $derived(initialized && $auth.status?.authenticated === true
		&& $auth.status.is_admin === true && !$auth.status.setup_required
		&& $auth.status.onboarding_complete !== false && !ownerPasswordBlocking);
	$effect(() => {
		if (cliUpdateNotice) return installCliUpdateNotice();
	});

	// Delay protected children until bootstrap has real auth evidence. A failed
	// refresh after mounting retains the existing authenticated UI and its draft.
	// A signed-out boot prepares nothing, so the first sign-in after it runs
	// the signed-in preparation (and the protected page waits for it) once.
	$effect(() => {
		const { status, loading, error } = $auth;
		if (!mounted || loading || error || typeof status?.authenticated !== 'boolean') return;
		if (initialized && (!status.authenticated || bootstrapPreparation)) return;
		let current = true;
		// Metadata failures can start another auth check through the 401 handler.
		// Reuse this work so that confirmation cannot restart failing requests.
		// The sidebar's session list does not wait for the model registry: the
		// app page's boot load joins this request (see prefetchSessions).
		if (status.authenticated && (mobileApp || currentPath === '/') && !status.setup_required
			&& status.onboarding_complete !== false && !ownerPasswordBlocking) appData.prefetchSessions();
		const preparation = status.authenticated
			? (bootstrapPreparation ??= prepareSignedIn())
			: Promise.resolve();
		void preparation.then(() => { if (current) initialized = true; });
		// A newer auth check or unmount retires this bootstrap continuation.
		return () => { current = false; };
	});

	// The phone app covers this page until it has something to show: here, that
	// it cannot get in (MobileAppLayout says so for everything after). Nothing
	// here names the worker, so the app's own bar, with its way back in, stays.
	$effect(() => {
		if (mobileApp && !$auth.loading && ($auth.error ? !prepared : initialized && $auth.status?.authenticated === false)) {
			announceWorkerBar(false);
			announceUiReady();
		}
	});

	async function refreshAuth() {
		// Owner password state first, so a blocking step never flashes the app.
		// The auth probe goes out alongside it; its answer is applied after.
		const ownerStatus = ownerAccess.refresh();
		if (parallelAuthProbesEnabled()) prefetchAuthStatus();
		await ownerStatus;
		try { await auth.checkAuth(); }
		catch { /* The store retains prior auth and exposes a connection error. */ }
	}

	function startAuthPoll() {
		if (authPollTimer) return;
		authPollTimer = setInterval(() => {
			if (!auth.current.loading) void refreshAuth();
		}, AUTH_POLL_INTERVAL_MS);
	}

	function stopAuthPoll() {
		if (authPollTimer) {
			clearInterval(authPollTimer);
			authPollTimer = null;
		}
	}

	function handleAuthVisibility() {
		if (document.hidden) {
			stopAuthPoll();
		} else {
			// Check immediately on tab return, then resume interval
			void refreshAuth();
			startAuthPoll();
		}
	}

	onMount(() => {
		// Size the app shell to the visible viewport so the composer stays
		// above the virtual keyboard (100dvh does not shrink with it).
		teardownVisualViewport = bindVisualViewport();

		// Initialize theme on mount (applies from localStorage immediately to prevent flash)
		theme.init();
		// Desktop shell bridge (no-op in a browser): title-bar colours, menu commands.
		teardownDesktop = initDesktop();
		teardownLiveSync = startLiveSync();
		// File links in chat download in place; a refused one shows an error
		// instead of replacing the app with the API's JSON.
		teardownFileLinks = installFileLinkGuard();

		// PWA features are the web UI's. The phone UI (served at /mobile/ and
		// shown by the phone apps) gets no service worker and drops a stale one.
		if (!mobileApp) pwa.init();
		else void pwa.removeAppServiceWorkers();
		// Every client, the phone UI included: notice when the worker serves a
		// newer build than this page runs, and reload or offer to (#707).
		teardownAppUpdates = installAppUpdateWatch();

		// Funnel uncaught frontend errors into the durable error_log so agents
		// can read them via GetAppErrors. Gated on auth inside the reporter.
		teardownErrorHandlers = installGlobalErrorHandlers();

		mounted = true;
		void refreshAuth();

		// Start visibility-aware auth polling
		startAuthPoll();
		document.addEventListener('visibilitychange', handleAuthVisibility);
	});

	onDestroy(() => {
		teardownDesktop?.();
		teardownDesktop = null;
		teardownLiveSync?.();
		stopAuthPoll();
		document.removeEventListener('visibilitychange', handleAuthVisibility);
		teardownErrorHandlers?.();
		teardownErrorHandlers = null;
		teardownVisualViewport?.();
		teardownVisualViewport = null;
		teardownFileLinks?.();
		teardownFileLinks = null;
		teardownAppUpdates?.();
		teardownAppUpdates = null;
	});
</script>

<svelte:head>
	<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content" />
	<meta name="theme-color" content="#0f0f0f" />
	<meta name="mobile-web-app-capable" content="yes" />
	<meta name="apple-mobile-web-app-capable" content="yes" />
	<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
	<!-- Prevent flash of wrong theme by applying theme class before paint -->
	{@html `<script>
		(function() {
			var stored = localStorage.getItem('ai-shuffle-theme');
			var theme = stored || 'system';
			var resolved = theme;
			if (theme === 'system') {
				resolved = window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
			}
			document.documentElement.classList.add(resolved);
			document.documentElement.classList.remove(resolved === 'dark' ? 'light' : 'dark');
			var meta = document.querySelector('meta[name="theme-color"]');
			if (meta) meta.setAttribute('content', resolved === 'dark' ? '#0f0f0f' : '#ffffff');
		})();
	</script>`}
</svelte:head>

{#if mobileApp && initialized && !$auth.loading && !$auth.error && $auth.status?.authenticated === false}
	<!-- The phone UI cannot sign in by itself: the app minted the session. Its
	     page stays unmounted until auth is verified (the loading branch below
	     covers a pending retry), so the page's one-shot boot load runs signed in. -->
	<div class="min-h-screen flex items-center justify-center">
		<div class="text-center">
			<p role="status" class="text-muted-foreground mb-4">Your session on this worker has expired.</p>
			<p class="text-muted-foreground mb-4">Go back to Shuffle and use Refresh chat to reconnect.</p>
			<button type="button" class="btn" onclick={() => void refreshAuth()}>Try again</button>
		</div>
	</div>
{:else if !mobileApp && currentPath !== '/pair' && initialized && !$auth.loading && !$auth.error && $auth.status?.authenticated === false}
	<!-- Sign in with the owner password, create the first one, or a notice. -->
	<OwnerAccessGate status={ownerAccess.status} authenticated={false} firstRun={$auth.status?.onboarding_complete === false} onDone={refreshAuth} onRetry={() => void refreshAuth()} />
{:else if ownerPasswordBlocking && initialized && !$auth.loading}
	<!-- The blocking "set an owner password" step. -->
	<OwnerAccessGate status={ownerAccess.status} authenticated={true} firstRun={$auth.status?.onboarding_complete === false} onDone={refreshAuth} onRetry={() => void refreshAuth()} />
{:else if (mobileApp && (!initialized || !$isAuthenticated || !prepared)) || (!mobileApp && currentPath !== '/pair' && (!initialized || ($isAuthenticated && !prepared) || authDestination || (currentPath !== '/setup' && !$isAuthenticated)))}
	<div class="min-h-screen flex items-center justify-center">
		<div class="text-center">
			{#if $auth.error && !$auth.loading}
				<p role="status" class="text-muted-foreground mb-4">Could not verify your connection to this worker.</p>
				<button type="button" class="btn" onclick={() => void refreshAuth()}>Try again</button>
			{:else}
				<div class="animate-spin w-8 h-8 border-2 border-primary border-t-transparent rounded-full mx-auto mb-4"></div>
				<p class="text-gray-400">Loading...</p>
			{/if}
		</div>
	</div>
{:else}
	<!-- PWA Components -->
	{#if !mobileApp}<InstallPrompt />{/if}
	<BannerHost />
	{#if $isAuthenticated}<ComputerUseBanner /><SupportReportHost /><AwayAllChatsEdge />{/if}

	{@render children?.()}
{/if}
