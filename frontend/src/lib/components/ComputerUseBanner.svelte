<script module lang="ts">
	// A long name keeps its start and end, on one line: nothing here may change
	// the bar's height. If the other computer's name would read the same, it
	// starts where the two differ, even while only one of them is active.
	export function workerHeading(node: HTMLElement, names: string[]) {
		function fit() {
			const [name, other = ''] = names;
			const chars = Array.from(name), theirs = Array.from(other);
			node.title = name;
			node.textContent = name;
			if (!node.clientWidth || node.scrollWidth <= node.clientWidth) return;
			const middle = (text: string[], n: number) => text.slice(0, n).join('') + '…' + text.slice(-n).join('');
			let low = 1, high = Math.max(1, Math.floor(chars.length / 2));
			while (low < high) {
				const n = Math.ceil((low + high) / 2);
				node.textContent = middle(chars, n);
				if (node.scrollWidth > node.clientWidth) high = n - 1;
				else low = n;
			}
			node.textContent = middle(chars, low);
			if (name === other || middle(theirs, low) !== node.textContent) return;
			const at = chars.findIndex((c, i) => c !== theirs[i]);
			node.textContent = '…' + chars.slice(at < 0 ? -2 : at).join('');
		}
		fit();
		const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(fit);
		observer?.observe(node);
		return { update(next: string[]) { names = next; fit(); }, destroy() { observer?.disconnect(); } };
	}

</script>

<script lang="ts">
	/**
	 * The computer-use pill: shown while an agent controls a desktop. One plain
	 * sentence says what is happening, the line under it on which computer, and
	 * Stop is always at its right end. It draws in the shared notification dock
	 * (#1823), over the chat column. Its dots fold it to the name and Stop.
	 */
	import { onMount, untrack } from 'svelte';
	import { Monitor, Square, X } from 'lucide-svelte';
	import { sidePanel, sessionPanelKey } from '$lib/stores/side-panel.svelte';
	import { computerUse, localComputer, stopNotice } from '$lib/stores/computerUse.svelte';
	import { voiceCallState } from '$lib/services/voiceCall';
	import DotMatrix from './chat/DotMatrix.svelte';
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
	type Ended = { name: string; title: string; detail: string; roomy: boolean };
	let chatEnded = $state<Ended | null>(null);
	let localEnded = $state<Ended | null>(null);
	let localFirst = $state(false);
	let lastSession: string | null = null;
	let lastChat = '', lastHost = '';
	// A finished bar keeps its size, so the other computer's Stop stays put.
	// Once a warning took a line, the line stays reserved for that whole task.
	let chatRoomy = $state(false), hostRoomy = $state(false);
	function ended(name: string, reason: string | null, roomy: boolean): Ended {
		return { name, roomy, ...(stopNotice(reason) ?? { title: 'Computer use ended', detail: 'You have control.' }) };
	}
	$effect(() => {
		if (lastSession !== computerUse.sessionId) {
			lastSession = computerUse.sessionId;
			lastChat = '';
			chatEnded = null;
			collapsed = false;
		}
		if (chat) {
			if (!lastChat) chatRoomy = false;
			if (computerUse.warning) chatRoomy = true;
			lastChat = peerName;
			chatEnded = null;
		} else if (lastChat) {
			if (!computerUse.active) chatEnded = ended(lastChat, computerUse.stopReason, untrack(() => chatRoomy));
			lastChat = '';
		}
		if (local) {
			if (!lastHost) hostRoomy = false;
			if (localComputer.warning) hostRoomy = true;
			lastHost = computerUse.hostName;
			localEnded = null;
		} else if (lastHost) {
			if (hasChat && !localComputer.active) localEnded = ended(lastHost, localComputer.stopReason, untrack(() => hostRoomy));
			lastHost = '';
		}
		if (!hasChat) localEnded = null;
	});
	// Chat first, independent of poll completion order. The one exception:
	// once the host is visible alone, never push it down to insert a peer.
	const showHost = $derived(local && (localComputer.status?.host_session_id === computerUse.sessionId || computerUse.status || computerUse.connectionLost || waitExpired || localFirst));
	$effect(() => {
		if (!local && !localEnded) localFirst = false;
		else if (showHost && !chat && !chatEnded) localFirst = true;
	});
	/** A finished task's words leave by themselves; a running one's stay. */
	function expireNotice(node: HTMLElement, dismiss: (() => void) | undefined) {
		let timer = dismiss ? expire(node, dismiss) : undefined;
		let armed = !!dismiss;
		return {
			update(next: (() => void) | undefined) {
				if (!!next === armed) return;
				armed = !!next;
				timer?.destroy();
				timer = next ? expire(node, next) : undefined;
			},
			destroy() { timer?.destroy(); }
		};
	}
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
	const doing = $derived(computerUse.connectionLost || !computerUse.active || computerUse.status?.mode === 'paused'
		|| computerUse.status?.voice_control ? computerUse.state.title
		: !computerUse.busy && (computerUse.secondsSince ?? 0) > 2 ? 'Thinking'
		: actions[computerUse.action ?? ''] ?? 'Using this computer');

