<script lang="ts">
	/**
	 * Computer-use status bar: a compact bar shown while an agent controls the
	 * host desktop. It draws in the shared notification dock (#1823), under the
	 * page header and centred on the chat column, so it never lands under the
	 * desktop app's window controls or over the composer. Hiding it shrinks it
	 * in place to a chip that keeps Stop within reach; it does not move.
	 */
	import { onMount, untrack } from 'svelte';
	import { ChevronDown, ChevronUp, Monitor, Square, X } from 'lucide-svelte';
	import { sidePanel, sessionPanelKey } from '$lib/stores/side-panel.svelte';
	import { computerUse, localComputer, stopNotice } from '$lib/stores/computerUse.svelte';
	import { voiceCallState } from '$lib/services/voiceCall';
	import PcSoundButton from './voice/PcSoundButton.svelte';
	import NotificationSlot from './NotificationSlot.svelte';
	import { DOCK_ORDER } from '$lib/stores/notification-dock.svelte';

	onMount(() => {
		computerUse.start();
		computerUse.hostBanner = hostBanner;
		return () => {
			computerUse.hostBanner = null;
			computerUse.stop();
		};
	});
	const hasChat = $derived(!!computerUse.sessionId);
	$effect(() => {
		if (!hasChat) return;
		untrack(() => localComputer.start());
		return () => localComputer.stop();
	});
	function safety(esc: boolean, overlay: boolean) {
		return `${esc ? 'Esc on host to stop' : 'Esc unavailable. Use Stop'}${overlay ? '' : ' · Screen overlay unavailable'}`;
	}
	let dismissed = $state(false);
	let collapsed = $state(false);
	$effect(() => {
		if (computerUse.active) dismissed = false;
		else collapsed = false;
	});
	const notice = $derived(stopNotice(computerUse.stopReason));
	let otherNotice = $state<ReturnType<typeof stopNotice>>(null);
	let sawOther = false;
	$effect(() => {
		if (!hasChat || localComputer.active) {
			sawOther = hasChat && localComputer.showControls;
			otherNotice = null;
		} else if (sawOther) {
			sawOther = false;
			otherNotice = stopNotice(localComputer.stopReason);
		}
	});
	const actions: Record<string, string> = {
		screenshot: 'Looking at screen', zoom: 'Reading detail', mouse_move: 'Moving pointer',
		left_click: 'Clicking', right_click: 'Right-clicking', middle_click: 'Middle-clicking',
		double_click: 'Double-clicking', triple_click: 'Triple-clicking', left_click_drag: 'Dragging',
		left_mouse_down: 'Holding mouse button', left_mouse_up: 'Releasing mouse button',
		type: 'Typing', key: 'Pressing keys', hold_key: 'Holding keys', scroll: 'Scrolling',
		wait: 'Waiting', open_application: 'Opening an app', switch_display: 'Screen selected',
		list_windows: 'Listing windows', focus_window: 'Switching windows', window_control: 'Arranging a window',
		ui_tree: 'Reading controls', click_element: 'Clicking', set_value: 'Filling a field',
		read_clipboard: 'Reading clipboard', write_clipboard: 'Writing clipboard'
	};
	const detail = $derived(computerUse.connectionLost ? 'Connection lost — status may be out of date'
		: computerUse.status?.mode === 'paused' || computerUse.status?.voice_control ? computerUse.modeText
		: !computerUse.busy && (computerUse.secondsSince ?? 0) > 2 ? 'Thinking · computer control is still active'
		: actions[computerUse.action ?? ''] ?? 'Using computer');
	const hint = $derived(safety(computerUse.escapeAvailable, computerUse.overlayAvailable));
</script>

