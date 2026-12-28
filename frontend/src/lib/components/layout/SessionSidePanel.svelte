<script lang="ts">
	/**
	 * The one frame of everything that opens beside the chat: the view's name,
	 * full width and close, and an edge to drag. The view under it brings its own
	 * controls. The phone app has no frame: there the view's own bar takes the
	 * buttons (`panelActions`), as its screens do.
	 */
	import { onDestroy, onMount, type Snippet } from 'svelte';
	import { Maximize2, Minimize2, X } from 'lucide-svelte';
	import { sidePanelNames, type SidePanelView } from '$lib/stores/side-panel.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { whenEscapeUnclaimed } from '$lib/utils/escape-layers';
	import { UI_MOUNT } from '$lib/utils/ui-signature';
	import { closeOnPhoneBack } from '$lib/navigation/close-on-back.svelte';
	let { active, expanded, width, mobile = false, covered = false,
		onClose, onResize, onExpand, children }: {
		active: SidePanelView; expanded: boolean; width: number; mobile?: boolean;
		/** Another screen (the phone's home) lies over the chat and this panel. */
		covered?: boolean;
		onClose: () => void;
		onResize: (width: number) => void; onExpand: () => void; children: Snippet<[Snippet | undefined]>;
	} = $props();
	let element: HTMLElement;
	let resizing = $state(false);
	let cleanupResize = () => {};
	let cancelEscape = () => {};
	onDestroy(() => { cleanupResize(); cancelEscape(); });
	const framed = !platform.isMobile;
	// Opened with a button: the focus follows into the panel, and goes back when
	// it closes. One an agent opens leaves the reader where they are.
	onMount(() => {
		const opener = document.activeElement;
		if (framed && opener instanceof HTMLElement && opener.matches('button, a')) element.focus({ preventScroll: true });
		return () => {
			// The panel is out of the page by now: a focus that was in it is on the body.
			if (!framed || !(opener instanceof HTMLElement) || (document.activeElement ?? document.body) !== document.body) return;
			// A row in the transcript may be drawn anew meanwhile: then the message box has it.
			const back = opener.isConnected ? opener : document.querySelector<HTMLElement>('.chat-row [data-message-editor] .ProseMirror');
			back?.focus({ preventScroll: true });
		};
	});
	function resizeByKey(event: KeyboardEvent) {
		const by = event.key === 'ArrowLeft' ? 32 : event.key === 'ArrowRight' ? -32 : 0;
		if (!by) return;
		event.preventDefault();
		onResize(Math.min(element.parentElement?.clientWidth ?? width, element.getBoundingClientRect().width + by));
	}
	// The browser, files and terminal cover the chat on the phone. A panel an
	// agent opens in a chat under home takes no Back step until that chat shows.
	closeOnPhoneBack('sidePanel', () => !covered, () => onClose());
	function startResize(event: PointerEvent) {
		if (event.button !== 0) return;
		event.preventDefault();
		cleanupResize();
		const start = event.clientX;
		const initial = element.getBoundingClientRect().width;
		const maximum = element.parentElement?.clientWidth ?? initial;
		resizing = true;
		const move = (e: PointerEvent) => onResize(Math.min(maximum, initial + start - e.clientX));
		cleanupResize = () => {
			resizing = false;
			window.removeEventListener('pointermove', move);
			window.removeEventListener('pointerup', cleanupResize);
			window.removeEventListener('pointercancel', cleanupResize);
		};
		window.addEventListener('pointermove', move);
		window.addEventListener('pointerup', cleanupResize);
		window.addEventListener('pointercancel', cleanupResize);
	}
</script>

<svelte:window onkeydown={(e) => {
	if (e.key !== 'Escape') return;
	// Changes owns Escape so its confirmation dialog gets the first dismissal.
	if (active === 'changes') return;
	// Inside a terminal, Esc belongs to the shell (vim, less, readline).
	if (active === 'terminal' && e.target instanceof Element
		&& e.target.closest('.xterm, .tpanel input, .tpanel [role="alertdialog"]')) return;
	// The panel is the bottom layer: it closes only if no dialog, popover or
	// input claimed this Escape (on the phone screen Esc is Android's Back, and
	// the screen claims it the same way).
	cancelEscape();
	cancelEscape = whenEscapeUnclaimed(e, () => onClose());
}} />

