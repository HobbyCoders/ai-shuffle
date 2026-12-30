<script lang="ts">
	/**
	 * The voice island: the one voice UI while you are away from the chat you
	 * dictate into or talk to, and for dictation started with the hotkey.
	 *
	 * Closed it is a pill with the voice's dots, one word and the time. A tap
	 * opens it; a tap on it, a tap outside or Escape closes it again. It draws
	 * in the notification dock under the page header until it is moved
	 * (voice-island-move.svelte.ts).
	 *
	 * Dictation and a call can run together. There is still one island: the
	 * pill shows the dictation, which is short and can lose words, and opening
	 * it shows the call with all its buttons underneath.
	 *
	 * Escape never discards words by surprise: on an open island it only
	 * closes. On a closed one it discards the dictation, as in the composer.
	 * Finished words that could not be delivered stay here until they are
	 * copied or discarded with their button.
	 *
	 * In the desktop app the call's controls can also pop out into their own
	 * always-on-top window (desktop/src/main/call-popout.ts). This page keeps the
	 * call and the audio: the window only mirrors the state below and sends button
	 * presses back. The Android app's ongoing call notification does the same
	 * (voiceCallNative.ts): it keeps the call alive behind the lock screen.
	 */
	import { onMount, tick, untrack } from 'svelte';
	import { get } from 'svelte/store';
	import { ArrowUpRight, Check, CircleAlert, Copy, Mic, MicOff, Phone, PhoneOff, PictureInPicture2, ScreenShareOff, Trash2, Undo2, VideoOff, Volume2, VolumeX, X } from 'lucide-svelte';
	import NotificationSlot from '$lib/components/NotificationSlot.svelte';
	import { DOCK_ORDER } from '$lib/stores/notification-dock.svelte';
	import { ASTRA_CONTROL_MODEL } from '$lib/constants/voice-engines';
	import { play, settled } from '$lib/motion/move';
	import { springs } from '$lib/motion/spring';
	import { phoneHome } from '$lib/navigation/phone-home.svelte';
	import { composerDictation } from '$lib/services/composerDictation';
	import { desktop, type DesktopCallState } from '$lib/services/desktop';
	import { cancelVoiceInput, clearError, copyUndelivered, dropUndelivered, globalSttAudio, globalSttState, globalSttUpload, triggerToggle } from '$lib/services/globalStt';
	import { hangup, isCallSurfaceActive, MIC_PROBLEM_LABEL, reconcileVoiceCall, showCallNotice, toggleAgent, toggleMic, voiceCallState } from '$lib/services/voiceCall';
	import { nativeCallControls, NOTIFICATIONS_OFF_NOTICE } from '$lib/services/voiceCallNative';
	import { stopVideo, voiceVideoState } from '$lib/services/voiceVideo';
	import { activeSession } from '$lib/stores/active-session';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { layout } from '$lib/stores/layout.svelte';
	import PcSoundButton from './PcSoundButton.svelte';
	import VoiceAura from './VoiceAura.svelte';
	import { callAuraMode, levelFromBands } from './voice-aura';
	import { islandEscape } from './voice-island-escape';
	import { createIslandMove } from './voice-island-move.svelte';

	let { onReturn }: { onReturn: (sessionId: string) => void } = $props();

	const bodyId = $props.id();
	const titleOf = (id: string | null | undefined, fallback: string) => $sessions.find((s) => s.id === id)?.title || fallback;

	// --- The call -----------------------------------------------------------------
	const call = $derived($voiceCallState);
	const callUp = $derived(isCallSurfaceActive(call, call.sessionId));
	const callAway = $derived(callUp && (phoneHome.open || $activeSession.sessionId !== call.sessionId || $layout.activeView?.type !== 'session'));
	const micProblem = $derived(call.status === 'live' && !call.micMuted && !!call.micProblem);
	const callTitle = $derived(titleOf(call.sessionId, 'Voice session'));
	const callLabel = $derived(call.computerControl
		? `PC control · ${micProblem ? MIC_PROBLEM_LABEL : call.status}`
		: micProblem ? MIC_PROBLEM_LABEL : `Voice call · ${call.status}`);
	const callWord = $derived(call.status === 'connecting' ? 'Connecting'
		: call.status === 'reconnecting' ? 'Reconnecting'
		: call.micMuted ? 'Muted'
		: micProblem ? 'No mic'
		: call.computerControl ? 'PC control' : 'Talking');
	// Camera or screen video going to the call: its Stop is one tap away on every page.
	const video = $derived($voiceVideoState);
	const sharing = $derived(callAway && video.phase !== 'off');
	const videoLabel = $derived(video.phase === 'requesting' ? 'Cancel video request' : video.source === 'screen' ? 'Stop sharing screen' : 'Stop camera');

	// --- Dictation ----------------------------------------------------------------
	const stt = $derived($globalSttState);
	/** The chat whose message box is being dictated into, out of sight. */
	const draft = $derived(stt.source === 'composer' && $composerDictation && (!$composerDictation.attached || phoneHome.open) ? $composerDictation : null);
	/** The dictation is this island's. A composer in sight shows its own. */
	const own = $derived(stt.source === 'global' || !!draft);
	const busy = $derived(own && (stt.isPreparing || stt.isRecording || stt.isTranscribing));
	const recording = $derived(own && stt.isRecording);
	/** Finished words that reached neither their chat nor the clipboard. A new dictation goes first. */
	const kept = $derived(busy ? null : stt.undelivered);
	const error = $derived(own ? stt.error : null);
	const dictating = $derived(busy || !!error || !!kept);
	const failure = $derived(error ?? kept?.error ?? null);
	const words = $derived(kept ? kept.text : [...stt.segments, stt.partial].join(' ').trim());
	const dictationWord = $derived(!busy ? 'Failed' : stt.isPreparing ? 'Starting' : recording ? 'Listening' : 'Transcribing');
	const dictationLabel = $derived(!busy ? 'Voice input'
		: stt.isPreparing ? 'Getting microphone ready…'
		: recording ? 'Listening…' : 'Transcribing…');
	/** The chat the words are for. Undefined: they are for no chat. */
	const chatId = $derived(kept ? kept.sessionId : draft?.sessionId);
	const dictationTarget = $derived(chatId !== undefined ? `${busy ? 'Goes to ' : ''}${titleOf(chatId, 'Chat draft')}` : busy ? 'Goes to your cursor and the clipboard' : 'Voice input');
	const hint = $derived(stt.isPreparing ? 'Start speaking when it says “Listening”.'
		: stt.isTranscribing ? 'Finishing your transcript…'
		: stt.mode === 'batch' ? 'Speak naturally. Your words show when you finish.' : 'Speak naturally.');

	// --- The pop-out window ---------------------------------------------------------
	const popout = desktop?.voiceCall ?? null;
	const nativeCall = nativeCallControls();
	let poppedOut = $state(false);
	const callShown = $derived(callAway && !poppedOut);
	const visible = $derived(dictating || callShown);

	// --- The clock ------------------------------------------------------------------
	let dictationStart = $state<number | null>(null);
	$effect(() => { dictationStart = stt.isRecording ? Date.now() : null; });
	const since = $derived(dictating ? (busy ? dictationStart : null) : callShown && call.status !== 'connecting' ? call.startedAt : null);
	let now = $state(Date.now());
	$effect(() => {
		if (!since) return;
		now = Date.now();
		const timer = setInterval(() => (now = Date.now()), 1000);
		return () => clearInterval(timer);
	});
	function clock(from: number | null): string {
		if (!from) return '';
		const seconds = Math.max(0, Math.floor((now - from) / 1000));
		return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
	}
	const time = $derived(busy && stt.isTranscribing && $globalSttUpload !== null && $globalSttUpload < 1
		? `${Math.round($globalSttUpload * 100)}%` : clock(since));

	// --- What the pill says -----------------------------------------------------------
	const callTone = $derived(micProblem || (call.status === 'live' && call.micMuted) ? 'warn' : 'normal');
	const tone = $derived(dictating ? (failure ? 'error' : 'normal') : callTone);
	const word = $derived(dictating ? (failure ? 'Failed' : dictationWord) : callWord);
	const target = $derived(dictating ? dictationTarget : call.computerControl ? `PC control · ${callTitle}` : callTitle);
	const announce = $derived(dictating ? dictationLabel : call.status === 'live' && call.micMuted ? `${callLabel}, microphone muted` : callLabel);
	const auraMode = $derived(!dictating ? callAuraMode(call)
		: recording ? 'listening' : busy ? 'thinking' : 'off');
	/** Read once per frame by the dots. */
	function level(): number {
		if (dictating) return levelFromBands(get(globalSttAudio).bands);
		const live = get(voiceCallState);
		return live.micMuted || live.agentSpeaking ? 0 : Math.max(0, Math.min(live.level ?? 0, 1)) ** 0.75;
	}

	// --- Open and closed ----------------------------------------------------------------
	let open = $state(false);
	let card = $state<HTMLElement>();
	let main = $state<HTMLElement>();
	let more = $state<HTMLElement>();
	let spoken = $state<HTMLElement>();
	let area = $state<HTMLElement>();

	const refocus = () => void tick().then(() => main?.focus({ preventScroll: true }));
	const mover = createIslandMove({ card: () => card, area: () => area, refocus });

	/** What had the keyboard before it came to the island. */
	let origin: HTMLElement | null = null;
	function focusIn(event: FocusEvent) {
		const from = event.relatedTarget;
		if (from instanceof HTMLElement && !card?.contains(from)) origin = from;
	}
	/** A button that goes away with its action hands the keyboard back. Text also lands where the cursor is. */
	function handBack() {
		if (!card?.contains(document.activeElement)) return;
		if (origin?.isConnected) origin.focus({ preventScroll: true });
		else main?.focus({ preventScroll: true });
	}

	function close() {
		if (more?.contains(document.activeElement)) main?.focus({ preventScroll: true });
		open = false;
	}
	function finish() {
		handBack();
		triggerToggle();
	}
	function dismiss() {
		handBack();
		open = false;
		if (busy) { cancelVoiceInput(); return; }
		if (error) clearError();
		if (kept) dropUndelivered();
	}
	function copy() {
		handBack();
		void copyUndelivered();
	}
	function end() {
		handBack();
		void hangup();
	}
	function openChat(id: string) {
		open = false;
		onReturn(id);
	}

	// An error opens the island by itself. Closed again, the pill still says so.
	$effect(() => { if (failure) open = true; });
	// The next voice starts as a pill.
	$effect(() => { if (!dictating) open = false; });
	$effect(() => { if (!visible) open = false; });

	$effect(() => {
		islandEscape.open = open;
		return () => { islandEscape.open = false; };
	});
	function escape(event: KeyboardEvent) {
		if (event.key !== 'Escape') return;
		event.preventDefault();
		event.stopImmediatePropagation();
		if (open && (busy || kept || !dictating)) {
			islandEscape.closed();
			close();
		} else if (!islandEscape.trailing(event)) dismiss();
	}
	$effect(() => {
		// Closed over kept words, Escape belongs to the page: only their button discards them.
		if (!open && (!dictating || kept)) return;
		window.addEventListener('keydown', escape, true);
		return () => window.removeEventListener('keydown', escape, true);
	});
	$effect(() => {
		if (!open) return;
		const outside = (event: PointerEvent) => {
			if (event.target instanceof Node && !card?.contains(event.target)) close();
		};
		window.addEventListener('pointerdown', outside, true);
		return () => window.removeEventListener('pointerdown', outside, true);
	});

	// --- Movement ------------------------------------------------------------------------
	/** Everything that changes the island's size. It springs from the last size to the new one. */
	const shape = $derived([open, word, dictating, callShown, sharing, !!failure, !!mover.position].join());
	let drawn: { card: HTMLElement; width: number; height: number; open: boolean } | null = null;
	let growing: Animation | null = null;
	$effect(() => {
		void shape;
		const el = card;
		if (!el) { drawn = null; return; }
		untrack(() => {
			const from = growing?.playState === 'running' ? { width: el.offsetWidth, height: el.offsetHeight } : drawn;
			growing?.cancel();
			const width = el.offsetWidth, height = el.offsetHeight;
			if (from && drawn?.card === el && (from.width !== width || from.height !== height)) {
				growing = play(el, [
					{ width: `${from.width}px`, height: `${from.height}px` },
					{ width: `${width}px`, height: `${height}px` }
				], { spring: open ? springs.bouncy : springs.move });
				// Not `more`: the dock draws the island, and binds it, after this runs.
				const inner = el.querySelector<HTMLElement>('.more');
				if (growing && open && !drawn.open && inner) {
					// Its lines are set for the full width from the start, so no word jumps.
					inner.style.width = `${width - 2}px`;
					void settled(growing).then(() => { inner.style.width = ''; });
					play(inner, [{ opacity: 0, transform: 'translateY(-8px)' }, { opacity: 1, transform: 'none' }], { delay: 70 });
				}
			}
			drawn = { card: el, width, height, open };
		});
	});
	// The newest words stay in view.
	$effect(() => {
		void words;
		if (spoken) spoken.scrollTop = spoken.scrollHeight;
	});

	// --- The call outside this page ----------------------------------------------------------
	function snapshot(): DesktopCallState {
		return { label: callLabel, title: callTitle, micMuted: !!call.micMuted, agentMuted: !!call.agentMuted, micProblem };
	}
	async function popOut() {
		if (!popout || !call.sessionId) return;
		poppedOut = (await popout.open(snapshot()).catch(() => false)) === true;
	}
	function bringBack() {
		// Don't depend on a closed event from a window that may already be gone.
		poppedOut = false;
		popout?.close();
	}

	// Keep the popped-out window in step with the call; close it when the call ends.
	$effect(() => {
		if (!popout || !poppedOut) return;
		if (!callUp) {
			bringBack();
			return;
		}
		popout.update(snapshot());
	});

	// The phone app's call notification follows the call (title, mute, elapsed time).
	$effect(() => {
		nativeCall?.report(callUp ? { status: call.status, micMuted: !!call.micMuted, startedAt: call.startedAt ?? null } : null, titleOf(call.sessionId, ''));
	});

	onMount(() => {
		const offNative = nativeCall?.onCommand((command) => {
			const current = $voiceCallState;
			if (!isCallSurfaceActive(current, current.sessionId)) return;
			if (command === 'mute' && !current.micMuted) toggleMic();
			else if (command === 'unmute' && current.micMuted) toggleMic();
			else if (command === 'hangup') void hangup();
			else if (command === 'notifications-off') showCallNotice(NOTIFICATIONS_OFF_NOTICE);
		});
		const reconcile = () => {
			if (document.visibilityState === 'visible') void reconcileVoiceCall();
		};
		document.addEventListener('visibilitychange', reconcile);
		window.addEventListener('pageshow', reconcile);
		const offCommand = popout?.onCommand((command) => {
			const sessionId = $voiceCallState.sessionId;
			if (command === 'toggle-mic') toggleMic();
			else if (command === 'toggle-agent') toggleAgent();
			else if (command === 'hangup') void hangup();
			else if (command === 'return' && sessionId) onReturn(sessionId);
		});
		const offClosed = popout?.onClosed(() => { poppedOut = false; });
		return () => {
			document.removeEventListener('visibilitychange', reconcile);
			window.removeEventListener('pageshow', reconcile);
			mover.stop();
			offCommand?.();
			offClosed?.();
			offNative?.();
			// Nothing here would answer the pop-out's buttons any more.
			if (poppedOut) popout?.close();
		};
	});
