<script lang="ts">
	import { onMount, type Snippet } from 'svelte';
	import { Hand, Monitor, MousePointer2, PanelTop, Play, Square } from 'lucide-svelte';
	import { computerUse as desktop } from '$lib/stores/computerUse.svelte';

	let { sessionId, panelActions }: { sessionId: string; panelActions?: Snippet } = $props();
	onMount(() => {
		desktop.showPanel(true);
		return () => desktop.showPanel(false);
	});
	const status = $derived(desktop.sessionId === sessionId ? desktop.status : null);
	const paused = $derived(status?.mode === 'paused');
	const busy = $derived(!!desktop.pending || desktop.connectionLost);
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
		type: 'Typed', set_value: 'Filled a field', key: 'Pressed keys', key_down: 'Held a key',
		hold_key: 'Held keys', open_application: 'Opened an app', focus_window: 'Selected a window',
		window_control: 'Changed a window'
	};
	const routes: Record<string, string> = {
		uia: 'App control', message: 'Window message', background: 'Background',
		borrowed: 'Borrowed mouse', foreground: 'Foreground'
	};
</script>

<section aria-label="Computer use">
	<header>
		<Monitor size={17} aria-hidden="true" />
		<strong>{status?.app || status?.display_label || 'Computer use'}</strong>
		{@render panelActions?.()}
	</header>
	<div class="body">
		<p role="status">{desktop.modeText}</p>
		{#if status?.active && status.control_id && !status.voice_control}
			<div class="controls">
				<button class="primary" disabled={busy} onclick={() => desktop.control(paused ? 'resume' : 'pause')}>
					{#if paused}<Play size={15} aria-hidden="true" />Hand back
					{:else}<Hand size={15} aria-hidden="true" />Take over{/if}
				</button>
				<button class="stop" disabled={desktop.pending === 'stop'} onclick={() => desktop.control('stop')}>
					<Square size={12} fill="currentColor" aria-hidden="true" />Stop
				</button>
				{#if status.mode === 'waiting'}
					<button disabled={busy} onclick={() => desktop.control('borrow')}>Use the mouse now</button>
				{/if}
			</div>
			{#if desktop.controlError}<p role="alert">{desktop.controlError}</p>{/if}
			{#if status.image && !paused && !desktop.connectionLost}
				<figure>
					<img alt="Last window view seen by the agent" src={`data:image/png;base64,${status.image}`} />
					{#if pointer}
						<span class="pointer" role="note" aria-label="Agent pointer" style:left={`${pointer.x * 100}%`} style:top={`${pointer.y * 100}%`}>
							<MousePointer2 size={22} fill="var(--primary)" aria-hidden="true" />
						</span>
					{/if}
					<figcaption>{status.possibly_stale ? 'Covered window. This view may be out of date.' : 'Last view, not live video'}</figcaption>
				</figure>
			{:else if !desktop.connectionLost}
				<p class="empty">{paused ? 'The agent can’t see your screen while paused.' : 'No window view yet.'}</p>
			{/if}
			{#if status.can_front}
				<button disabled={busy} onclick={() => desktop.control('front')}>
					<PanelTop size={15} aria-hidden="true" />Bring window to front
				</button>
			{/if}
			{#if status.recent?.length}
				<h3>Recent actions</h3>
				<ol>
					{#each status.recent as step}
						<li><span>{labels[step.action] ?? 'Used the app'}</span>
							<small>{routes[step.route] ?? 'Desktop'}</small><small>{step.duration_ms} ms</small></li>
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
	.controls, li { flex-wrap: wrap; }
	button { justify-content: center; min-height: 38px; padding: 8px 12px; border: 1px solid var(--border); border-radius: var(--radius); cursor: pointer; font-size: 13px; font-weight: 500; }
	button:hover { background: var(--muted); }
	button:disabled { opacity: .6; cursor: wait; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	button.primary { flex: 1; background: var(--primary); color: var(--primary-foreground); }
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
