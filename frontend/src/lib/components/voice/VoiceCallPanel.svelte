<script lang="ts">
	/** Session-scoped call status and controls: a card the shape of the composer
	 * it sits on, with the voice aura along its bottom edge. Unmounting this
	 * view never ends the call. */
	import { onDestroy, untrack } from 'svelte';
	import PcSoundButton from './PcSoundButton.svelte';
	import VoiceVideoControls from './VoiceVideoControls.svelte';
	import VoiceAura from './VoiceAura.svelte';
	import { callAuraMode } from './voice-aura';
	import { Mic, MicOff, PhoneOff, Volume2, VolumeX } from 'lucide-svelte';
	import { voiceCallState, hangup, toggleAgent, toggleMic, MIC_PROBLEM_LABEL } from '$lib/services/voiceCall';
	import { getVoiceCallState, voiceModelLabel, usesDelegation, usesAudioStream } from '$lib/api/voice';
	import { ASTRA_CONTROL_MODEL, isCodexVoiceModel, isLiveApiModel } from '$lib/constants/voice-engines';

	interface Props {
		sessionId: string;
		compact?: boolean;
		/** The chat's agent is working on something: the aura sweeps while it does. */
		working?: boolean;
	}

	let { sessionId, compact = false, working = false }: Props = $props();

	const call = $derived($voiceCallState);

	// The controller is a singleton: only reflect it when it is pointed at THIS
	// session, so switching to another voice session doesn't show a stale call.
	const mine = $derived(call.sessionId === sessionId);
	const status = $derived(mine ? call.status : 'idle');
	const live = $derived(status === 'live' || status === 'reconnecting');
	const boundModel = $derived(mine ? call.model : null);
	const delegated = $derived(mine && usesDelegation(call.model, call.options));
	const realtime = $derived(mine && !!call.model && !usesAudioStream(call.model));
	const engineLabel = $derived(mine && call.model ? voiceModelLabel(call.model) : 'Voice agent');
	const direct = $derived(call.computerControl && boundModel === ASTRA_CONTROL_MODEL);
	const modeLabel = $derived(direct ? 'Speech and screen snapshots · Text replies'
		: delegated ? 'Conversation + your chat agent'
		: isLiveApiModel(call.model) ? 'OpenAI Responses delegation'
		: realtime ? (call.options?.turn_detection === 'server_vad' ? 'Realtime agent tools · Normal VAD' : 'Realtime agent tools')
		: 'Full-duplex conversation');

	// Never show a healthy call while the microphone is not reaching it (#1824).
	const micProblem = $derived(status === 'live' && !call.micMuted && call.micProblem);
	const statusLabel = $derived(
		status === 'live'
			? call.micMuted
				? 'Mic muted'
				: call.micProblem
					? MIC_PROBLEM_LABEL
					: call.agentSpeaking
					? 'Speaking…'
					: call.userSpeaking
						? 'Hearing you…'
						: direct || realtime || isLiveApiModel(call.model) || call.model === 'grok-voice-latest' || call.model === 'grok-voice-supergrok' || isCodexVoiceModel(call.model) ? 'Listening' : 'Audio connected'
			: status === 'connecting'
				? 'Connecting…'
				: status === 'reconnecting'
					? 'Reconnecting…'
					: status === 'ended'
						? 'Call ended'
						: status === 'error'
							? 'Call failed'
							: 'No call running'
	);

	// Elapsed timer — ticks only while a call is up.
	let now = $state(Date.now());
	let ticker: ReturnType<typeof setInterval> | null = null;
	$effect(() => {
		if (live && call.startedAt) {
			now = Date.now();
			ticker ??= setInterval(() => (now = Date.now()), 1000);
		} else if (ticker) {
			clearInterval(ticker);
			ticker = null;
		}
	});
	// Server-side call state (VW5) — the spend estimate (only the server sees
	// `response.done` usage) and how many worker agents are running. Polled
	// slowly and best-effort: a glanceable status line, not a meter.
	const COST_POLL_MS = 10_000;
	let costUsd = $state<number | null>(null);
	let activeTasks = $state(0);
	let costTimer: ReturnType<typeof setInterval> | null = null;

	async function pollCost() {
		try {
			const id = sessionId;
			const model = call.model;
			const state = await getVoiceCallState(id);
			if (!mine || !live || sessionId !== id || call.model !== model || !realtime) return;
			costUsd = state?.estimated_cost_usd ?? null;
			activeTasks = state?.active_tasks ?? 0;
		} catch {
			/* a failed poll just leaves the last estimate on screen */
		}
	}

	$effect(() => {
		// Only binding/status changes restart telemetry, never microphone levels.
		void boundModel;
		void sessionId;
		costUsd = null;
		activeTasks = 0;
		if (live && realtime) {
			untrack(() => void pollCost());
			costTimer = setInterval(() => void pollCost(), COST_POLL_MS);
		}
		return () => {
			if (costTimer) clearInterval(costTimer);
			costTimer = null;
		};
	});

	/** "~$0.12" once there is something to show; "<$0.01" while it is tiny. */
	const costLabel = $derived(
		costUsd === null || costUsd <= 0 ? '' : costUsd >= 0.01 ? `~$${costUsd.toFixed(2)}` : '<$0.01'
	);

	onDestroy(() => {
		if (ticker) clearInterval(ticker);
		if (costTimer) clearInterval(costTimer);
	});

	const elapsed = $derived.by(() => {
		if (!live || !call.startedAt) return '';
		const total = Math.max(0, Math.floor((now - call.startedAt) / 1000));
		const m = Math.floor(total / 60);
		const s = total % 60;
		return `${m}:${String(s).padStart(2, '0')}`;
	});

	// The aura rises with the caller between the agent's turns: every engine
	// reports `level`, so it moves whenever the microphone hears you. The
	// agent's own turn has no level here; the aura gives it a rhythm.
	const micLevel = $derived(live && !call.micMuted && !call.agentSpeaking ? Math.max(0, Math.min(call.level, 1)) ** 0.75 : 0);
	const auraMode = $derived(callAuraMode({
		status, micMuted: call.micMuted, micProblem: call.micProblem,
		agentSpeaking: call.agentSpeaking, userSpeaking: call.userSpeaking,
		working: working || activeTasks > 0
	}));
	// The dots come out of End: it appears right above the Talk button just pressed.
	let endButton = $state<HTMLButtonElement>();
	const workingLabel = $derived(
		activeTasks === 1 ? '1 agent working' : activeTasks > 1 ? `${activeTasks} agents working` : ''
	);
