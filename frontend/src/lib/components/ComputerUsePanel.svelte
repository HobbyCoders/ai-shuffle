<script lang="ts">
	import { onMount, type Snippet } from 'svelte';
	import { Hand, Monitor, MousePointer2, PanelTop, Play, Square } from 'lucide-svelte';
	import { computerUse as desktop, stopNotice } from '$lib/stores/computerUse.svelte';
	import { workerHeading } from './ComputerUseBanner.svelte';

	let { sessionId, panelActions }: { sessionId: string; panelActions?: Snippet } = $props();
	onMount(() => {
		desktop.showPanel(true);
		return () => desktop.showPanel(false);
	});
	const status = $derived(desktop.sessionId === sessionId ? desktop.status : null);
	const paused = $derived(status?.mode === 'paused');
	const name = $derived(status?.remote ? desktop.peerName : desktop.hostName);
	const busy = $derived(!!desktop.pending || desktop.connectionLost);
	// Start the guard when the new label renders, not when the request began.
	// Keep one focusable button so a held key cannot land on another action.
	let lastPaused = false;
	let guarding = $state(false);
	$effect(() => {
		if (paused === lastPaused) return;
		lastPaused = paused;
		guarding = true;
		const timer = setTimeout(() => guarding = false, 600);
		return () => clearTimeout(timer);
	});
	const blocked = $derived(guarding || (paused ? busy || !status?.can_authorize
		: desktop.pending === 'pause' || desktop.pending === 'resume' || desktop.pending === 'stop'));
	const pointer = $derived.by(() => {
		if (!status?.region || !status.cursor) return null;
		const [left, top, width, height] = status.region;
		const x = (status.cursor[0] - left) / width;
		const y = (status.cursor[1] - top) / height;
		return x >= 0 && x <= 1 && y >= 0 && y <= 1 ? { x, y } : null;
	});
	const labels: Record<string, string> = {
		mouse_move: 'Moved the pointer', left_click: 'Clicked', right_click: 'Right-clicked',
		middle_click: 'Middle-clicked', double_click: 'Double-clicked', triple_click: 'Triple-clicked',
		click_element: 'Clicked a control', left_click_drag: 'Dragged', scroll: 'Scrolled',
		left_mouse_down: 'Held the mouse button', mouse_down: 'Held the mouse button',
		type: 'Typed text', set_value: 'Filled a field', key: 'Pressed keys', key_down: 'Held a key',
		hold_key: 'Held keys', open_application: 'Opened an app', focus_window: 'Selected a window',
		window_control: 'Changed a window'
	};
	function routeLabel(action: string, route: string) {
		if (['uia', 'message', 'background'].includes(route)) return 'In background';
		if (route === 'borrowed' || route === 'foreground') {
			return ['type', 'key', 'key_down', 'key_up', 'hold_key'].includes(action)
				? 'Used your keyboard' : 'Used your mouse';
		}
		return 'Desktop';
	}
</script>

