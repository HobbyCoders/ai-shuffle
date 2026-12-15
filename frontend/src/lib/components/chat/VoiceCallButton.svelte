<script lang="ts">
	/** An explicit microphone action on the current conversation. Legacy calls
	 * keep their original reconnect path. On the new-session composer the
	 * press creates a normal conversation from the composer's picks first. */
	import { onMount } from 'svelte';
	import { AudioLines, MonitorCog } from 'lucide-svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { isLocalRunner, workerInstalls } from '$lib/stores/worker-presence';
	import { getVoiceComputerControl, isVoiceEnabled } from '$lib/api/voice';
	import { confirmCallReplacement, startCallForSession, voiceCallState, isCallSurfaceActive } from '$lib/services/voiceCall';
	import { reportCallStartFailure } from '$lib/services/voiceCallOutcome';
	import { callBusyReason, explainBlockedCall, freshCallReason, prefersTouch } from './call-gate';

	interface Props {
		disabled?: boolean;
		/** Why `disabled` is set (upload, recording, transcription), shown as the tooltip. */
		disabledReason?: string | null;
		/**
		 * `circle`: the composer's Talk circle beside Send (the waveform in the
		 * accent on a light accent tint). It holds the send slot while there is
		 * nothing to send. Same gate and the same call path as the icon.
		 */
		variant?: 'icon' | 'circle';
		/** The agent's name: a new session's button reads "Talk to <agent>". */
		agentName?: string | null;
		/**
		 * Out: whether the button shows at all (voice on, a surface that takes
		 * calls, no call already running here). The composer shows Send in its
		 * place when it does not.
		 */
		available?: boolean;
		showTalk?: boolean;
		controlVisible?: boolean;
	}

	let {
		disabled = false, disabledReason = null, variant = 'icon', agentName = null,
		available = $bindable(false), showTalk = true, controlVisible = $bindable(false)
	}: Props = $props();

	let voiceEnabled = $state<boolean | null>(null);
	let localWindows = $state(false);
	let startingVoice = $state(false);

	const sessionRow = $derived(
		$sessions.find((s) => s.id === $activeSession.sessionId) ?? null
	);
	const legacyVoice = $derived($activeSession.mode === 'voice');
	// The new-session composer has no conversation yet; the call creates one.
	const freshComposer = $derived(!$activeSession.sessionId);
	// A conversation another worker runs takes a call too: the call runs here
	// and forwards to that worker (#700).
	const permittedSurface = $derived(freshComposer || (!sessionRow?.hidden && !sessionRow?.parent_session_id));
	const canCallHere = $derived(permittedSurface && !isCallSurfaceActive($voiceCallState, $activeSession.sessionId));
	const show = $derived(voiceEnabled === true && canCallHere);
	const showControl = $derived(variant === 'circle' && localWindows && voiceEnabled !== null && canCallHere && !legacyVoice);
	// Every conversation takes a call at any time, even while it works (see
	// callBusyReason); only one whose worker is offline is refused.
	const blockedReason = $derived(
		(freshComposer ? freshCallReason($activeSession) : null)
			?? callBusyReason($activeSession, sessionRow)
			?? (disabled ? (disabledReason || 'Unavailable right now') : null)
	);
	const label = $derived(
		freshComposer
			? (agentName?.trim() ? `Talk to ${agentName.trim()}` : 'Start a call in a new conversation')
			: 'Start a call in this conversation'
	);
	$effect(() => {
		available = show;
		controlVisible = showControl;
	});
	// On a touch screen the tooltip never shows, so the blocked button stays
	// tappable (aria-disabled) and a tap says why.
	let touch = $state(false);

	onMount(() => {
		touch = prefersTouch();
		void isVoiceEnabled().then(enabled => { voiceEnabled = enabled; });
		if (variant !== 'circle') return;
		// Don't flash Control on other platforms. Older workers and previews
		// may omit this hint; keep the button discoverable there.
		const probe = new AbortController();
		const { signal } = probe;
		void getVoiceComputerControl(signal).catch(() => null).then(capability => {
			if (!signal.aborted) localWindows = capability?.local_windows !== false;
		});
		return () => probe.abort();
	});

	const controlScope = 'Start a microphone call. The agent can see your screen and use your mouse and keyboard across apps without asking at each step. End the call to stop control.';
	const controlDescription = $props.id();
	const conversation = $derived($activeSession.sessionId);
	const runner = $derived(freshComposer ? $activeSession.deviceIntent?.id : null);
	const remote = $derived(freshComposer
		? !isLocalRunner($workerInstalls, runner)
		: ($activeSession.isRemote || sessionRow?.is_remote));
	const controlBlocked = $derived(blockedReason ?? (remote
		? 'Use a chat running on this PC to control the computer.'
		: !voiceEnabled ? 'Turn on Voice calls in Settings > Voice to control the computer.' : null));

	// Only the explicit press may act on PC access. Never carry a pending request
	// over to another chat or runner, or fall back to plain Talk on refusal.
	let check: AbortController | undefined;
	$effect(() => {
		conversation;
		runner;
		showControl;
		return () => check?.abort();
	});

	async function startVoiceCall(computerControl = false) {
		if (startingVoice) return;
		startingVoice = true;
		let sessionId = $activeSession.sessionId;
		try {
			if (computerControl) {
				check = new AbortController();
				const { signal } = check;
				voiceEnabled = await isVoiceEnabled();
				if (signal.aborted || !showControl) return;
				if (controlBlocked) return explainBlockedCall(controlBlocked);
				const capability = await getVoiceComputerControl(signal).catch(() => null);
				if (signal.aborted || !showControl) return;
				if (controlBlocked) return explainBlockedCall(controlBlocked);
				if (capability?.local_windows === false) localWindows = false;
				if (!localWindows || capability?.available !== true) {
					return explainBlockedCall(capability?.reason || 'PC control is unavailable on this worker.');
				}
			} else if (blockedReason) {
				if (touch) explainBlockedCall(blockedReason);
				return;
			}
			if (!sessionId) {
				// Settle a call running elsewhere before anything is created, so
				// declining leaves no new session behind.
				if (!(await confirmCallReplacement(null))) return;
				if (computerControl && (check?.signal.aborted || controlBlocked)) return;
				// Errors surface where a failed first send shows them.
				sessionId = await activeSession.startSessionWithoutPrompt();
				if (!sessionId) return;
			}
			await startCallForSession(sessionId, computerControl ? { attach: true, computerControl } : { attach: !legacyVoice });
		} catch (e) {
			// A start the call controller refused outright (another call came up
			// meanwhile) would otherwise be an unhandled rejection with no reason
			// on screen.
			console.error('[voice] call start failed:', e);
			reportCallStartFailure(e, sessionId);
		} finally {
			check = undefined;
			startingVoice = false;
		}
	}
