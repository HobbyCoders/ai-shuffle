/**
 * One notice for all the provider updates this worker found at startup, in the
 * phone app only: it has no update button. Everywhere else the sidebar update
 * button installs them with AI Shuffle's own update (DesktopUpdateButton.svelte),
 * and asking here only tells that button to look again.
 *
 * The worker only looks. Nothing is installed until the owner presses Update
 * here or in Settings > Providers, where each provider also has the switch
 * that turns its check off. Closing a banner hides that version in this
 * browser; the next version shows again.
 */
import { getErrorMessage } from '$lib/api/client';
import { getAntigravityStatus, updateAntigravity } from '$lib/api/antigravity';
import { getCliUpdates, getClaudeCliInstallation, updateClaudeCli, type CliUpdate } from '$lib/api/claude-cli';
import { liveBanners, notify } from '$lib/stores/notifications';

type Provider = CliUpdate['provider'];

const DISMISSED_KEY = 'ai-shuffle-cli-update-dismissed';
/** The worker's check runs in the background after it starts: ask once more later. */
export const SETTLE_MS = 30_000;
const POLL_MS = 2000;
const JOB_LIMIT_MS = 15 * 60_000;
const RESULT_MS = 8000;
/** The sidebar update button re-reads every worker's status on this. */
const BUTTON_EVENT = 'application-update-policy';

/** The action always applies to the exact list the owner saw. */
let shown: { id: string; updates: CliUpdate[]; stage: 'offer' | 'progress' | 'result' } | null = null;
let running = false;
let recheckAfterUpdate = false;
let installed = false;
let asking = false;
let timer: ReturnType<typeof setTimeout> | null = null;
let stopWatching: (() => void) | null = null;

function dismissedVersions(): Record<string, string> {
	try {
		const raw = JSON.parse(localStorage.getItem(DISMISSED_KEY) ?? '{}');
		return raw && typeof raw === 'object' ? raw : {};
	} catch {
		return {};
	}
}

function rememberDismissed(updates: CliUpdate[]): void {
	try {
		const versions = dismissedVersions();
		for (const update of updates) versions[update.provider] = update.latest_version;
		localStorage.setItem(DISMISSED_KEY, JSON.stringify(versions));
	} catch { /* storage off: the banner shows again on the next load */ }
}

/** Programmatic replacement is not a dismissal by the owner. */
function drop(): void {
	if (shown) notify.dismissLive(shown.id);
	shown = null;
}

