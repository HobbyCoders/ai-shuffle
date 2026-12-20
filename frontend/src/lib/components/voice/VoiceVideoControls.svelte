<script lang="ts">
	/**
	 * Live camera or screen video in a voice call (GPT-Live 1.2), in the call
	 * dock. Shown only when the server offers video on this call; each source
	 * starts from the user's own press and shows a live preview of exactly what
	 * is being sent, with Stop always next to it.
	 */
	import { ScreenShare, ScreenShareOff, Video, VideoOff, X } from 'lucide-svelte';
	import { voiceVideoState, startVideo, stopVideo, dismissVideoNotice, videoSourceSupported, type VoiceVideoSource } from '$lib/services/voiceVideo';

	/** Only a live call (not connecting or reconnecting) may start video. */
	let { live }: { live: boolean } = $props();
	const video = $derived($voiceVideoState);
	const sources = (['camera', 'screen'] as const).filter(source => videoSourceSupported(source));
	const on = $derived(video.phase === 'starting' || video.phase === 'sharing');
	const noun = (source: VoiceVideoSource | null) => (source === 'screen' ? 'screen' : 'camera');
	const statusText = $derived(
		video.phase === 'requesting'
			? video.source === 'screen' ? 'Choose what to share in your browser…' : 'Waiting for camera permission…'
			: video.phase === 'starting'
				? `Starting ${noun(video.source)} video…`
				: video.phase === 'sharing'
					? video.source === 'screen' ? 'Your screen is being sent to the call' : 'Your camera is being sent to the call'
					: ''
	);

	// Replace a lost preview in place, so an unexpected disconnect doesn't
	// move the call controls under the pointer. Dismiss or share to resize.
	let panelHeight = $state(0);
	let sharedHeight = $state(0);
	$effect(() => {
		if (!video.notice) sharedHeight = on ? panelHeight : 0;
	});

	let preview = $state<HTMLVideoElement>();
	$effect(() => {
		const el = preview;
		const stream = video.stream;
		if (!el) return;
		if (el.srcObject !== stream) el.srcObject = stream;
		if (stream) void el.play?.()?.catch?.(() => {});
	});
</script>

{#if (live && video.offer !== 'none') || video.phase !== 'off' || video.notice}
	<div class="vv" data-testid="voice-video" bind:clientHeight={panelHeight}
		style:min-height={video.notice && sharedHeight ? `${sharedHeight}px` : undefined}>
		{#if video.phase !== 'off'}
			<div class="vv-live" class:confirmed={video.phase === 'sharing'}>
				{#if on && video.stream}
					<!-- svelte-ignore a11y_media_has_caption -->
					<video class="vv-preview" bind:this={preview} autoplay muted playsinline aria-label={`Preview of your ${noun(video.source)}`}></video>
				{/if}
				<p class="vv-state" role="status"><span class="vv-dot" aria-hidden="true"></span>{statusText}</p>
				<button type="button" class="vv-stop" onclick={stopVideo}
					aria-label={video.phase === 'requesting' ? `Cancel ${noun(video.source)} request` : video.source === 'screen' ? 'Stop sharing screen' : 'Stop camera'}>
					{#if video.source === 'screen'}<ScreenShareOff size={16} />{:else}<VideoOff size={16} />{/if}
					<span>{video.phase === 'requesting' ? 'Cancel' : 'Stop'}</span>
				</button>
			</div>
		{/if}
		{#if live && video.offer === 'available'}
			{#if sources.length}
				<div class="vv-choices" role="group" aria-label="Share video in this call">
					{#each sources as source (source)}
						{#if !(on && video.source === source)}
							<button type="button" class="vv-choice" disabled={video.phase === 'requesting'} onclick={() => startVideo(source)}
								title={source === 'screen' ? 'Share a screen, window or tab with this call' : 'Share your camera with this call'}>
								{#if source === 'screen'}<ScreenShare size={16} />{:else}<Video size={16} />{/if}
								<span>{on ? (source === 'screen' ? 'Share screen instead' : 'Camera instead') : source === 'screen' ? 'Share screen' : 'Camera'}</span>
							</button>
						{/if}
					{/each}
				</div>
			{:else if video.phase === 'off'}
				<p class="vv-off">Video can’t be shared from this app or browser.</p>
			{/if}
		{:else if live && video.offer === 'unavailable' && video.phase === 'off'}
			<p class="vv-off" data-testid="voice-video-unavailable">Video isn’t available on this call{video.reason ? `: ${video.reason}` : '.'}</p>
		{/if}
		{#if video.notice}
			<p class="vv-notice" role="alert">
				<span>{video.notice}</span>
				<button type="button" class="vv-dismiss" aria-label="Dismiss video message" onclick={dismissVideoNotice}><X size={14} /></button>
			</p>
		{/if}
	</div>
{/if}

<style>
	.vv { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px; width: 100%; max-width: 32rem; }
	.vv-live { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 8px; padding: 6px 8px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--background); max-width: 100%; }
	.vv-live.confirmed { border-color: var(--destructive); }
	.vv-preview { display: block; width: auto; height: auto; max-width: min(176px, 60vw); max-height: 132px; border-radius: calc(var(--radius) - 2px); background: var(--muted); object-fit: contain; }
	.vv-state { display: flex; align-items: center; gap: 6px; margin: 0; font-size: 12px; color: var(--foreground); min-width: 0; overflow-wrap: anywhere; }
	.vv-dot { flex-shrink: 0; width: 8px; height: 8px; border-radius: 50%; background: var(--muted-foreground); }
	.confirmed .vv-dot { background: var(--destructive); }
	.vv-choices { display: flex; flex-wrap: wrap; justify-content: center; gap: 6px; }
	button { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 36px; padding: 6px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--background); color: var(--foreground); font-size: 12px; cursor: pointer; }
	button:hover:not(:disabled) { background: var(--muted); border-color: var(--primary); }
	button:focus-visible { outline: 2px solid var(--primary); outline-offset: 2px; }
	button:disabled { opacity: .6; cursor: default; }
	.vv-stop { color: var(--destructive); border-color: color-mix(in oklab, var(--destructive) 40%, var(--border)); }
	.vv-off, .vv-notice { margin: 0; font-size: 11px; line-height: 1.4; text-align: center; color: var(--muted-foreground); overflow-wrap: anywhere; }
	.vv-notice { display: flex; align-items: center; gap: 4px; color: var(--warning); }
	.vv-dismiss { min-height: 28px; min-width: 28px; padding: 4px; border: 0; color: inherit; background: transparent; }
	@media (pointer: coarse) { button { min-height: 44px; } .vv-dismiss { min-height: 44px; min-width: 44px; } }
</style>