</script>

<div class="voice-dock-wrapper" class:compact data-testid="voice-call-dock">
	{#if mine && call.error}<p class="vp-msg err" role="alert">{call.error}</p>{/if}
	{#if mine && call.notice}<p class="vp-msg warn">{call.notice}</p>{/if}
	<div class="call-card" class:direct data-testid="voice-card">
		<VoiceAura mode={auraMode} level={() => micLevel} origin={() => endButton} />
		<div class="vp-text">
			<p class="vp-status" class:mic-problem={micProblem} role="status">
				{#if call.computerControl}<strong>PC control</strong>{' · '}{/if}{#key statusLabel}<span class="vp-word">{statusLabel}</span>{/key}{#if direct && live}
					<span class="direct-input">Astra sees screen snapshots{!micProblem && !call.micMuted ? ' and hears your speech' : ''}. Replies appear as text in chat.</span>
					<span class="direct-input">
						{#if call.pcAudio === 'unavailable'}Couldn’t share PC sound. Try again.
						{:else if call.pcAudio === 'stopped'}PC sound sharing stopped.
						{:else if call.pcAudio === 'on'}Astra hears PC sound even if you mute your mic.
						{:else}PC sound goes to Astra separately from your mic.{/if}
					</span>
				{/if}
			</p>
			<div class="vp-meta" title={modeLabel}>
				<h3>{engineLabel}</h3>
				<p class="sr-only">{modeLabel}</p>
				{#if elapsed}<span class="vp-elapsed">{elapsed}</span>{/if}
				{#if realtime && costLabel}<span title="Estimated OpenAI spend for this call">{costLabel}</span>{/if}
				{#if realtime && live && workingLabel}<span>{workingLabel}</span>{/if}
			</div>
		</div>
		<div class="vp-controls" role="group" aria-label="Voice call controls">
			<button type="button" class="vp-btn mic" class:active={call.micMuted} aria-pressed={call.micMuted}
				onclick={() => toggleMic()} aria-label={call.micMuted ? 'Mic muted' : 'Mute mic'} title={call.micMuted ? 'Unmute your microphone' : 'Mute your microphone'}>
				{#if call.micMuted}<MicOff size={18} />{:else}<Mic size={18} />{/if}
			</button>
			{#if !direct}
				<button type="button" class="vp-btn audio" class:active={call.agentMuted} aria-pressed={call.agentMuted}
					onclick={() => toggleAgent()} aria-label={call.agentMuted ? 'Agent muted' : 'Mute agent audio'} title={call.agentMuted ? 'Unmute the agent' : 'Mute the agent audio'}>
					{#if call.agentMuted}<VolumeX size={18} />{:else}<Volume2 size={18} />{/if}
				</button>
			{:else if status === 'live'}
				<PcSoundButton dock />
			{/if}
			<button type="button" class="vp-btn danger" bind:this={endButton} onclick={() => hangup()}
				aria-label={call.computerControl ? 'End call and stop PC control' : 'Stop voice agent'}
				title={call.computerControl ? 'End call and stop PC control' : 'End call; background work continues'}>
				{#if call.computerControl}End{:else}<PhoneOff size={18} />{/if}
			</button>
		</div>
	</div>
	{#if mine && !call.computerControl}<VoiceVideoControls live={status === 'live'} />{/if}
</div>

<style>
	/* The composer's own gutters and column, so the card and the box line up. */
	.voice-dock-wrapper { display: flex; flex-direction: column; align-items: center; flex-shrink: 0; gap: 6px; width: 100%; max-width: calc(var(--column-width) + 3rem); margin-inline: auto; padding: 8px 1.5rem; }
	.voice-dock-wrapper.compact { padding-block: 4px 8px; }
	@media (max-width: 480px) { .voice-dock-wrapper { padding-inline: 12px; } }

	.call-card { position: relative; isolation: isolate; display: flex; align-items: flex-start; gap: 12px; width: 100%; min-height: 88px; padding: 14px 12px 14px 16px; border: 1px solid var(--composer-border, var(--border)); border-radius: var(--radius-composer); background: var(--composer-bg, var(--card)); box-shadow: var(--composer-shadow, var(--shadow-s)); animation: card-in 260ms cubic-bezier(0.22, 1, 0.36, 1); }
	.call-card.direct { flex-direction: column; }
	.vp-text { position: relative; flex: 1; min-width: 0; }
	.vp-controls { position: relative; display: flex; flex-shrink: 0; gap: 8px; align-self: flex-end; }

	.vp-status { margin: 0; font-size: 15px; line-height: 1.4; color: var(--foreground); }
	.vp-status.mic-problem { color: var(--warning); }
	/* A new state comes into focus in place of the last one. */
	.vp-word { display: inline-block; animation: word-in 260ms ease-out; }
	.direct-input { display: block; font-size: 12px; color: var(--muted-foreground); text-wrap: pretty; }
	.vp-meta { display: flex; flex-wrap: wrap; gap: 0 10px; margin-top: 2px; font-size: 12px; line-height: 1.4; color: var(--muted-foreground); }
	.vp-meta h3 { margin: 0; font: inherit; overflow-wrap: anywhere; }
	.vp-elapsed { font-variant-numeric: tabular-nums; }

	/* Opaque: the aura's dots pass behind them. */
	.vp-btn { display: grid; place-items: center; width: 44px; height: 44px; padding: 0; border: 1px solid transparent; border-radius: 50%; background: color-mix(in oklab, var(--foreground) 10%, var(--card)); color: var(--foreground); cursor: pointer; transition: background-color 150ms ease, transform 100ms ease; }
	.vp-btn:hover { background: color-mix(in oklab, var(--foreground) 18%, var(--card)); }
	.vp-btn:active { transform: scale(0.94); }
	.vp-btn:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.vp-btn.active { color: var(--warning); background: color-mix(in oklab, var(--warning) 16%, var(--card)); }
	.vp-btn.danger { color: var(--destructive); background: color-mix(in oklab, var(--destructive) 14%, var(--card)); }
	.vp-btn.danger:hover { background: color-mix(in oklab, var(--destructive) 24%, var(--card)); }

	.vp-msg { margin: 0; max-width: 32rem; font-size: 12px; text-align: center; overflow-wrap: anywhere; }
	.err { color: var(--destructive); } .warn { color: var(--warning); }
	.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
	@keyframes card-in { from { opacity: 0; transform: translateY(6px); } }
	@keyframes word-in { from { opacity: 0; filter: blur(4px); } }
	@media (prefers-reduced-motion: reduce) { .call-card, .vp-word { animation: none; } .vp-btn { transition: none; } }
</style>