function show(available: CliUpdate[]): void {
	const dismissed = dismissedVersions();
	const updates = available.filter((u) => Object.hasOwn(jobs, u.provider) && dismissed[u.provider] !== u.latest_version);
	if (!updates.length) {
		if (shown?.stage === 'offer') drop();
		return;
	}
	// A settle/reconnect check can still list failed or unfinished jobs. Don't
	// replace their result with a second offer for those same versions.
	if (shown?.stage === 'result' && updates.every((u) => shown?.updates.some((prev) =>
		prev.provider === u.provider && prev.latest_version === u.latest_version))) return;
	if (shown?.stage === 'offer' && JSON.stringify(shown.updates) === JSON.stringify(updates)) return;
	drop();
	const multiple = updates.length > 1;
	const [first] = updates;
	const message = multiple
		? updates.map((u) => `${u.name} ${u.installed_version} → ${u.latest_version}`).join('; ')
		: `${first.name} ${first.latest_version} is available. This worker has ${first.installed_version}.`;
	const id = notify.banner(message, {
		title: multiple ? `${updates.length} provider updates on this worker` : undefined,
		severity: 'info', category: 'cli-update', duration_ms: 0,
		action: { label: multiple ? 'Update all' : 'Update', onClick: () => void runUpdates(updates) },
		onDismiss: () => rememberDismissed(updates)
	});
	shown = { id, updates, stage: 'offer' };
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

interface JobResult { state: string; message: string | null }

async function claudeJob(): Promise<JobResult> {
	// This worker only: the notice names this worker, whatever "Update all workers" says.
	let status = await updateClaudeCli(true);
	const until = Date.now() + JOB_LIMIT_MS;
	while (status.job?.state === 'running' && Date.now() < until) {
		await sleep(POLL_MS);
		status = await getClaudeCliInstallation();
	}
	return { state: status.job?.state ?? 'failed', message: status.job?.message ?? null };
}

async function antigravityJob(): Promise<JobResult> {
	let job = await updateAntigravity();
	const until = Date.now() + JOB_LIMIT_MS;
	while (job.state === 'running' && Date.now() < until) {
		await sleep(POLL_MS);
		job = (await getAntigravityStatus()).install;
	}
	return { state: job.state, message: job.message ?? job.error ?? null };
}

// Adding a provider to CliUpdate requires an explicit local update job.
const jobs: Record<Provider, () => Promise<JobResult>> = { claude: claudeJob, antigravity: antigravityJob };

/** Keep failures local to one job so every selected provider gets a result. */
async function runJob({ provider, name }: CliUpdate) {
	const failed = `${name} could not be updated. Try again in Settings > Providers.`;
	try {
		const job = await jobs[provider]();
		if (job.state === 'succeeded') return { state: job.state, message: job.message || `${name} is up to date.` };
		if (job.state === 'running') {
			return { state: job.state, message: `${name} is still updating. Settings > Providers shows the result.` };
		}
		return { state: 'failed', message: job.message || failed };
	} catch (e) {
		return { state: 'failed', message: getErrorMessage(e, failed) };
	}
}

async function runUpdates(updates: CliUpdate[]): Promise<void> {
	if (running || shown?.updates !== updates || shown.stage !== 'offer') return;
	running = true;
	const names = new Intl.ListFormat('en').format(updates.map((u) => u.name));
	drop();
	const progress = notify.banner(`Updating ${names}`, { severity: 'info', category: 'cli-update', duration_ms: 0 });
	shown = { id: progress, updates, stage: 'progress' };
	try {
		const results = await Promise.all(updates.map(runJob));
		if (!installed) return;
		const severity = results.some((r) => r.state === 'failed') ? 'error'
			: results.some((r) => r.state === 'running') ? 'info' : 'success';
		const message = results.map(({ message }, i) => {
			const { name } = updates[i];
			return results.length === 1 || message.includes(name) ? message : `${name}: ${message}`;
		}).join(' ');
		drop();
		const id = notify.banner(message, {
			severity, category: 'cli-update', duration_ms: severity === 'error' ? 0 : RESULT_MS
		});
		shown = { id, updates, stage: 'result' };
	} finally {
		running = false;
		if (recheckAfterUpdate) {
			recheckAfterUpdate = false;
			void checkCliUpdates();
		}
	}
}

/** Ask the worker what its start-time check found and show what is new. */
export async function checkCliUpdates(): Promise<void> {
	if (!installed) {
		if (typeof window !== 'undefined') window.dispatchEvent(new Event(BUTTON_EVENT));
		return;
	}
	if (asking) return;
	if (running) {
		recheckAfterUpdate = true;
		return;
	}
	asking = true;
	try {
		const { updates } = await getCliUpdates();
		if (!installed) return;
		if (running) recheckAfterUpdate = true;
		else show(updates);
	} catch {
		/* A worker that cannot answer has nothing to offer; the next ask tries again. */
	} finally {
		asking = false;
	}
}

/** The worker may have just started (first load, or live sync came back): ask now and once it has settled. */
export function recheckCliUpdates(): void {
	void checkCliUpdates();
	if (timer) clearTimeout(timer);
	timer = setTimeout(() => { timer = null; void checkCliUpdates(); }, SETTLE_MS);
}

/**
 * Start for a signed-in owner. Returns the teardown. Calling it again while
 * installed is a no-op.
 */
export function installCliUpdateNotice(): () => void {
	if (typeof window === 'undefined' || installed) return () => {};
	installed = true;
	// Closing or eviction clears the visible notice, not the job in flight.
	stopWatching = liveBanners.subscribe((live) => {
		if (shown && !live.some((b) => b.id === shown?.id)) shown = null;
	});
	recheckCliUpdates();
	return () => {
		installed = false;
		if (timer) clearTimeout(timer);
		timer = null;
		drop();
		stopWatching?.();
		stopWatching = null;
	};
}
