<script module lang="ts">
	// Keep the distinguishing suffix. If the abbreviated names collide, wrap
	// both from the start, even while only one worker is active.
	export function workerHeading(node: HTMLElement, names: string[]) {
		function fit() {
			const [name, other = ''] = names;
			const chars = Array.from(name);
			node.title = name;
			node.textContent = name;
			node.style.whiteSpace = 'nowrap';
			if (node.clientWidth && node.scrollWidth > node.clientWidth) {
				const middle = (text: string[], n: number) => text.slice(0, n).join('') + '…' + text.slice(-n).join('');
				let low = 0, high = Math.floor(chars.length / 2);
				while (low < high) {
					const n = Math.ceil((low + high) / 2);
					node.textContent = middle(chars, n);
					if (node.scrollWidth > node.clientWidth) high = n - 1;
					else low = n;
				}
				const short = middle(chars, low);
				node.textContent = !low || short === middle(Array.from(other), low) ? name : short;
			}
			node.style.whiteSpace = '';
		}
		fit();
		const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(fit);
		observer?.observe(node);
		return { update(next: string[]) { names = next; fit(); }, destroy() { observer?.disconnect(); } };
	}

	// Remember positions across the dock/panel switch. A stationary emergency
	// Stop remains immediate, including when its neighbour just disappeared.
	const targets = new Map<string, { node: HTMLElement; left: number; top: number; until: number }>();
	export function protectStop(node: HTMLButtonElement, key: string) {
		function measure() {
			if (!node.isConnected) return;
			const { left, top } = node.getBoundingClientRect();
			const last = targets.get(key);
			const moved = last && (last.left !== left || last.top !== top);
			const until = moved ? performance.now() + 600 : last?.until ?? 0;
			targets.set(key, { node, left, top, until });
			return performance.now() < until;
		}
		function guard(e: MouseEvent | KeyboardEvent) {
			if ('key' in e && e.key !== 'Enter' && e.key !== ' ') return;
			if (measure() || ('repeat' in e && e.repeat)) {
				e.preventDefault();
				e.stopImmediatePropagation();
			}
		}
		const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
		observer?.observe(node.closest('.dock-stack, section') ?? node);
		observer?.observe(node);
		queueMicrotask(measure);
		node.addEventListener('click', guard, true);
		node.addEventListener('keydown', guard, true);
		return { destroy() {
			observer?.disconnect();
			node.removeEventListener('click', guard, true);
			node.removeEventListener('keydown', guard, true);
			requestAnimationFrame(() => { if (targets.get(key)?.node === node) targets.delete(key); });
		} };
	}
</script>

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
	let collapsed = $state(false);
	let waitExpired = $state(false);
	$effect(() => {
		if (computerUse.status || computerUse.connectionLost || !hasChat) return;
		const timer = setTimeout(() => waitExpired = true, 250);
		return () => clearTimeout(timer);
	});
	const chat = $derived(computerUse.showControls);
	const local = $derived(hasChat && localComputer.showControls);
	const peerName = $derived(computerUse.status?.remote ? computerUse.peerName : computerUse.hostName);
	type Ended = { name: string; title: string; detail: string };
	let chatEnded = $state<Ended | null>(null);
	let localEnded = $state<Ended | null>(null);
	let localFirst = $state(false);
	let lastSession: string | null = null;
	let lastChat = '', lastHost = '';
	function ended(name: string, reason: string | null): Ended {
		return { name, ...(stopNotice(reason) ?? { title: 'Computer use ended', detail: 'You have control.' }) };
	}
	$effect(() => {
		if (lastSession !== computerUse.sessionId) {
			lastSession = computerUse.sessionId;
			lastChat = '';
			chatEnded = null;
			collapsed = false;
		}
		if (chat) {
			lastChat = peerName;
			chatEnded = null;
		} else if (lastChat) {
			if (!computerUse.active) chatEnded = ended(lastChat, computerUse.stopReason);
			lastChat = '';
		}
		if (local) {
			lastHost = computerUse.hostName;
			localEnded = null;
		} else if (lastHost) {
			if (hasChat && !localComputer.active) localEnded = ended(lastHost, localComputer.stopReason);
			lastHost = '';
		}
		if (!hasChat) localEnded = null;
	});
	// Chat first, independent of poll completion order. The one exception:
	// once the host is visible alone, never push it down to insert a peer.
	const showHost = $derived(local && (computerUse.status || computerUse.connectionLost || waitExpired || localFirst));
	$effect(() => {
		if (!local && !localEnded) localFirst = false;
		else if (showHost && !chat && !chatEnded) localFirst = true;
	});
	function expire(node: HTMLElement, dismiss: () => void) {
		const dock = node.closest('.notification-dock, section') ?? node;
		function check() {
			if (!dock.matches(':hover, :focus-within')) dismiss();
		}
		function outside() { queueMicrotask(check); }
		const timer = setTimeout(() => {
			dock.addEventListener('pointerleave', outside);
			dock.addEventListener('focusout', outside);
			check();
		}, 5000);
		return { destroy() {
			clearTimeout(timer);
			dock.removeEventListener('pointerleave', outside);
			dock.removeEventListener('focusout', outside);
		} };
	}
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

