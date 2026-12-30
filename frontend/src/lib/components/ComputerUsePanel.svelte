<script lang="ts">
	import { onMount, type Snippet } from 'svelte';
	import { Hand, MousePointer2, PanelTop, Play, Square } from 'lucide-svelte';
	import { computerUse as desktop } from '$lib/stores/computerUse.svelte';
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
	{#if panelActions}
		<header><strong>Computer use</strong>{@render panelActions()}</header>
	{/if}
	<!-- A fixed room: the other computer's Stop sits right under these words. -->
	<div class="summary">
		<div class="mode" role="status">
			{#if desktop.place}<h2 class="placed" title={desktop.place}>{desktop.verb} {desktop.place}</h2>
			{:else}<h2>{desktop.state.title}</h2>{/if}
			<p>{desktop.state.detail || desktop.escapeHint || (status?.active ? 'Use Stop to end it.' : '')}</p>
		</div>
		<div class="where">
			<h3 class="worker-heading" aria-label={name} use:workerHeading={[name, desktop.hostName]}></h3>
			<span class="app">{status?.active ? (!desktop.place && status.app) || status.display_label || '' : ''}</span>
		</div>
		{@render desktop.hostBanner?.()}
	</div>
	<div class="body">
		{#if desktop.warning}<p class="warning">{desktop.warning}</p>{/if}
		{#if desktop.controlError}<p class="problem" role="alert">{desktop.controlError}</p>{/if}
		{#if status?.active && !status.voice_control}
			{#if status.image && !paused && !desktop.connectionLost}
				<figure>
					<div class="screen">
						<img alt="Last window view seen by the agent" src={`data:image/png;base64,${status.image}`} />
						{#if pointer}
							<span class="pointer" role="note" aria-label="Agent pointer" style:left={`${pointer.x * 100}%`} style:top={`${pointer.y * 100}%`}>
								<MousePointer2 size={22} fill="var(--primary)" aria-hidden="true" />
							</span>
						{/if}
					</div>
					<figcaption>
						{status.possibly_stale ? 'Covered window. This view may be out of date.' : 'Last view, not live video.'}
						{#if status.frame_age != null}{status.frame_age} {status.frame_age === 1 ? 'second' : 'seconds'} ago.{/if}
					</figcaption>
				</figure>
			{:else if !desktop.connectionLost}
				<p class="screen empty">{paused ? 'The agent can’t see your screen while paused.' : 'No window view yet.'}</p>
			{/if}
			<div class="rows">
				{#if status.mode === 'waiting' && status.can_authorize}
					<button class="row" disabled={busy} title="Allow one use now or on the next wait within 3 seconds." onclick={() => desktop.control('borrow')}>
						<MousePointer2 size={17} aria-hidden="true" />Use the mouse now
					</button>
				{/if}
				<button class="row" disabled={busy || !status.can_front} onclick={() => desktop.control('front')}>
					<PanelTop size={17} aria-hidden="true" />Bring window to front
				</button>
				{#if !status.can_front}
					<small>{status.busy ? 'Available between actions or after you take over.' : 'No granted window is selected.'}</small>
				{/if}
				{#if !status.can_authorize && (paused || status.mode === 'waiting')}
					<small>Only the owner can hand back control or allow the agent to use the mouse now.</small>
				{/if}
			</div>
			{#if status.recent?.length}
				<div class="recent">
					<h3>Recent actions</h3>
					<ol>
						{#each status.recent as step}
							<li><span>{labels[step.action] ?? 'Used the app'}</span>
								<small>{routeLabel(step.action, step.route)}</small><small class="time">{step.duration_ms} ms</small></li>
						{/each}
					</ol>
				</div>
			{/if}
		{/if}
	</div>
	<!-- Always at the foot, so neither target moves with what is above it. -->
	{#if status?.active}
		<div class="controls">
			{#if !status.voice_control}
				<button class="primary" aria-disabled={blocked}
					onkeydown={e => {
						if ((e.key === 'Enter' || e.key === ' ') && (blocked || e.repeat)) e.preventDefault();
					}}
					onclick={() => { if (!blocked) void desktop.control(paused ? 'resume' : 'pause'); }}>
					{#if paused}<Play size={16} aria-hidden="true" />Hand back
					{:else}<Hand size={16} aria-hidden="true" />Take over{/if}
				</button>
			{/if}
			<button class="stop" aria-disabled={desktop.stopGuarded} onkeydown={desktop.stopKey} aria-label={desktop.workerName ? `Stop on ${name}` : 'Stop'}
				disabled={desktop.pending === 'stop'} onclick={() => !desktop.stopGuarded && desktop.control('stop')}>
				<Square size={12} fill="currentColor" aria-hidden="true" />Stop
			</button>
		</div>
	{/if}
</section>

<style>
	section { container-type: inline-size; height: 100%; display: flex; flex-direction: column; color: var(--foreground); font-size: 14px; line-height: 20px; }
	header { flex: none; display: flex; align-items: center; gap: 8px; padding: 8px 12px; }
	header strong { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

	.summary { flex: none; max-height: 60%; padding: 16px 20px 0; overflow: auto; }
	/* The other computer's pill lies in the panel here; it doesn't float over it. */
	.summary :global(.computer-stack) { padding-bottom: 14px; }
	.summary :global(.cu-bar) { box-shadow: var(--float-edge); }
	.mode { min-height: 52px; }
	/* With another computer's Stop below, no wording may move it. */
	.summary:has(:global(.computer-stack)) .mode { min-height: 80px; }
	h2 { margin: 0; font-size: 22px; line-height: 28px; font-weight: 640; letter-spacing: -0.03em; text-wrap: balance; overflow-wrap: anywhere; }
	.mode p { margin: 2px 0 0; min-height: 20px; color: var(--muted-foreground); overflow-wrap: anywhere; }
	.where { display: flex; gap: 8px; margin: 8px 0 14px; min-width: 0; font-size: 13px; line-height: 18px; color: var(--muted-foreground); }
	.worker-heading { flex: 0 1 auto; min-width: 0; max-width: 60%; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font: inherit; font-weight: 560; color: var(--foreground); }
	.app { flex: 1 1 0; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

	.body { flex: 1; min-height: 0; overflow: auto; overscroll-behavior: contain; padding: 0 20px 16px; display: flex; flex-direction: column; gap: 16px; }
	.body > * { flex: none; }
	.problem, .warning { margin: 0; }
	.problem { color: var(--destructive); }
	.warning { color: var(--muted-foreground); }
	.placed { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	figure { margin: 0; }
	.screen { position: relative; overflow: hidden; border-radius: var(--radius-card); background: var(--muted); box-shadow: var(--float-edge); }
	.empty { display: grid; place-items: center; min-height: 168px; margin: 0; padding: 20px; text-align: center; color: var(--muted-foreground); box-shadow: none; }
	img { display: block; width: 100%; }
	.pointer { position: absolute; transform: translate(-4px, -4px); color: var(--primary-foreground); filter: drop-shadow(0 1px 2px oklch(0 0 0 / 0.5)); transition: left 200ms ease, top 200ms ease; }
	figcaption { margin-top: 8px; font-size: 13px; line-height: 18px; color: var(--muted-foreground); font-variant-numeric: tabular-nums; }

	button { display: flex; align-items: center; border: 0; background: none; color: inherit; font: inherit; cursor: pointer; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.rows { display: grid; gap: 2px; }
	.row { gap: 12px; width: calc(100% + 20px); min-height: 36px; margin: 0 -10px; padding: 6px 10px; border-radius: 9px; text-align: left; }
	.row:hover:not(:disabled) { background: var(--hover-overlay); }
	.row:disabled { opacity: 0.5; cursor: default; }
	.row :global(svg) { flex: none; color: var(--muted-foreground); }
	small { font-size: 13px; line-height: 18px; color: var(--muted-foreground); }

	.recent h3 { margin: 0 0 4px; font-size: 13.5px; line-height: 20px; font-weight: 400; color: var(--muted-foreground); }
	ol { margin: 0; padding: 0; list-style: none; }
	li { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 10px; padding: 6px 0; }
	li span { flex: 1 1 110px; }
	.time { min-width: 58px; text-align: right; font-variant-numeric: tabular-nums; }

	.controls { flex: none; display: flex; justify-content: flex-end; gap: 8px; padding: 12px 20px calc(16px + env(safe-area-inset-bottom, 0px)); }
	.controls button { justify-content: center; gap: 8px; min-width: 0; height: 42px; border-radius: 21px; font-weight: 600; letter-spacing: -0.01em; white-space: nowrap; }
	.controls .primary { flex: 1; background: var(--action); color: var(--action-foreground); }
	.controls .primary:hover { background: var(--action-hover); }
	.controls .stop { flex: none; padding: 0 20px; background: var(--muted); color: var(--destructive); }
	.controls .stop:hover { background: color-mix(in oklab, var(--destructive) 12%, var(--muted)); }
	.controls button:is(:disabled, [aria-disabled='true']) { opacity: 0.6; cursor: wait; }

	@container (max-width: 340px) {
		.summary { padding-inline: 12px; }
		.body { padding-inline: 12px; }
		.mode { min-height: 86px; }
		.summary:has(:global(.computer-stack)) .mode { min-height: 116px; }
		h2 { font-size: 18px; line-height: 24px; }
		.controls { padding-inline: 12px; gap: 6px; }
		.controls button { gap: 6px; font-size: 13px; }
		.controls .stop { padding: 0 12px; }
	}
	@media (pointer: coarse) { .row { min-height: 44px; } .controls button { height: 44px; border-radius: 22px; } }
	@media (prefers-reduced-motion: reduce) { .pointer { transition: none; } }
</style>
