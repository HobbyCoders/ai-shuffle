<script lang="ts">
	/**
	 * "Connected to <worker>" (issue #1816): the worker chip on the second line
	 * of the phone's one bar (AppTopBar). It names the worker this phone is
	 * connected to and opens a sheet listing the owner's workers (online state,
	 * running chats, the current one marked) to connect the app to another.
	 * In a chat (`plain`) the line is only text over the title button, and the
	 * sheet opens from Chat actions. It is one component for both, always
	 * mounted, because the Android app hides its own bar while this one shows.
	 * This is never where a chat runs: moving one chat is "Runs on" in Chat
	 * controls, and the sheet says so.
	 *
	 * In the Android app this chip replaces the app's own worker-name bar: it
	 * tells the app it is shown (native-shell.ts). Worker management lives in
	 * Settings > Devices; the native Workers screen is a connection-recovery
	 * fallback, so pairing remains available without a reachable worker. In the
	 * app the sheet also opens the app's own Settings (account, sign out, phone
	 * tools), which the hidden native bar no longer reaches (#951).
	 */
	import { onMount, untrack } from 'svelte';
	import { Check, Info, LoaderCircle, Settings, Smartphone } from 'lucide-svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import type { Install } from '$lib/api/installs';
	import { refreshWorkerPresence } from '$lib/stores/worker-presence';
	import { isBundledMobile, nativeCapability } from '$lib/api/runtime';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { streamingSessions } from '$lib/stores/active-session';
	import { notify } from '$lib/stores/notifications';
	import { openSettings } from '$lib/settings/navigation.svelte';
	import { connectionWorkers, switchRoute, WORKER_SWITCH_CAPABILITY, type ConnectionWorker } from './worker-connection';
	import { announceWorkerBar, hasShellBridge, nativeAppSettingsRoute, openNativeAppSettings, openNativeWorkers } from '$lib/api/native-shell';

	interface Props {
		/** Text only: the button under it (the chat's title) takes the tap. */
		plain?: boolean;
		/** Id of the connection in words, for the button this line describes. */
		labelId?: string;
		open?: boolean;
		/** Out: the connection in words ("Connected to <worker>"). */
		label?: string;
	}
	let { plain = false, labelId, open = $bindable(false), label = $bindable('') }: Props = $props();

	/** How long "Connecting to" waits before giving the bar back (the app refused, or nothing happened). */
	const CONNECT_TIMEOUT_MS = 5000;
	const STATUS_REFRESH_MS = 15000;
	const STATUS_TIMEOUT_MS = 5000;

	let installs = $state<Install[]>([]);
	let loaded = $state(false);
	let loading = $state(false);
	let loadError = $state(false);
	let browserOnline = $state(true);
	let connecting = $state<string | null>(null);
	let mounted = false;
	let connectTimer: ReturnType<typeof setTimeout> | undefined;
	let statusTimer: ReturnType<typeof setTimeout> | undefined;
	let statusRequest: AbortController | null = null;

	async function load() {
		if (loading || !mounted) return;
		loading = true;
		const request = new AbortController();
		statusRequest = request;
		statusTimer = setTimeout(() => request.abort(), STATUS_TIMEOUT_MS);
		try {
			// Shared with the composer, which asks for the same list at launch.
			const result = await refreshWorkerPresence({ signal: request.signal });
			if (!mounted) return;
			installs = result;
			loadError = false;
		} catch {
			if (mounted) loadError = true;
		} finally {
			clearTimeout(statusTimer);
			statusRequest = null;
			if (mounted) {
				loaded = true;
				loading = false;
			}
		}
	}

	onMount(() => {
		mounted = true;
		browserOnline = navigator.onLine;
		void load();
		const refresh = () => {
			if (document.visibilityState === 'visible' && browserOnline) void load();
		};
		const online = () => { browserOnline = true; refresh(); };
		const offline = () => { browserOnline = false; statusRequest?.abort(); };
		const timer = setInterval(refresh, STATUS_REFRESH_MS);
		window.addEventListener('online', online);
		window.addEventListener('offline', offline);
		document.addEventListener('visibilitychange', refresh);
		return () => {
			mounted = false;
			clearInterval(timer);
			clearTimeout(connectTimer);
			clearTimeout(statusTimer);
			statusRequest?.abort();
			window.removeEventListener('online', online);
			window.removeEventListener('offline', offline);
			document.removeEventListener('visibilitychange', refresh);
		};
	});

	// The app hides its own worker-name bar while this one is on screen.
	const canManage = hasShellBridge();
	// With that bar hidden, this sheet is the way into the app's own Settings
	// (account, sign out, phone tools). Older builds still need Workers > Settings
	// until a minimum app build is enforced, despite that route losing chat's Back stack.
	const appSettingsRoute = nativeAppSettingsRoute();
	$effect(() => {
		announceWorkerBar(true);
		return () => { announceWorkerBar(false); };
	});

	const streaming = $derived(new Set([...$streamingSessions.keys()]));
	// Only this worker's fresh request result is evidence of the phone's connection.
	const currentReachable = $derived(!browserOnline || loadError ? false : loaded ? true : undefined);
	const workers = $derived(connectionWorkers(installs, $sessions, streaming, currentReachable));
	const current = $derived(workers.find((w) => w.current) ?? null);
	const currentName = $derived(current?.name ?? (loaded ? 'this worker' : '…'));
	const currentOnline = $derived(currentReachable === true && current?.online === true);
	const nativeManagement = $derived(canManage && (loadError || !browserOnline));
	const connectionLabel = $derived(
		!browserOnline || loadError ? `Connection to ${currentName} lost`
			: !loaded ? 'Checking worker connection'
			: !current ? 'Worker connection unknown'
			: currentOnline ? `Connected to ${currentName}`
			: `${currentName} is offline`
	);
	const connectingName = $derived(connecting ? (workers.find((w) => w.id === connecting)?.name ?? 'worker') : null);
	$effect(() => {
		label = connectingName ? `Connecting to ${connectingName}` : connectionLabel;
	});

	// However it was opened (the chip, or Chat actions), the list is fresh.
	$effect(() => {
		if (open) untrack(() => void load());
	});

	function closeSheet() {
		open = false;
	}

	function connect(worker: ConnectionWorker) {
		const route = switchRoute(worker, {
			inApp: isBundledMobile(),
			canSwitch: nativeCapability(WORKER_SWITCH_CAPABILITY),
			pageUrl: window.location.href
		});
		if (route.kind === 'current') { closeSheet(); return; }
		if (route.kind === 'unavailable') { notify(route.reason, { severity: 'info' }); return; }
		connecting = worker.id;
		window.location.assign(route.url);
		// The app answers a refused switch natively and stays here; give the bar back.
		clearTimeout(connectTimer);
		connectTimer = setTimeout(() => { if (connecting === worker.id) connecting = null; }, CONNECT_TIMEOUT_MS);
	}

	function manageWorkers() {
		closeSheet();
		if (nativeManagement && openNativeWorkers()) return;
		openSettings({ category: 'devices' });
	}

	function appSettings() {
		closeSheet();
		openNativeAppSettings();
	}
