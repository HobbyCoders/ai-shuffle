<script lang="ts">
	/**
	 * VoiceRecorder — the composer's microphone control.
	 *
	 * A trigger, not a recorder: capture, streaming and transcription all live in
	 * the shared stack (`globalStt`), which the global hotkey drives too. What
	 * this owns is the affordance: the microphone turns into a check while you
	 * talk, and back when it finishes. The composer shows the voice itself, as
	 * the aura along its bottom edge (VoiceAura). The button keeps its size in
	 * every state, so nothing in the action row moves.
	 *
	 * For composer dictation, live text is written
	 * straight into the composer through the `live` sink below, so the editor IS
	 * the feedback. Voice settings choose automatic silence detection or a second
	 * button press to finish recording.
	 */
	import { onDestroy } from 'svelte';
	import { Check } from 'lucide-svelte';
	import { islandEscape } from '$lib/components/voice/voice-island-escape';
	import { phoneHome } from '$lib/navigation/phone-home.svelte';
	import { composerDictation } from '$lib/services/composerDictation';
	import {
		globalSttState,
		globalSttUpload,
		toggleVoiceInput,
		cancelVoiceInput,
		warmVoiceInput
	} from '$lib/services/globalStt';

	interface Props {
		/** Final text, for the batch path and as the settle call on the live one. */
		onTranscription: (text: string) => void;
		/** Running dictation while the user is still speaking. Called with the
		 *  FULL text each time — replace, do not append. */
		onLiveText?: (text: string) => void;
		/** Dictation finished; release whatever span `onLiveText` was writing to. */
		onLiveCommit?: () => void;
		onLiveDiscard?: () => void;
		/** Read synchronously so navigation invalidates callbacks before effects run. */
		getOwner?: () => unknown;
		sessionId?: string | null;
		onStart?: () => void;
		disabled?: boolean;
		isRecording?: boolean;
		isTranscribing?: boolean;
		/** This composer's dictation error, for the composer to show with its
		 *  other notices above the box. Never rendered here: inside the action
		 *  row it pushed Stop off-screen (#1631). Dismiss with `clearError`. */
		error?: string | null;
	}

	let {
		onTranscription,
		onLiveText,
		onLiveCommit,
		onLiveDiscard,
		getOwner,
		sessionId,
		onStart,
		disabled = false,
		isRecording = $bindable(false),
		isTranscribing = $bindable(false),
		error = $bindable(null)
	}: Props = $props();

	const ownsInput = $derived($globalSttState.source === 'composer' &&
		(!$composerDictation || ($composerDictation.attached && $composerDictation.sessionId === sessionId)));
	const busyElsewhere = $derived(!ownsInput && ($globalSttState.isPreparing || $globalSttState.isRecording || $globalSttState.isTranscribing));
	// Other sessions remain usable while the shared microphone is occupied.
	$effect(() => {
		isRecording = ownsInput && $globalSttState.isRecording;
	});
	$effect(() => {
		isTranscribing = ownsInput && $globalSttState.isTranscribing;
	});
	$effect(() => {
		error = ownsInput ? $globalSttState.error : null;
	});

	const isPreparing = $derived(ownsInput && $globalSttState.isPreparing);
	const busy = $derived(isRecording || isTranscribing || isPreparing);

	let alive = true;
	function toggleRecording() {
		if (isRecording) {
			toggleVoiceInput(onTranscription);
			return;
		}
		if (onStart) { onStart(); return; }
		const owner = getOwner?.();
		const isCurrent = () => alive && (!getOwner || getOwner() === owner);
		toggleVoiceInput((text) => { if (isCurrent()) onTranscription(text); }, onLiveText ? {
			onText: (text) => { if (isCurrent()) onLiveText?.(text); },
			onCommit: () => { if (isCurrent()) onLiveCommit?.(); },
			onDiscard: () => { if (isCurrent()) onLiveDiscard?.(); }
		} : undefined);
	}

	// Escape discards. Bound on the window in the capture phase rather than
	// through registerShortcut: that registry lets only the newest owner of a
	// combo fire, so claiming 'Escape' would shadow the app's close-modal binding
	// while the recorder is open. Under the phone's home this composer is out of
	// sight, and the voice island answers Escape. So does an open island, which
	// may be showing a call in another chat.
	$effect(() => {
		if (!busy || phoneHome.open || $globalSttState.source !== 'composer') return;
		const onKey = (event: KeyboardEvent) => {
			if (event.key !== 'Escape' || islandEscape.open) return;
			event.stopPropagation();
			event.preventDefault();
			if (!islandEscape.trailing(event)) cancelVoiceInput();
		};
		window.addEventListener('keydown', onKey, true);
		return () => window.removeEventListener('keydown', onKey, true);
	});

	// A recording left running when the composer goes away would hold the
	// microphone open with nowhere to put its text. Navigation keeps words
	// already visible in the draft; only Escape discards them.
	onDestroy(() => {
		alive = false;
		if (onStart) return; // The session-owned sink survives this button.
		const state = $globalSttState;
		if (state.source === 'composer' && (state.isRecording || state.isPreparing || state.isTranscribing)) {
			cancelVoiceInput({ discard: false });
		}
	});
</script>

