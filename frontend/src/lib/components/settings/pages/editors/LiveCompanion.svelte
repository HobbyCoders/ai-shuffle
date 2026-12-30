<script lang="ts">
	import { onMount } from 'svelte';
	import { Mic, Square } from 'lucide-svelte';
	import { getErrorMessage, isRouteMissing } from '$lib/api/client';
	import { listInstalls } from '$lib/api/installs';
	import { requestLive, type LiveCommand, type LiveSnapshot } from '$lib/api/live';
	import { workerOptions } from '$lib/components/deck/files/files-workers';
	import { workerDisplayName } from '$lib/components/ui/worker-name';
	import { cancelVoiceInput, globalSttState, toggleVoiceInput, triggerToggle } from '$lib/services/globalStt';
	import Segmented from '../../rows/Segmented.svelte';
	import SelectField, { type SelectOption } from '../../rows/SelectField.svelte';

	const phases = {
		off: 'Off', pick: 'Choose a window', ready: 'Ready', thinking: 'Thinking…',
		approval: 'Review Assist input on the PC', acting: 'Applying input…', answer: 'Answer',
		paused: 'Paused', error: 'Needs attention'
	};
	const modes = [{ value: 'guide', label: 'Guide' }, { value: 'assist', label: 'Assist' }] as const;
	const limit = 1500;
	let device = $state('');
	let workers = $state<SelectOption[]>([{ value: '', label: 'This worker' }]);
	let directoryError = $state(false);
	let snapshot = $state.raw<LiveSnapshot | null>(null);
	let mode = $state<LiveSnapshot['mode']>('guide');
	let prompt = $state('');
	let error = $state('');
	let busy = $state<LiveCommand['action']>();
	let request: AbortController | undefined;
	let poll: ReturnType<typeof setTimeout>;
	const pinned = $derived(snapshot?.active && snapshot.session && snapshot.target && snapshot.phase !== 'pick');
	const pending = $derived(snapshot?.phase === 'approval' || snapshot?.phase === 'thinking');

	// Capture is shared with chat. Only cancel a sink we own, and never send
	// transcript text until the person has had a chance to edit it.
	let voice = $state<symbol>();
	let voiceError = $state('');
	const micBusy = $derived($globalSttState.isPreparing || $globalSttState.isRecording || $globalSttState.isTranscribing);

	function discardVoice() {
		if (voice) cancelVoiceInput({ discard: true });
		voice = undefined;
		voiceError = '';
	}

	async function dictate() {
		if (!pinned || !snapshot || busy || micBusy) return;
		if (pending) {
			const { session, revision, target } = snapshot;
			const cleared = await update({ action: 'clear', session, revision });
			if (!cleared || cleared !== snapshot || cleared.session !== session || cleared.target !== target) return;
			if (cleared.phase !== 'ready' || !pinned || micBusy) return;
		}
		const before = prompt;
		const id = Symbol();
		voice = id;
		voiceError = '';
		function write(text: string) {
			if (voice === id) prompt = [before.trimEnd(), text.trim()].filter(Boolean).join(' ');
		}
		toggleVoiceInput(write, {
			onText: write,
			onCommit() {
				if (voice !== id) return;
				voice = undefined;
				// The shared recorder settles its sink before publishing some errors.
				queueMicrotask(() => { voiceError = $globalSttState.error ?? ''; });
			},
			onDiscard() {
				if (voice === id) {
					prompt = before;
					voice = undefined;
				}
			}
		});
		if (!micBusy) voice = undefined;
	}

	function reset() {
		clearTimeout(poll);
		request?.abort();
		request = undefined;
		busy = undefined;
		discardVoice();
		prompt = '';
		mode = 'guide';
		snapshot = null;
		error = '';
	}

	// Never let a poll overwrite a command or the previous worker write into
	// the new one. No background requests when off, collapsed or out of view.
	async function update(command?: LiveCommand) {
		clearTimeout(poll);
		request?.abort();
		const current = new AbortController();
		request = current;
		const timeout = setTimeout(() => current.abort(), 15_000);
		busy = command?.action;
		error = '';
		if (command) discardVoice();
		try {
			const next = await requestLive(device, current.signal, command);
			if (request !== current) return;
			current.signal.throwIfAborted();
			if (snapshot?.session !== next.session || snapshot.target !== next.target || !next.active || next.phase === 'pick') {
				discardVoice();
				prompt = '';
				mode = 'guide';
			} else if (snapshot.revision !== next.revision || snapshot.phase !== next.phase) {
				discardVoice();
			}
			if (command?.action === 'ask') prompt = '';
			snapshot = next;
			if (next.active) {
				const delay = pending || next.phase === 'pick' || next.phase === 'acting' ? 1000 : 2500;
				poll = setTimeout(() => void update(), delay);
			}
			return next;
		} catch (e) {
			if (request !== current) return;
			const timedOut = current.signal.aborted;
			reset();
			if (timedOut) error = 'Live did not respond. Check the bar on the PC before trying again.';
			else if (isRouteMissing(e)) error = 'Live is unavailable. Update AI Shuffle on this worker.';
			else error = getErrorMessage(e, 'Could not reach Live. Check the worker and try again.');
		} finally {
			clearTimeout(timeout);
			if (request === current) {
				request = undefined;
				busy = undefined;
			}
		}
	}

	function refresh() {
		reset();
		if (!document.hidden) void update();
	}

	onMount(() => {
		const directory = new AbortController();
		listInstalls({ signal: directory.signal }).then(({ installs }) => {
			if (directory.signal.aborted) return;
			workers = workerOptions(installs).map((worker) => ({
				value: worker.key ?? '',
				label: [workerDisplayName(worker.name), worker.isSelf ? 'This worker' : worker.hint, worker.reason].filter(Boolean).join(' · '),
				disabled: worker.disabled
			}));
		}).catch(() => { if (!directory.signal.aborted) directoryError = true; });
		refresh();
		return () => {
			directory.abort();
			reset();
		};
	});
