<script lang="ts">
	import { onMount, untrack } from 'svelte';
	import { Download, RefreshCw, LoaderCircle, CircleAlert } from 'lucide-svelte';
	import { api, getErrorMessage } from '$lib/api/client';
	import { auth } from '$lib/stores/auth.svelte';
	import { notify } from '$lib/stores/notifications';
	import { resourceSync } from '$lib/services/resource-sync';
	import NotificationSlot from '$lib/components/NotificationSlot.svelte';
	import { DOCK_ORDER } from '$lib/stores/notification-dock.svelte';
	import { DATA_KEPT, INSTALLER_ACTION, INSTALLER_RECOMMENDED, INSTALLER_URL } from '$lib/components/settings/pages/update-remedy';
	import {
		STOP_STOPS_IT, blockerView, notSent, offerDescribesStaged, operationOutcome, outcomeView, receiptRows, receiptText, refusedWorkers, waitingSummary, waitingView,
		type BlockerView
	} from '$lib/components/settings/pages/update-waiting';
	import { providerLine, providerNames, providerText } from '$lib/components/settings/pages/update-providers';
	import { CHECK_ANSWER_MS, CHECK_TIMEOUT_MS } from '$lib/components/settings/pages/update-check';
	import { checkEnded, checkResult, list, resultText, resultTrouble, checkedAt, refusedCheck, type SentCheck } from './update-check-result';
	import { alongsideText, reached, shownTargets, type Targets } from './update-reach';
	import { updateControl, type BusyGroup, type Panel, type Receipt, type Role, type Snapshot, type UpdateControl, type Worker } from './update-control.svelte';

	/** States in which the restart is held or already requested. */
	const RESTART_WAITS = new Set(['blocked', 'waiting_for_idle', 'stopping', 'queued']);
	// Older container supervisors leave "Application update is running." on an
	// idle status after an install; a message like that does not fit idle.
	const IN_PROGRESS = /\b(?:update is running|checking|downloading|building|preparing|installing)\b/i;
	/** `canCheck` tells the host whether a manual "Check for updates" entry
	 *  makes sense right now: updates are allowed and this is not an agent
	 *  preview. The button itself only appears once there is something to show.
	 *  `onOpen`: the phone, where a finger has no hover to read first. The button
	 *  is a signal there and opens the Workers sheet, which shows the state and
	 *  its choices (update-control). */
	let { canCheck = $bindable(false), bar = false, panelBounds = null, onOpen }: {
		canCheck?: boolean; bar?: boolean; panelBounds?: HTMLElement | null; onOpen?: () => void
	} = $props();
	const iconSize = $derived(bar ? 18 : 16);
	const iconStroke = $derived(bar ? 1.75 : 1.85);
	const tooltipId = $props.id();
	const completionKey = 'application-update-completed';
	// Poll quickly only while something is moving: a request just sent, a
	// download, or an install being verified. Otherwise the button only has to
	// notice a new update, and a hidden window does not poll at all.
	const FAST_POLL_MS = 2000;
	const IDLE_POLL_MS = 60_000;
	// The desktop updater picks a request up on its next 30 s report.
	const REQUEST_WATCH_MS = 45_000;
	// A completion older than this is history: a fresh browser must not pop it.
	const CELEBRATE_WINDOW_S = 10 * 60;
	let snapshot = $state<Snapshot | null>(null);
	let pending = $state(false);
	// A request was accepted, but no status read since shows it yet: stay busy
	// instead of offering the same action again for a moment.
	let unconfirmed = $state(false);
	// The completion moment is for provider updates, not for the last recorded install.
	let providersDone = $state(false);
	let confirmSeq = 0;
	let requested = $state('');
	let installRequested = $state(false);
	let requestError = $state('');
	let receipt = $state('');
	// The receipt only repeats the server's held text: it is history once the restart is ready.
	let receiptHeld = $state(false);
	let wasReady = false;
	let celebration = $state<'none' | 'complete' | 'leaving'>('none');
	// A finished update that left some workers behind, until the owner closes it.
	let partialShown = $state('');
	// An accepted stop / when-idle request, held until a snapshot read AFTER it
	// lands: the snapshot polled before still says "blocked" and must not
	// re-enable Stop (a second stop request). lockSeq is the action it belongs to.
	let optimistic = $state<'stopping' | 'waiting_for_idle' | 'queued' | null>(null);
	let actionSeq = 0;
	let lockSeq = 0;
	// Server clock minus this client's, from the snapshot's server_time.
	let skew = $state(0);
	// Reasons workers gave for refusing the last request, by device id.
	let refusals = $state<Record<string, string>>({});
	let tipOpen = $state(false);
	let tipPosition = $state({ left: 0, width: 0, edge: 0, height: 0, above: true });
	let tipEl = $state<HTMLDivElement | null>(null);
	let tipHovered = false;
	let buttonHovered = false;
	let tipTransit: { from: HTMLElement; toward: HTMLElement } | null = null;
	let panel = $state<Panel | null>(null);
	let buttonEl = $state<HTMLButtonElement | null>(null);
	const panelId = `${tooltipId}-panel`;
	let acknowledged = '';
	let watched = '';
	let active = false;
	let reading = false;
	// Asked for during a read that may have been answered before the action or change it is about.
	let reread = false;
	let finishTimer: ReturnType<typeof setTimeout> | undefined;
	let hideTimer: ReturnType<typeof setTimeout> | undefined;
	let pollTimer: ReturnType<typeof setTimeout> | undefined;
	let watchUntil = 0;
	// A manual check reports its outcome once, after every worker it asked has
	// answered (the same rule as Settings > Updates): an offered update shows the
	// button, and nothing found says so instead of leaving the user guessing.
	let manualCheckAt = $state(0);
	// Workers seen queued or checking since the request.
	let checkSeen = new Set<string>();
	// A worker picks a check up within seconds; never call a check finished sooner.
	const MANUAL_CHECK_SETTLE_MS = 5000;
	const STILL_CHECKING = 'Still checking. The update button appears here if an update is found.';
	// The phone's Workers sheet, while open, shows the answer itself.
	let sheetOpen = false;
	let checkedBefore = new Map<string, number | null>();
	let sentCheck: SentCheck = { before: checkedBefore, refused: new Map(), seen: checkSeen };
	let answered = $state(false);
	let restartNotSent = $state('');
	const operation = $derived(snapshot?.operation);
	// The aggregate outcome first, the legacy phase only for an older server (#344).
	const outcomeInfo = $derived(operation ? outcomeView(operation) : null);
	const waiting = $derived(outcomeInfo?.outcome === 'waiting' || installRequested);
	const celebrating = $derived(celebration !== 'none');
	// The worker classifies (app/core/update_workers.py classify()); the copy
	// below only covers a snapshot without roles.
	const offers = $derived(offeredUpdates(snapshot));
	const rows = $derived(snapshot?.workers.map(worker => withNotice(worker, worker.role && typeof worker.label === 'string'
		? { role: worker.role, label: worker.label } : classify(worker, snapshot!.update_all_workers, offers))) ?? []);
	// A Docker worker told ahead that a coming update needs a newer image (#1821).
	function withNotice(worker: Worker, row: { role: Role; label: string }) {
		// A just-accepted stop or schedule shows at once on the workers it held.
		const own = optimistic && worker.install_state === 'blocked' && row.role === 'staged'
			? { ...worker, install_state: optimistic, stop_result: null,
				wait_reason: optimistic === 'stopping' ? 'stopping_work' : optimistic === 'queued' ? 'updater_acknowledgement' : 'running_work' }
			: worker;
		// server_time is this worker's clock; a peer's epochs come from its own.
		const wait = waitingView(own, worker.is_self ? { skewSeconds: skew } : {});
		// The launcher's reason is technical; the installer panel shows it as detail.
		if (worker.remedy === 'installer') return { worker, role: row.role, label: 'Needs the latest installer', wait };
		// What a staged restart waits for says more than "Staged"; plain ready, and a
		// retained download the server already labels ("Check for updates before restarting"), keep the worker's label.
		const label = wait && wait.state !== 'ready' && wait.reason !== 'updater_idle' ? wait.title : row.label;
		return { worker, role: row.role, wait, label: worker.notice && worker.phase !== 'image-required' ? `${label}; a coming update needs a newer Docker image` : label };
	}
	const targets = $derived(rows.filter(row => row.role !== 'excluded'));
	// Claude Code and Antigravity updates on the workers in scope. They need no restart, but a
	// restart would end one still running on that worker, so a staged worker's own come first.
	const providerRows = $derived(rows.flatMap(row => row.worker.online && (snapshot!.update_all_workers || row.worker.is_self !== false)
		? (row.worker.providers ?? []).map(item => ({ worker: row.worker, item, staged: row.role === 'staged' })) : []));
	const inState = (...states: string[]) => providerRows.filter(row => states.includes(row.item.state));
	const providersFound = $derived(inState('available'));
	const providersFailed = $derived(inState('failed'));
	const providersUpdating = $derived(inState('updating'));
	const ownProviders = $derived(inState('available', 'updating').filter(row => row.staged));
	const providerNote = $derived(ownProviders.length
		? `Restart waits for the ${providerNames(ownProviders.map(row => row.item))} update${snapshot?.update_all_workers ? ` on ${[...new Set(ownProviders.map(row => row.worker.device_name))].join(', ')}` : ''}.` : '');
	const answer = $derived(answered ? checkResult(rows.filter(row => snapshot!.update_all_workers || row.worker.is_self !== false), sentCheck) : null);
	// Restarts held by running work, scheduled for when it ends, being stopped, or requested.
	// Staged workers only: a newer offer elsewhere is never hidden behind the waiting panel.
	const restartWaits = $derived(targets.flatMap(row => row.role === 'staged' && row.wait && RESTART_WAITS.has(row.wait.state) ? [{ worker: row.worker, view: row.wait }] : []));
	const stopping = $derived(restartWaits.some(w => w.view.state === 'stopping'));
	const restartQueued = $derived(restartWaits.some(w => w.view.state === 'queued'));
	const blocked = $derived(restartWaits.some(w => w.view.state === 'blocked'));
	// A worker waiting to restart until its running work ends ("Restart when work finishes").
	const deferred = $derived(restartWaits.some(w => w.view.state === 'waiting_for_idle') || !!snapshot?.workers.some(w => w.deferred));
	// A stop or restart request is in flight: never send a second one.
	const restartLocked = $derived(stopping || restartQueued || !!optimistic);
	const named = $derived(restartWaits.length > 1 || !!snapshot?.update_all_workers);
	// A retained download on an idle updater: not installable until a check reads the feed again.
	// The server includes it (role available, "Check for updates before restarting"); an older
	// server that still excludes it shows no button for it, as before.
	const checkRows = $derived(targets.filter(row => row.wait?.reason === 'updater_idle'));
	const retainedIdle = $derived(checkRows.length > 0);
	const plan = $derived(snapshot?.plan ?? null);
	const downloading = $derived(targets.some(row => row.role === 'preparing'));
	// There is nothing to download for a retained download on an idle updater: its action is a check.
	const available = $derived(targets.some(row => row.role === 'available' && row.wait?.reason !== 'updater_idle'));
	// Something must still be prepared before any restart, on this worker or another: the
	// server refuses a restart until then, so the click prepares it rather than ask about running work.
	const canPrepare = $derived(available || ownProviders.some(row => row.item.state === 'available'));
	const prepareFirst = $derived(blocked && !deferred && !restartLocked && !pending && canPrepare);
	const preparing = $derived(available || downloading || ownProviders.length > 0);
	const staged = $derived(targets.filter(row => row.role === 'staged').length);
	const unknown = $derived(targets.filter(row => row.role === 'unknown'));
	// Included workers whose update only the latest installer can finish
	// (app/core/update_workers.py remedy()). Clicking opens the download panel.
	const installer = $derived(targets.filter(row => row.worker.remedy === 'installer'));
	const dataKept = $derived(installer.length > 0 && installer.every(row => row.worker.data_kept));
	// The Workers sheet lists every worker, so it also helps a desktop the update leaves out because it cannot update itself.
	const needInstaller = $derived(rows.filter(row => row.worker.remedy === 'installer' && row.worker.online && row.worker.allow_updates !== false
		&& (!!snapshot?.update_all_workers || row.worker.is_self !== false)));
	// Included desktops whose in-app updates work but whose launcher only the latest installer
	// updates (installer_recommended). Said in the tooltip; never makes the button appear by itself.
	const recommended = $derived(targets.filter(row => row.worker.installer_recommended === true && row.worker.remedy !== 'installer'));
	const installerMessage = $derived(installer.length
		? `${installer.length > 1 || snapshot?.update_all_workers ? `${installer.map(row => row.worker.device_name).join(', ')}: ` : ''}This update cannot finish inside the app. ${INSTALLER_ACTION} to finish it.${dataKept ? ` ${DATA_KEPT}` : ''}` : '');
	// Restart is offered only once EVERY included worker is staged, never on the first one.
	// The server's plan decides when it sends one; a retained download on an idle updater
	// anywhere in scope always holds the restart until a check reads the feed again (#361).
	const ready = $derived((typeof plan?.ready === 'boolean' ? plan.ready : staged > 0 && !downloading && !available && !unknown.length) && !retainedIdle && !ownProviders.length);
	// The next click is a check, not an install: a staged worker waits for one that must check first.
	// The server holds the restart for a check (#361), even when the worker that must check is too
	// old to say so; unknown workers hold it for their own reason ("Restart waits for …").
	const checkHeld = $derived(retainedIdle || (staged > 0 && !unknown.length && plan?.action === 'check' && plan.ready === false));
	const checkFirst = $derived(!ready && !available && !downloading && checkHeld);
	// A worker whose first status read is still on its way is not a problem to report.
	const unreadable = $derived(unknown.filter(row => !row.worker.reading));
	const waitedFor = $derived(unreadable.map(row => `${row.worker.device_name} (${row.label})`).join(', '));
	// A restart already scheduled on a worker goes ahead by itself: only a new request is held.
	const held = $derived(staged > 0 && !downloading && !available && waitedFor
		? deferred ? `The scheduled restart still happens when its work finishes. Restarting sooner waits for ${waitedFor}.` : `Restart waits for ${waitedFor}.` : '');
	// Release notes travel in the signed manifest and describe the offered version.
	// A staged build that differs from that offer never wears its name or notes.
	const offered = $derived(targets.find(row => row.role !== 'unknown' && !!row.worker.notes?.trim()
		&& (row.role !== 'staged' || offerDescribesStaged(row.worker)))?.worker);
	// Refused: the restart never started on those workers, so never "startup could not be confirmed".
	const operationError = $derived(outcomeInfo?.outcome === 'refused' || outcomeInfo?.outcome === 'failed' ? outcomeInfo.detail : '');
	const partialNote = $derived(outcomeInfo?.outcome === 'partial' && operation && partialShown === operation.id ? outcomeInfo.detail : '');
	// The workers this update is for, by name when the others are already up to date.
	const behind = $derived(new Set([...targets.map(row => row.worker.device_name), ...inState('available', 'failed', 'updating').map(row => row.worker.device_name)]));
	// A failed provider update is reported once nothing else is left to do; it never hides a restart.
	const providerError = $derived(providersFailed.length && !ready && !available && !downloading && !providersFound.length && !providersUpdating.length
		? providersFailed.map(({ worker, item }) => `${behind.size > 1 ? `${worker.device_name}: ` : ''}${providerLine(item).replace(/\.$/, '')}.`).join(' ') : '');
	const error = $derived(requestError || operationError || installerMessage || targets.find(row => row.worker.error)?.worker.error || held || providerError);
	// "Allow updates" covers AI Shuffle itself; provider updates have their own switch in Settings > Providers.
	const visible = $derived(!!snapshot && (providersFound.length > 0 || providersFailed.length > 0 || providersUpdating.length > 0 || celebrating
		|| (snapshot.allow_updates && (waiting || ready || available || downloading || restartWaits.length > 0 || checkFirst || !!partialNote || !!error
			// The sheet says how the last request ended; on home that alone is no signal.
			|| (!!receipt && !onOpen)))));
	// Only provider updates are running: a restart or download elsewhere stays available.
	const updatingProviders = $derived(providersUpdating.length > 0 && !ready && !available && !downloading && !providersFound.length);
	const busy = $derived(pending || unconfirmed || downloading || waiting || celebrating || restartLocked || updatingProviders);
	// A manual check is held only by a restart in flight. A worker that is downloading
	// declines the check itself; every other worker still reads its feed.
	const checkBlocked = $derived(pending || waiting || celebrating || restartLocked);
	const providerNamesFound = $derived(providerNames((providersFound.length ? providersFound : providersFailed).map(row => row.item)));
	const providerAction = $derived(providersFound.length ? `Update ${providerNamesFound}` : providersFailed.length ? `Retry ${providerNamesFound} update` : '');
	const action = $derived(ready ? 'Update and restart' : available ? 'Download update' : checkFirst ? 'Check for updates' : providerAction || 'Check for updates');
	const nameOf = (w: Worker) => w.device_name;
	const stagedWorkers = $derived(targets.filter(row => row.role === 'staged').map(row => row.worker));
	/** Provider updates that go along with the restart, on other workers: those do not restart. */
	const alsoUpdates = $derived(alongsideText(rows, !!snapshot?.update_all_workers, nameOf));
	const involved = $derived(ready ? new Set(stagedWorkers.map(nameOf)) : behind);
	const scope = $derived(!snapshot?.update_all_workers ? 'Current worker'
		: involved.size && involved.size < rows.filter(row => row.worker.online).length ? [...involved].join(', ') : 'All online workers');
	const UP_TO_DATE = new Set(['Already up to date', 'No update offered']);
	const isCurrent = (row: (typeof rows)[number]) => row.role === 'excluded' && UP_TO_DATE.has(row.label) && !row.worker.providers?.length;
	const current = $derived(rows.filter(isCurrent));
	const showOperation = $derived(!!operation && (waiting || (celebrating && !providersDone) || !!operationError || !!partialNote));
	const reports = $derived(showOperation
		? operation!.workers.map(w => `${w.device_name}: ${w.message}`).join('; ')
		: rows.map(row => `${row.worker.device_name}: ${[row.label, ...(row.worker.providers ?? []).map(providerLine)].join(', ')}`).join('; '));
	// A desktop's first start after an update can take minutes before its window returns; never look hung.
	const FIRST_START_NOTE = 'Starting the new version can take a few minutes.';
	// Only the workers that needed the update restart: name them when that is not everyone.
	// Until the server's record of this install arrives, those are the staged ones.
	const restarting = $derived(outcomeInfo?.outcome === 'waiting' ? operation!.workers.filter(w => w.status !== 'skipped') : stagedWorkers);
	const startingUp = $derived(snapshot?.update_all_workers && rows.some(({ worker }) => worker.online && !restarting.some(w => w.device_id === worker.device_id))
		? restarting.map(w => w.device_name).join(', ') : '');
	const headline = $derived(celebrating ? 'Update complete' : waiting ? `Waiting ${startingUp ? `for ${startingUp}` : 'on all workers'} to finish startup`
		: stopping ? 'Stopping running work…' : restartQueued ? 'Restart requested' : deferred ? 'Restarts when work finishes'
		: operationError ? outcomeInfo!.headline : error ? 'Update needs attention' : prepareFirst ? action : blocked ? 'Ready; waiting for running work'
		: partialNote ? outcomeInfo!.headline : updatingProviders && !pending ? `Updating ${providerNames(providersUpdating.map(row => row.item))}…` : busy ? 'Preparing updates…' : action);
	// Name who must check first once another worker already waits staged for it.
	const checkWhy = $derived(staged > 0
		? `Restart waits for an update check${checkRows.length ? ` on ${checkRows.map(row => row.worker.device_name).join(', ')}` : ''}.`
		: 'Previous download retained; the updater is idle.');
	const checkText = $derived(`${checkWhy} Click to check for updates.`);
	const progressNote = $derived(targets.length > 1 ? ` ${staged} of ${targets.length} staged.` : '');
	const waitText = $derived(restartWaits.map(w => `${named ? `${w.worker.device_name}: ` : ''}${waitingSummary(w.view)}`).join(' '));
	const providerSummary = $derived(providersFound.map(({ item }) => item).filter((item, i, all) => all.findIndex(other => other.provider === item.provider) === i)
		.map(item => `${item.name} ${item.latest_version}`).join(' and '));
	const summary = $derived(error || (prepareFirst ? (available ? '' : `${providerNote} Click to update it.`) : waitText) || (updatingProviders && !pending ? headline : busy ? `Preparing updates…${progressNote}`
		: ready ? `Update ready. Click to install and restart.${alsoUpdates ? ` ${alsoUpdates}.` : ''}` : partialNote || (checkFirst ? checkText
		: available ? `Update available. Click to download.${providerSummary ? ` Also updates to ${providerSummary}.` : ''}` : providerSummary ? `${providerSummary} available. Click to update.` : 'Update available. Click to download.')));
	// Workers a still-running install will not restart, named while the rest finish.
	const refusedNote = $derived(waiting && outcomeInfo?.outcome === 'waiting' ? outcomeInfo.detail : '');
	const status = $derived(waiting ? `${headline}. ${FIRST_START_NOTE} ${reports}${refusedNote ? ` ${refusedNote}` : ''}` : celebrating ? `${headline}. ${reports}` : `${scope}: ${summary}${receipt ? ` Last request: ${receipt}.` : ''} ${reports}`);
	const panelLabel = $derived(blocked ? 'Work is still running' : stopping ? 'Stopping running work' : restartQueued ? 'Restart requested' : 'Restart scheduled');
	// The controls that fit any waiting worker; stop and restart stay visible but disabled while one is in flight.
	// A worker that must check first holds the restart: stop and restart would not be sent (#361).
	// So does one whose state is unknown (a failed check, a refusal, no answer): a new check is the way on.
	const restartHeld = $derived(checkHeld || (staged > 0 && !preparing && unknown.length > 0));
	const holdNote = $derived(checkHeld ? `${checkWhy} Restart controls return once every worker is staged.`
		: deferred && held ? held : `${held || 'Checking worker status…'} Restart controls return once every worker has answered.`);
	// Nothing restarts while a worker still has something to download or update first.
	const prepareNote = $derived(providerNote || (preparing && !deferred ? 'Restart controls return once every worker is staged.' : ''));
	// Checking again cannot help a worker that needs the installer.
	const checkHelps = $derived(checkHeld || unknown.some(row => row.worker.remedy !== 'installer'));
	const offerStop = $derived(!restartHeld && !preparing && (restartWaits.some(w => w.view.controls.stop) || restartLocked));
	const offerWhenIdle = $derived(!restartHeld && !preparing && (restartWaits.some(w => w.view.controls.whenIdle) || (restartLocked && !deferred)));
	const offerCancel = $derived(restartWaits.some(w => w.view.controls.cancel));
	// Only the partial outcome keeps the button up: clicking shows who was left behind.
	const outcomeOnly = $derived(!!partialNote && !busy && !ready && !available && !error && !restartWaits.length);
	// The click shows what the restart waits for, so the button stays operable while it is busy.
	const opensPanel = $derived(restartWaits.length > 0 && !waiting && !celebrating && !prepareFirst);
	// What the busy button is doing: a check, or a click on provider updates alone, downloads no update.
	const providersAsked = $derived((pending || unconfirmed) && requested === 'update-providers' && !available && !downloading && !ready && providersFound.length + providersFailed.length > 0);
	const busyName = $derived(providersAsked ? `Updating ${providerNamesFound}…`
		: requested !== 'download' && downloading && targets.every(row => row.role !== 'preparing' || row.worker.phase === 'checking') ? 'Checking for updates' : 'Downloading update');
	const signal = $derived(waiting || celebrating || deferred || restartLocked || outcomeOnly || updatingProviders || blocked || error ? headline
		: busy ? busyName : ready ? 'Update ready' : available ? 'Update available' : providersFound.length ? `${providerNamesFound} update available` : action);
	const leftBehind = $derived(operation && partialNote ? refusedWorkers(operation) : []);
	// A panel showing live restart state closes once nothing waits any more.
	$effect(() => { if (panel?.kind === 'waiting' && !restartWaits.length) panel = null; });
	$effect(() => { if (panel?.kind === 'outcome' && !partialNote) panel = null; });
	$effect(() => { canCheck = !!snapshot?.allow_updates; });
	// Clears on the turn to ready, not on a stale snapshot that already read ready when the server held it.
	$effect(() => {
		const now = ready;
		if (now && !wasReady && untrack(() => receiptHeld)) { receipt = ''; receiptHeld = false; }
		wasReady = now;
	});

	const same = (a?: string | null, b?: string | null) => !!a && !!b && (a.startsWith(b) || b.startsWith(a));
	type Offer = { version: string; channel?: string | null; checked_at?: number | null };
	function offeredUpdates(next: Snapshot | null): Offer[] {
		return (next?.workers ?? []).filter(w => (next!.update_all_workers || w.is_self !== false) && w.online && w.supported && w.allow_updates
			&& ['available', 'downloading', 'ready'].includes(w.phase) && !!w.version && !same(w.version, w.running_version))
			.map(w => ({ version: w.version!, channel: w.channel, checked_at: w.checked_at }));
	}
	// An idle worker that has not read its feed since another worker found an
	// update has simply not seen it yet (containers check once a day). A worker
	// that does not report checked_at predates this rule and is left out of it.
	function notChecked(w: Worker, found: Offer[]): boolean {
		if (w.checked_at === undefined) return false;
		return newerOffers(w, found).some(offer => (typeof w.checked_at !== 'number' || (typeof offer.checked_at === 'number' && w.checked_at < offer.checked_at)));
	}
	function newerOffers(w: Worker, found: Offer[]): Offer[] {
		return found.filter(offer => !same(offer.version, w.running_version) && !(offer.channel && w.channel && offer.channel !== w.channel));
	}

	function classify(w: Worker, all: boolean, found: Offer[] = []): { role: Role; label: string } {
		// A peer read only to verify an earlier all-worker install is outside a current-worker update.
		if (!all && w.is_self === false) return { role: 'excluded', label: 'Not in scope; current worker only' };
		if (!w.online) return { role: 'excluded', label: w.reason || 'Offline; not included' };
		// A failed status read is not proof the worker sits this update out.
		if (w.phase === 'unknown') return { role: 'unknown', label: w.reading ? 'Checking worker status…' : 'Status unavailable' };
		if (!w.supported) return { role: 'excluded', label: w.reason || 'No application updater; not included' };
		if (!w.allow_updates) return { role: 'excluded', label: 'Updates disabled on this worker; not included' };
		// Before the same-version test: the container updater reports the running revision here (#1901).
		if (w.phase === 'image-required') return { role: 'excluded', label: w.message || 'Needs a new Docker image; not included' };
		// Containers name the running version while idle, checking or after an error: only a check that succeeded says "current".
		const namesRunning = same(w.version, w.running_version);
		const unseen = ['idle', 'checking'].includes(w.phase) && notChecked(w, found);
		if (namesRunning && !['downloading', 'error'].includes(w.phase) && !unseen) {
			return { role: 'excluded', label: 'Already up to date' };
		}
		// Queued but not yet taken (a desktop takes requests on its 30 s report).
		if (w.request_pending && w.phase !== 'ready') return { role: 'preparing', label: 'Request queued; waiting for the updater' };
		// A worker that refused the last request and is not preparing or staged
		// would be left behind; restart waits until a new request reaches it.
		const refused = refusals[w.device_id];
		if (refused && !['checking', 'downloading', 'ready', 'image-required'].includes(w.phase)) return { role: 'unknown', label: `Refused: ${refused}` };
		switch (w.phase) {
			case 'checking': return { role: 'preparing', label: 'Checking for updates…' };
			case 'downloading': return { role: 'preparing', label: `${w.message || 'Downloading update…'}${typeof w.percent === 'number' ? ` ${Math.round(w.percent)}%` : ''}` };
			case 'ready': return { role: 'staged', label: w.error ? `Staged, awaiting restart. ${w.error}` : 'Staged, awaiting restart' };
			case 'available': return w.version ? { role: 'available', label: 'Update available; not downloaded' } : { role: 'excluded', label: 'No update offered' };
			case 'error': return w.version && (!namesRunning || newerOffers(w, found).length) ? { role: 'available', label: w.error || 'Download failed; retry' } : { role: 'unknown', label: w.error || 'Update check failed' };
			case 'idle': if (unseen) return { role: 'available', label: 'Not checked yet; will check and download' };
			// fall through
			default: return { role: 'excluded', label: (w.message && !IN_PROGRESS.test(w.message) ? w.message : '')
				|| (w.phase === 'idle' && typeof w.checked_at === 'number' && !w.error ? 'Already up to date' : 'No update offered') };
		}
	}

	// In the side panel it keeps to the column's own bounds.
	$effect(() => {
		if (!tipOpen) return;
		if (!visible || !buttonEl) {
			buttonHovered = false;
			closeTip();
			return;
		}
		const button = buttonEl;
		const sidebar = button.closest('aside');
		const host = panelBounds ?? sidebar;
		const place = () => {
			const rect = button.getBoundingClientRect();
			const bounds = host?.getBoundingClientRect();
			const sidebarRect = sidebar?.getBoundingClientRect();
			const leftBound = Math.max(0, bounds?.left ?? sidebarRect?.right ?? rect.right);
			const rightBound = Math.min(window.innerWidth, bounds?.right ?? window.innerWidth);
			const width = Math.max(0, Math.min(280, rightBound - leftBound - 16));
			const left = Math.max(leftBound + 8, Math.min(rect.right - width, rightBound - width - 8));
			const top = Math.max(0, sidebarRect?.top ?? 0) + 8;
			const bottom = Math.min(window.innerHeight, sidebarRect?.bottom ?? window.innerHeight) - 8;
			const aboveEdge = Math.min(bottom, rect.top - 8);
			const belowEdge = Math.max(top, rect.bottom + 8);
			const above = aboveEdge - top >= bottom - belowEdge;
			const edge = above ? window.innerHeight - aboveEdge : belowEdge;
			const height = Math.max(0, above ? aboveEdge - top : bottom - belowEdge);
			tipPosition = { left, width, edge, height, above };
		};
		place();
		const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(place) : null;
		for (const node of new Set([button, sidebar, host])) if (node) observer?.observe(node);
		window.addEventListener('resize', place);
		// Keyboard focus can scroll the trigger into view in a short window.
		const onScroll = (event: Event) => { if (event.target !== tipEl) place(); };
		window.addEventListener('scroll', onScroll, true);
		return () => {
			observer?.disconnect();
			window.removeEventListener('resize', place);
			window.removeEventListener('scroll', onScroll, true);
		};
	});
	function showTip() {
		tipTransit = null;
		if (!panel && !onOpen) tipOpen = true;
	}
	function closeTip() {
		tipTransit = null;
		tipHovered = false;
		tipOpen = false;
	}
	function closeUnattendedTip() {
		if (!buttonHovered && !tipHovered && !tipTransit && document.activeElement !== buttonEl) closeTip();
	}
	function leaveTip(event: MouseEvent, toward: HTMLElement | null) {
		if (!tipOpen) return;
		tipTransit = null;
		if (toward && event.relatedTarget instanceof Node) {
			if (toward.contains(event.relatedTarget)) return;
			tipTransit = { from: event.currentTarget as HTMLElement, toward };
			trackTipTransit(event, event.relatedTarget);
		} else closeUnattendedTip();
	}
	function trackTipTransit(event: MouseEvent, target = event.target) {
		if (!tipTransit) return;
		const toward = tipTransit.toward.getBoundingClientRect();
		const { clientX, clientY } = event;
		// A rounded tooltip corner can expose a chat row inside the card's box.
		// Allow that last step into the card without taking the row's pointer events.
		const enteringCard = tipTransit.toward === tipEl
			&& clientX >= toward.left && clientX <= toward.right && clientY >= toward.top && clientY <= toward.bottom;
		// Outside the card, real controls take precedence over the hover corridor.
		if (!enteringCard && target instanceof Element && target.closest('button, a[href], input, select, textarea, summary, [role="button"], [role="link"], [role="switch"]')) {
			tipTransit = null;
			closeUnattendedTip();
			return;
		}
		const from = tipTransit.from.getBoundingClientRect();
		// Keep the tip open anywhere on a straight path between the two boxes.
		// Interpolating their edges gives the corridor without creating a hit target.
		let first = 0;
		let last = 1;
		const insideEdge = (point: number, start: number, end: number) => {
			const change = end - start;
			const distance = point - start + 1; // allow subpixel rounding
			if (!change) return distance >= 0;
			const at = distance / change;
			if (change > 0) last = Math.min(last, at);
			else first = Math.max(first, at);
			return first <= last;
		};
		if (insideEdge(clientX, from.left, toward.left) && insideEdge(-clientX, -from.right, -toward.right)
			&& insideEdge(clientY, from.top, toward.top) && insideEdge(-clientY, -from.bottom, -toward.bottom)) return;
		tipTransit = null;
		closeUnattendedTip();
	}
	function scrollTip(event: KeyboardEvent) {
		if (!tipOpen || !tipEl || tipEl.scrollHeight <= tipEl.clientHeight) return;
		if (event.key !== 'PageDown' && event.key !== 'PageUp') return;
		event.preventDefault();
		tipEl.scrollTop += (event.key === 'PageDown' ? 1 : -1) * tipEl.clientHeight;
	}
	/** The restart notice draws in the shared notification dock (#1823), not under this button. */
	function openPanel(next: Panel) {
		closeTip();
		// The phone's choices are in the sheet. Closed, its next step opens them.
		if (onOpen && !sheetOpen) return;
		panel = next;
	}
	function closePanel() { panel = null; if (!onOpen) restartNotSent = ''; }
	const CHANGED = 'The workers changed. Nothing was sent.';
	const shown = (action: Parameters<typeof shownTargets>[2]) => shownTargets(rows, !!snapshot?.update_all_workers, action);
	/** The server found more workers than were shown, or none of them: show how it is now. */
	async function showChanged(result: Receipt) {
		installRequested = false;
		restartNotSent = result.reason || CHANGED;
		try {
			const next = await api.get<Snapshot>('/settings/application-updates/workers?fresh=true');
			if (!active) return;
			applySnapshot(next);
		} catch { /* The next poll shows it. */ }
		if (restartWaits.length) openPanel({ kind: 'waiting' });
		tell('warning', restartNotSent, { title: 'Update was not sent', persist: false });
	}
	/** Staged workers a panel does not list, because no work holds them. */
	const alsoRestarts = (ids: (string | null | undefined)[]) => list(stagedWorkers.filter(w => !ids.includes(w.device_id)).map(nameOf));
	/** News for the bell, unless the open Workers sheet is showing it. On the phone a notice never
	 *  restarts or stops anything: the sheet shows what that covers now, and asks there. */
	function tell(kind: 'info' | 'success' | 'warning' | 'error', message: string, options: Parameters<typeof notify.info>[1]) {
		if (sheetOpen) return;
		notify[kind](message, onOpen
			? { ...options, action: kind === 'warning' || kind === 'error' ? { label: 'Open Workers', onClick: onOpen } : undefined, secondaryAction: undefined }
			: options);
	}
	function openInstallerPage() { window.open(INSTALLER_URL, '_blank', 'noopener,noreferrer'); }
	function panelKey(event: KeyboardEvent) {
		if (event.key !== 'Escape' || event.defaultPrevented || (!panel && !tipOpen)) return;
		event.preventDefault();
		if (panel) { closePanel(); buttonEl?.focus(); }
		closeTip();
	}
	/** Plain text of what is running, for the bell: "Fix login (Run tests); Update docs". */
	function busyText(workers: BusyGroup[]): string {
		return workers.map(w => `${workers.length > 1 ? `${w.device_name}: ` : ''}${w.blockers?.length
			? w.blockers.map(b => b.text.replace(/\.$/, '')).join('; ')
			: w.busy.map(b => b.tasks.length ? `${b.title} (${b.tasks.join(', ')})` : b.title).join('; ')}`).join('. ');
	}
	/** A restart refused because work is running: say so at once, here and in the bell (#1818). */
	function refusedForWork(result: Receipt): boolean {
		// An older worker lists its running work even when it had nothing to install: that work is no reason to wait.
		const workers = result.results.filter(w => w.accepted === false && !notSent(w) && (w.busy?.length || (w.install_state !== 'idle' && w.blocked_by?.length)))
			.map(w => ({ device_id: w.device_id, device_name: w.device_name, busy: w.busy ?? [],
				blockers: w.blocked_by?.length ? w.blocked_by.map((b, i) => blockerView(b, i, w.monitor_serving_idle_seconds)) : null }));
		if (!workers.length) return false;
		openPanel({ kind: 'busy', workers });
		// The notice can be pressed later: it is about these workers.
		const targets = { app: workers.flatMap(w => w.device_id ?? []), providers: [] };
		const named = targets.app.length === workers.length ? targets : undefined;
		tell('warning', `Restart would stop running work: ${busyText(workers)}.`, {
			title: 'Restart is waiting', persist: false,
			action: { label: 'Restart when work finishes', onClick: () => void restartLater('when_idle', named) },
			secondaryAction: { label: 'Stop running work and restart', onClick: () => void restartLater('stop', named) }
		});
		return true;
	}
	/** Remember a request's refusals: not-sent rows are not the worker's refusal, so they only show as the receipt. */
	function keepReceipt(result: Receipt, check = false) {
		receipt = receiptText(receiptRows(result.results));
		receiptHeld = false;
		// A refused check holds nothing back (app/core/update_workers.py _dispatch): a worker already
		// checking refuses it, and its own result must still show.
		refusals = check ? {} : Object.fromEntries(result.results.filter(w => !w.accepted && !notSent(w) && !w.providers_only && w.device_id).map(w => [w.device_id!, w.reason]));
	}
	/** Phone: a restart only goes to workers it named when it was tapped, by a new reading of them. */
	async function reachesOnlyNamed(): Promise<boolean> {
		if (pending || !snapshot) return false;
		const reach = () => Object.values(reached(rows, !!snapshot?.update_all_workers, 'install')).flat().map(w => w.is_self ? 'self' : w.device_id);
		const named = new Set(reach());
		pending = true; restartNotSent = '';
		try {
			// Asks every worker now: a kept reading may still call one up to date that has an update ready since.
			const next = await api.get<Snapshot>('/settings/application-updates/workers?fresh=true');
			if (!active) return false;
			applySnapshot(next);
			if (reach().every(id => named.has(id))) return true;
			restartNotSent = CHANGED;
			// The work a refusal listed was the earlier workers' own.
			if (panel && restartWaits.length) panel = { kind: 'waiting' };
		} catch {
			restartNotSent = 'Could not check the workers. Nothing was sent.';
		} finally { pending = false; }
		tell('warning', restartNotSent, { title: 'Restart was not sent', persist: false });
		return false;
	}
	/** "Restart when work finishes" or "Stop running work and restart". */
	async function restartLater(mode: 'when_idle' | 'stop', targets: Targets = shown('install')) {
		if (onOpen && !(await reachesOnlyNamed())) return;
		closePanel();
		if (pending || restartLocked) return;
		pending = true; requestError = ''; answered = false;
		try {
			const result = await api.post<Receipt>('/settings/application-updates', { action: 'install', mode, targets });
			if (!active) return;
			if (result.changed) { await showChanged(result); return; }
			const refused = result.results.filter(w => !w.accepted);
			keepReceipt(result);
			const accepted = result.results.filter(w => w.accepted);
			if (accepted.length) {
				const said = accepted.map(w => w.install_state).find(state => state === 'stopping' || state === 'waiting_for_idle' || state === 'queued');
				optimistic = (said as typeof optimistic) ?? (mode === 'stop' ? 'stopping' : 'waiting_for_idle');
				lockSeq = ++actionSeq;
			}
			if (refused.length) tell('warning', receipt, { title: refused.every(notSent) ? 'Restart was not sent' : 'Update needs attention', persist: false });
			else tell('info', mode === 'stop' ? 'Stop requested. Stopping running work, then requesting restart…' : 'Restarts when running work finishes.',
				{ title: mode === 'stop' ? 'Stopping running work' : 'Restart scheduled', persist: false });
		} catch (cause) {
			if (active) { requestError = getErrorMessage(cause, 'Could not schedule the restart'); notify.error(requestError); }
		} finally { if (active) { pending = false; watchUntil = Date.now() + REQUEST_WATCH_MS; void refresh(); } }
	}
	async function cancelRestart() {
		closePanel();
		if (pending) return;
		pending = true;
		try {
			await api.post<Receipt>('/settings/application-updates', { action: 'cancel' });
			if (active) tell('info', 'The update stays downloaded.', { title: 'Schedule cancelled', persist: false });
		} catch (cause) {
			if (active) notify.error(getErrorMessage(cause, 'Could not cancel the restart'));
		} finally { if (active) { pending = false; optimistic = null; void refresh(); } }
	}
	function closeOutcome() { partialShown = ''; closePanel(); }
	function clicked() {
		if (onOpen) { onOpen(); return; }
		if (panel) { closePanel(); return; }
		// What the restart waits for, and the controls that fit, rather than a request that would be refused.
		if (opensPanel) { openPanel({ kind: 'waiting' }); void refresh(); return; }
		if (outcomeOnly) { openPanel({ kind: 'outcome' }); return; }
		// A retained download the updater cannot install yet: check, and always say what was found.
		// Even beside a worker error: the check always reports what it found.
		if (checkFirst && !busy && !installer.length) { void checkForUpdates(); return; }
		if (installer.length && !busy) { openPanel({ kind: 'installer' }); return; }
		void activate();
	}
	/** Say once how the provider updates this view watched ended. */
	function announceProviders(before: typeof providerRows, after: typeof providerRows) {
		const key = (row: (typeof providerRows)[number]) => `${row.worker.device_id}:${row.item.provider}`;
		const running = new Set(before.filter(row => row.item.state === 'updating').map(key));
		const ended = after.filter(row => running.has(key(row)) && (row.item.state === 'updated' || row.item.state === 'failed'));
		const say = (state: string) => ended.filter(row => row.item.state === state)
			.map(({ worker, item }) => `${snapshot?.update_all_workers ? `${worker.device_name}: ` : ''}${item.message || `${item.name} ${state === 'updated' ? 'is up to date.' : 'could not be updated.'}`}`).join(' ');
		if (say('updated')) {
			tell('success', say('updated'), { title: 'Provider updated', persist: false });
			// The button is about to go away: end like an app update does, once nothing is left to do.
			if (!available && !downloading && !staged && !waiting && !providersFound.length && !providersUpdating.length && !providersFailed.length) {
				providersDone = true;
				celebrate();
			}
		}
		if (say('failed')) tell('error', say('failed'), { title: 'Provider update failed', persist: false });
	}
	function celebrate() {
		clearTimeout(finishTimer); clearTimeout(hideTimer);
		celebration = 'complete';
		finishTimer = setTimeout(() => { celebration = 'leaving'; }, 1850);
		hideTimer = setTimeout(() => { celebration = 'none'; providersDone = false; closeTip(); }, 2150);
	}
	function applySnapshot(next: Snapshot) {
		const before = untrack(() => providerRows);
		snapshot = next;
		announceProviders(before, untrack(() => providerRows));
		skew = typeof next.server_time === 'number' ? next.server_time - Date.now() / 1000 : 0;
		if (!pending) installRequested = false;
		const done = next.operation;
		if (done && operationOutcome(done) === 'waiting') watched = done.id;
		settleManualCheck(next);
		if (done?.phase !== 'complete') return;
		// In the sheet, an install that finished long ago says nothing about the last request.
		if (!onOpen || acknowledged !== done.id) { receipt = ''; requestError = ''; refusals = {}; }
		if (acknowledged === done.id) return;
		acknowledged = done.id;
		try { localStorage.setItem(completionKey, acknowledged); } catch { /* Still dedupe within this mount. */ }
		// Celebrate only the install this view watched finish, or one that just
		// finished (the app restarted into it). Never replay an older completion
		// while a newer update is staged or being prepared.
		const recent = watched === done.id || (typeof done.completed_at === 'number' && typeof next.server_time === 'number'
			&& next.server_time - done.completed_at < CELEBRATE_WINDOW_S);
		const view = outcomeView(done);
		// Workers were left behind: name them once, never an all-worker success.
		if (!view.celebrate) {
			if (recent && view.outcome === 'partial') {
				partialShown = done.id;
				notify.warning(view.detail, { title: view.headline, persist: false });
			}
			return;
		}
		if (!recent || staged || available || downloading) return;
		providersDone = false;
		celebrate();
	}
	function schedule() {
		clearTimeout(pollTimer); pollTimer = undefined;
		if (!active || document.hidden) return;
		// An up-to-date worker that is asked to check is no part of an update yet, but its answer may be.
		const checks = !!snapshot && inScope(snapshot).some(w => w.online && (w.phase === 'checking' || !!w.request_pending || !!w.providers_checking || !!w.reading));
		const moving = pending || unconfirmed || waiting || downloading || checks || providersUpdating.length > 0 || (manualCheckAt > 0 && Date.now() - manualCheckAt < CHECK_TIMEOUT_MS) || Date.now() < watchUntil;
		pollTimer = setTimeout(refresh, moving ? FAST_POLL_MS : IDLE_POLL_MS);
	}
	async function refresh() {
		if (reading) { reread = true; return; }
		if (auth.current.status?.preview_access) { snapshot = null; schedule(); return; }
		reading = true;
		const seq = actionSeq;
		try {
			const next = await api.get<Snapshot>('/settings/application-updates/workers');
			if (!active) return;
			if (seq >= confirmSeq) unconfirmed = false;
			// Read after the accepted action: the worker's own state now speaks for it.
			if (optimistic && seq >= lockSeq) optimistic = null;
			applySnapshot(next);
		} catch {
			unconfirmed = false;
			// Keep waiting through the worker's restart; never offer a stale install.
			// A manual check still ends on time: a read that works minutes later must
			// not bring a late notice, nor keep the 2 s poll going meanwhile (#519).
			if (manualCheckAt && Date.now() - manualCheckAt >= CHECK_TIMEOUT_MS) {
				manualCheckAt = 0;
				stillChecking();
			}
		}
		finally {
			reading = false;
			if (reread && active) { reread = false; void refresh(); } else schedule();
		}
	}
	function visibilityChanged() {
		if (document.hidden) { clearTimeout(pollTimer); pollTimer = undefined; } else void refresh();
	}
	onMount(() => {
		active = true;
		const takeBack = updateControl.lend(control);
		try { acknowledged = localStorage.getItem(completionKey) || ''; } catch { /* Storage may be unavailable. */ }
		void refresh();
		// An update was requested in another window or on another worker: show it now, not at the next poll.
		const unsubscribe = resourceSync.subscribe(['updates'], refresh);
		window.addEventListener('application-update-policy', refresh);
		window.addEventListener('application-update-request', activateFromNotification);
		document.addEventListener('visibilitychange', visibilityChanged);
		return () => {
			active = false; takeBack(); unsubscribe(); clearTimeout(pollTimer); clearTimeout(finishTimer); clearTimeout(hideTimer);
			window.removeEventListener('application-update-policy', refresh);
			window.removeEventListener('application-update-request', activateFromNotification);
			document.removeEventListener('visibilitychange', visibilityChanged);
		};
	});
	async function activateFromNotification() {
		// Never fall back to the shell's local-only install when policy cannot
		// be read. A ready desktop may still have peers that need preparation.
		if (auth.current.status?.preview_access) {
			notify.error('Application updates cannot be requested from an agent preview.');
			return;
		}
		if (pending) return;
		// The notice speaks for this worker; the button may have shown others that take part.
		const listed = new Set([...targets.map(row => row.worker), ...providerRows.map(row => row.worker)].map(w => w.device_id));
		pending = true;
		try {
			const next = await api.get<Snapshot>('/settings/application-updates/workers');
			if (!active) return;
			applySnapshot(next);
		} catch (cause) {
			notify.error(getErrorMessage(cause, 'Could not check application update scope. Try again.'));
			return;
		} finally { pending = false; }
		if (!snapshot?.allow_updates) {
			notify.error('Application updates are disabled in Settings.');
			return;
		}
		if (busy) {
			notify.info(status, { title: 'Update in progress', persist: false });
			return;
		}
		// Retrying in the app would fail the same way.
		if (installer.length) { openPanel({ kind: 'installer' }); return; }
		await activate(true, undefined, (w) => w.is_self !== false || listed.has(w.device_id));
	}
	/** Start watching a check the server sent. */
	function startManualCheck(result: Receipt) {
		manualCheckAt = Date.now();
		checkSeen = new Set();
		sentCheck = { before: checkedBefore, refused: refusedCheck(result), seen: checkSeen };
	}
	/** Whether every worker has answered: queued or checking is not done, afterwards its own word
	 *  that the check ran is, or a reason why not. One that says neither is waited for as long as
	 *  a kept reading of a peer can hide its answer. */
	function checkSettled(next: Snapshot, elapsed: number): boolean {
		let settled = true;
		for (const w of inScope(next)) {
			if (!w.online) continue;
			// A worker already checking refuses a second check ("already in progress"),
			// but its check can still find an update: wait for it either way.
			if (w.phase === 'checking' || w.request_pending) {
				checkSeen.add(w.device_id);
				if (!checkedBefore.has(w.device_id)) checkedBefore.set(w.device_id, w.checked_at ?? null);
				settled = false;
				continue;
			}
			// Waited for, but no sign that the app's own check ran.
			if (w.providers_checking) { settled = false; continue; }
			if (!checkEnded(w, sentCheck) && elapsed < CHECK_ANSWER_MS) settled = false;
		}
		return settled;
	}
	function settleManualCheck(next: Snapshot) {
		if (!manualCheckAt) return;
		const elapsed = Date.now() - manualCheckAt;
		const settled = checkSettled(next, elapsed);
		if (elapsed < MANUAL_CHECK_SETTLE_MS || (!settled && elapsed < CHECK_TIMEOUT_MS)) return;
		manualCheckAt = 0;
		if (onOpen) { reportCheck(); return; }
		const found = available || staged > 0 || providersFound.length > 0 || targets.some(row => row.role === 'preparing' && row.worker.phase === 'downloading');
		if (found) {
			tell('info', summary, { title: ready ? 'Update ready' : 'Update found', persist: false });
			return;
		}
		if (!settled) stillChecking();
		else if (error) tell('warning', error, { title: 'Update check needs attention', persist: false,
			...(installer.length ? { action: { label: INSTALLER_ACTION, onClick: openInstallerPage } } : {}) });
		else {
			// Workers the update leaves out for a reason of their own (no updater, switched off, a new image) say it in their row.
			const result = checkResult(rows.filter(({ worker: w }) => w.online && (next.update_all_workers || w.is_self !== false)
				&& (w.phase === 'unknown' || (w.supported && w.allow_updates && w.phase !== 'image-required'))), sentCheck);
			if (resultTrouble(result, nameOf)) tell('warning', `${resultText(result, nameOf)}.`, { title: 'Update check needs attention', persist: false });
			else tell('info', snapshot?.update_all_workers ? 'Every included worker is up to date.' : 'This worker is up to date.', { title: 'No updates found', persist: false });
		}
	}
	/** The phone's answer, for the sheet and, when that is closed, the bell. */
	function reportCheck() {
		if (!snapshot) return;
		answered = true;
		const name = (w: Worker) => w.is_self ? 'This worker' : w.device_name;
		const trouble = resultTrouble(answer!, name);
		tell(trouble ? 'warning' : 'info', `${resultText(answer!, name)}.`, { persist: false,
			title: trouble ? 'Update check needs attention' : answer!.offered.length ? 'Update found' : 'No updates found' });
	}
	function stillChecking() {
		if (onOpen) { reportCheck(); return; }
		tell('info', STILL_CHECKING, { title: 'Checking for updates', persist: false });
	}
	const inScope = (next: Snapshot) => next.workers.filter(w => next.update_all_workers || w.is_self !== false);
	/** The manual "Check for updates" entry (#1623). Asks every worker in scope
	 *  to read its feed now instead of waiting for the daily check. */
	export async function checkForUpdates() {
		if (auth.current.status?.preview_access) {
			notify.error('Application updates cannot be requested from an agent preview.');
			return;
		}
		if (!snapshot?.allow_updates) {
			notify.error('Application updates are disabled in Settings.');
			return;
		}
		// Like Settings > Updates, always ask every worker in scope: an update this
		// worker already offers says nothing about peers that have not read their feed.
		if (checkBlocked) {
			notify.info(status, { title: 'Update in progress', persist: false });
			return;
		}
		const result = await activate(false, 'check');
		if (!result) {
			if (requestError) notify.error(requestError);
			return;
		}
		if (result.results.some(w => w.accepted)) {
			startManualCheck(result);
			tell('info', 'Asking each worker in scope for its latest version.', { title: 'Checking for updates', persist: false });
		} else {
			tell('warning', receipt || 'No worker accepted the check.', { title: 'Update check needs attention', persist: false });
		}
	}
	/** `listed`: which of the workers shown now were shown when this was pressed, if not all. */
	async function activate(announce = false, forced?: 'check' | 'update-providers', listed: (w: Worker) => boolean = () => true): Promise<Receipt | null> {
		const providersWaiting = providersFound.length > 0 || providersFailed.length > 0;
		if ((forced === 'check' ? checkBlocked : busy) || !snapshot || !(snapshot.allow_updates || providersWaiting)) return null;
		// "download" prepares everything a worker is behind on, its providers included.
		const requestedAction = forced ?? (ready ? 'install' : available ? 'download' : providersWaiting ? 'update-providers' : 'check');
		const targets = requestedAction === 'check' ? undefined : shownTargets(rows.filter(row => listed(row.worker)), snapshot.update_all_workers, requestedAction === 'update-providers' ? 'providers' : requestedAction);
		if (onOpen && requestedAction === 'install' && (!(await reachesOnlyNamed()) || busy)) return null;
		watchUntil = Date.now() + REQUEST_WATCH_MS;
		pending = true; requested = requestedAction; installRequested = requestedAction === 'install'; requestError = ''; receipt = ''; refusals = {}; answered = false; restartNotSent = '';
		checkedBefore = checkedAt(snapshot.workers);
		try {
			const result = await api.post<Receipt>('/settings/application-updates', { action: requestedAction, ...(targets && { targets }) });
			if (!active) return null;
			if (result.changed) { await showChanged(result); return null; }
			const sentAction = typeof result.sent === 'string' ? result.sent : requestedAction;
			// Keep only refusals: accepted work shows up in each worker's live phase.
			keepReceipt(result, sentAction === 'check');
			if (result.results.some(w => w.accepted)) { unconfirmed = true; confirmSeq = ++actionSeq; }
			if (!result.results.some(w => w.accepted)) installRequested = false;
			// The server sent less than asked (a check instead of an install): nothing restarts,
			// so never wait on startup, and say why whether or not this request was announced.
			if (sentAction !== requestedAction || result.held) {
				installRequested = false;
				const why = result.held?.replace(/\.+$/, '') || 'Nothing was installed';
				receipt = [why, receipt].filter(Boolean).join('; ');
				receiptHeld = true;
				if (sentAction === 'check' && result.results.some(w => w.accepted)) startManualCheck(result);
				tell('warning', `${why}.${sentAction === 'check' ? ' Checking for updates first.' : sentAction === 'download' ? ' Downloading first.' : ''}`,
					{ title: 'Restart held', persist: false });
				return result;
			}
			if (requestedAction === 'install' && refusedForWork(result)) return result;
			if (announce) {
				const sent = result.results.filter(w => !notSent(w)).map(w => `${w.device_name}: ${w.reason}`);
				const each = [receiptText(result.results.filter(notSent)), ...sent].filter(Boolean).join('; ');
				const message = `${scope}. ${each}${requestedAction === 'download' ? ' When preparation finishes, choose Update and restart to install.' : ''}`;
				if (result.results.some(w => !w.accepted)) notify.warning(message, { title: 'Update needs attention', persist: false });
				else notify.info(message, { title: 'Update requested', persist: false });
			}
			return result;
		} catch (cause) {
			if (active) {
				requestError = getErrorMessage(cause, 'Could not request application update');
				if (announce) notify.error(requestError);
			}
			return null;
		}
		finally { if (active) { pending = false; void refresh(); } }
	}

	/** What the phone's Workers sheet works with (update-control). */
	const control: UpdateControl = {
		get allowed() { return !!snapshot?.allow_updates || providerRows.length > 0; },
		get canCheck() { return !!snapshot?.allow_updates; },
		get all() { return !!snapshot?.update_all_workers; },
		get rows() { return rows; },
		get operation() { return operation ?? null; },
		get outcome() { return outcomeInfo; },
		get headline() { return headline; },
		get error() { return error === installerMessage || error === providerError ? '' : error; },
		get receipt() { return receipt; },
		get notSent() { return restartNotSent; },
		get checkFirst() { return checkHeld ? checkWhy : ''; },
		get answer() { return answer; },
		get pending() { return pending || unconfirmed; },
		get checking() { return manualCheckAt > 0; },
		get preparing() { return downloading; },
		get available() { return available; },
		get providerAction() { return providerAction; },
		get providersFirst() { return !available && canPrepare; },
		get updatingProviders() {
			return updatingProviders ? `Updating ${providerNames(providersUpdating.map(row => row.item))}…`
				: (pending || unconfirmed) && requested !== 'check' && !ready && !available && providerAction ? `Updating ${providerNamesFound}…` : '';
		},
		get ready() { return ready; },
		get waiting() { return waiting; },
		get celebrating() { return celebrating; },
		get locked() { return restartLocked; },
		get deferred() { return deferred; },
		get installer() { return needInstaller; },
		get dataKept() { return needInstaller.length > 0 && needInstaller.every(row => row.worker.data_kept); },
		get outcomeOnly() { return outcomeOnly; },
		get restartWaits() { return restartWaits; },
		get panel() { return panel; },
		get panelLabel() { return panelLabel; },
		get hold() { return restartHeld ? holdNote : prepareNote; },
		get checkHelps() { return restartHeld && checkHelps; },
		get offerStop() { return offerStop; },
		get offerWhenIdle() { return offerWhenIdle; },
		get offerCancel() { return offerCancel; },
		watch(open) {
			if (sheetOpen === open) return;
			sheetOpen = open;
			if (open) { void refresh(); return; }
			answered = false; restartNotSent = '';
			closePanel();
		},
		check: checkForUpdates,
		advance: () => activate(),
		updateProviders: () => activate(false, 'update-providers'),
		restartLater, cancelRestart, openPanel, closePanel, closeOutcome
	};