<aside bind:this={element} class="side-panel" tabindex="-1" class:expanded class:mobile class:resizing data-ui-mount={UI_MOUNT.sidePanel}
	style:--panel-width={`${width}px`} aria-label="Session side panel">
	{#if !expanded && !mobile}
		<!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
		<div class="resize-handle" role="separator" aria-label="Resize side panel" tabindex="0" aria-valuenow={Math.round(width)}
			aria-orientation="vertical" onpointerdown={startResize} onkeydown={resizeByKey}></div>
	{/if}
	{#snippet panelActions()}
		<div class="panel-actions">
			{#if !mobile}<button onclick={onExpand} aria-label={expanded ? 'Restore side panel' : 'Expand side panel'} title={expanded ? 'Restore side panel' : 'Expand side panel'}>
				{#if expanded}<Minimize2 size={16} />{:else}<Maximize2 size={16} />{/if}
			</button>{/if}
			<button onclick={onClose} aria-label="Close side panel" title="Close side panel (Esc)"><X size={18} /></button>
		</div>
	{/snippet}
	{#if framed}<header class="panel-frame"><h2>{sidePanelNames[active]}</h2>{@render panelActions()}</header>{/if}
	<div class="panel-content">{@render children(framed ? undefined : panelActions)}</div>
</aside>

<style>
	.side-panel { position: relative; flex: 0 0 auto; width: var(--panel-width); max-width: min(70%, max(320px, calc(100% - 360px))); min-width: 0; min-height: 0; display: flex; flex-direction: column; background: var(--background); border-left: 1px solid var(--border); z-index: 20; outline: none; }
	.panel-frame { flex: none; box-sizing: border-box; height: 56px; display: flex; align-items: center; gap: 12px; padding: 0 16px 0 20px; }
	.panel-frame h2 { flex: 1; min-width: 0; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 18px; line-height: 24px; font-weight: 640; letter-spacing: -0.02em; }
	.panel-frame button { min-width: 34px; min-height: 34px; border-radius: 50%; }
	/* The desktop app: this is the window's top strip here, and the system draws its
	   buttons over the end of it. */
	:global(html.desktop) .panel-frame { height: max(56px, var(--titlebar-height)); -webkit-app-region: drag; app-region: drag; }
	:global(html:is(.desktop-win32, .desktop-linux):not(.desktop-fullscreen)) .panel-frame { padding-right: calc(var(--titlebar-right) + 12px); }
	.side-panel.expanded, .side-panel.mobile { position: absolute; inset: 0; width: 100%; max-width: 100%; border: 0; }
	.side-panel.mobile { padding-bottom: env(safe-area-inset-bottom, 0px); }
	.panel-actions { display: flex; align-items: center; gap: 4px; flex-shrink: 0; -webkit-app-region: no-drag; }
	button { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-width: 32px; min-height: 32px; padding: 6px; border: 0; border-radius: 6px; background: transparent; color: var(--muted-foreground); font-size: 12px; cursor: pointer; }
	button:hover { background: var(--muted); color: var(--foreground); }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	/* A view's own layers stay in it, under the edge it is dragged by. */
	.panel-content { flex: 1; min-height: 0; min-width: 0; overflow: hidden; isolation: isolate; }
	.resize-handle { position: absolute; inset: 0 auto 0 -4px; width: 8px; cursor: col-resize; z-index: 30; touch-action: none; }
	.resize-handle:focus-visible { outline: none; }
	.resize-handle:is(:hover, :focus-visible) { background: color-mix(in oklch, var(--ring) 30%, transparent); }
	.resizing { user-select: none; }
	/* At high zoom a non-shrinking toolbar can push Close offscreen. */
	@media (max-width: 340px) {
		.side-panel.mobile :global(header:has(> .panel-actions)) { flex-wrap: wrap; }
		.panel-actions { margin-inline-start: auto; }
	}
	.resizing .panel-content { pointer-events: none; }
	@media (max-width: 700px) { .side-panel { position: absolute; inset: 0 0 0 auto; max-width: 100%; } }
</style>