</script>

<svelte:document onvisibilitychange={refresh} />

<div class="live">
	<div class="line">
		<span>Windows PC</span>
		<SelectField label="Live worker" options={workers} bind:value={device} onchange={refresh} />
	</div>
	{#if directoryError}<p class="st-msg err" role="alert">Could not list paired workers. Reopen Single window to retry.</p>{/if}
	<p class="st-note">
		{#if device}Paired workers need HTTPS.{' '}{/if}With the bar open, focus a window on the PC and press <kbd>{snapshot?.shortcut || 'Ctrl+Alt+Space'}</kbd> to pin it.
		Exact control names work locally. Broader requests use your ChatGPT subscription and send the visible part of the window and its controls to ChatGPT. Hide sensitive information first.
	</p>
	<p class="st-note">Guide only answers or highlights. Assist requires confirmation on the PC for each input.</p>
	{#if error}
		<p class="st-msg err" role="alert">{error}</p>
		<div class="st-acts"><button class="st-btn" type="button" onclick={refresh}>Check again</button></div>
	{:else if !snapshot}
		<p class="st-note" role="status">Checking Live…</p>
	{:else if !snapshot.active && busy !== 'open'}
		{#if !snapshot.available}
			<p class="st-msg" role="status">{snapshot.reason || 'Choose a Windows worker with an interactive desktop.'}</p>
		{:else}
			<div class="st-acts">
				<span class="st-left">{snapshot.model}</span>
				<button type="button" class="st-btn primary" onclick={() => update({ action: 'open' })}>Open Live bar</button>
			</div>
		{/if}
	{:else}
		<!-- Opening shows this layout at once: the page below must not move when the PC answers. -->
		{@const { session, revision, phase } = snapshot}
		<div class="st-acts bar">
			<p class="st-note">Leaving these controls keeps the bar open on the PC.</p>
			<button type="button" class="st-btn" disabled={busy === 'close' || busy === 'open'} onclick={() => update({ action: 'close', session })}>Close bar</button>
		</div>
		<div class="request">
			<div class="response" role="status">
				<strong>{busy === 'open' ? 'Opening…' : phases[phase]}</strong>{#if pinned}{' · '}<bdi>{snapshot.target}</bdi>{/if}
				{#if snapshot.message}<p>{snapshot.message}</p>{/if}
				{#if phase === 'approval'}<p>Confirm this input on the PC or decline it here.</p>{/if}
			</div>
			{#if pinned}
				<div class="line">
					<Segmented label="Next request" options={modes} bind:value={mode} disabled={!!busy} />
					<span>{snapshot.model}{#if snapshot.latency_ms != null} · {snapshot.latency_ms} ms{/if}</span>
				</div>
				<textarea class="st-area" rows="2" aria-label="Live prompt"
					placeholder={snapshot.model === 'Local controls' ? 'Show me Square root' : 'Where do I change the page size?'}
					maxlength={limit} bind:value={prompt} readonly={!!voice || !!busy}></textarea>
				<p class="st-note">Dictate uses your mic and speech service. Review before sending.{pending ? ' Starting dictation cancels the pending request.' : ''}</p>
				{#if voiceError}<p class="st-msg err" role="alert">{voiceError}</p>{/if}
				{#if prompt.length > limit}<p class="st-msg err" role="alert">Shorten the prompt to {limit} characters.</p>{/if}
				<div class="st-acts">
					{#if voice}
						<button type="button" class="st-btn danger st-left" disabled={!$globalSttState.isRecording}
							onclick={() => { if (voice && $globalSttState.isRecording) triggerToggle(); }}>
							<Square /> {$globalSttState.isRecording ? 'Finish dictation' : $globalSttState.isPreparing ? 'Starting…' : 'Transcribing…'}
						</button>
						<button type="button" class="st-btn" onclick={discardVoice}>Discard</button>
					{:else}
						<button type="button" class="st-btn st-left" onclick={dictate} disabled={!!busy || micBusy}><Mic /> Dictate</button>
						<button type="button" class="st-btn primary" disabled={!!busy || !prompt.trim() || prompt.length > limit}
							onclick={() => update({ action: 'ask', session, revision, mode, prompt: prompt.trim() })}>
							{busy === 'ask' ? 'Sending…' : pending ? 'Replace request' : 'Send'}
						</button>
					{/if}
				</div>
				<div class="st-acts">
					<button type="button" class="st-btn" disabled={!!busy} onclick={() => update({ action: 'clear', session, revision })}>
						{phase === 'approval' ? 'Decline' : 'Clear'}
					</button>
					<button type="button" class="st-btn danger" disabled={busy === 'stop' || busy === 'close'}
						onclick={() => update({ action: 'stop', session })}>Stop sharing</button>
				</div>
			{/if}
		</div>
	{/if}
</div>

<style>
	.live {
		font-size: 13px;
		overflow-wrap: anywhere;
	}
	.line {
		display: flex;
		align-items: center;
		justify-content: space-between;
		flex-wrap: wrap;
		gap: 8px;
	}
	.line :global(.st-sel-wrap) { flex: 1 1 180px; }
	kbd {
		color: var(--st-fg);
		border: 1px solid var(--st-border-strong);
		border-radius: var(--st-radius-sm);
		padding: 1px 4px;
	}
	.bar .st-note { flex: 1; margin: 0; }
	/* Pinning happens on the PC, not here. Leave room for the request controls
	   with a wrapped window name and the Ready message. Match the Settings
	   kit's touch sizing. Longer replies can still grow the panel. */
	.request { min-height: 23em; }
	:global(.settings-shell[data-stacked]) .request { min-height: 33em; }
	@media (max-width: 600px), (pointer: coarse) {
		.request { min-height: 33em; }
	}
	.response {
		margin-block: 12px;
		padding-inline-start: 10px;
		border-inline-start: 2px solid var(--st-primary);
	}
	.response p { margin: 4px 0 0; white-space: pre-wrap; }
	.live textarea.st-area { min-height: 0; margin-top: 8px; }
</style>
