<script lang="ts">
	/**
	 * WorkerSwitcher: which worker this phone is connected to, and the sheet that
	 * connects it to another (issue #1816). Its name is the first line of the
	 * menu, and a line on home while the connection has trouble (WorkerName);
	 * both open this sheet, and a tap on a worker there switches.
	 *
	 * The list is the app's (`worker-list` capability) joined with the page's own
	 * directory, which knows what each worker's chats are doing; a browser and an
	 * older app have the directory alone (worker-connection.ts). `notable` is what
	 * a chat's bar says, only when the connection is lost or is not to the worker
	 * this phone usually uses.
	 *
	 * It is always mounted, because the Android app hides its own worker bar while
	 * the page says it names the worker (native-shell.ts).
	 * This is never where a chat runs: moving one chat is "Runs on" in Setup.
	 *
	 * An owner updates the workers from here too: one row says the next step, and
	 * a worker says how its update stands. All of it is the update button's own
	 * state (update-control); worker-updates.ts puts it in the sheet's words.
	 */
	import { onMount, untrack } from 'svelte';
	import { Check, LoaderCircle, Plus, RefreshCw } from 'lucide-svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import StateLine from '$lib/components/ui/StateLine.svelte';
	import type { Install } from '$lib/api/installs';
	import { refreshWorkerPresence } from '$lib/stores/worker-presence';
	import { isBundledMobile, nativeCapability } from '$lib/api/runtime';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { activeSession, streamingSessions } from '$lib/stores/active-session';
	import { needsYou } from '$lib/stores/needs-you.svelte';
	import { dropHandedDrafts, handOverDrafts } from '$lib/stores/session/handed-drafts';
	import { pendingSendReason } from '$lib/stores/session/message-sender';
	import { isCallActiveFor, voiceCallState } from '$lib/services/voiceCall';
	import { addNativeWorker, announceWorkerBar, connectNativeWorker, HANGUP_WAIT_MS, hasShellBridge, leaveCall, watchNativeConnect, watchNativeWorkers, type NativeWorker } from '$lib/api/native-shell';
	import { updateControl } from '$lib/components/layout/sidebar/update-control.svelte';
	import UpdateChoices from './UpdateChoices.svelte';
	import { shieldTaps } from '$lib/components/ui/tap-shield';
	import { choicesTitle, updateLine, updateStep } from './worker-updates';
	import { connectionWorkers, mergeWorkers, switchRoute, workerKey, workerState, WORKER_SWITCH_CAPABILITY, type ConnectionWorker, type SwitchRoute } from './worker-connection';

	interface Props {
		/** Id of the connection in words, for the chat title this describes. */
		labelId?: string;
		isAdmin?: boolean;
		open?: boolean;
		/** Out: the connection in words ("Connected to <worker>"). */
		label?: string;
		/** Out: what a chat's bar says about it, or null when nothing is unusual. */
		notable?: string | null;
		/** Out: the worker's name for home and the menu, or null where there is nothing to switch. */
		name?: string | null;
		/** Out: what is wrong with it, beside the name. */
		trouble?: string | null;
	}
	let {
		labelId, isAdmin = false, open = $bindable(false), label = $bindable(''), notable = $bindable(null), name = $bindable(null), trouble = $bindable(null)
	}: Props = $props();

	const USUAL_KEY = 'ai-shuffle:usual-worker';
	/** The name as last shown, so the line is there from the first paint. */
	const NAME_KEY = 'ai-shuffle:worker-name';
	const STATUS_REFRESH_MS = 15000;
	const STATUS_TIMEOUT_MS = 5000;
	/** An app that does not answer at all, and a switch that began but never left this page. */
	const ANSWER_MS = 5000;
	const CONNECT_MS = 30000;
	const SEND_CHECK_MS = 100;

	let installs = $state<Install[]>([]);
	let appWorkers = $state.raw<NativeWorker[] | null>(null);
	let loaded = $state(false);
	let loading = $state(false);
	let loadError = $state(false);
	let browserOnline = $state(true);
	/** The row that was tapped, by `workerKey`, and the name it had then. */
	let connecting = $state.raw<{ key: string; name: string } | null>(null);
	let refused = $state.raw<{ key: string; reason: string } | null>(null);
	/** What the app was asked and has not settled. Any other answer is a late one. */
	let asked: ConnectionWorker | null = null;
	/** Another worker's page was asked for: this one closes unless that fails. */
	let leaving = false;
	/** The pick that has not gone yet: it waits for a message on its way out, then for a call to end. */
	let picked = $state.raw<{ worker: ConnectionWorker; route: Exclude<SwitchRoute, { kind: 'current' | 'unavailable' }> } | null>(null);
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
		// Hidden on its way out: the copy is what is unsent now. Shown again: it stayed.
		const visibility = () => {
			if (document.visibilityState === 'visible') dropHandedDrafts();
			else if (leaving) handOver();
			refresh();
		};
		// Back from the other worker's page: this one is connected again.
		const shown = (event: PageTransitionEvent) => { if (event.persisted) stopConnecting(); };
		const timer = setInterval(refresh, STATUS_REFRESH_MS);
		const stopList = watchNativeWorkers((list) => (appWorkers = list));
		const stopConnect = watchNativeConnect(({ worker, state, message }) => {
			if (!asked || asked.appId !== worker) return;
			if (state === 'refused') refuse(asked, message);
			else wait(asked, CONNECT_MS);
		});
		window.addEventListener('online', online);
		window.addEventListener('offline', offline);
		window.addEventListener('pageshow', shown);
		document.addEventListener('visibilitychange', visibility);
		return () => {
			mounted = false;
			picked = null;
			clearInterval(timer);
			clearTimeout(connectTimer);
			clearTimeout(statusTimer);
			statusRequest?.abort();
			stopList();
			stopConnect();
			window.removeEventListener('online', online);
			window.removeEventListener('offline', offline);
			window.removeEventListener('pageshow', shown);
			document.removeEventListener('visibilitychange', visibility);
		};
	});

	// The app hides its own worker-name bar while this page names the worker.
	const inApp = hasShellBridge();
	$effect(() => {
		announceWorkerBar(true);
		return () => { announceWorkerBar(false); };
	});

	const streaming = $derived(new Set([...$streamingSessions.keys()]));
	const waiting = $derived(new Set(needsYou.ids));
	const lost = $derived(loadError || !browserOnline);
	// Only this worker's fresh request result is evidence of the phone's connection.
	const currentReachable = $derived(lost ? false : loaded ? true : undefined);
	const directory = $derived.by(() => {
		const rows = connectionWorkers(installs, $sessions, streaming, currentReachable, waiting);
		// Without this worker nobody knows how the others stand.
		return lost ? rows.map((w) => (w.current ? w : { ...w, online: null, needs: 0, running: 0 })) : rows;
	});
	const workers = $derived(mergeWorkers(directory, appWorkers, currentReachable));
	const current = $derived(workers.find((w) => w.current) ?? null);
	const currentName = $derived(current?.name ?? (loaded ? 'this worker' : '…'));
	const currentOnline = $derived(currentReachable === true && current?.online === true);
	const connectionLabel = $derived(
		lost ? `Connection to ${currentName} lost`
			: !loaded ? 'Checking worker connection'
			: !current ? 'Worker connection unknown'
			: currentOnline ? `Connected to ${currentName}`
			: `${currentName} is offline`
	);
	// The first worker this phone connected through is its usual one.
	let usual = $state<string | null>(null);
	$effect(() => {
		const id = directory.find((w) => w.current)?.id;
		if (!id || untrack(() => usual)) return;
		usual = remembered(USUAL_KEY) ?? id;
		remember(USUAL_KEY, usual);
	});
	function remembered(key: string): string | null {
		try { return localStorage.getItem(key); } catch { return null; }
	}
	function remember(key: string, value: string | null) {
		try {
			if (value) localStorage.setItem(key, value);
			else localStorage.removeItem(key);
		} catch { /* Only the first paint is poorer for it. */ }
	}

	const connectingName = $derived(connecting?.name ?? null);
	const lastName = remembered(NAME_KEY);
	// --- updates -----------------------------------------------------------------
	/** Null for anyone who may not update: not the owner, updates off, an agent preview. */
	const updates = $derived(isAdmin && updateControl.current?.allowed ? updateControl.current : null);
	const step = $derived(updates && updateStep(updates, workers));
	const choosing = $derived(!!updates?.panel);
	// The second tap of a double tap must not press what the first one put under the
	// finger: another page's rows, a restart where a download was, or the same
	// choices for other workers.
	let shown = '';
	$effect(() => {
		const page = !open ? '' : updates?.panel?.kind ?? (step?.restarts ? 'restart' : '');
		const now = `${page} ${page && updates?.notSent}`.trim();
		if (now !== shown) shieldTaps(!!page);
		shown = now;
	});
	$effect(() => {
		const control = updateControl.current;
		const watching = open && isAdmin;
		if (!control) return;
		untrack(() => control.watch(watching));
		return () => untrack(() => control.watch(false));
	});

	/** One worker in a browser leaves nothing to switch and nothing to add, unless it can be updated. */
	const switchable = $derived(inApp || workers.length > 1 || !!updates);
	$effect(() => {
		label = connectingName ? `Connecting to ${connectingName}` : connectionLabel;
		notable = connectingName ? `Connecting to ${connectingName}`
			: lost ? `${current?.name ?? 'Worker'} out of reach`
			: !loaded ? null
			: !currentOnline ? `${currentName} is offline`
			: usual && current && directory.find((w) => w.current)?.id !== usual ? `On ${currentName}`
			: null;
		trouble = connectingName ? 'connecting' : lost ? 'out of reach' : loaded && !currentOnline ? 'offline' : null;
		name = connectingName ?? (current
			? (switchable || trouble ? current.name : null)
			: lastName ?? (inApp || trouble ? 'Worker' : null));
	});
	$effect(() => { if (loaded && current && !lost) remember(NAME_KEY, switchable ? current.name : null); });

	// However it was opened, the list is fresh.
	$effect(() => {
		if (open) untrack(() => void load());
	});

	function closeSheet() {
		open = false;
		refused = null;
		if (picked) stopConnecting();
	}

	// --- switching ---------------------------------------------------------------
	function wait(worker: ConnectionWorker, ms: number, over = () => refuse(worker, '')) {
		refused = null;
		connecting = { key: workerKey(worker), name: worker.name };
		clearTimeout(connectTimer);
		connectTimer = setTimeout(over, ms);
	}
	function stopConnecting() {
		clearTimeout(connectTimer);
		connecting = null;
		asked = null;
		leaving = false;
		picked = null;
		dropHandedDrafts();
	}
	/** Back to the list, with the reason on the row that was tapped. */
	function refuse(worker: ConnectionWorker, reason: string) {
		stopConnecting();
		refused = { key: workerKey(worker), reason: reason || `Could not connect to ${worker.name}` };
		open = true;
	}

	function connect(worker: ConnectionWorker) {
		if (connecting && !picked) return;
		// Until it has gone, a pick is replaced by the next one, or by staying here.
		stopConnecting();
		const route = switchRoute(worker, {
			inApp: isBundledMobile(),
			canSwitch: nativeCapability(WORKER_SWITCH_CAPABILITY),
			pageUrl: window.location.href
		});
		if (route.kind === 'current') return closeSheet();
		if (route.kind === 'unavailable') return refuse(worker, route.reason);
		picked = { worker, route };
		leave();
	}

	function leave() {
		if (!picked) return;
		const { worker } = picked;
		// Its words are in no draft until it is sent or put back (a refused send does that before
		// the next check). The waits before a send are bounded; a request under way may have arrived.
		if (pendingSendReason()) return wait(worker, SEND_CHECK_MS, leave);
		if (!leaveCall(`Connecting to ${worker.name} ends the current voice call. Continue?`, go)) stopConnecting();
		// Counted from the answer: the question can stay open for as long as it likes.
		else if (picked) wait(worker, HANGUP_WAIT_MS + ANSWER_MS);
	}

	/** The app closes this page for the next worker's, unless a voice call keeps it. */
	function handOver() {
		if (isCallActiveFor($voiceCallState.sessionId)) dropHandedDrafts();
		else handOverDrafts($activeSession);
	}

	/** With the pick as it is now: a hangup takes a moment, and the person may have stayed. */
	function go() {
		if (!picked) return;
		// A message sent while the call ended is waited for as well.
		if (pendingSendReason()) return leave();
		const { worker, route } = picked;
		picked = null;
		leaving = true;
		handOver();
		if (route.kind === 'native') {
			// The app answers at once. Another worker's page takes as long as it takes.
			wait(worker, ANSWER_MS);
			asked = worker;
			if (!connectNativeWorker(route.id)) refuse(worker, '');
			return;
		}
		// An app without the list says itself why it stayed, and tells the page nothing.
		if (route.kind === 'app') wait(worker, ANSWER_MS, stopConnecting);
		else wait(worker, CONNECT_MS);
		window.location.assign(route.url);
	}

	function addWorker() {
		closeSheet();
		addNativeWorker();
	}