<!-- Voice control is rendered inline within the send-button-wrapper -->
<div class="voice-btn-wrapper">
	<button
		type="button"
		onclick={toggleRecording}
		onpointerenter={warmVoiceInput}
		onpointerdown={warmVoiceInput}
		onfocus={warmVoiceInput}
		disabled={disabled || busyElsewhere || isTranscribing || isPreparing}
		class="voice-btn"
		class:preparing={isPreparing}
		class:recording={isRecording}
		class:transcribing={isTranscribing}
		title={isPreparing
			? 'Starting…'
			: isRecording
				? 'Listening — click to finish dictation (Esc to discard)'
				: isTranscribing
					? 'Transcribing…'
					: 'Voice input'}
		aria-label={isRecording ? 'Stop voice input' : 'Start voice input'}
		style="--upload: {($globalSttUpload ?? 0) * 100}%"
	>
		<div class="voice-btn-content">
			{#if isRecording}
				<Check size={16} strokeWidth={2.2} aria-hidden="true" />
			{:else if isTranscribing}
				<div class="voice-processing" aria-hidden="true">
					<span class="processing-dot"></span>
					<span class="processing-dot"></span>
					<span class="processing-dot"></span>
				</div>
			{:else if isPreparing}
				<svg class="voice-icon voice-icon-preparing" fill="none" stroke="currentColor" viewBox="0 0 24 24">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 11a7 7 0 01-7 7m0 0a7 7 0 01-7-7m7 7v4m0 0H8m4 0h4m-4-8a3 3 0 01-3-3V5a3 3 0 116 0v6a3 3 0 01-3 3z" />
				</svg>
			{:else}
				<svg class="voice-icon" fill="none" stroke="currentColor" viewBox="0 0 24 24">
					<path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" d="M19 11a7 7 0 01-7 7m0 0a7 7 0 01-7-7m7 7v4m0 0H8m4 0h4m-4-8a3 3 0 01-3-3V5a3 3 0 116 0v6a3 3 0 01-3 3z" />
				</svg>
			{/if}
		</div>
	</button>
</div>

<style>
	/* ===== VOICE CONTROL ===== */
	.voice-btn-wrapper {
		position: relative;
		display: flex;
		align-items: center;
		justify-content: center;
		border-radius: min(50%, calc(var(--radius, 0.75rem) * 2.67));
	}

	.voice-btn {
		position: relative;
		display: flex;
		align-items: center;
		justify-content: center;
		width: 28px;
		height: 28px;
		padding: 0;
		background: transparent;
		border: none;
		border-radius: min(50%, calc(var(--radius, 0.75rem) * 2.67));
		cursor: pointer;
		color: var(--muted-foreground);
		overflow: hidden;
		transition: background 180ms ease, color 180ms ease;
	}

	.voice-btn:hover:not(:disabled) {
		background: var(--hover-overlay);
		color: var(--foreground);
	}

	.voice-btn:disabled {
		opacity: 0.5;
		cursor: not-allowed;
	}

	.voice-btn.preparing { opacity: 1; }
	.voice-btn.preparing .voice-icon-preparing {
		animation: voice-pulse 1s ease-in-out infinite;
	}

	/* Opaque: the aura's dots pass behind it. */
	.voice-btn.recording,
	.voice-btn.recording:hover:not(:disabled),
	.voice-btn.transcribing {
		opacity: 1;
		background-color: color-mix(in oklab, var(--foreground) 14%, var(--card));
		color: var(--foreground);
	}
	.voice-btn.recording:hover:not(:disabled) {
		background-color: color-mix(in oklab, var(--foreground) 22%, var(--card));
	}

	/* Transcribing fills left-to-right with real upload progress, so a long clip
	   on a slow connection shows movement instead of three dots and hope. */
	.voice-btn.transcribing {
		background-image: linear-gradient(
			to right,
			color-mix(in srgb, var(--primary) 34%, transparent) var(--upload, 0%),
			transparent var(--upload, 0%)
		);
	}

	.voice-btn-content {
		position: relative;
		z-index: 2;
		display: flex;
		align-items: center;
		justify-content: center;
		width: 100%;
		height: 100%;
	}

	/* Each state's icon focuses in as it replaces the last one. */
	.voice-btn-content > :global(*) {
		animation: voice-icon-in 220ms cubic-bezier(0.22, 1, 0.36, 1);
	}

	.voice-icon {
		width: 15px;
		height: 15px;
		flex-shrink: 0;
	}

	/* Processing dots */
	.voice-processing {
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 3px;
	}

	.processing-dot {
		width: 4px;
		height: 4px;
		background: currentColor;
		border-radius: 50%;
		animation: processing-bounce 1.2s infinite ease-in-out;
	}

	.processing-dot:nth-child(1) { animation-delay: 0s; }
	.processing-dot:nth-child(2) { animation-delay: 0.2s; }
	.processing-dot:nth-child(3) { animation-delay: 0.4s; }

	.voice-btn:active:not(:disabled) {
		transform: scale(0.95);
	}

	@keyframes voice-icon-in {
		from { transform: scale(0.5); opacity: 0; filter: blur(4px); }
	}

	@keyframes voice-pulse {
		0%, 100% { transform: scale(1); opacity: 0.6; }
		50% { transform: scale(1.12); opacity: 1; }
	}

	@keyframes processing-bounce {
		0%, 80%, 100% { transform: scale(0.8); opacity: 0.5; }
		40% { transform: scale(1.2); opacity: 1; }
	}

	@media (prefers-reduced-motion: reduce) {
		.voice-btn { transition: none; }
		.voice-btn-content > :global(*),
		.processing-dot,
		.voice-btn.preparing .voice-icon-preparing {
			animation: none;
		}
	}
</style>