</script>

{#snippet block(host: boolean)}
	{@const store = host ? localComputer : computerUse}
	{@const notice = host ? localEnded : chatEnded}
	{@const name = notice?.name ?? (host ? computerUse.hostName : peerName)}
	{@const hide = !host && collapsed}
	{@const dismiss = () => { if (host) localEnded = null; else chatEnded = null; }}
	{@const label = host ? 'Computer use on this host' : 'Computer use controls'}
	{@const target = store.status?.chat_title || store.status?.app || (host ? 'Another chat' : store.displayLabel)}
	<aside class="cu-bar control" class:host class:collapsed={hide} class:stopped={!!notice}
		aria-label={notice?.title ?? label} data-testid={notice ? undefined : 'computer-use-banner'}>
		<h3 class="worker-heading" aria-label={name} use:workerHeading={[name, host ? computerUse.peerName : computerUse.hostName]}></h3>
		{#if notice}
			<div class="reason" role="status" use:expire={dismiss}>
				<strong>Stopped on {name}</strong>
				<small>{notice.detail}</small>
			</div>
			<button class="cu-icon" aria-label="Dismiss computer use status" onclick={dismiss}><X size={15} /></button>
		{:else}
			<button class="cu-stop" use:protectStop={host ? 'host' : 'chat'}
				aria-label={store.workerName || (host && chatEnded) ? `Stop on ${name}` : 'Stop computer use'}
				onclick={() => store.halt()} disabled={store.stopping || store.pending === 'stop'}>
				<Square size={10} fill="currentColor" aria-hidden="true" />Stop
			</button>
			{#if !host}
				{#if $voiceCallState.status === 'live' && $voiceCallState.pcAudioTask}
					<PcSoundButton />
				{/if}
				{#if computerUse.sessionId}
					<button class="cu-open" onclick={() => sidePanel.open(sessionPanelKey(computerUse.sessionId!), 'computer')}>
						<Monitor size={15} aria-hidden="true" /> Show desktop
					</button>
				{/if}
				<button class="cu-icon" aria-label={hide ? 'Show computer use details' : 'Hide computer use message'} title={hide ? 'Show details' : 'Hide details (computer use continues)'} aria-expanded={!hide} onclick={() => collapsed = !collapsed}>
					{#if hide}<ChevronDown size={15} aria-hidden="true" />{:else}<ChevronUp size={15} aria-hidden="true" />{/if}
				</button>
			{/if}
			{#if !hide}
				<div class="cu-copy" role="status">
					<span class="cu-mode">{hasChat ? store.modeText : detail}</span>
					<div class="cu-line">
						<span class="cu-dot" class:lost={store.connectionLost} aria-hidden="true"></span>
						<strong class="cu-title">Computer use</strong>
						<span class="cu-target" use:workerHeading={[target ?? '']}></span>
					</div>
					<small class="cu-hint">{safety(store.escapeAvailable, store.overlayAvailable)}</small>
				</div>
			{/if}
		{/if}
	</aside>
{/snippet}

{#snippet hostBanner()}
	{#if showHost || localEnded}{@render block(true)}{/if}
	{#if hasChat && localComputer.controlError}
		{@render error(localComputer.controlError, () => localComputer.controlError = '')}
	{/if}
{/snippet}

{#if !computerUse.panelOpen && (chat || chatEnded || showHost || localEnded || computerUse.controlError || localComputer.controlError)}
	<NotificationSlot order={DOCK_ORDER.computerUse}>
		<div class="computer-stack">
			{#each (localFirst ? [true, false] : [false, true]) as host (host)}
				{#if host ? showHost || localEnded : chat || chatEnded}
					{@render block(host)}
				{/if}
			{/each}
			{#each [computerUse, localComputer] as store}
				{#if store.controlError}{@render error(store.controlError, () => store.controlError = '')}{/if}
			{/each}
		</div>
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

	.cu-bar.stopped { border-color: var(--border-strong, #444); }

	.cu-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; background: var(--cu-accent); box-shadow: 0 0 0 0 color-mix(in oklab, var(--cu-accent) 60%, transparent); animation: cu-pulse 1.8s ease-out infinite; }
	.cu-dot.lost { background: var(--muted-foreground, #999); animation: none; }

	@keyframes cu-pulse { 70% { box-shadow: 0 0 0 7px transparent; } 100% { box-shadow: 0 0 0 0 transparent; } }
	@media (prefers-reduced-motion: reduce) { .cu-dot { animation: none; } }

	.cu-copy { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
	.cu-line { display: flex; align-items: baseline; gap: 6px; min-width: 0; white-space: nowrap; }
	.cu-title { font-weight: 600; font-size: 12.5px; white-space: nowrap; }
	.cu-target { flex: 1; min-width: 0; color: var(--muted-foreground, #a1a1aa); overflow: hidden; text-overflow: ellipsis; }

	.cu-hint { color: var(--muted-foreground, #a1a1aa); font-size: 11px; overflow-wrap: anywhere; }

	button { display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; cursor: pointer; border-radius: 8px; }
	button:focus-visible { outline: 2px solid var(--cu-accent, #8b6cff); outline-offset: 2px; }
	.cu-stop { gap: 6px; height: 28px; padding: 0 10px; background: #7c3aed; color: #fff; font-size: 12px; font-weight: 600; }
	.cu-stop:hover { background: #6d28d9; }
	.cu-open { gap: 6px; padding: 6px 8px; background: var(--secondary); color: var(--secondary-foreground); }
	.cu-open:hover { background: var(--accent); }
	.computer-stack { display: grid; grid-template-columns: minmax(0, 1fr); width: 100%; gap: 8px; }
	.control {
		display: grid;
		width: 100%;
		grid-template-columns: 88px minmax(0, 1fr) auto 28px;
		grid-template-rows: auto 36px 58px;
		gap: 3px;
		padding: 6px 10px;
	}
	.control.collapsed { grid-template-rows: auto 36px; }
	.worker-heading { grid-area: 1 / 1 / 2 / -1; overflow-wrap: anywhere; font-weight: 600; }
	.cu-stop { grid-area: 2 / 1; width: 100%; min-height: 32px; white-space: nowrap; }
	.cu-open { grid-area: 2 / 2; justify-self: start; min-height: 32px; }
	.cu-icon { grid-area: 2 / 4; width: 28px; height: 28px; color: var(--muted-foreground); }
	.cu-icon:hover { background: var(--accent); }
	.cu-copy { grid-area: 3 / 1 / 4 / -1; }
	.cu-mode { overflow-wrap: anywhere; }
	.cu-hint { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.cu-stop:disabled { opacity: 0.65; cursor: wait; }
	.reason { grid-area: 2 / 1 / -1 / -2; min-width: 0; max-height: 100%; overflow: auto; overflow-wrap: anywhere; }
	.reason small { display: block; }
	@media (max-width: 390px) {
		.cu-open { font-size: 11px; padding-inline: 3px; }
		.control { grid-template-columns: 76px minmax(0, 1fr) auto 28px; padding-inline: 6px; }
		.cu-stop { padding-inline: 4px; font-size: 11px; }
	}
	@media (max-width: 340px) {
		.control { grid-template-columns: minmax(0, 1fr) 28px; grid-template-rows: auto 36px 36px 78px; }
		.control.collapsed { grid-template-rows: auto 36px 36px; }
		.control.host { grid-template-rows: auto 36px 78px; }
		.host .cu-copy { grid-area: 3 / 1 / 4 / -1; }
		.cu-icon { grid-area: 2 / 2; }
		.cu-open { grid-area: 3 / 1; }
		.cu-copy { grid-area: 4 / 1 / 5 / -1; }
	}
</style>
