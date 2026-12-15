<script lang="ts">
	/** An explicit microphone action on the current conversation. Legacy calls
	 * keep their original reconnect path. On the new-session composer the
	 * press creates a normal conversation from the composer's picks first. */
	import { onMount } from 'svelte';
	import { AudioLines, MonitorCog } from 'lucide-svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { sessions } from '$lib/stores/app-data.svelte';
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
	}

	let { disabled = false, disabledReason = null, variant = 'icon', agentName = null, available = $bindable(false) }: Props = $props();

	let voiceEnabled = $state(false);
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
	const show = $derived(voiceEnabled && permittedSurface && !isCallSurfaceActive($voiceCallState, $activeSession.sessionId));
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
	});
	// On a touch screen the tooltip never shows, so the blocked button stays
	// tappable (aria-disabled) and a tap says why.
	let touch = $state(false);

	onMount(async () => {
		touch = prefersTouch();
		voiceEnabled = await isVoiceEnabled();
	});

	const controlLabel = 'Talk & control this PC';
	const controlDescription = $props.id();
	const conversation = $derived($activeSession.sessionId);
	const localChat = $derived(!legacyVoice && !(freshComposer ? $activeSession.deviceIntent : sessionRow?.is_remote));
	let controlMenu = $state<HTMLSpanElement>();
	let trigger = $state<HTMLButtonElement>();
	let expanded = $state(false);
	let capability = $state<{ available: boolean; reason: string } | null>(null);
	const unavailable = 'PC control is unavailable on this worker.';

	// A different conversation must never inherit an open menu or its eligibility.
	$effect(() => {
		conversation;
		if (!controlMenu) return;
		return () => { expanded = false; };
	});
	$effect(() => {
		if (!expanded || !controlMenu) return;
		const request = new AbortController();
		const { signal } = request;
		capability = null;
		getVoiceComputerControl(signal).then(result => {
			if (signal.aborted) return;
			capability = result?.available === true
				? result : { available: false, reason: result?.reason || unavailable };
		}).catch(() => {
			if (!signal.aborted) capability = { available: false, reason: unavailable };
		});
		const outside = (event: Event) => {
			if (!controlMenu?.contains(event.target as Node)) expanded = false;
		};
		document.addEventListener('pointerdown', outside, { signal });
		document.addEventListener('focusin', outside, { signal });
		document.addEventListener('keydown', event => {
			if (event.key !== 'Escape') return;
			event.preventDefault();
			expanded = false;
			trigger?.focus();
		}, { signal });
		return () => request.abort();
	});

	async function startVoiceCall(computerControl = false) {
		if (computerControl && (!localChat || !expanded || !capability?.available)) return;
		if (blockedReason) {
			if (touch) explainBlockedCall(blockedReason);
			return;
		}
		if (startingVoice) return;
		expanded = false;
		startingVoice = true;
		let sessionId = $activeSession.sessionId;
		try {
			if (!sessionId) {
				// Settle a call running elsewhere before anything is created, so
				// declining leaves no new session behind.
				if (!(await confirmCallReplacement(null))) return;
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
			startingVoice = false;
		}
	}
</script>

{#if show && variant === 'circle'}
	{#if localChat}
		<span class="control-menu" bind:this={controlMenu}>
			<button type="button" class="control-trigger" bind:this={trigger}
				aria-label={controlLabel + ' options'} title={controlLabel}
				aria-expanded={expanded} disabled={startingVoice} onclick={() => expanded = !expanded}>
				<MonitorCog size={17} aria-hidden="true" />
			</button>
			{#if expanded}
				<span class="control-options">
					<span id={controlDescription}>For this call only, the agent can see your screen and operate across apps without asking at each step. End the call to stop control.</span>
					<span role="status">{blockedReason ?? (capability ? capability.reason : 'Checking availability…')}</span>
					<button type="button" aria-describedby={controlDescription} disabled={!!blockedReason || !capability?.available || startingVoice}
						onclick={() => startVoiceCall(true)}>{controlLabel}</button>
				</span>
			{/if}
		</span>
	{/if}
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
	.control-menu { display: contents; }
	.control-trigger {
		display: grid; place-items: center; width: 32px; height: 32px;
		border: none; background: transparent; color: var(--muted-foreground);
		border-radius: var(--composer-btn-radius, 50%); cursor: pointer;
	}
	.control-trigger:hover, .control-trigger[aria-expanded='true'] { background: var(--muted); color: var(--foreground); }
	.control-options {
		position: absolute; right: 0; bottom: calc(100% + 8px);
		display: grid; gap: 10px; width: min(284px, calc(100vw - 56px));
		padding: 14px; font-size: 13px; line-height: 1.45; white-space: normal; overflow-wrap: anywhere;
		background: var(--popover); color: var(--popover-foreground);
		border: 1px solid var(--border); border-radius: var(--radius); box-shadow: var(--shadow-l);
	}
	.control-options [role='status'] { color: var(--muted-foreground); }
	.control-options [role='status']:empty { display: none; }
	.control-options button {
		min-height: 40px; border: none; border-radius: var(--radius); font-weight: 600;
		background: var(--action); color: var(--action-foreground); cursor: pointer;
	}
	.control-options button:hover:not(:disabled) { background: var(--action-hover); }
	.control-menu button:disabled { opacity: 0.55; cursor: not-allowed; }
	.control-menu button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }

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