</script>

<svelte:window onkeydown={panelKey} onmousemove={trackTipTransit} />

{#snippet blockerList(blockers: BlockerView[], stopOffered = true)}
	<ul class="busy-list blockers">
		{#each blockers as blocker (blocker.key)}
			<li data-kind={blocker.kind}>
				<span class="kind-tag">{blocker.kind}</span>
				<span class="busy-title">{blocker.text}</span>
				{#each blocker.meta.filter(line => stopOffered || line !== STOP_STOPS_IT) as line (line)}<span class="busy-tasks">{line}</span>{/each}
			</li>
		{/each}
	</ul>
{/snippet}

<!-- What a restart reaches beyond the workers the panel lists. -->
{#snippet covers(also: string)}
	{#if also}<p class="wait-note">Also restarts: {also}</p>{/if}
	{#if alsoUpdates}<p class="wait-note">{alsoUpdates}</p>{/if}
{/snippet}

{#if visible}
	<div class="update-slot" class:bar class:complete={celebrating} class:leaving={celebration === 'leaving'}>
		<button class="update-button" class:ready class:failed={!!error && !waiting && !celebrating && !deferred}
			class:held={(blocked || deferred) && !error && !waiting && !celebrating} class:attention={outcomeOnly}
			type="button" onclick={clicked} aria-disabled={busy && !opensPanel && !onOpen} aria-busy={busy && !celebrating} bind:this={buttonEl}
			aria-label={onOpen ? signal : waiting || celebrating || deferred || restartLocked || outcomeOnly || updatingProviders || (blocked && !error) ? headline : busy ? busyName : installer.length ? 'Update needs the latest installer' : action}
			aria-haspopup="dialog" aria-expanded={!!panel} aria-controls={panel ? panelId : undefined}
			aria-describedby={tipOpen ? tooltipId : undefined}
			onmouseenter={() => { buttonHovered = true; showTip(); }} onmouseleave={(event) => { buttonHovered = false; leaveTip(event, tipEl); }}
			onfocus={showTip} onblur={closeUnattendedTip}
			onkeydown={scrollTip}>
			{#if waiting || celebrating}
				<svg class="completion-ring" width={iconSize} height={iconSize} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width={iconStroke} stroke-linecap="round" aria-hidden="true"><path d="M12 3a9 9 0 1 1-6.36 2.64" /></svg>
				<svg class="completion-check" width={iconSize} height={iconSize} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width={iconStroke} stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12 4.5 4.5L19 7" /></svg>
				<span class="halo" aria-hidden="true"></span>
				<span class="burst" aria-hidden="true">{#each Array(8) as _, i}<i class="spark" style={`--angle:${i * 45 + 12}deg`}></i>{/each}</span>
			{:else if busy}<LoaderCircle size={iconSize} strokeWidth={iconStroke} class="update-spinner" />
			{:else if error || outcomeOnly}<CircleAlert size={iconSize} strokeWidth={iconStroke} />
			{:else if ready}<RefreshCw size={iconSize} strokeWidth={iconStroke} />
			{:else}<Download size={iconSize} strokeWidth={iconStroke} />{/if}
		</button>
		{#if panel && !onOpen}
			<NotificationSlot order={DOCK_ORDER.restart}>
			<div class="update-panel" id={panelId} role="dialog" aria-label={panel.kind === 'busy' ? 'Work is still running' : panel.kind === 'installer' ? 'Update needs the latest installer' : panel.kind === 'outcome' ? (outcomeInfo?.headline ?? 'Update finished') : panelLabel}>
				{#if panel.kind === 'installer'}
					<strong>Update needs the latest installer</strong>
					<p class="panel-hint">This update cannot finish inside the app. Run the latest installer to finish it.{dataKept ? ` ${DATA_KEPT}` : ''}</p>
					{#each installer as row (row.worker.device_id)}
						{#if row.worker.error || row.worker.message}
							<span class="panel-worker">{installer.length > 1 || snapshot?.update_all_workers ? `${row.worker.device_name}: ` : ''}{row.worker.error || row.worker.message}</span>
						{/if}
					{/each}
					<div class="panel-actions">
						<a class="panel-primary" href={INSTALLER_URL} target="_blank" rel="noopener noreferrer" onclick={closePanel}>{INSTALLER_ACTION}</a>
						{#if providersFound.length || providersFailed.length}<button type="button" class="panel-outline" disabled={busy} onclick={() => { closePanel(); void activate(false, 'update-providers'); }}>Update {providerNamesFound}</button>{/if}
						<button type="button" class="panel-quiet" onclick={closePanel}>Not now</button>
					</div>
				{:else if panel.kind === 'busy'}
					<strong>Work is still running</strong>
					<p class="panel-hint">Restart would stop it.</p>
					{#each panel.workers as group, i (group.device_id ?? i)}
						{#if panel.workers.length > 1}<span class="panel-worker">{group.device_name}</span>{/if}
						{#if group.blockers}
							{@render blockerList(group.blockers)}
						{:else}
							<ul class="busy-list">
								{#each group.busy as item (item.session_id)}
									<li><span class="busy-title">{item.title}</span>{#if item.tasks.length}<span class="busy-tasks">{item.tasks.join(', ')}</span>{/if}</li>
								{/each}
							</ul>
						{/if}
					{/each}
					{@render covers(alsoRestarts(panel.workers.map(w => w.device_id)))}
					<div class="panel-actions">
						<button type="button" class="panel-primary" onclick={() => restartLater('when_idle')}>Restart when work finishes</button>
						<button type="button" class="panel-danger" onclick={() => restartLater('stop')}>Stop running work and restart</button>
						<button type="button" class="panel-quiet" onclick={closePanel}>Not now</button>
					</div>
				{:else if panel.kind === 'outcome'}
					<strong>{outcomeInfo?.headline}</strong>
					<p class="panel-hint">Not restarted:</p>
					<ul class="busy-list">
						{#each leftBehind as worker, i (worker.device_id ?? i)}
							<li><span class="busy-title">{worker.device_name}</span><span class="busy-tasks">{worker.reason}</span></li>
						{/each}
					</ul>
					<div class="panel-actions">
						<button type="button" class="panel-quiet" onclick={closeOutcome}>Close</button>
					</div>
				{:else}
					<strong>{panelLabel}</strong>
					{#if restartNotSent}<p class="wait-text check-first" role="alert"><i class="tone-dot warn" aria-hidden="true"></i><span>{restartNotSent}</span></p>{/if}
					{#each restartWaits as wait (wait.worker.device_id)}
						<section class="wait-group" data-state={wait.view.state}>
							{#if named}<span class="panel-worker">{wait.worker.device_name}</span>{/if}
							<p class="wait-text"><i class="tone-dot {wait.view.tone}" aria-hidden="true"></i><span>{wait.view.text}</span></p>
							{#if wait.view.blockers?.length}{@render blockerList(wait.view.blockers, offerStop)}{/if}
							{#each wait.view.notes as note (note)}<p class="wait-note">{note}</p>{/each}
						</section>
					{/each}
					{#if (offerStop || offerWhenIdle) && !restartLocked}{@render covers(alsoRestarts(restartWaits.map(w => w.worker.device_id)))}{/if}
					{#if restartLocked}<p class="wait-note">Another stop or restart can be requested once this one finishes.</p>{/if}
					{#if prepareNote && !restartLocked}<p class="wait-text check-first"><i class="tone-dot busy" aria-hidden="true"></i><span>{prepareNote}</span></p>{/if}
					{#if restartHeld && !restartLocked}<p class="wait-text check-first"><i class="tone-dot warn" aria-hidden="true"></i><span>{holdNote}</span></p>{/if}
					<div class="panel-actions">
						{#if restartHeld && installer.length}<a class="panel-primary" href={INSTALLER_URL} target="_blank" rel="noopener noreferrer" onclick={closePanel}>{INSTALLER_ACTION}</a>{/if}
						{#if restartHeld && checkHelps && !restartLocked}<button type="button" class="panel-primary" disabled={pending} onclick={() => { closePanel(); void checkForUpdates(); }}>Check for updates</button>{/if}
						{#if canPrepare && !restartHeld && !restartLocked}<button type="button" class="panel-primary" disabled={busy} onclick={() => { closePanel(); void activate(); }}>{action}</button>{/if}
						{#if offerWhenIdle}<button type="button" class="panel-primary" disabled={pending || restartLocked} onclick={() => restartLater('when_idle')}>Restart when work finishes</button>{/if}
						{#if offerStop}<button type="button" class="panel-danger" disabled={pending || restartLocked} onclick={() => restartLater('stop')}>Stop running work and restart</button>{/if}
						{#if offerCancel}<button type="button" class="panel-outline" disabled={pending} onclick={cancelRestart}>Cancel schedule</button>{/if}
						<button type="button" class="panel-quiet" onclick={closePanel}>Close</button>
					</div>
				{/if}
			</div>
			</NotificationSlot>
		{/if}
		{#if tipOpen}
			<div class="update-tooltip" id={tooltipId} role="tooltip" tabindex="-1" bind:this={tipEl}
				onmouseenter={() => { tipHovered = true; tipTransit = null; }}
				onmouseleave={(event) => { tipHovered = false; leaveTip(event, buttonEl); }}
				style:left={`${tipPosition.left}px`} style:width={`${tipPosition.width}px`} style:max-height={`${tipPosition.height}px`}
				style:top={tipPosition.above ? undefined : `${tipPosition.edge}px`}
				style:bottom={tipPosition.above ? `${tipPosition.edge}px` : undefined}>
				<strong>{headline}</strong>
				{#if operation && showOperation}
					{#if operationError || partialNote}<span class="tip-lead">{operationError || partialNote}</span>{/if}
					{#each operation.workers as worker (worker.device_id)}
						<div class="worker-row"><span>{worker.device_name}</span><span class:verified={worker.status === 'verified'} class:skipped={worker.status === 'skipped'}>{worker.status === 'skipped' ? `Not restarted: ${worker.message}` : worker.message}</span></div>
					{/each}
					{#if refusedNote}<p>{refusedNote}</p>{/if}
				{:else}
					{#if error || !restartWaits.length}<span>{scope}: {summary}</span>{/if}
					{#each rows.filter(row => !isCurrent(row)) as row (row.worker.device_id)}
						<div class="worker-row"><span>{row.worker.device_name}</span><span class:verified={row.role === 'staged' && (!row.wait || row.wait.state === 'ready')}>{row.label}</span></div>
						{#each row.worker.providers ?? [] as item (item.provider)}
							<div class="worker-row provider-row" data-state={item.state}><span>{item.name}</span><span>{item.state === 'failed' && providerError ? 'Not updated' : providerText(item)}</span></div>
						{/each}
						{#if row.wait && row.wait.state !== 'ready' && row.role !== 'excluded' && row.wait.reason !== 'updater_idle'}
							<div class="wait-tip">
								<span>{row.wait.text}</span>
								{#each (row.wait.blockers ?? []).slice(0, 3) as blocker (blocker.key)}<span class="wait-tip-item">{blocker.text}</span>{/each}
								{#if (row.wait.blockers?.length ?? 0) > 3}<span class="wait-tip-item">and {row.wait.blockers!.length - 3} more</span>{/if}
								{#each row.wait.notes as note (note)}<span class="wait-tip-item">{note}</span>{/each}
							</div>
						{/if}
					{/each}
					{#if current.length}<p class="up-to-date">Up to date: {current.map(row => row.worker.device_name).join(', ')}</p>{/if}
					{#if receipt}<p>Last request: {receipt}</p>{/if}
				{/if}
				{#if offered && !waiting && !celebrating}
					<div class="release-notes">
						<strong>What's new{offered.release ? ` in ${offered.release}` : ''}</strong>
						<div class="notes-text">{offered.notes}</div>
					</div>
				{/if}
				{#if waiting}<p>Checking that every worker included in this update has the new version. {FIRST_START_NOTE}</p>{/if}
				{#if recommended.length && !waiting && !celebrating}
					<p class="tip-installer" data-testid="installer-recommended">{recommended.length > 1 || snapshot?.update_all_workers ? `${recommended.map(row => row.worker.device_name).join(', ')}: ` : ''}{INSTALLER_RECOMMENDED} The download link is in Settings → System → Updates.</p>
				{/if}
			</div>
		{/if}
	</div>
	<span class="sr-only" role={error && !waiting ? 'alert' : 'status'}>{status}</span>
{/if}

<style>
	.update-slot { width: 32px; height: 32px; position: relative; flex: none; -webkit-app-region: no-drag; }
	.update-button { width: 100%; height: 100%; flex: none; display: grid; place-items: center; position: relative; border: none; border-radius: 9px; color: var(--primary); background: color-mix(in oklch, var(--primary) 12%, transparent); cursor: pointer; }
	.update-button:hover { background: color-mix(in oklch, var(--primary) 22%, transparent); }
	.update-button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.update-button[aria-disabled='true'] { cursor: wait; }
	.update-button.ready { box-shadow: inset 0 0 0 1px color-mix(in oklch, var(--primary) 35%, transparent); }
	.update-button.failed { color: var(--destructive); background: color-mix(in oklch, var(--destructive) 12%, transparent); }
	.update-slot.bar { width: 36px; height: 36px; }
	.bar .update-button { border-radius: var(--radius-control); background: transparent; }
	.bar .update-button:not(.failed) { color: var(--sidebar-muted); }
	.bar .update-button:hover { color: var(--foreground); background: var(--row-hover); }
	.bar .update-button:active { transform: scale(.95); }
	.bar .update-button:focus-visible { outline-offset: -2px; }
	/* A finger apart on a narrow or touch window (#1528). */
	@media (max-width: 600px), (pointer: coarse) {
		.bar .update-button::before { content: ''; position: absolute; inset: -4px; }
	}
	.update-button :global(.update-spinner), .completion-ring { animation: update-spin 1s linear infinite; }
	.completion-ring, .completion-check { position: absolute; }
	.completion-check { opacity: 0; stroke-dasharray: 25; stroke-dashoffset: 25; }
	.burst, .halo { position: absolute; inset: 0; pointer-events: none; }
	.halo { border: 1px solid currentColor; border-radius: 9px; opacity: 0; }
	.spark { position: absolute; left: calc(50% - 1px); top: calc(50% - 2px); width: 2px; height: 4px; border-radius: 2px; background: currentColor; opacity: 0; }
	.spark:nth-child(3n) { height: 2px; }
	.complete .update-button { animation: update-pop .52s cubic-bezier(.2,.8,.2,1) both; cursor: default; }
	.complete .completion-ring { animation: ring-out .2s ease-out forwards; }
	.complete .completion-check { animation: check-in .32s .1s ease-out forwards; }
	.complete .spark { animation: update-spark .65s .14s ease-out both; }
	.complete .halo { animation: update-halo .6s .12s ease-out both; }
	.leaving { animation: close-gap .3s ease-in forwards; }
	.leaving .update-button { animation: update-leave .3s ease-in forwards; }
	.update-tooltip { position: fixed; z-index: 250; box-sizing: border-box; overflow-y: auto; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--popover); color: var(--popover-foreground); box-shadow: 0 8px 24px #0004; font-size: 11px; line-height: 1.5; overflow-wrap: anywhere; }
	.update-tooltip strong { display: block; font-size: 12px; margin-bottom: 8px; }
	.worker-row { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 3fr); gap: 12px; margin-top: 6px; }
	.worker-row span:last-child { text-align: right; color: var(--muted-foreground); }
	.provider-row { margin-top: 2px; padding-left: 10px; color: var(--muted-foreground); }
	.provider-row[data-state='failed'] span:last-child { color: var(--destructive); }
	.provider-row[data-state='updated'] span:last-child { color: var(--primary); }
	.worker-row .verified { color: var(--primary) !important; }
	.release-notes { margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); }
	.release-notes strong { margin-bottom: 4px; }
	.notes-text { white-space: pre-line; color: var(--muted-foreground); display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 12; line-clamp: 12; overflow: hidden; }
	.update-tooltip p { margin: 10px 0 0; padding-top: 8px; border-top: 1px solid var(--border); color: var(--muted-foreground); }
	.update-panel { width: 100%; max-width: 100%; padding: 12px 16px; border: 1px solid var(--border); border-radius: 10px; background: var(--card); color: var(--card-foreground, var(--foreground)); box-shadow: var(--shadow-l); font-size: 13px; line-height: 1.45; overflow-wrap: break-word; }
	.update-panel strong { display: block; font-size: 14px; }
	.panel-hint { margin: 2px 0 8px; color: var(--muted-foreground); }
	.panel-worker { display: block; margin-top: 6px; font-size: 11px; color: var(--muted-foreground); }
	.busy-list { margin: 4px 0 0; padding: 0; list-style: none; max-height: 160px; overflow-y: auto; }
	.busy-list li { display: flex; flex-direction: column; padding: 5px 8px; border-radius: 6px; background: color-mix(in oklch, var(--muted) 60%, transparent); }
	.busy-list li + li { margin-top: 4px; }
	.busy-title { color: var(--foreground); }
	.busy-tasks { font-size: 11px; color: var(--muted-foreground); }
	.panel-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
	.panel-actions button, .panel-actions a { min-height: 32px; padding: 0 10px; border-radius: 7px; border: 1px solid transparent; font-size: 12px; text-align: center; cursor: pointer; }
	.panel-actions a { display: inline-flex; align-items: center; text-decoration: none; }
	.panel-actions button:focus-visible, .panel-actions a:focus-visible { outline: 2px solid var(--ring); outline-offset: 1px; }
	.panel-primary { color: var(--primary-foreground); background: var(--primary); }
	.panel-primary:hover { background: color-mix(in oklab, var(--primary) 88%, var(--foreground)); }
	.panel-actions .panel-danger { color: var(--destructive); background: color-mix(in oklch, var(--destructive) 10%, transparent); border-color: color-mix(in oklch, var(--destructive) 30%, transparent); }
	.panel-danger:hover { background: color-mix(in oklch, var(--destructive) 18%, transparent); }
	.panel-quiet { color: var(--muted-foreground); background: transparent; }
	.panel-actions .panel-outline { color: var(--foreground); background: transparent; border-color: var(--border); }
	.panel-outline:hover { background: var(--hover-overlay, color-mix(in oklch, var(--muted) 60%, transparent)); }
	.panel-actions button:disabled { opacity: .45; cursor: not-allowed; }
	/* Restart waiting state (#344): one group per worker, a tone dot, then what still runs. */
	.wait-group { margin-top: 8px; }
	.wait-group + .wait-group { padding-top: 8px; border-top: 1px dashed var(--border); }
	.wait-text { display: flex; gap: 8px; align-items: baseline; margin: 4px 0 0; }
	.wait-text.check-first { margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); }
	.tone-dot { flex: none; width: 7px; height: 7px; border-radius: 50%; transform: translateY(-1px); background: var(--muted-foreground); }
	.tone-dot.warn { background: var(--warning); }
	.tone-dot.err { background: var(--destructive); }
	.tone-dot.ok { background: var(--success); }
	.tone-dot.busy { background: var(--primary); animation: wait-pulse 1.4s ease-in-out infinite; }
	.wait-note { margin: 6px 0 0; font-size: 11px; color: var(--muted-foreground); }
	.blockers { margin-top: 8px; max-height: 220px; }
	.blockers li { gap: 2px; padding: 6px 8px 6px 10px; border-left: 2px solid color-mix(in oklch, var(--muted-foreground) 45%, transparent); border-radius: 2px 6px 6px 2px; }
	.blockers li[data-kind='service'] { border-left-color: var(--warning); }
	.blockers li[data-kind='turn'] { border-left-color: var(--primary); }
	.kind-tag { align-self: flex-start; font-family: var(--font-mono); font-size: 9.5px; letter-spacing: .06em; text-transform: uppercase; color: var(--muted-foreground); }
	.update-button.attention { color: var(--warning); background: color-mix(in oklch, var(--warning) 14%, transparent); }
	.update-button.held::after { content: ''; position: absolute; top: 3px; right: 3px; width: 6px; height: 6px; border-radius: 50%; background: var(--warning); box-shadow: 0 0 0 2px var(--sidebar, var(--background)); }
	.tip-lead { display: block; margin-bottom: 4px; }
	.worker-row .skipped { color: var(--warning) !important; }
	.wait-tip { display: flex; flex-direction: column; gap: 2px; margin: 3px 0 2px; padding-left: 8px; border-left: 2px solid var(--border); color: var(--muted-foreground); }
	.wait-tip-item { font-size: 10.5px; }
	@keyframes wait-pulse { 50% { opacity: .35; } }
	.panel-quiet:hover { background: var(--hover-overlay, color-mix(in oklch, var(--muted) 60%, transparent)); color: var(--foreground); }
	@keyframes update-spin { to { transform: rotate(360deg); } }
	@keyframes ring-out { to { opacity: 0; transform: scale(.5) rotate(90deg); } }
	@keyframes check-in { from { opacity: 1; stroke-dashoffset: 25; } to { opacity: 1; stroke-dashoffset: 0; } }
	@keyframes update-pop { 0%,100% { transform: scale(1); } 28% { transform: scale(.88); } 62% { transform: scale(1.18); } 82% { transform: scale(.97); } }
	@keyframes update-spark { 0% { opacity: 0; transform: rotate(var(--angle)) translateY(-12px) scale(.6); } 20% { opacity: 1; } 100% { opacity: 0; transform: rotate(var(--angle)) translateY(-26px) scale(.1); } }
	@keyframes update-halo { from { opacity: .7; transform: scale(.95); } to { opacity: 0; transform: scale(1.7); } }
	@keyframes update-leave { to { opacity: 0; transform: scale(.65); } }
	@keyframes close-gap { to { width: 0; margin-left: calc(-1 * var(--update-gap, 8px)); } }
	.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
	@media (max-width: 639px), (pointer: coarse) { .panel-actions button, .panel-actions a { min-height: 44px; } }
	@media (hover: none) { .update-slot { width: 40px; height: 40px; } .update-button { border-radius: 11px; } }
	@media (hover: none) { .update-slot:not(.bar) .update-button::before { content: ''; position: absolute; inset: -2px; } }
	@media (prefers-reduced-motion: reduce) {
		.update-button :global(.update-spinner), .completion-ring, .complete .update-button, .leaving { animation: none; }
		.complete .completion-ring { animation: none; opacity: 0; }
		.complete .completion-check { animation: none; opacity: 1; stroke-dashoffset: 0; }
		.spark, .halo { display: none; }
		.tone-dot.busy { animation: none; }
		.leaving .update-button { animation: none; opacity: 0; }
	}
</style>
