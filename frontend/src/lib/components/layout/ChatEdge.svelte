<script lang="ts">
	/**
	 * What lies on the transcript's top edge once it has scrolled: a soft fade,
	 * and the chat's title, small, with the same menu as the large one. It also
	 * carries the way to bring the side panel back while that is hidden, and in
	 * the desktop app the strip the window is dragged by.
	 */
	import { CornerLeftUp, PanelLeft } from 'lucide-svelte';
	import { openSessionLink, sessionHref } from '$lib/services/session-navigation';
	import SessionTitleMenu from './SessionTitleMenu.svelte';
	import { parentChat } from './parent-chat.svelte';
	import type { ChatFrame } from './chat-frame.svelte';

	let { frame, titled, onShowSidebar }: {
		frame: ChatFrame;
		/** The chat has a title to show (not the empty new chat). */
		titled: boolean;
		/** Set while the side panel is hidden and has no control of its own. */
		onShowSidebar?: () => void;
	} = $props();

	const place = $derived(frame.place);
	const small = $derived(titled && !frame.titleInView);
	const parent = parentChat(() => place.sessionId);
</script>

<div class="chat-edge" style:--chat-top-room={`${frame.topRoom}px`}>
	<div class="edge-fade" class:on={titled && frame.scrolled} aria-hidden="true"></div>
	<!-- Before the controls: of two window regions the later one wins (app.css). -->
	<div class="edge-drag" aria-hidden="true"></div>
	{#if onShowSidebar}
		<button type="button" class="edge-button" onclick={onShowSidebar} aria-label="Show sidebar" title="Show sidebar"><PanelLeft size={17} strokeWidth={1.85} aria-hidden="true" /></button>
	{/if}
	<div class="edge-title" class:on={small} class:beside={!!onShowSidebar} inert={!small} style:padding-right={frame.cornerRoom ? `${frame.cornerRoom + 24}px` : undefined}>
		{#if parent.id && parent.chat}
			<a class="edge-parent" href={sessionHref(parent.id)} onclick={(event) => openSessionLink(event, parent.id!)} data-sveltekit-reload title={parent.chat.title || 'Parent chat'}
				aria-label={`Open parent chat: ${parent.chat.title || 'Untitled chat'}`}><CornerLeftUp size={14} strokeWidth={2} aria-hidden="true" /><span>{parent.chat.title || 'Parent chat'}</span></a>
		{/if}
		<SessionTitleMenu title={place.title} sessionId={place.sessionId} variant="edge" />
	</div>
</div>

<style>
	.chat-edge { position: absolute; inset: 0 0 auto; z-index: 5; height: 0; pointer-events: none; }
	.chat-edge:has(:global([aria-expanded='true'])) { z-index: 60; }
	/* Solid as far as anything lies on it, then gone within a line of text. The
	   scrollbar stays clear of it. */
	.edge-fade { position: absolute; inset: 0 10px auto 0; height: calc(var(--chat-top-room) + 20px); background: linear-gradient(to bottom, var(--background) calc(100% - 36px), transparent); opacity: 0; transition: opacity 160ms ease; }
	.edge-fade.on { opacity: 1; }
	.edge-drag { display: none; }
	.edge-title { box-sizing: border-box; position: absolute; top: 8px; left: 0; right: 0; height: 40px; display: flex; align-items: center; gap: 12px; padding: 0 24px 0 max(24px, calc((100% - var(--column-width) - 48px) / 2 + 24px)); opacity: 0; transform: translateY(6px); transition: opacity 140ms ease, transform var(--dur-move, 260ms) var(--spring-move, ease); }
	.edge-title.beside { padding-left: max(64px, calc((100% - var(--column-width) - 48px) / 2 + 24px)); }
	.edge-title.on { opacity: 1; transform: none; }
	.edge-title.on > :global(*) { pointer-events: auto; }
	.edge-parent { flex: 0 1 auto; display: inline-flex; align-items: center; gap: 5px; min-width: 0; max-width: 40%; font-size: 13.5px; color: var(--muted-foreground); text-decoration: none; border-radius: 6px; }
	.edge-parent span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.edge-parent :global(svg) { flex: none; }
	.edge-parent:hover { color: var(--foreground); }
	.edge-button { position: absolute; top: 12px; left: 14px; width: 32px; height: 32px; display: grid; place-items: center; border: 0; border-radius: var(--radius-control); background: transparent; color: var(--muted-foreground); cursor: pointer; pointer-events: auto; }
	.edge-button:hover { background: var(--accent); color: var(--foreground); }
	.edge-button:active { background: var(--row-selected); }
	.edge-parent:focus-visible, .edge-button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }

	/* The desktop app: the card's top strip moves the window; its controls do not. */
	:global(html.desktop) .edge-drag { display: block; position: absolute; inset: 0 0 auto; height: var(--titlebar-height); -webkit-app-region: drag; app-region: drag; }
	/* A floating chat list lies over it but comes before it in the document (app.css). */
	:global(html.desktop .app-body:has(> .sidebar-slot:is(.floating, .panel-overlay:not(.rail-only)))) .edge-drag { display: none; }
	:global(html.desktop) :is(.edge-button, .edge-title.on > :global(*)) { -webkit-app-region: no-drag; app-region: no-drag; }
	:global(html.desktop-darwin:not(.desktop-fullscreen) .app-body > .main-panel:first-child) .edge-button { left: calc(var(--titlebar-left) + 4px); }

	@media (prefers-reduced-motion: reduce) { .edge-fade, .edge-title { transition: none; } }
</style>