<section aria-label="Computer use">
	<!-- On the desktop the panel's frame has the name, so this says only which app. -->
	{#if panelActions || status?.app || status?.display_label}
		<header>
			<Monitor size={17} aria-hidden="true" />
			<strong>{status?.app || status?.display_label || 'Computer use'}</strong>
			{@render panelActions?.()}
		</header>
	{/if}
	<h3 class="worker-heading" aria-label={name} use:workerHeading={[name, desktop.hostName]}></h3>
	<div class="controls">
		{#if status?.active}
			{#if !status.voice_control}
				<button class="primary" aria-disabled={blocked}
					onkeydown={e => {
						if ((e.key === 'Enter' || e.key === ' ') && (blocked || e.repeat)) e.preventDefault();
					}}
					onclick={() => { if (!blocked) void desktop.control(paused ? 'resume' : 'pause'); }}>
					{#if paused}<Play size={15} aria-hidden="true" />Hand back
					{:else}<Hand size={15} aria-hidden="true" />Take over{/if}
				</button>
			{/if}
			<button class="stop" aria-disabled={desktop.stopGuarded} onkeydown={desktop.stopKey} aria-label={desktop.workerName ? `Stop on ${name}` : 'Stop'}
				disabled={desktop.pending === 'stop'} onclick={() => !desktop.stopGuarded && desktop.control('stop')}>
				<Square size={12} fill="currentColor" aria-hidden="true" />Stop
			</button>
		{:else if status}
			<strong>Stopped on {name}</strong>
		{/if}
	</div>
	<div class="summary">
		<p class="mode" role="status">
			{status && !status.active ? stopNotice(desktop.stopReason)?.detail ?? 'You have control.' : desktop.modeText}
			{#if status?.active && desktop.escapeHint}<small>{desktop.escapeHint}</small>{/if}
		</p>
		{@render desktop.hostBanner?.()}
	</div>
	<div class="body">
		{#if desktop.controlError}<p role="alert">{desktop.controlError}</p>{/if}
		{#if status?.active}
			{#if !status.voice_control && status.mode === 'waiting' && status.can_authorize}
				<button disabled={busy} title="Allow one use now or on the next wait within 3 seconds." onclick={() => desktop.control('borrow')}>Use the mouse now</button>
			{/if}
			{#if !status.voice_control && !status.can_authorize && (paused || status.mode === 'waiting')}
				<small>Only the owner can hand back control or allow the agent to use the mouse now.</small>
			{/if}
		{/if}
		{#if status?.active && !status.voice_control}
			{#if status.image && !paused && !desktop.connectionLost}
				<figure>
					<img alt="Last window view seen by the agent" src={`data:image/png;base64,${status.image}`} />
					{#if pointer}
						<span class="pointer" role="note" aria-label="Agent pointer" style:left={`${pointer.x * 100}%`} style:top={`${pointer.y * 100}%`}>
							<MousePointer2 size={22} fill="var(--primary)" aria-hidden="true" />
						</span>
					{/if}
					<figcaption>
						{status.possibly_stale ? 'Covered window. This view may be out of date.' : 'Last view, not live video'}
						{#if status.frame_age != null} · {status.frame_age} {status.frame_age === 1 ? 'second' : 'seconds'} ago{/if}
					</figcaption>
				</figure>
			{:else if !desktop.connectionLost}
				<p class="empty">{paused ? 'The agent can’t see your screen while paused.' : 'No window view yet.'}</p>
			{/if}
			<button disabled={busy || !status.can_front} onclick={() => desktop.control('front')}>
				<PanelTop size={15} aria-hidden="true" />Bring window to front
			</button>
			{#if !status.can_front}
				<small>{status.busy ? 'Available between actions or after you take over.' : 'No granted window is selected.'}</small>
			{/if}
			{#if status.recent?.length}
				<h3>Recent actions</h3>
				<ol>
					{#each status.recent as step}
						<li><span>{labels[step.action] ?? 'Used the app'}</span>
							<small>{routeLabel(step.action, step.route)}</small><small>{step.duration_ms} ms</small></li>
					{/each}
				</ol>
			{/if}
		{/if}
	</div>
</section>

<style>
	section { height: 100%; display: flex; flex-direction: column; color: var(--foreground); font-size: 14px; }
	header, .controls, button, li { display: flex; align-items: center; gap: 8px; }
	header { padding: 8px 12px; border-bottom: 1px solid var(--border); }
	strong { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.body { overflow: auto; padding: 16px; display: flex; flex-direction: column; gap: 14px; }
	.body > * { flex: none; }
	/* Keep both action targets out of scrolling and variable-height content. */
	header { flex: none; }
	.worker-heading { flex: none; margin: 8px 16px 0; overflow-wrap: anywhere; }
	.controls { flex: none; display: grid; grid-template-columns: minmax(0, 1fr) 76px; grid-template-rows: 42px; padding: 8px 16px 0; }
	.controls button { height: 100%; min-width: 0; }
	.controls strong { grid-column: 1 / -1; }
	.stop { grid-column: 2; padding: 0 4px; }
	.summary { flex: none; max-height: 60%; padding: 12px 16px 0; overflow: auto; }
	.mode { overflow-wrap: anywhere; min-height: 3lh; }
	@media (max-width: 340px) {
		.controls { grid-template-columns: minmax(0, 1fr) 56px; padding-inline: 8px; }
		.controls button { font-size: 12px; padding: 0 3px; gap: 3px; }
		.summary { padding-inline: 8px; }
		.mode { font-size: 12px; min-height: 4lh; }
	}
	li { flex-wrap: wrap; }
	button { justify-content: center; min-height: 38px; padding: 8px 12px; border: 1px solid var(--border); border-radius: var(--radius); cursor: pointer; font-size: 13px; font-weight: 500; }
	button:hover { background: var(--muted); }
	button:disabled, .stop[aria-disabled="true"] { opacity: .6; cursor: wait; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	button.primary { flex: 1; background: var(--primary); color: var(--primary-foreground); }
	button.primary[aria-disabled="true"] { cursor: wait; filter: saturate(.5); }
	button.primary:hover { filter: brightness(.93); }
	.stop, [role=alert] { color: var(--destructive); }
	figure, .empty { border-radius: var(--radius); border: 1px solid var(--border); position: relative; overflow: hidden; }
	.empty { padding: 32px 12px; text-align: center; background: var(--muted); }
	img { display: block; width: 100%; }
	.pointer { position: absolute; transform: translate(-4px, -4px); color: var(--primary-foreground); filter: drop-shadow(0 1px 2px var(--foreground)); }
	figcaption { position: absolute; bottom: 4px; left: 4px; margin-right: 4px; padding: 4px 8px; font-size: 12px; border-radius: var(--radius); background: var(--popover); color: var(--popover-foreground); }
	h3 { font-weight: 600; }
	li { padding: 8px 0; border-top: 1px solid var(--border); font-size: 13px; }
	li span { flex: 1 1 90px; }
	small { color: var(--muted-foreground); font-size: 12px; font-variant-numeric: tabular-nums; }
</style>