</script>

{#snippet videoStop(text: string)}
	<button type="button" class="stop" class:act={!!text} class:round={!text} aria-label={videoLabel} title={videoLabel} onclick={stopVideo}>
		{#if video.source === 'screen'}<ScreenShareOff size={16} />{:else}<VideoOff size={16} />{/if}{text}
	</button>
{/snippet}

{#snippet callButtons()}
	<button type="button" class="round" aria-label={call.micMuted ? 'Unmute microphone' : 'Mute microphone'} aria-pressed={call.micMuted} onclick={toggleMic}>
		{#if call.micMuted}<MicOff size={18} />{:else}<Mic size={18} />{/if}
	</button>
	<button type="button" class="round end" aria-label={call.computerControl ? 'End call and stop PC control' : 'End voice call'} onclick={end}><PhoneOff size={18} /></button>
{/snippet}

{#snippet callDetails()}
	{#if micProblem}<p class="note warn">{MIC_PROBLEM_LABEL}</p>{/if}
	{#if call.notice}<p class="note">{call.notice}</p>{/if}
	<div class="acts">
		{#if sharing}{@render videoStop(video.phase === 'requesting' ? 'Cancel' : video.source === 'screen' ? 'Stop sharing' : 'Stop camera')}{/if}
		<button type="button" class="act" onclick={() => call.sessionId && openChat(call.sessionId)}><ArrowUpRight size={16} />Open chat</button>
		{#if !call.computerControl || call.model !== ASTRA_CONTROL_MODEL}
			<button type="button" class="act" aria-label={call.agentMuted ? 'Unmute speaker' : 'Mute speaker'} aria-pressed={call.agentMuted} onclick={toggleAgent}>
				{#if call.agentMuted}<VolumeX size={16} />{:else}<Volume2 size={16} />{/if}Speaker
			</button>
		{:else if call.status === 'live'}
			<PcSoundButton dock />
		{/if}
		{#if popout}
			<button type="button" class="act" aria-label="Pop out call controls" title="Keep the call controls on top of other apps" onclick={popOut}><PictureInPicture2 size={16} />Pop out</button>
		{/if}
		{@render putBack()}
	</div>
{/snippet}

{#snippet putBack()}
	{#if mover.position}
		<button type="button" class="act" aria-label="Put back at the top" title="Put back at the top" onclick={mover.putBack}><Undo2 size={16} />Put back</button>
	{/if}
{/snippet}

{#snippet recover()}
	<button type="button" class="act" onclick={bringBack}><Undo2 size={16} />Bring call controls back</button>
{/snippet}

{#snippet island()}
	<!-- A press never takes the focus: the field being dictated into keeps its cursor. Kept words can be selected. -->
	<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
	<aside class="island {tone}" class:open class:dragging={mover.dragging} aria-label="Voice" data-testid="voice-island" data-no-drawer-swipe
		bind:this={card} onmousedown={(event) => { if (!kept || event.target !== spoken) event.preventDefault(); }} onfocusin={focusIn}>
		<div class="dots"><VoiceAura mode={auraMode} {level} surface={() => card} /></div>
		<p class="sr-only" role="status">{announce}</p>
		<div class="line">
			<button type="button" class="main" bind:this={main} aria-expanded={open} aria-controls={open ? bodyId : undefined}
				aria-keyshortcuts="ArrowUp ArrowDown ArrowLeft ArrowRight Home"
				title={mover.position ? 'Drag or use the arrow keys to move. Home puts it back.' : 'Drag or use the arrow keys to move.'}
				onpointerdown={mover.start} onkeydown={mover.key}
				onclick={(event) => { if (mover.isTap(event)) { if (open) close(); else open = true; } }}>
				<span class="face">
					{#if tone === 'error'}<CircleAlert size={15} aria-hidden="true" />{:else if tone === 'warn'}<MicOff size={15} aria-hidden="true" />{/if}
					{#key word}<span class="word">{word}</span>{/key}
					{#if time}<span class="time">{time}</span>{/if}
					{#if dictating && callAway && !open}
						<span class="also {callTone}"><Phone size={14} aria-hidden="true" /><span class="sr-only">Voice call: {callWord}</span></span>
					{/if}
				</span>
				<span class={open ? 'target' : 'sr-only'}>{target}</span>
			</button>
			{#if open}
				{#if !dictating}{@render callButtons()}
				{:else if recording}
					<button type="button" class="round done" aria-label="Finish voice input" title="Finish dictation" onclick={finish}><Check size={18} /></button>
				{:else if !busy && !kept}
					<button type="button" class="round" aria-label="Dismiss voice input error" title="Dismiss (Esc)" onclick={dismiss}><X size={18} /></button>
				{/if}
			{:else if sharing}
				{@render videoStop('')}
			{/if}
		</div>
		{#if open}
			<div class="more" id={bodyId} bind:this={more}>
				{#if dictating}
					{#if error}<p class="note error" role="alert">{error}</p>{/if}
					{#if kept}<p class="note error" role="alert">{kept.error}</p>{/if}
					{#if words}<p class="words" bind:this={spoken}>{words}</p>{:else if busy}<p class="note">{hint}</p>{/if}
					{#if busy && stt.isTranscribing && $globalSttUpload !== null}
						<progress aria-label="Uploading recording" max="1" value={$globalSttUpload}></progress>
					{/if}
					<div class="acts">
						{#if kept}<button type="button" class="act" onclick={copy}><Copy size={16} />Copy</button>{/if}
						{#if chatId}
							{@const id = chatId}
							<button type="button" class="act" onclick={() => openChat(id)}><ArrowUpRight size={16} />Open chat</button>
						{/if}
						{#if busy || kept}<button type="button" class="act" aria-label="Discard voice input" onclick={dismiss}><Trash2 size={16} />Discard</button>{/if}
						{#if !callShown}{@render putBack()}{/if}
					</div>
					{#if callUp && poppedOut}
						<div class="acts second">{#if sharing}{@render videoStop('Stop')}{/if}{@render recover()}</div>
					{:else if callShown}
						<div class="second" role="group" aria-label="Voice call">
							<div class="line">
								<p class="other"><span class="face {callTone}">{#if callTone === 'warn'}<MicOff size={15} aria-hidden="true" />{/if}{callWord} <span class="time">{clock(call.startedAt)}</span></span><span class="target">{callTitle}</span></p>
								{@render callButtons()}
							</div>
							{@render callDetails()}
						</div>
					{/if}
				{:else}
					{@render callDetails()}
				{/if}
			</div>
		{/if}
	</aside>
{/snippet}

{#if visible}
	<!-- The area a moved island may cover: below the desktop title strip and inside the phone's safe areas. -->
	<div class="area" bind:this={area} aria-hidden="true"></div>
	{#if mover.position}
		<div class="float" style:--x={mover.position.x} style:--y={mover.position.y}>{@render island()}</div>
	{:else}
		<NotificationSlot order={DOCK_ORDER.voiceCall}>{@render island()}</NotificationSlot>
	{/if}
{:else if callUp && poppedOut}
	<NotificationSlot order={DOCK_ORDER.voiceCall}>
		<div class="island popped" data-voice-popped>
			<!-- The window has no video controls: Stop stays here. -->
			{#if sharing}{@render videoStop('Stop')}{/if}
			{@render recover()}
		</div>
	</NotificationSlot>
{/if}

<style>
	.island { position: relative; isolation: isolate; box-sizing: border-box; flex: none; width: max-content; max-width: 100%; overflow: hidden; border: 1px solid var(--border-strong); border-radius: 22px; background: color-mix(in oklab, var(--foreground) 5%, var(--popover)); color: var(--popover-foreground); box-shadow: var(--shadow-m); font-size: 14px; line-height: 20px; }
	.island.open { width: min(340px, 100%); }
	.island.warn { border-color: color-mix(in oklab, var(--warning) 45%, var(--border)); }
	.island.error { border-color: color-mix(in oklab, var(--destructive) 55%, var(--border)); }
	.island.dragging { cursor: grabbing; }

	/* The voice's dots run along the bottom edge, behind everything. */
	.dots { position: absolute; inset: auto 0 0; z-index: -1; height: 40px; pointer-events: none; }
	.open .dots { height: 72px; }

	button { font: inherit; color: inherit; cursor: pointer; -webkit-tap-highlight-color: transparent; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	.line { display: flex; align-items: center; gap: 8px; }
	.island.open > .line { padding: 6px 8px 0 0; }
	.main { flex: 1; min-width: 0; min-height: 38px; padding: 0 16px; border: 0; border-radius: 22px; background: none; text-align: left; touch-action: none; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; }
	.open .main { min-height: 48px; }
	.dragging .main { cursor: grabbing; }
	.face { display: flex; align-items: center; gap: 6px; font-weight: 600; white-space: nowrap; }
	.face :global(svg) { flex: none; }
	.warn .face > :global(svg), .face.warn > :global(svg), .also.warn { color: var(--warning); }
	.error .face > :global(svg) { color: var(--destructive); }
	.word { animation: word-in 240ms ease-out; }
	.time { font-weight: 400; font-variant-numeric: tabular-nums; color: var(--muted-foreground); }
	.also { display: inline-flex; color: var(--muted-foreground); }
	.target { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; line-height: 18px; color: var(--muted-foreground); }

	.round { display: grid; flex: none; place-items: center; width: 38px; height: 38px; padding: 0; border: 0; border-radius: 50%; background: color-mix(in oklab, var(--foreground) 10%, var(--popover)); transition: background-color 150ms ease, transform 100ms ease; }
	.round:hover { background: color-mix(in oklab, var(--foreground) 18%, var(--popover)); }
	.round:active, .act:active { transform: scale(0.95); }
	.round[aria-pressed='true'], .act[aria-pressed='true'] { color: var(--warning); background: color-mix(in oklab, var(--warning) 16%, var(--popover)); }
	.round.done { background: var(--foreground); color: var(--background); }
	.round.end { background: var(--destructive); color: var(--destructive-foreground); }
	.round.end:hover { background: color-mix(in oklab, var(--foreground) 12%, var(--destructive)); }
	.round.done:hover { background: color-mix(in oklab, var(--background) 14%, var(--foreground)); }

	.more { box-sizing: border-box; max-height: min(420px, 60dvh); overflow-y: auto; padding: 6px 16px 22px; }
	.note, .words { margin: 0 0 10px; line-height: 1.45; overflow-wrap: anywhere; }
	.note { font-size: 13px; color: var(--muted-foreground); }
	.note.error { color: var(--destructive); }
	.note.warn { color: var(--popover-foreground); }
	.words { max-height: 7.25em; overflow-y: auto; }
	progress { display: block; width: 100%; height: 4px; margin: 0 0 12px; accent-color: var(--primary); }

	.acts { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
	.act { display: inline-flex; align-items: center; gap: 6px; min-height: 34px; padding: 0 12px; border: 0; border-radius: 17px; background: color-mix(in oklab, var(--foreground) 9%, var(--popover)); font-size: 13px; transition: background-color 150ms ease, transform 100ms ease; }
	.act:hover { background: color-mix(in oklab, var(--foreground) 16%, var(--popover)); }
	.stop, .stop:hover { background: color-mix(in oklab, var(--destructive) 16%, var(--popover)); color: var(--destructive); }
	.island > .line > .stop { width: 32px; height: 32px; margin-right: 3px; }

	/* The call under a dictation. */
	.second { margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }
	.second .line { margin: 0 -8px 10px 0; }
	.other { flex: 1; min-width: 0; margin: 0; }

	.popped { display: flex; flex-wrap: wrap; gap: 6px; padding: 4px; }

	/* A finger needs 44px. */
	@media (pointer: coarse) {
		.main { min-height: 42px; }
		.round, .island > .line > .stop { width: 44px; height: 44px; }
		.island > .line > .stop { margin: -1px -1px -1px 0; }
		.act { min-height: 44px; padding: 0 14px; border-radius: 22px; }
	}

	/* Moved by the user. The fraction is of the free space: CSS keeps the island
	   inside the area at any window size, so a resize never strands it. */
	.area, .float {
		--top: calc(var(--titlebar-height, 0px) + max(8px, env(safe-area-inset-top)));
		--bottom: max(8px, env(safe-area-inset-bottom));
		position: fixed;
	}
	.area { inset: var(--top) 8px var(--bottom); visibility: hidden; pointer-events: none; }
	.float {
		left: calc(8px + (100vw - 16px) * var(--x));
		top: calc(var(--top) + (100dvh - var(--top) - var(--bottom)) * var(--y));
		translate: calc(var(--x) * -100%) calc(var(--y) * -100%);
		z-index: 150;
		width: max-content;
		max-width: calc(100vw - 16px);
		-webkit-app-region: no-drag;
	}
	.float > .island.open { width: min(340px, 100vw - 16px); }

	.sr-only { position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
	@keyframes word-in { from { opacity: 0; filter: blur(4px); } }
	@media (prefers-reduced-motion: reduce) { .word { animation: none; } .round, .act { transition: none; } }
</style>
