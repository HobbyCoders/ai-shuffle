/**
 * Shared computer-use status store.
 *
 * Polls `/api/v1/computer-use/status` and exposes live state consumed by the
 * global toggle (Settings > Security) and the "AI Shuffle is controlling
 * your screen" toast. There is exactly ONE poller per app instance: the
 * store is a module singleton and `start()`/`stop()` are ref-counted, so any
 * number of session views share a single timer.
 *
 * Cadence is adaptive. While the capability is available the status is
 * refreshed every 2 s for the local safety banner, every 500 ms in an active
 * open panel and every 10 s on idle peers. When the server says computer use is
 * unavailable there is nothing to react to, so the poll backs off to
 * `POLL_UNAVAILABLE_MS` (60 s) until it comes back. Polling pauses entirely
 * while the page is hidden (`document.visibilityState`) and resumes — with an
 * immediate refresh — when it becomes visible again. In the 2026-08-22 incident
 * this endpoint was hit 78 times in ten minutes from a single device while the
 * backend was already struggling, every call slow.
 */
import type { Snippet } from 'svelte';
import {
	controlComputerUse,
	type ComputerCommand,
	getComputerUseStatus,
	setComputerUseEnabled,
	setComputerUseInputMode,
	stopComputerUse,
	type ComputerUseInputMode,
	type ComputerUseStatus
} from '$lib/api/computerUse';
import { notify } from '$lib/stores/notifications';
import { get } from 'svelte/store';
import { isCallSurfaceActive, voiceCallState } from '$lib/services/voiceCall';

export const POLL_AVAILABLE_MS = 2_000;
export const POLL_UNAVAILABLE_MS = 60_000;

/** Interrupt sources that are a person's chat Stop (backend abort._USER_SOURCES). */
const USER_STOP_SOURCES = new Set(['user_stop', 'user_stopped', 'user_stopped_all']);

/** What the app was doing when it interrupted the turn (backend abort._APP_SOURCES). */
const APP_STOP_SOURCES: Record<string, string> = {
	server_shutdown: 'The app is shutting down',
	worker_update: 'This worker is updating',
	session_handoff: 'The chat is moving to another worker',
	app_stop: 'The app stopped the chat',
	checkout_cleanup: "The chat's checkout was removed",
	assistant: 'An assistant limit stopped the run',
	automation_timeout: 'The automation hit its time limit',
	lease_lost: 'This worker lost ownership of the turn',
	fence_superseded: 'Another worker took over the turn'
};

export interface StopNotice {
	title: string;
	detail: string;
}

/**
 * Why control ended, for the banner, from the status endpoint's
 * `stop_reason`. Only a person's Esc or Stop is described as theirs; an app
 * interrupt says what the app did. Null when there is nothing to report.
 */
export function stopNotice(reason: string | null | undefined): StopNotice | null {
	if (!reason || reason === 'call_ended') return null;
	const detail = 'You have control.';
	if (reason === 'escape') return { title: 'Stopped with Esc', detail };
	if (reason === 'user') return { title: 'Computer use stopped', detail };
	if (reason === 'takeover') return { title: 'You took over', detail: 'Reply in the chat to continue.' };
	if (reason === 'disabled') return { title: 'Turned off in Settings', detail };
	if (reason === 'completed') return { title: 'The turn ended', detail };
	if (reason.startsWith('interrupt:')) {
		const source = reason.slice('interrupt:'.length);
		if (USER_STOP_SOURCES.has(source)) return { title: 'Stopped from the chat', detail };
		return { title: APP_STOP_SOURCES[source] ?? 'The app interrupted the turn', detail };
	}
	// "stopped": a turn interrupt whose source was not recorded.
	return { title: 'The turn was stopped', detail };
}

function pageHidden(): boolean {
	return typeof document !== 'undefined' && document.visibilityState === 'hidden';
}

