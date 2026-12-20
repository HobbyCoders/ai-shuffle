<script lang="ts">
	/**
	 * VoiceRecorder — the composer's microphone control.
	 *
	 * A trigger, not a recorder: capture, streaming and transcription all live in
	 * the shared stack (`globalStt`), which the global hotkey drives too. What
	 * this owns is the affordance — the button grows into a live waveform while
	 * you talk, and shrinks back when it finishes.
	 *
	 * For composer dictation, live text is written
	 * straight into the composer through the `live` sink below, so the editor IS
	 * the feedback. Voice settings choose automatic silence detection or a second
	 * button press to finish recording.
	 */
	import { onDestroy } from 'svelte';
	import { composerDictation } from '$lib/services/composerDictation';
	import {
		globalSttState,
		globalSttAudio,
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
	const audioLevel = $derived($globalSttAudio.level);
	const expanded = $derived(isRecording || isTranscribing || isPreparing);

	// Spread the meter's 28 bands across the button rather than taking only
	// the first N, which would show only bass.
	const BAR_COUNT = 20;
	const bars = $derived.by(() => {
		const bands = $globalSttAudio.bands;
		if (!bands.length) return new Array(BAR_COUNT).fill(0);
		const step = bands.length / BAR_COUNT;
		return Array.from({ length: BAR_COUNT }, (_, i) => {
			const start = Math.floor(i * step);
			const end = Math.max(start + 1, Math.floor((i + 1) * step));
			let peak = 0;
			for (let j = start; j < end && j < bands.length; j++) {
				if (bands[j] > peak) peak = bands[j];
			}
			return peak;
		});
	});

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
	// while the recorder is open.
	$effect(() => {
		if (!expanded || $globalSttState.source !== 'composer') return;
		const onKey = (event: KeyboardEvent) => {
			if (event.key !== 'Escape') return;
			event.stopPropagation();
			event.preventDefault();
			cancelVoiceInput();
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
<div class="voice-btn-wrapper" class:expanded>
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
		class:expanded
		title={isPreparing
			? 'Starting…'
			: isRecording
				? 'Listening — click to finish dictation (Esc to discard)'
				: isTranscribing
					? 'Transcribing…'
					: 'Voice input'}
		aria-label={isRecording ? 'Stop voice input' : 'Start voice input'}
		style="--audio-level: {audioLevel}; --upload: {($globalSttUpload ?? 0) * 100}%"
	>
		<div class="voice-btn-content">
			{#if isRecording}
				<!-- The waveform IS the button while recording: no separate overlay,
				     nothing to look away from the composer for. -->
				<div class="voice-waveform" aria-hidden="true">
					{#each bars as bar, i (i)}
						<span
							class="waveform-bar"
							style="height: {Math.round(Math.max(0.14, Math.min(1, bar * 1.7)) * 100)}%"
						></span>
					{/each}
				</div>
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

	/* Expanded, the wrapper holds a pill and must not clip it to a circle. */
	.voice-btn-wrapper.expanded {
		border-radius: 999px;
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
		/* Width is the animated property: the control grows out of the icon
		   rather than swapping to a different element. */
		transition:
			width 260ms cubic-bezier(0.22, 1, 0.36, 1),
			border-radius 260ms cubic-bezier(0.22, 1, 0.36, 1),
			background 180ms ease,
			color 180ms ease,
			box-shadow 180ms ease;
	}

	.voice-btn.expanded {
		width: 118px;
		border-radius: 999px;
	}

	.voice-btn:hover:not(:disabled) {
		background: var(--hover-overlay);
		color: var(--foreground);
	}

	.voice-btn:disabled {
		opacity: 0.5;
		cursor: not-allowed;
	}

	.voice-btn.preparing {
		width: 52px;
		background: var(--status-warning-bg);
		color: var(--warning);
	}

	.voice-btn.preparing .voice-icon-preparing {
		animation: voice-pulse 1s ease-in-out infinite;
	}

	/* Recording: the live state, tinted and lit in proportion to loudness. */
	.voice-btn.recording {
		background: var(--status-error-bg);
		color: var(--destructive);
		box-shadow: 0 0 0 1px var(--status-error-border),
			0 0 calc(4px + var(--audio-level) * 14px)
				color-mix(in srgb, var(--destructive) calc(20% + var(--audio-level) * 40%), transparent);
	}

	/* Transcribing fills left-to-right with real upload progress, so a long clip
	   on a slow connection shows movement instead of three dots and hope. */
	.voice-btn.transcribing {
		width: 52px;
		color: var(--primary);
		background:
			linear-gradient(
				to right,
				color-mix(in srgb, var(--primary) 26%, transparent) var(--upload, 0%),
				transparent var(--upload, 0%)
			),
			var(--chip-primary-bg);
		transition:
			width 260ms cubic-bezier(0.22, 1, 0.36, 1),
			background 220ms ease-out,
			color 180ms ease;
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

	.voice-icon {
		width: 15px;
		height: 15px;
		flex-shrink: 0;
		transition: transform 0.2s ease;
	}

	/* Waveform */
	.voice-waveform {
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 2px;
		width: 100%;
		height: 14px;
		padding: 0 9px;
	}

	.waveform-bar {
		flex: 1 1 0;
		min-width: 2px;
		max-width: 3px;
		background: currentColor;
		border-radius: 999px;
		/* Fast enough to feel attached to the voice, slow enough to smooth the
		   frame-to-frame jitter of the FFT. */
		transition: height 80ms cubic-bezier(0.22, 1, 0.36, 1);
	}

	/* Processing dots */
	.voice-processing {
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 4px;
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

	@keyframes voice-pulse {
		0%, 100% { transform: scale(1); opacity: 0.7; }
		50% { transform: scale(1.1); opacity: 1; }
	}

	@keyframes processing-bounce {
		0%, 80%, 100% { transform: scale(0.8); opacity: 0.5; }
		40% { transform: scale(1.2); opacity: 1; }
	}

	@media (prefers-reduced-motion: reduce) {
		.voice-btn,
		.waveform-bar {
			transition: none;
		}
		.processing-dot,
		.voice-btn.preparing .voice-icon-preparing {
			animation: none;
		}
	}
</style>