</script>

<span class="sr-only" id={labelId}>{label}</span>

<PhoneSheet {open} title={updates && choosing ? choicesTitle(updates) : 'Workers'} marker="connectedWorkerSheet" initialFocus="[aria-checked='true']"
	onBack={choosing ? updates?.closePanel : undefined} onClose={closeSheet}>
	{#if updates && choosing}
		<UpdateChoices {updates} {workers} />
	{:else}
	{#if !loaded && !workers.length}
		<p class="empty" role="status"><LoaderCircle size={16} class="conn-spin" aria-hidden="true" />Loading workers</p>
	{:else}
		{#if lost}
			<div class="load-error">
				<p role="alert">{current?.name ?? 'This worker'} is out of reach.</p>
				<button type="button" class="retry" disabled={loading} onclick={() => { void load(); }}>{loading ? 'Checking…' : 'Try again'}</button>
			</div>
		{/if}
		<!-- A row's own content is only its name to a screen reader: the refusal is announced from here. -->
		{#if refused}<p class="sr-only" role="alert">{refused.reason}</p>{/if}
		{#if workers.length}
			<div class="workers" class:switching={!!connecting} role="radiogroup" aria-label="Connected to">
				{#each workers as worker (workerKey(worker))}
					{@const going = connecting?.key === workerKey(worker)}
					{@const state = going ? { line: 'working' as const, text: 'Connecting' } : workerState(worker)}
					{@const update = updates && !going ? updateLine(updates, worker) : ''}
					{@const reason = refused?.key === workerKey(worker) ? refused.reason : null}
					<button type="button" class="phone-sheet-row wk" class:going class:off={worker.online === false && !going} data-worker={worker.id}
						role="radio" aria-checked={worker.current} aria-disabled={!!connecting && !picked} onclick={() => connect(worker)}>
						<span class="wk-line">{#if state.line}<StateLine state={state.line} width={28} height={16} />{/if}</span>
						<span class="wk-text">
							<span class="wk-who"><span class="wk-name">{worker.name}</span>{#if worker.current}<Check size={18} strokeWidth={2.2} aria-hidden="true" />{/if}</span>
							<span class="wk-state" data-state={state.line}>{state.text}</span>
							{#if update}<span class="wk-update">{update}</span>{/if}
							{#if reason}<span class="wk-reason">{reason}</span>{/if}
						</span>
					</button>
				{/each}
			</div>
		{:else if !lost}
			<p class="empty">No workers found.</p>
		{/if}
	{/if}
	{#if step && (!lost || step.busy)}
		<button type="button" class="phone-sheet-row wk step" class:next={step.next} aria-disabled={!step.run || !!connecting} aria-busy={step.busy} aria-haspopup={step.opens ? 'dialog' : undefined}
			onclick={() => { if (!connecting) step.run?.(); }}>
			<span class="wk-line">{#if step.busy}<StateLine state="working" width={28} height={16} />{:else}<RefreshCw size={20} strokeWidth={1.8} aria-hidden="true" />{/if}</span>
			<span class="grow">{step.label}{#if step.note}<small>{step.note}</small>{/if}{#if step.scope}<small>{step.scope}</small>{/if}</span>
		</button>
		<p class="sr-only" role="status">{step.said}</p>
	{/if}
	{#if inApp}
		<button type="button" class="phone-sheet-row wk add" disabled={!!connecting} onclick={addWorker}>
			<span class="wk-line"><Plus size={20} strokeWidth={1.8} aria-hidden="true" /></span>Add worker
		</button>
	{/if}
	{/if}
</PhoneSheet>

<style>
	/* The rows are the chat list's: the state line, then the name. */
	.wk { gap: 14px; min-height: 56px; }
	.wk-line { flex: none; display: grid; place-items: center start; width: 28px; }
	/* The state goes under the name when the two do not fit side by side. */
	.wk-text { display: flex; flex: 1; flex-wrap: wrap; align-items: baseline; gap: 0 14px; min-width: 0; }
	.wk-who { display: flex; flex: 1 0 auto; align-items: center; gap: 8px; max-width: 100%; }
	.wk-who :global(svg) { flex: none; }
	.wk-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.wk[aria-checked='true'] .wk-name { font-weight: 600; }
	.wk-state { flex: none; font-size: 15px; color: var(--muted-foreground); font-variant-numeric: tabular-nums; }
	.wk-state[data-state='needs'] { color: color-mix(in oklab, var(--warning) 62%, var(--foreground)); }
	.wk-reason { flex: 1 0 100%; font-size: 15px; line-height: 20px; color: var(--destructive); overflow-wrap: anywhere; }
	.wk-update { flex: 1 0 100%; font-size: 15px; line-height: 20px; color: var(--muted-foreground); overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
	.off .wk-name { color: var(--muted-foreground); }
	.add, .step { color: var(--muted-foreground); }
	/* An update to take is worth a look; looking for one is not. */
	.step.next { color: var(--foreground); }
	.workers .wk { transition: opacity var(--dur-quick) ease; }
	/* One worker is on its way: the rest step back. */
	.switching .wk:not(.going) { opacity: 0.3; }

	.empty { display: flex; align-items: center; gap: 8px; margin: 0; padding: 14px 0; font-size: 17px; color: var(--muted-foreground); }
	.load-error { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 0 0 4px; }
	.load-error p { margin: 0; font-size: 15px; color: var(--muted-foreground); }
	.retry { flex: none; min-height: 44px; padding: 0; border: 0; background: none; color: var(--foreground); font: inherit; font-size: 15px; font-weight: 600; cursor: pointer; }
	.retry:disabled { cursor: progress; opacity: 0.6; }
	.retry:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 10px; }
	:global(.conn-spin) { animation: conn-spin 0.9s linear infinite; }
	@keyframes conn-spin { to { transform: rotate(360deg); } }
	@media (prefers-reduced-motion: reduce) {
		:global(.conn-spin) { animation: none; }
		.workers .wk { transition: none; }
	}
</style>