</script>

{#if showControl}
	<button type="button" class="control-trigger"
		aria-label="Control computer" aria-describedby={controlDescription}
		title={controlBlocked ?? controlScope} aria-disabled={controlBlocked ? 'true' : undefined}
		disabled={startingVoice} aria-busy={startingVoice || undefined}
		onclick={() => startVoiceCall(true)}>
		<MonitorCog size={17} aria-hidden="true" />
		<span>Control<span class="control-object">{' '}computer</span></span>
		<span id={controlDescription} class="sr-only">{controlBlocked ?? controlScope}</span>
	</button>
{/if}
{#if show && variant === 'circle'}
	<span class="talk-slot" hidden={!showTalk}>
		<button
			type="button"
			class="call-circle"
			class:starting={startingVoice}
			class:blocked={!!blockedReason}
			onclick={() => startVoiceCall()}
			disabled={(!!blockedReason && !touch) || startingVoice}
			aria-disabled={blockedReason ? 'true' : undefined}
			aria-busy={startingVoice || undefined}
			aria-label={label}
			title={blockedReason ?? label}
		>
			<AudioLines size={17} strokeWidth={1.9} aria-hidden="true" />
		</button>
	</span>
{:else if show}
	<button
		type="button"
		class="voice-call-btn"
		class:starting={startingVoice}
		onclick={() => startVoiceCall()}
		class:blocked={!!blockedReason}
		disabled={(!!blockedReason && !touch) || startingVoice}
		aria-disabled={blockedReason ? 'true' : undefined}
		aria-label={label}
		title={blockedReason ?? label}
	>
		<AudioLines size={15} strokeWidth={1.7} />
	</button>
{/if}

<style>
	.talk-slot { display: contents; }
	.talk-slot[hidden] { display: none; }
	.control-trigger {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 6px;
		height: 32px;
		padding: 0 10px;
		border: 1px solid var(--border);
		border-radius: min(16px, var(--composer-btn-radius));
		background: transparent;
		color: var(--foreground);
		font-size: 12px;
		font-weight: 500;
		white-space: nowrap;
		cursor: pointer;
	}
	.control-trigger:hover:not(:disabled) { background: var(--hover-overlay); }
	.control-trigger:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.control-trigger[aria-disabled='true'] { color: var(--muted-foreground); cursor: help; }
	.control-trigger:disabled { opacity: 0.6; cursor: wait; }
	:global(.phone-composer) .control-trigger { height: 40px; }
	:global(.phone-composer) .control-object { display: none; }
	:global(.phone-composer .send-cluster:has(.stop-btn, .expanded, .transcribing, .preparing)) .control-trigger {
		width: 40px;
		padding: 0;
		border-radius: var(--composer-btn-radius);
	}
	:global(.phone-composer .send-cluster:has(.stop-btn, .expanded, .transcribing, .preparing)) .control-trigger > span:not(.sr-only) { display: none; }

	/* Same footprint as the VoiceRecorder's .voice-btn so the three actions
	   (call, STT, send) read as one cluster — primary accent so it reads as a
	   mode choice rather than another input control. */
	.voice-call-btn {
		display: flex;
		align-items: center;
		justify-content: center;
		width: 28px;
		height: 28px;
		background: transparent;
		border: none;
		border-radius: min(50%, calc(var(--radius, 0.75rem) * 2.67));
		cursor: pointer;
		color: var(--primary);
		transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1);
	}

	.voice-call-btn:hover:not(:disabled):not(.blocked) {
		background: color-mix(in oklch, var(--primary) 14%, transparent);
	}

	.voice-call-btn:active:not(:disabled):not(.blocked) {
		transform: scale(0.95);
	}

	.voice-call-btn:disabled,
	.voice-call-btn.blocked {
		opacity: 0.3;
		cursor: not-allowed;
	}

	.voice-call-btn.starting :global(svg) {
		animation: voice-call-pulse 1s ease-in-out infinite;
	}

	.voice-call-btn:focus-visible { outline:2px solid var(--ring); outline-offset:3px; }

	/* Circle variant: the composer's one filled action while there is nothing
	   to send, in the slot Send takes once there is. Its corners follow the composer's (--composer-btn-radius, set by ChatInput), so it is square
	   on a square theme and round on the rest. */
	.call-circle {
		display: grid;
		place-items: center;
		flex: none;
		width: 32px;
		height: 32px;
		padding: 0;
		border: none;
		border-radius: var(--composer-btn-radius, 50%);
		background: var(--action);
		color: var(--action-foreground);
		cursor: pointer;
		transition: background-color 150ms ease, transform 100ms ease;
	}
	.call-circle:hover:not(:disabled):not(.blocked) {
		background: var(--action-hover);
	}
	.call-circle:active:not(:disabled):not(.blocked) { transform: scale(0.94); }
	.call-circle:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.call-circle:disabled, .call-circle.blocked { opacity: 0.4; cursor: not-allowed; }
	.call-circle.starting { cursor: progress; }
	.call-circle.starting :global(svg) { animation: voice-call-pulse 1s ease-in-out infinite; }
	@media (prefers-reduced-motion: reduce) {
		.call-circle { transition: none; }
		.call-circle.starting :global(svg) { animation: none; }
	}
	@media (hover:none) { .voice-call-btn { min-width:44px; min-height:44px; } }
	@media (prefers-reduced-motion:reduce) { .voice-call-btn { transition:none; } .voice-call-btn.starting :global(svg) { animation:none; } }
	@keyframes voice-call-pulse {
		0%,
		100% {
			transform: scale(1);
			opacity: 0.7;
		}
		50% {
			transform: scale(1.1);
			opacity: 1;
		}
	}
</style>