class ComputerUseStore {
	constructor(private readonly hostOnly = false) {}
	available = $state(true);
	reason = $state('ok');
	/** Why it is unavailable and what to do, from the server (null when available). */
	detail = $state<string | null>(null);
	enabled = $state(false);
	inputMode = $state<ComputerUseInputMode>('shared_desktop');
	active = $state(false);
	#handledByCall = $state(false);
	get showControls(): boolean {
		if (this.hostOnly && (!this.status || (computerUse.status && this.status.host_session_id === computerUse.sessionId))) return false;
		return this.active && (!!this.sessionId || this.hostOnly || !this.#handledByCall || this.connectionLost);
	}
	display = $state<number | null>(null);
	displayLabel = $state<string | null>(null);
	action = $state<string | null>(null);
	busy = $state(false);
	cursor = $state<ComputerUseStatus['cursor']>(null);
	geometry = $state<ComputerUseStatus['geometry']>(null);
	apps = $state<string[]>([]);
	secondsSince = $state<number | null>(null);
	stopReason = $state<string | null>(null);
	escapeAvailable = $state(false);
	overlayAvailable = $state(false);
	stopping = $state(false);
	connectionLost = $state(false);
	sessionId = $state<string | null>(null);
	panelOpen = $state(false);
	status = $state.raw<ComputerUseStatus | null>(null);
	pending = $state<ComputerCommand | null>(null);
	controlError = $state('');
	#revision = 0;
	#refreshAgain = false;
	#commandId = 0;
	#acknowledged = false;

	get escapeHint(): string {
		return this.escapeAvailable && !this.controlError ? 'Press Esc on that computer to stop.' : '';
	}

	/** Shown for the whole task, folded or not. Esc needs no such line: it is
	    only armed while the agent uses the real mouse and keyboard. */
	get warning(): string {
		return this.active && !this.connectionLost && !this.overlayAvailable ? 'No screen overlay.' : '';
	}

	/** What is happening, in a few words, and what it means for the person there. */
	get state(): StopNotice {
		const say = (title: string, detail = '') => ({ title, detail });
		if (this.connectionLost) return say('Connection lost', 'Desktop status is unknown.');
		if (!this.status) return say('Checking the desktop');
		if (!this.active) return stopNotice(this.stopReason) ?? say('Computer use stopped', 'You have control.');
		if (!this.sessionId && !this.status.host_session_id) return say('Computer use is active on this host');
		if (this.status.taken_over) return say('You took over', 'Reply in the chat to continue.');
		if (this.status.approved_task) return say('Using this computer');
		if (this.status.voice_control) return say('The call controls this computer');
		switch (this.status.mode) {
			case 'paused': return say('You have control', 'The agent is paused.');
			case 'waiting': return say('Waiting for the mouse', 'It starts at the next quiet moment.');
			case 'borrowing': case 'foreground': return say('Using the mouse');
			default: return say('Working in the background', 'Your mouse and keyboard are free.');
		}
	}

	/** What it does in {@link place}; together they replace the state's title. */
	get verb(): string {
		return this.status?.approved_task ? 'Using'
			: ['borrowing', 'foreground'].includes(this.status?.mode ?? '') ? 'Using the mouse in' : 'Working in';
	}

	/** The app being worked in, where that is known. */
	get place(): string {
		if (!this.status || !this.active || this.connectionLost || this.status.taken_over) return '';
		// Several approved apps don't say which one is in use.
		if (this.status.approved_task) return this.status.app || (this.apps.length === 1 ? this.apps[0] : '');
		if (this.status.voice_control || ['paused', 'waiting'].includes(this.status.mode ?? '')) return '';
		return this.status.app ?? '';
	}

	/** Whether the agent is doing something now, rather than held or unknown. */
	get working(): boolean {
		return this.active && !this.connectionLost && this.status?.mode !== 'paused' && !this.status?.taken_over;
	}

	// The floating dock can overlap a narrow or expanded panel. While open,
	// the panel renders the same local safety switch below its own controls.
	hostBanner = $state.raw<Snippet | null>(null);
	peerName = $state('Remote worker');
	hostName = $state('Local');
	get workerName(): string {
		if (this.status?.remote) return this.peerName;
		return localComputer.showControls && computerUse.active ? computerUse.hostName : '';
	}

	selectSession(id: string | null, peerName = 'Remote worker', hostName = 'Local') {
		this.peerName = peerName;
		this.hostName = hostName;
		if (id === this.sessionId) return;
		this.sessionId = id;
		this.stopGuarded = false;
		// A stalled peer must not hold up the next chat. Its old revision
		// owns neither the status nor the timer after the switch.
		this.#inFlight = null;
		this.#refreshAgain = false;
		this.#commandId++;
		this.status = null;
		this.escapeAvailable = false;
		this.active = false;
		this.#wasActive = false;
		this.controlError = '';
		this.connectionLost = false;
		this.stopReason = null;
		this.pending = null;
		this.#changed();
	}

	stopGuarded = $state(false);
	#stopTimer?: ReturnType<typeof setTimeout>;

	// Only switching surfaces or removing the row above Stop can arm this.
	guardStop() {
		if (!this.#polling || !this.showControls) return;
		clearTimeout(this.#stopTimer);
		this.stopGuarded = true;
		this.#stopTimer = setTimeout(() => this.stopGuarded = false, 600);
	}

	stopKey = (e: KeyboardEvent) => {
		if ((e.key === 'Enter' || e.key === ' ') && (e.repeat || this.stopGuarded)) e.preventDefault();
	};

	showPanel(open: boolean) {
		if (open !== this.panelOpen) {
			this.guardStop();
			localComputer.guardStop();
		}
		this.panelOpen = open;
		if (!open && this.status) this.status = { ...this.status, image: null, frame_id: null };
		this.#changed();
	}

	// An old poll must never put another chat's frame back, even if that
	// chat is reopened before the network answers. Keep one request in flight.
	#changed() {
		this.#revision++;
		this.#clearTimer();
		if (this.#inFlight !== null) this.#refreshAgain = true;
		else if ((this.#polling || this.panelOpen) && !pageHidden()) void this.refresh();
	}

	async control(command: ComputerCommand) {
		const session = this.sessionId;
		const safety = command === 'stop' || command === 'pause';
		const key = safety ? null : this.status?.control_id ?? null;
		if (!session || (!safety && !key) || this.pending === 'stop') return;
		if (command !== 'stop' && (this.status?.voice_control || (this.pending && command !== 'pause'))) return;
		this.#acknowledged = false;
		this.pending = command;
		this.controlError = '';
		const commandId = ++this.#commandId;
		this.#revision++;
		try {
			await controlComputerUse(session, key, command);
			// Don't re-enable the old label between a successful command and
			// the poll that shows its result. Stop can still preempt this.
			if (commandId === this.#commandId) this.#acknowledged = command === 'pause' || command === 'resume';
		} catch {
			if (commandId === this.#commandId && command === 'stop') this.escapeAvailable = false;
			if (commandId === this.#commandId) this.controlError = command === 'stop'
				? 'Could not confirm Stop. Use Stop in chat.'
				: 'Could not confirm the change. Check the current desktop status.';
		} finally {
			if (commandId === this.#commandId) {
				if (!this.#acknowledged) this.pending = null;
				this.#changed();
			}
		}
	}

	#timer: ReturnType<typeof setTimeout> | null = null;
	#subscribers = 0;
	static #hostActive = false;
	#wasActive = false;
	#polling = false;
	#inFlight: number | null = null;
	#visibilityHandler: (() => void) | null = null;

	/** Current poll interval, derived from the last known availability. */
	get pollIntervalMs(): number {
		if (this.panelOpen && this.active) return 500;
		if (this.status?.remote && !this.active && !this.panelOpen) return 10_000;
		return this.available ? POLL_AVAILABLE_MS : POLL_UNAVAILABLE_MS;
	}

	/** Whether a poll loop is currently armed (for tests / diagnostics). */
	get polling(): boolean {
		return this.#polling;
	}

	async refresh() {
		// One request in flight at a time: a slow backend must not let the
		// timer stack requests on top of each other.
		if (this.#inFlight !== null) return;
		const revision = this.#revision;
		this.#inFlight = revision;
		try {
			const previous = this.status;
			const known = previous?.image ? previous.frame_id ?? undefined : undefined;
			const s = await getComputerUseStatus(this.sessionId, this.panelOpen, known);
			if (revision !== this.#revision) return;
			this.status = { ...s, image: this.panelOpen && s.active && s.frame_id
				? s.image ?? (known === s.frame_id ? previous?.image : null) : null };
			this.connectionLost = false;
			this.available = s.available;
			this.reason = s.reason;
			this.detail = s.detail ?? null;
			this.enabled = s.enabled;
			this.inputMode = s.input_mode === 'dedicated_desktop' ? 'dedicated_desktop' : 'shared_desktop';
			this.active = s.active;
			// An active call dock can stand in for the local safety bar, never
			// for the Stop button in the controlling chat.
			const call = get(voiceCallState);
			this.#handledByCall = s.voice_control === true && !!call.computerControl
				&& isCallSurfaceActive(call, call.sessionId);
			this.display = s.display;
			this.displayLabel = s.display_label;
			this.action = s.action ?? null;
			this.busy = s.busy ?? false;
			this.cursor = s.cursor ?? null;
			this.geometry = s.geometry ?? null;
			this.apps = s.apps ?? [];
			this.secondsSince = s.seconds_since ?? null;
			this.stopReason = s.stop_reason ?? null;
			this.escapeAvailable = s.escape_available ?? false;
			this.overlayAvailable = s.overlay_available ?? false;
			// The local host has one activity edge, regardless of which chat
			// shows it. A peer has its own independent safety indicator.
			if (!this.sessionId || s.remote) {
				const remote = !!this.sessionId;
				const active = this.hostOnly ? s.active : this.showControls;
				const wasActive = remote ? this.#wasActive : ComputerUseStore.#hostActive;
				if (active && !wasActive && !computerUse.panelOpen && s.mode !== 'paused' && !s.taken_over) {
					notify(`AI Shuffle is controlling ${s.display_label ?? 'your screen'}`, {
						severity: 'info', duration_ms: 4000
					});
				}
				if (remote) this.#wasActive = active;
				else ComputerUseStore.#hostActive = active;
			}
		} catch {
			if (revision === this.#revision) {
				this.connectionLost = true;
				if (this.status) this.status = { ...this.status, image: null, frame_id: null };
				this.escapeAvailable = false;
			}
		} finally {
			if (revision === this.#revision && this.#acknowledged) {
				this.#acknowledged = false;
				this.pending = null;
			}
			if (this.#inFlight === revision) {
				this.#inFlight = null;
				if (this.#refreshAgain) {
					this.#refreshAgain = false;
					if (!pageHidden()) await this.refresh();
				} else this.#schedule();
			}
		}
	}

	/** Release host input immediately; don't wait for the next status poll. */
	async halt() {
		if (this.sessionId) return this.control('stop');
		if (this.stopping) return;
		this.stopping = true;
		this.controlError = '';
		this.#revision++;
		try {
			await stopComputerUse();
			this.#revision++;
			this.active = false;
			ComputerUseStore.#hostActive = false;
			this.stopReason = 'user';
			this.cursor = null;
			this.geometry = null;
			this.apps = [];
			this.display = null;
			this.displayLabel = null;
		} catch {
			this.controlError = 'Could not stop computer use. Use Stop in chat.';
		} finally {
			this.escapeAvailable = false;
			this.stopping = false;
		}
	}

	/** Begin polling. Ref-counted: multiple components share one loop. */
	start() {
		this.#subscribers++;
		if (this.#polling) return;
		this.#polling = true;
		this.#installVisibilityListener();
		void this.#tick();
	}

	/** Stop polling when the last consumer unmounts. */
	stop() {
		this.#subscribers = Math.max(0, this.#subscribers - 1);
		if (this.#subscribers > 0) return;
		this.#polling = false;
		clearTimeout(this.#stopTimer);
		this.stopGuarded = false;
		if (!this.hostOnly) ComputerUseStore.#hostActive = false;
		this.#clearTimer();
		this.#removeVisibilityListener();
		this.#revision++;
		this.#refreshAgain = false;
		this.status = null;
	}

	/** Set the global computer-use toggle (persisted server-side). */
	async setEnabled(on: boolean) {
		const prev = this.enabled;
		// Optimistic flip; rolled back below if the server rejects it.
		this.enabled = on;
		if (!on) {
			this.#revision++;
			this.status = null;
		}
		try {
			const res = await setComputerUseEnabled(on);
			this.enabled = res.enabled;
		} catch (e) {
			console.warn('computer-use toggle failed', e);
			this.enabled = prev;
		}
		await this.refresh();
	}

	/** Say whether only agents use this computer (persisted server-side). */
	async setInputMode(mode: ComputerUseInputMode) {
		const prev = this.inputMode;
		// A poll already in flight carries the old mode; drop its answer.
		this.#revision++;
		this.inputMode = mode;
		try {
			const res = await setComputerUseInputMode(mode);
			this.inputMode = res.input_mode;
		} catch (e) {
			console.warn('computer-use input mode change failed', e);
			this.inputMode = prev;
		}
		await this.refresh();
	}

	// ── poll loop ──────────────────────────────────────────────────────

	async #tick() {
		if (!this.#polling) return;
		if (pageHidden()) {
			// Nothing to show in a hidden tab; the visibility listener restarts
			// the loop when the page is shown again.
			this.#clearTimer();
			return;
		}
		await this.refresh();
	}

	#schedule() {
		this.#clearTimer();
		if (!this.#polling || pageHidden()) return;
		this.#timer = setTimeout(() => {
			this.#timer = null;
			void this.#tick();
		}, this.pollIntervalMs);
	}

	#clearTimer() {
		if (this.#timer !== null) {
			clearTimeout(this.#timer);
			this.#timer = null;
		}
	}

	#installVisibilityListener() {
		if (typeof document === 'undefined' || this.#visibilityHandler) return;
		this.#visibilityHandler = () => {
			if (!this.#polling) return;
			if (pageHidden()) {
				this.#clearTimer();
			} else if (this.#timer === null) {
				// Came back to the foreground with no timer armed: refresh now
				// rather than waiting out a (possibly 60 s) interval.
				void this.#tick();
			}
		};
		document.addEventListener('visibilitychange', this.#visibilityHandler);
	}

	#removeVisibilityListener() {
		if (typeof document === 'undefined' || !this.#visibilityHandler) return;
		document.removeEventListener('visibilitychange', this.#visibilityHandler);
		this.#visibilityHandler = null;
	}
}

export const computerUse = new ComputerUseStore();
// Local Stop must stay reachable even if the selected chat's worker is slow
// or off line. This second subscriber never opens a panel or requests pixels.
export const localComputer = new ComputerUseStore(true);