</script>

{#snippet line()}
	{#if connectingName}
		<LoaderCircle size={11} class="conn-spin" aria-hidden="true" />
		<b>{connectingName}</b>
	{:else}
		{#if !loaded && browserOnline}
			<LoaderCircle size={11} class="conn-spin" aria-hidden="true" />
		{:else}
			<span class="dot" class:off={!currentOnline} aria-hidden="true"></span>
		{/if}
		<b>{currentName}</b>
	{/if}
{/snippet}

{#if plain}
	<span class="conn-chip plain" class:busy={!!connecting} aria-hidden="true">{@render line()}</span>
	<span class="sr-only" id={labelId}>{label}</span>
{:else}
	<button
		type="button"
		class="conn-chip"
		class:busy={!!connecting}
		aria-haspopup="dialog"
		aria-expanded={open}
		aria-label={connectingName ? `Connecting to ${connectingName}` : `${connectionLabel}. Switch worker`}
		title={connectionLabel}
		onclick={() => (open = true)}
	>{@render line()}</button>
{/if}

<PhoneSheet {open} title="Connected to" marker="connectedWorkerSheet" initialFocus="[aria-checked='true']" onClose={closeSheet}>
	<p class="sub">The worker this phone connects through. Pick one to switch now.</p>
	{#if !loaded}
		<p class="empty" role="status"><LoaderCircle size={16} class="conn-spin" aria-hidden="true" />Loading workers</p>
	{:else}
		{#if loadError || !browserOnline}
			<div class="load-error">
				<p role="alert">Could not refresh worker status.{workers.length ? ' Showing the last known workers.' : ''}</p>
				<button type="button" class="retry" disabled={loading} onclick={() => { void load(); }}>{loading ? 'Checking…' : 'Try again'}</button>
			</div>
		{/if}
		{#if workers.length}
			<div class="phone-sheet-group" role="radiogroup" aria-label="Connected to">
				{#each workers as worker (worker.id)}
					<button type="button" class="phone-sheet-row" role="radio" aria-checked={worker.current} disabled={!!connecting} onclick={() => connect(worker)}>
						<span class="dot" class:off={loadError || !browserOnline || !worker.online} aria-hidden="true"></span>
						<span class="grow">
							<span class="wk-name">{worker.name}</span>
							<small>{loadError || !browserOnline ? 'Status unavailable' : worker.online ? 'Online' : 'Offline'} · {worker.running} running chat{worker.running === 1 ? '' : 's'}</small>
						</span>
						<span class="ck">{#if connecting === worker.id}<LoaderCircle size={18} class="conn-spin" aria-hidden="true" />{:else if worker.current}<Check size={18} aria-hidden="true" />{/if}</span>
					</button>
				{/each}
			</div>
		{:else if !loadError}
			<p class="empty">No workers found. Add a worker in Settings > Devices.</p>
		{/if}
	{/if}
	<div class="phone-sheet-group more">
		<button type="button" class="phone-sheet-row" aria-label={nativeManagement ? 'Open app Workers' : 'Manage workers'} disabled={!!connecting} onclick={manageWorkers}>
			<Settings size={18} strokeWidth={1.8} aria-hidden="true" />
			<span class="grow">{nativeManagement ? 'Open app Workers' : 'Manage workers'}
				{#if !nativeManagement}<small>Settings > Devices</small>{/if}</span>
		</button>
		{#if appSettingsRoute}
			<button type="button" class="phone-sheet-row" aria-label="App settings" aria-describedby="conn-app-settings" disabled={!!connecting} onclick={appSettings}>
				<Smartphone size={18} strokeWidth={1.8} aria-hidden="true" />
				<span class="grow">App settings
					<small id="conn-app-settings">{appSettingsRoute === 'workers' ? 'Via app Workers' : 'Account, sign out'}</small></span>
			</button>
		{/if}
	</div>
	<p class="note"><Info size={15} aria-hidden="true" />To move one chat, use Runs on in Setup, under the composer.</p>
</PhoneSheet>

<style>
	/* A 44px-tall tap target whose dot + name ride on the bar's second line
	   (text at the bottom, 7px above the bar's edge). */
	.conn-chip {
		/* Keeps its own width (up to 40% of the line); the chat trail after it
		   gives way first, so the worker name stays readable. */
		flex: 0 0 auto;
		min-width: 44px;
		max-width: 40%;
		/* 44px tall (a full tap target); the text rides on its bottom edge, so
		   the top 28px reach up beside the title line without moving it. */
		height: 44px;
		display: flex;
		align-items: flex-end;
		gap: 5px;
		padding: 0 2px 7px 0;
		border: 0;
		border-radius: 6px;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 11.5px;
		line-height: 16px;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
		transition: color 120ms ease;
	}
	/* In a chat: words over the title button, which takes the tap. */
	.conn-chip.plain { flex: 0 1 auto; max-width: 100%; height: auto; cursor: inherit; }
	.conn-chip:hover, .conn-chip[aria-expanded='true'] { color: var(--foreground); }
	.conn-chip:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	/* Centred on the 16px text line. */
	.conn-chip .dot { margin-bottom: 5px; }
	.conn-chip :global(.conn-spin) { flex: none; margin-bottom: 2.5px; color: var(--warning); }
	.conn-chip.busy b { color: var(--warning); }
	.conn-chip b { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
	.dot { display: inline-block; flex-shrink: 0; width: 6px; height: 6px; border-radius: 50%; background: var(--success, var(--primary)); }
	/* A hollow dot distinguishes unknown/offline without relying on color. */
	.dot.off { background: transparent; box-shadow: inset 0 0 0 1.5px var(--muted-foreground); }

	.sub { margin: 4px 8px 12px; font-size: 13px; line-height: 1.45; color: var(--muted-foreground); }
	.phone-sheet-row > .dot { margin: 0 6px; }
	.wk-name { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.phone-sheet-row[aria-checked='true'] .wk-name { font-weight: 600; }
	.ck { flex: none; display: grid; place-items: center; width: 22px; color: var(--primary); }
	.empty { display: flex; align-items: center; gap: 8px; margin: 0; padding: 14px 8px; font-size: 13px; color: var(--muted-foreground); }
	.more { margin-top: 16px; }
	.retry { min-height: 44px; padding: 0 14px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--card); color: var(--foreground); font: inherit; cursor: pointer; }
	.retry:active:not(:disabled) { background: var(--active-overlay); }
	.retry:disabled { cursor: progress; opacity: 0.6; }
	.retry:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.load-error { margin: 0 8px 12px; }
	.load-error p { margin: 0 0 8px; font-size: 13px; color: var(--muted-foreground); }
	.note { display: flex; align-items: flex-start; gap: 8px; margin: 14px 8px 2px; font-size: 12px; line-height: 1.5; color: var(--muted-foreground); }
	.note :global(svg) { flex: none; margin-top: 2px; }
	:global(.conn-spin) { animation: conn-spin 0.9s linear infinite; }
	@keyframes conn-spin { to { transform: rotate(360deg); } }
	@media (prefers-reduced-motion: reduce) {
		:global(.conn-spin) { animation: none; }
		.conn-chip { transition: none; }
	}
</style>