{#snippet hostBanner()}
{#if hasChat && localComputer.showControls}
	<aside class="cu-bar" aria-label="Computer use on this host" data-testid="computer-use-banner">
		<div class="cu-copy" role="status">
			<div class="cu-line"><strong class="cu-title">Computer use</strong>
				<span class="cu-target">{localComputer.status?.chat_title || 'Another chat'}</span>
			</div>
			<small class="cu-hint">{localComputer.bannerMode}</small>
			<small class="cu-hint">{safety(localComputer.escapeAvailable, localComputer.overlayAvailable)}</small>
		</div>
		<button class="cu-stop" onclick={() => localComputer.halt()} disabled={localComputer.stopping}>
			{#if localComputer.workerName}<span>Stop on {localComputer.workerName}</span>
			{:else}{localComputer.stopping ? 'Stopping…' : 'Stop computer use'}{/if}
		</button>
	</aside>
{/if}
{#if otherNotice}
	{@render stopped(otherNotice, () => otherNotice = null)}
{/if}
{#if hasChat && localComputer.controlError}
	{@render error(localComputer.controlError, () => localComputer.controlError = '')}
{/if}
{/snippet}
{#if !computerUse.panelOpen && ((hasChat && (localComputer.showControls || localComputer.controlError)) || otherNotice)}
	<NotificationSlot order={DOCK_ORDER.computerUse}>{@render hostBanner()}</NotificationSlot>
{/if}
{#if computerUse.showControls && !computerUse.panelOpen}
	<NotificationSlot order={DOCK_ORDER.computerUse}>
	<aside class="cu-bar" class:collapsed aria-label="Computer use controls" data-testid="computer-use-banner">
		{#if collapsed}
			{#if !computerUse.sessionId}<strong class="cu-title">Computer use</strong>{/if}
		{:else}
			<div class="cu-copy" role="status">
				<div class="cu-line">
					<span class="cu-dot" class:lost={computerUse.connectionLost} aria-hidden="true"></span>
					<strong class="cu-title">Computer use</strong>
					<span class="cu-target">{computerUse.status?.chat_title || computerUse.status?.app || computerUse.displayLabel || 'Host desktop'}</span>
					{#if !computerUse.sessionId}
						<span class="cu-sep" aria-hidden="true">·</span>
						<span class="cu-action">{detail}</span>
					{/if}
				</div>
				{#if computerUse.sessionId}<small class="cu-hint">{computerUse.bannerMode}</small>{/if}
				<small class="cu-hint">{hint}</small>
			</div>
		{/if}
		{#if $voiceCallState.status === 'live' && $voiceCallState.pcAudioTask}
			<PcSoundButton />
		{/if}
		{#if computerUse.sessionId}
			<button class="cu-open" onclick={() => sidePanel.open(sessionPanelKey(computerUse.sessionId!), 'computer')}>
				<Monitor size={15} aria-hidden="true" /> Show desktop
			</button>
		{/if}
		<button class="cu-stop" onclick={() => computerUse.halt()} disabled={computerUse.stopping || computerUse.pending === 'stop'}>
			<Square size={10} fill="currentColor" aria-hidden="true" />{#if computerUse.workerName}<span>Stop on {computerUse.workerName}</span>
			{:else}{computerUse.stopping || computerUse.pending === 'stop' ? 'Stopping…' : 'Stop computer use'}{/if}
		</button>
		<button class="cu-icon" aria-label={collapsed ? 'Show computer use details' : 'Hide computer use message'} title={collapsed ? 'Show details' : 'Hide details (computer use continues)'} aria-expanded={!collapsed} onclick={() => collapsed = !collapsed}>
			{#if collapsed}<ChevronDown size={15} aria-hidden="true" />{:else}<ChevronUp size={15} aria-hidden="true" />{/if}
		</button>
	</aside>
	</NotificationSlot>
{:else if !computerUse.active && !computerUse.panelOpen && notice && !dismissed && !otherNotice}
	<NotificationSlot order={DOCK_ORDER.computerUse}>{@render stopped(notice, () => dismissed = true)}</NotificationSlot>
{/if}

{#snippet stopped(message: NonNullable<ReturnType<typeof stopNotice>>, dismiss: () => void)}
	<aside class="cu-bar stopped" aria-label={message.title}>
		<span class="cu-dot idle" aria-hidden="true"></span>
		<div class="cu-copy" role="status">
			<strong class="cu-title">{message.title}</strong>
			<small class="cu-hint">{message.detail}</small>
		</div>
		<button class="cu-icon" aria-label="Dismiss computer use status" onclick={dismiss}><X size={15} aria-hidden="true" /></button>
	</aside>
{/snippet}

{#if computerUse.controlError && !computerUse.panelOpen}
	<NotificationSlot order={DOCK_ORDER.computerUse}>
		{@render error(computerUse.controlError, () => computerUse.controlError = '')}
	</NotificationSlot>
{/if}

{#snippet error(message: string, dismiss: () => void)}
	<div class="cu-bar" role="alert">
		{message}
		<button class="cu-icon" aria-label="Dismiss error" onclick={dismiss}><X size={15} /></button>
	</div>
{/snippet}


<style>
	/* Agent-control accent, shared with the on-screen overlay and agent cursor. */
	.cu-bar {
		--cu-accent: #8b6cff;
		/* Placed by the notification dock; no position of its own. */
		display: flex;
		align-items: center;
		gap: 10px;
		width: max-content;
		max-width: 100%;
		padding: 6px 6px 6px 12px;
		border: 1px solid color-mix(in oklab, var(--cu-accent) 55%, var(--border-strong, #444));
		border-radius: 12px;
		background: var(--popover, #18181b);
		color: var(--popover-foreground, #f4f4f5);
		box-shadow: var(--shadow-l, 0 8px 24px #0005);
		font-size: 12px;
		line-height: 1.3;
	}
	.cu-bar.collapsed { gap: 8px; padding: 4px 4px 4px 10px; border-radius: 999px; }
	.cu-bar.stopped { border-color: var(--border-strong, #444); }

	.cu-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; background: var(--cu-accent); box-shadow: 0 0 0 0 color-mix(in oklab, var(--cu-accent) 60%, transparent); animation: cu-pulse 1.8s ease-out infinite; }
	.cu-dot.lost { background: var(--muted-foreground, #999); animation: none; }
	.cu-dot.idle { background: var(--muted-foreground, #999); animation: none; }
	@keyframes cu-pulse { 70% { box-shadow: 0 0 0 7px transparent; } 100% { box-shadow: 0 0 0 0 transparent; } }
	@media (prefers-reduced-motion: reduce) { .cu-dot { animation: none; } }

	.cu-copy { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
	.cu-line { display: flex; align-items: baseline; gap: 6px; min-width: 0; white-space: nowrap; }
	.cu-title { font-weight: 600; font-size: 12.5px; white-space: nowrap; }
	.cu-target { color: var(--muted-foreground, #a1a1aa); overflow: hidden; text-overflow: ellipsis; }
	.cu-sep { color: var(--muted-foreground, #a1a1aa); }
	.cu-action { overflow: hidden; text-overflow: ellipsis; }
	.cu-hint { color: var(--muted-foreground, #a1a1aa); font-size: 11px; overflow-wrap: anywhere; }

	button { display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; cursor: pointer; border-radius: 8px; }
	button:focus-visible { outline: 2px solid var(--cu-accent, #8b6cff); outline-offset: 2px; }
	.cu-stop { gap: 6px; height: 28px; padding: 0 10px; background: #7c3aed; color: #fff; font-size: 12px; font-weight: 600; }
	.cu-stop:hover { background: #6d28d9; }
	.cu-open { gap: 6px; padding: 6px 8px; background: var(--secondary); color: var(--secondary-foreground); }
	.cu-open:hover { background: var(--accent); }
	/* Keep Stop in the first cell. The dock stacks a second banner below
	   this one, so reserve the text rows even for short labels. */
	.cu-bar:has(.cu-stop) {
		display: grid;
		width: 100%;
		grid-template-columns: 150px minmax(0, 1fr) auto auto;
		grid-template-rows: 40px 48px;
		gap: 4px;
		padding: 6px 10px;
	}
	.cu-bar.collapsed { grid-template-rows: 40px; }
	.cu-stop { grid-area: 1 / 1; width: 100%; min-height: 32px; }
	.cu-open { grid-area: 1 / 2; justify-self: start; min-height: 32px; }
	.cu-bar:has(.cu-stop) .cu-icon { grid-area: 1 / 4; }
	.cu-bar:has(.cu-stop) .cu-copy { grid-area: 2 / 1 / 3 / -1; }
	.cu-bar:has(.cu-stop) .cu-hint { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.cu-stop span { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
	.cu-stop:disabled { opacity: 0.65; cursor: wait; }
	.collapsed .cu-stop { border-radius: 999px; }
	.cu-icon { width: 28px; height: 28px; color: var(--muted-foreground, #a1a1aa); }
	.cu-icon:hover { background: var(--accent, #27272a); color: var(--foreground, #f4f4f5); }
	.collapsed .cu-icon { border-radius: 999px; }

	@media (max-width: 390px) {
		.cu-open { font-size: 11px; padding-inline: 3px; }
		.cu-bar:has(.cu-stop) { grid-template-columns: 135px minmax(0, 1fr) auto auto; }
		.cu-stop { padding-inline: 4px; font-size: 11px; }
	}
	/* At high zoom keep Show desktop on its own row, outside Stop's hit box. */
	@media (max-width: 340px) {
		.cu-bar:has(.cu-stop) { grid-template-columns: minmax(0, 1fr) 28px; padding-inline: 6px; }
		.cu-bar:has(.cu-open) { grid-template-rows: 40px 36px 48px; }
		.cu-bar.collapsed:has(.cu-open) { grid-template-rows: 40px 36px; }
		.cu-bar:has(.cu-stop) .cu-icon { grid-area: 1 / 2; }
		.cu-open { grid-area: 2 / 1; }
		.cu-bar:has(.cu-open) .cu-copy { grid-area: 3 / 1 / 4 / -1; }
	}
</style>
