<script lang="ts">
	import { Volume2, VolumeX } from 'lucide-svelte';
	import { togglePcAudio, voiceCallState } from '$lib/services/voiceCall';

	let { dock = false }: { dock?: boolean } = $props();
	const state = $derived($voiceCallState.pcAudio);
	const busy = $derived(state === 'starting' || state === 'stopping');
	const sharing = $derived(state === 'on' || state === 'stopping');
	const hint = 'PC sound goes to Astra separately from your microphone.';
</script>

<button type="button" class:dock aria-label="Share PC sound with Astra" title={hint}
	aria-pressed={sharing} aria-busy={busy} disabled={busy} onclick={() => togglePcAudio()}>
	<span class="source">PC{#if sharing}<Volume2 size={12} />{:else}<VolumeX size={12} />{/if}</span>
	<span>{busy ? '…' : sharing ? 'On' : 'Off'}</span>
</button>

<style>
	button {
		display: grid; place-content: center; flex-shrink: 0; width: 40px; height: 40px;
		font-size: 11px; font-weight: 600; line-height: 1.2; cursor: pointer;
		border: 1px solid var(--border); border-radius: var(--radius);
		color: var(--foreground); background: var(--background);
	}
	.source { display: flex; align-items: center; gap: 1px; }
	.dock { position: absolute; right: 1px; bottom: 19px; border-radius: 50%; width: 44px; height: 44px; }
	button:hover { border-color: var(--primary); }
	button:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }
	button[aria-pressed='true'] { color: var(--primary-foreground); background: var(--primary); }
	button:disabled { cursor: wait; }
</style>