</script>

{#snippet block(host: boolean)}
	{@const store = host ? localComputer : computerUse}
	{@const notice = host ? localEnded : chatEnded}
	{@const name = notice?.name ?? (host ? computerUse.hostName : peerName)}
	{@const folded = !host && collapsed}
	{@const hide = folded && !notice}
	{@const dismiss = () => {
		if (!computerUse.panelOpen && host === localFirst) (host ? computerUse : localComputer).guardStop();
		if (host) localEnded = null; else chatEnded = null;
	}}
	{@const label = host ? 'Computer use on this host' : 'Computer use controls'}
	{@const state = notice ?? (hasChat ? store.state : { title: doing, detail: '' })}
	{@const hint = state.detail || store.escapeHint || 'Use Stop to end it.'}
	{@const warning = notice ? '' : store.warning}
	{@const roomy = notice ? notice.roomy : !!warning || (host ? hostRoomy : chatRoomy)}
	{@const placed = !notice && (hasChat || store.status?.approved_task) && store.place}
	{@const sound = !notice && !host && $voiceCallState.status === 'live' && !!$voiceCallState.pcAudioTask}
	{@const chatTitle = host ? store.status?.chat_title || 'Another chat' : hasChat ? '' : store.displayLabel}
	<aside class="cu-bar control" class:host class:collapsed={folded} class:roomy class:stopped={!!notice} class:lost={store.connectionLost}
		aria-label={notice?.title ?? label} data-testid={notice ? undefined : 'computer-use-banner'}>
		{#if host || notice}
			<span class="cu-mark"><DotMatrix pattern={notice || !store.working ? 'idle' : 'pulse'} /></span>
		{:else}
			<button class="cu-mark" aria-label={hide ? 'Show computer use details' : 'Hide computer use message'}
				title={hide ? 'Show details' : 'Hide details (computer use continues)'} aria-expanded={!hide}
				onclick={() => collapsed = !collapsed}><DotMatrix pattern={hasChat && !store.working ? 'idle' : 'pulse'} /></button>
		{/if}
		<div class="cu-copy" role={hide ? undefined : 'status'} use:expireNotice={notice ? dismiss : undefined}>
			{#if !hide}
				<p class="cu-title">
					{#if placed}
						<span class="cu-mode placed"><span class="cu-verb">{store.verb}&nbsp;</span><span class="cu-target">{placed}</span></span>
					{:else}
						<span class="cu-mode">{state.title}{#if !notice && store.status?.mode === 'paused' && !store.status.voice_control}<span class="sr-only">. {state.detail}</span>{/if}</span>
					{/if}
				</p>
			{/if}
			<div class="cu-line">
				<h3 class="worker-heading" aria-label={name} use:workerHeading={[name, host ? computerUse.peerName : computerUse.hostName]}></h3>
				{#if !hide}
					{#if chatTitle && !notice}<span class="cu-target">{chatTitle}</span>{/if}
				{/if}
				<span class="cu-hint" title={hint}>{hint}</span>
			</div>
			{#if warning}<p class="cu-warning">{warning}</p>{/if}
		</div>
		<div class="cu-actions">
			{#if notice}
				<button class="cu-icon" aria-label="Dismiss computer use status" onclick={dismiss}><X size={16} /></button>
			{:else}
				{#if sound}
					<PcSoundButton />
				{/if}
				{#if !host && !hide && computerUse.sessionId}
					<button class="cu-open" aria-label="Show desktop" title="Show desktop" onclick={() => sidePanel.open(sessionPanelKey(computerUse.sessionId!), 'computer')}>
						<Monitor size={16} aria-hidden="true" /><span>Show desktop</span>
					</button>
				{/if}
				<button class="cu-stop" aria-disabled={store.stopGuarded} onkeydown={store.stopKey}
					aria-label={store.workerName || (host && chatEnded) ? `Stop on ${name}` : 'Stop computer use'}
					onclick={() => !store.stopGuarded && store.halt()} disabled={store.stopping || store.pending === 'stop'}>
					<Square size={11} fill="currentColor" aria-hidden="true" />Stop
				</button>
			{/if}
		</div>
	</aside>
{/snippet}

{#snippet hostBanner()}
	{#if showHost || localEnded}<div class="computer-stack">{@render block(true)}</div>{/if}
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
	<div class="cu-bar cu-error" role="alert">
		<p>{message}</p>
		<button class="cu-icon" aria-label="Dismiss error" onclick={dismiss}><X size={16} /></button>
	</div>
{/snippet}


<style>
	/* The dock clips at its top edge; the pad keeps the pill's outline inside. */
	.computer-stack { container-type: inline-size; display: grid; grid-template-columns: minmax(0, 1fr); justify-items: center; width: 100%; gap: 8px; padding-top: 1px; box-sizing: border-box; }

	/* The Git pill's surface. Its shadow fits the dock, which clips a wider one. */
	.cu-bar {
		--live-dot-off: color-mix(in oklab, var(--primary) 18%, var(--popover));
		--live-dot-lit: var(--primary);
		--live-dot-hot: color-mix(in oklab, var(--primary) 45%, var(--foreground));
		box-sizing: border-box;
		width: min(600px, 100%);
		border-radius: var(--float-radius);
		background: var(--popover);
		color: var(--foreground);
		box-shadow: var(--float-edge), var(--shadow-m);
		font-size: 13px;
		line-height: 18px;
	}
	/* Every size gives the words a fixed room, so Stop never moves under a
	   pointer when the state changes. */
	.control {
		--room: 39px;
		display: grid;
		grid-template-columns: 36px minmax(0, 1fr) auto;
		align-items: center;
		gap: 0 10px;
		padding: 10px 10px 10px 12px;
	}
	.stopped, .lost {
		--live-dot-off: color-mix(in oklab, var(--foreground) 12%, var(--popover));
	}
	/* Folded, it is one low row that also holds the words of its ending. Its
	   width is fixed: it is centred, so any change would move Stop sideways. */
	.control.collapsed { --room: 39px; width: min(320px, 100%); }
	.control.collapsed.roomy { --room: 58px; }
	.collapsed .cu-mode { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

	.cu-mark { display: grid; place-items: center; width: 36px; height: 36px; border-radius: 50%; }
	button.cu-mark:hover { background: var(--hover-overlay); }

	.cu-copy { display: grid; align-content: center; gap: 1px; min-width: 0; min-height: var(--room); }
	.cu-title { min-width: 0; margin: 0; }
	.cu-mode { display: block; }
	.cu-mode { font-size: 14px; line-height: 20px; font-weight: 600; letter-spacing: -0.01em; overflow-wrap: anywhere; }
	.cu-mode.placed { display: flex; min-width: 0; white-space: nowrap; }
	.cu-verb { flex: none; }
	.cu-target { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.cu-line { display: flex; gap: 0 7px; min-width: 0; color: var(--muted-foreground); }
	.cu-line .cu-target { flex: 0 1 auto; max-width: 40%; }
	/* The hint gives way to the name. */
	.worker-heading { flex: none; min-width: 0; max-width: 45%; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; line-height: 18px; font-weight: 560; color: var(--foreground); }
	.collapsed .worker-heading { max-width: 100%; }
	.cu-hint { flex: 1 1 0; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	/* A missing safeguard gets a line of its own, whatever the width. */
	.control:not(.collapsed).roomy { --room: 58px; }
	.cu-warning { margin: 0; color: var(--muted-foreground); overflow-wrap: anywhere; }

	/* Folded, only a screen reader still gets the hint. */
	.collapsed .cu-hint { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }

	.cu-actions { display: flex; align-items: center; justify-content: flex-end; gap: 6px; min-width: 0; }
	button { display: inline-flex; align-items: center; justify-content: center; flex: none; border: 0; background: none; color: inherit; font: inherit; white-space: nowrap; cursor: pointer; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.cu-stop { gap: 7px; height: 36px; padding: 0 16px; border-radius: 18px; background: var(--action); color: var(--action-foreground); font-size: 14px; font-weight: 600; letter-spacing: -0.01em; }
	.cu-stop:hover { background: var(--action-hover); }
	.cu-stop:disabled, .cu-stop[aria-disabled='true'] { opacity: 0.6; cursor: wait; }
	.cu-open { gap: 7px; height: 36px; padding: 0 12px; border-radius: 18px; font-size: 14px; font-weight: 560; letter-spacing: -0.01em; }
	.cu-open :global(svg) { color: var(--muted-foreground); }
	.cu-icon { width: 36px; height: 36px; border-radius: 50%; color: var(--muted-foreground); }
	/* The PC sound button, in this row's shape. */
	.cu-actions :global(button[aria-pressed]) { width: 36px; height: 36px; border-radius: 50%; }
	:is(.cu-open, .cu-icon):hover { background: var(--hover-overlay); color: var(--foreground); }

	.cu-error { display: flex; align-items: center; gap: 10px; padding: 8px 8px 8px 18px; }
	.cu-error p { flex: 1; min-width: 0; margin: 0; overflow-wrap: anywhere; color: var(--destructive); }

	/* Less room: the state and the computer stay, the rest is for a screen reader. */
	@container (max-width: 560px) {
		.control:not(.collapsed) { --room: 59px; }
		.cu-open { width: 36px; padding: 0; }
		.cu-open span { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
		.control:not(.collapsed).roomy { --room: 78px; }
		.cu-line .cu-hint { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
		.worker-heading { max-width: 100%; }
		.cu-line .cu-target { max-width: 60%; }
	}
	@container (max-width: 320px) {
		/* Under the words, the buttons get a row with a slot each, so Stop keeps
		   its place and width when the PC sound button comes or goes. */
		.control { --slot: 36px; padding: 10px; }
		.control:not(.collapsed) { grid-template-columns: 36px minmax(0, 1fr); gap: 8px 10px; }
		.control:not(.collapsed) .cu-actions { grid-column: 1 / -1; }
		.control:not(.collapsed) .cu-open { order: -1; margin-right: auto; }
		.control:not(.collapsed) .cu-stop { width: calc(100% - 2 * var(--slot) - 12px); }
	}
	@container (max-width: 240px) {
		.control:not(.collapsed) { grid-template-columns: minmax(0, 1fr); }
		.control:not(.collapsed) .cu-mark { display: none; }
		/* Folded while it was wider. The buttons get their own row here too: this
		   can be the only PC sound switch, so it always stays in view. */
		.control.collapsed { grid-template-columns: 36px minmax(0, 1fr); gap: 4px 6px; }
		.collapsed .cu-actions { grid-column: 1 / -1; }
		.control.collapsed .cu-stop { width: calc(100% - var(--slot) - 4px); padding: 0; font-size: 13px; }
		.control:not(.collapsed) { --room: 99px; }
		.control:not(.collapsed).roomy { --room: 136px; }
		.control.collapsed.roomy { --room: 76px; }
		.cu-mode { font-size: 13px; }
		/* The app's name keeps one line of its own, so no name moves Stop. */
		.cu-mode.placed { display: grid; grid-template-columns: minmax(0, 1fr); }
		.cu-verb { white-space: normal; }
		.cu-line { flex-wrap: wrap; }
		.cu-line .cu-target { max-width: 100%; }
		.cu-actions { gap: 4px; }
		.control:not(.collapsed) .cu-stop { width: calc(100% - 2 * var(--slot) - 8px); gap: 5px; padding: 0; font-size: 13px; }
		.cu-stop :global(svg) { display: none; }
	}
	@media (pointer: coarse) {
		.cu-stop, .cu-open, .cu-icon, .cu-mark { height: 44px; }
		.cu-stop, .cu-open { border-radius: 22px; }
		.cu-icon, .cu-mark { width: 44px; }
		.cu-actions :global(button[aria-pressed]) { width: 44px; height: 44px; }
		.control { --slot: 44px; }
	}
</style>
