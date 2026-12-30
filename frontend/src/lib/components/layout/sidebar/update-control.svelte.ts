/**
 * Application updates, as the one mounted update button knows them.
 *
 * DesktopUpdateButton owns the whole flow: the only poll, the snapshot, what the
 * next step is and every request. While it is mounted it lends that here, so the
 * phone's Workers sheet can show the same state and press the same buttons
 * without a second copy of either.
 */
import type { ActionResult, Blocker, BlockerView, OutcomeView, UpdateOperation, WaitingFields, WaitingView } from '$lib/components/settings/pages/update-waiting';
import type { ProviderUpdate } from '$lib/components/settings/pages/update-providers';
import type { CheckResult } from './update-check-result';

// Waiting fields (install_state, blocked_by...) come from update-waiting.ts; older peers omit them.
export type Worker = WaitingFields & { device_id: string; device_name: string; is_self?: boolean; phase: string; supported: boolean; online: boolean; allow_updates: boolean; version?: string | null; running_version?: string | null; percent?: number | null; message?: string | null; error?: string | null; reason?: string | null; release?: string | null; notes?: string | null; request_pending?: boolean; channel?: string | null; checked_at?: number | null; role?: Role; label?: string; deferred?: boolean; notice?: string | null; remedy?: 'installer' | null; data_kept?: boolean; installer_recommended?: boolean; providers?: ProviderUpdate[] | null; providers_checking?: boolean | null; reading?: boolean | null };
/** The server's next step (app/core/update_workers.py plan()). Older servers omit it. */
export type Plan = { action?: 'install' | 'download' | 'check'; ready?: boolean; held?: string | null };
export type Snapshot = { allow_updates: boolean; update_all_workers: boolean; server_time?: number; workers: Worker[]; operation?: UpdateOperation | null; plan?: Plan | null };
// excluded: not part of this update (offline, no updater, disabled, current, nothing offered).
// unknown: an included worker whose state cannot be trusted; restart waits for it.
export type Role = 'excluded' | 'preparing' | 'available' | 'staged' | 'unknown';
/** A worker, its part in the next update in words, and what its restart waits for. */
export type WorkerRow = { worker: Worker; role: Role; label: string; wait: WaitingView | null };
/** A chat still running on a worker that refused to restart (#1818). */
export type Busy = { session_id: string; title: string; tasks: string[] };
/** `providers_only`: this worker was asked to update providers, not AI Shuffle. */
export type ReceiptRow = ActionResult & { providers_only?: boolean; busy?: Busy[]; deferred?: boolean; blocked_by?: Blocker[] | null; monitor_serving_idle_seconds?: number | null };
/** `request_state: 'not_sent'`: a preflight refusal; nothing reached any worker. */
/** `sent` is what the server actually sent; `held` says why it sent less than asked (a check instead of an install). */
/** `changed`: it would have gone past the workers that were shown, so nothing was sent. */
export type Receipt = { changed?: boolean; reason?: string | null; request_state?: string | null; sent?: string | null; held?: string | null; results: ReceiptRow[] };
export type BusyGroup = { device_id?: string | null; device_name: string; busy: Busy[]; blockers: BlockerView[] | null };
/** The restart panel: work that kept a restart from running, what each worker's restart
 *  waits for now (live from the snapshot), the workers a finished update left behind,
 *  or workers only the latest installer can update. */
export type Panel = { kind: 'busy'; workers: BusyGroup[] } | { kind: 'waiting' } | { kind: 'outcome' } | { kind: 'installer' };

/** Every field is live. Names and rules are DesktopUpdateButton's own. */
export interface UpdateControl {
	/** There is something to update here: updates are allowed or a provider has one, the viewer may read them, and this is no agent preview. */
	readonly allowed: boolean;
	/** "Allow updates" is on. It covers AI Shuffle itself, not the providers. */
	readonly canCheck: boolean;
	readonly all: boolean;
	readonly rows: WorkerRow[];
	readonly operation: UpdateOperation | null;
	readonly outcome: OutcomeView | null;
	readonly headline: string;
	/** What went wrong or holds the restart, in words. A needed installer is `installer`. */
	readonly error: string;
	readonly receipt: string;
	/** Why a restart was not sent, on the phone: it would reach other workers than it named, or that could not be read. */
	readonly notSent: string;
	/** Why a check comes before the restart; empty when it does not. */
	readonly checkFirst: string;
	/** How the last manual check ended, by the workers' present state. */
	readonly answer: CheckResult | null;
	readonly pending: boolean;
	/** A manual check that has not been answered yet. */
	readonly checking: boolean;
	readonly preparing: boolean;
	readonly available: boolean;
	/** Claude Code and Antigravity: what taking their updates is called, or nothing. */
	readonly providerAction: string;
	/** They come before a restart that waits on the same worker. */
	readonly providersFirst: boolean;
	/** They are being updated and nothing else can be taken meanwhile. */
	readonly updatingProviders: string;
	readonly ready: boolean;
	/** An install is being verified, or has just finished. */
	readonly waiting: boolean;
	readonly celebrating: boolean;
	/** A stop or restart request is in flight. */
	readonly locked: boolean;
	readonly deferred: boolean;
	/** Workers in scope that only the latest installer can update, also those the update itself leaves out. */
	readonly installer: WorkerRow[];
	readonly dataKept: boolean;
	/** Only a finished update that left workers behind is left to show. */
	readonly outcomeOnly: boolean;
	readonly restartWaits: { worker: Worker; view: WaitingView }[];
	readonly panel: Panel | null;
	readonly panelLabel: string;
	/** What keeps the restart choices away: a check, a worker that gave no answer, or a download or provider update. */
	readonly hold: string;
	/** A new check can end that. */
	readonly checkHelps: boolean;
	readonly offerStop: boolean;
	readonly offerWhenIdle: boolean;
	readonly offerCancel: boolean;
	/** The sheet is open: it shows what is said, so the bell stays quiet, and reads the state afresh. */
	watch(open: boolean): void;
	check(): Promise<void>;
	/** Download, with the provider updates, or install once every worker is ready. Running work refuses it and opens the panel. */
	advance(): Promise<unknown>;
	/** Only the provider updates: beside a worker that needs the installer. */
	updateProviders(): Promise<unknown>;
	restartLater(mode: 'when_idle' | 'stop'): Promise<void>;
	cancelRestart(): Promise<void>;
	openPanel(panel: Panel): void;
	closePanel(): void;
	closeOutcome(): void;
}

let mounted = $state.raw<UpdateControl | null>(null);

export const updateControl = {
	get current(): UpdateControl | null {
		return mounted;
	},
	/** Returns the way to take it back. */
	lend(control: UpdateControl): () => void {
		mounted = control;
		return () => {
			if (mounted === control) mounted = null;
		};
	}
};
