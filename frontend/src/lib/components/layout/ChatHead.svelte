<script lang="ts">
	/**
	 * The chat's large title and the quiet line under it, as the first thing in
	 * the transcript. The box has one height for every title, so a chat that
	 * gets its name (or a longer one) while it is read does not move, and it
	 * keeps that room, unseen, while there are turns above the first row.
	 */
	import { onDestroy, untrack } from 'svelte';
	import { CornerLeftUp } from 'lucide-svelte';
	import { openSessionLink, sessionHref } from '$lib/services/session-navigation';
	import SessionTitleMenu from './SessionTitleMenu.svelte';
	import { parentChat } from './parent-chat.svelte';
	import { placeWords, solidEdge, type ChatFrame, type ChatPlace } from './chat-frame.svelte';

	let { frame, sessionId, title, atStart, element = $bindable(null) }: {
		frame: ChatFrame;
		/** The chat whose rows are drawn: while another one opens, still the one before. */
		sessionId: string | null;
		title?: string | null;
		/** The first row on screen is the chat's first. */
		atStart: boolean;
		element?: HTMLElement | null;
	} = $props();

	let place = $state.raw<ChatPlace>(untrack(() => frame.place.sessionId === sessionId ? frame.place
		: { sessionId, title: title || 'Untitled', project: null, branch: null, worker: null }));
	$effect.pre(() => {
		const now = frame.place;
		if (now.sessionId === sessionId) place = now;
	});
	const parent = parentChat(() => sessionId);
	const words = $derived(placeWords(place));

	// Two facts, told only when they change; nothing runs per scrolled frame.
	let titleEl = $state<HTMLElement>();
	let onScreen = $state(true);
	let atTop = $state(true);
	/** Observe `target` from `cut` px under the transcript's top edge down. */
	function watch(target: HTMLElement | null | undefined, cut: number, threshold: number[], tell: (entry: IntersectionObserverEntry) => void) {
		if (!target || typeof IntersectionObserver === 'undefined') return;
		const observer = new IntersectionObserver((entries) => entries.forEach(tell), { root: target.closest('.msg-scroll'), rootMargin: `-${cut}px 0px 0px 0px`, threshold });
		observer.observe(target);
		return () => observer.disconnect();
	}
	// The title is gone once only the air under its last line is below the solid
	// part of the fade, wherever that ends.
	const cut = $derived(solidEdge(frame) + 6);
	$effect(() => watch(titleEl, cut, [0], (entry) => { onScreen = entry.isIntersecting; }));
	$effect(() => watch(element, EDGE_CUT, [0, 0.5, 0.6, 0.64, 0.66, 0.68], (entry) => {
		atTop = entry.boundingClientRect.top >= (entry.rootBounds?.top ?? 0) - EDGE_CUT - 4;
	}));
	const EDGE_CUT = 40;
	$effect(() => {
		frame.titleInView = atStart && onScreen;
		frame.scrolled = !atStart || !atTop;
	});
	onDestroy(() => { frame.titleInView = false; frame.scrolled = true; });
</script>

<header class="chat-head" bind:this={element} class:unseen={!atStart} inert={!atStart} aria-hidden={!atStart}
	class:tight={frame.tight} style:padding-right={frame.cornerRoom && !frame.tight ? `${frame.cornerRoom}px` : undefined}>
	<div class="chat-head-title" bind:this={titleEl}>
		<SessionTitleMenu title={place.title} {sessionId} variant="head" />
	</div>
	<p class="chat-head-line">
		{#if parent.id}
			{#if parent.chat}
				<a href={sessionHref(parent.id)} onclick={(event) => openSessionLink(event, parent.id!)} data-sveltekit-reload title={parent.chat.title || 'Parent chat'}
					aria-label={`Open parent chat: ${parent.chat.title || 'Untitled chat'}`}><CornerLeftUp size={14} strokeWidth={2} aria-hidden="true" />{parent.chat.title || 'Parent chat'}</a>
			{:else}<span title="Parent chat unavailable">Parent chat</span>{/if}
		{/if}
		{#if words}<span class="words" title={words}>{words}</span>{/if}
	</p>
</header>

<style>
	/* Fixed: two lines of title and the line under them. A one-line title sits
	   at the bottom of its room, next to its line. */
	.chat-head { flex: none; box-sizing: border-box; height: 128px; padding-top: 20px; display: flex; flex-direction: column; justify-content: flex-end; min-width: 0; overflow-anchor: none; }
	/* The desktop app's drag strip lies over the top of it. */
	:global(html.desktop) .chat-head { height: calc(104px + max(24px, var(--titlebar-height))); }
	.chat-head.tight { height: calc(142px + max(0px, var(--titlebar-height, 0px) - 10px)); }
	.tight :global(.title-menu.head) { --head-size: 24px; --head-line: 30px; }
	.chat-head.unseen { visibility: hidden; }
	.chat-head-title { min-width: 0; }
	.chat-head-line { display: flex; gap: 14px; flex: none; height: 22px; margin: 4px 0 0; font-size: 14.5px; line-height: 22px; color: var(--muted-foreground); white-space: nowrap; }
	.chat-head-line > * { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	.words { flex: 0 1 auto; }
	a { flex: 0 1 auto; color: var(--foreground); text-decoration: none; border-radius: 6px; }
	a :global(svg) { display: inline; margin-right: 5px; vertical-align: -2px; color: var(--muted-foreground); }
	a:hover { text-decoration: underline; text-underline-offset: 3px; }
	a:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
</style>
