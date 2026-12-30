<script lang="ts">
	/**
	 * ProjectNames: the projects of a new chat, along the top of its page. Tap a
	 * name, or swipe sideways anywhere on the page. The phone app has them in its
	 * top bar beside Back (AppTopBar), a web window on the page.
	 *
	 * With a mouse the wheel moves the row, and an arrow stands at each end that
	 * has more. "More" keeps its place after them, and all of it ends before the
	 * Git pill.
	 *
	 * "More" is always there: the picker, and its shortcut, work whatever became
	 * of the project catalog. The names wait until it has answered, or failed.
	 */
	import { getContext, onMount, tick } from 'svelte';
	import { ChevronLeft, ChevronRight } from 'lucide-svelte';
	import { CHAT_FRAME, PILL_REACH, type ChatFrame } from '$lib/components/layout/chat-frame.svelte';
	import { reducedMotion } from '$lib/motion/spring';
	import { activeSession } from '$lib/stores/active-session';
	import { appData, clusterProjects, projectCatalogReady, projects, sessions } from '$lib/stores/app-data.svelte';
	import { pickProject, projectNames, projectPicker } from './new-chat-projects.svelte';
	import { phoneLayout } from './phone-layout.svelte';

	/** What an arrow covers of the row's end. */
	const ARROW = 48;
	const frame = getContext<ChatFrame | undefined>(CHAT_FRAME);
	const phone = $derived(phoneLayout.active);

	/** Both halves of the catalog have answered. After a failure the names known so far are all there is. */
	let answered = $state(appData.projectCatalogLoaded);
	onMount(() => { void appData.whenProjectCatalogLoaded().then(() => { answered = true; }); });
	const known = $derived(answered || $projectCatalogReady);

	const list = $derived(projectNames({
		projects: $projects, clusterProjects: $clusterProjects, sessions: $sessions, project: $activeSession.project, projectV2Id: $activeSession.projectV2Id
	}));
	let row = $state<HTMLElement | null>(null);
	let placed = false;
	// On a phone the picked name comes to the row's start, so what follows it
	// shows too. Under a mouse the row stays put unless the name is out of sight.
	$effect(() => {
		void list.picked;
		void list.names.length;
		void known;
		void tick().then(() => {
			const name = row?.querySelector<HTMLElement>('[aria-pressed="true"]');
			if (!row || !name) return;
			const behavior = placed && !reducedMotion() ? 'smooth' : 'instant';
			placed = true;
			const start = Math.max(0, name.offsetLeft - (phone ? 8 : ARROW));
			const end = name.offsetLeft + name.offsetWidth + ARROW - row.clientWidth;
			if (phone || row.scrollLeft > start) row.scrollTo?.({ left: start, behavior });
			else if (row.scrollLeft < end) row.scrollTo?.({ left: end, behavior });
		});
	});

	let before = $state(false);
	let after = $state(false);
	function readEnds() {
		if (!row) return;
		before = row.scrollLeft > 2;
		after = row.scrollLeft + row.clientWidth < row.scrollWidth - 2;
	}
	$effect(() => {
		void list.names;
		void known;
		const host = row;
		if (phone || !host || typeof ResizeObserver === 'undefined') return;
		const observer = new ResizeObserver(readEnds);
		observer.observe(host);
		for (const name of host.children) observer.observe(name);
		// Not passive: a turn of the wheel is the row's while it has somewhere to go.
		const wheel = (event: WheelEvent) => {
			if (event.ctrlKey || Math.abs(event.deltaX) >= Math.abs(event.deltaY)) return;
			if (event.deltaY < 0 ? !before : !after) return;
			event.preventDefault();
			host.scrollLeft += event.deltaMode === 1 ? event.deltaY * 30 : event.deltaY;
		};
		host.addEventListener('wheel', wheel, { passive: false });
		return () => {
			observer.disconnect();
			host.removeEventListener('wheel', wheel);
		};
	});
	function step(way: 1 | -1) {
		row?.scrollBy({ left: way * Math.max(160, row.clientWidth - 2 * ARROW), behavior: reducedMotion() ? 'instant' : 'smooth' });
	}
	/** The keyboard stays up over a pick. */
	const keepFocus = (event: MouseEvent) => event.preventDefault();
</script>

{#snippet more()}
	{#if projectPicker.open}<button type="button" class="name more" data-name="More" data-project-control aria-haspopup="dialog" aria-label="More projects" onclick={(event) => { event.stopPropagation(); projectPicker.open?.(); }}>More</button>{/if}
{/snippet}

<div class="project-names" class:phone class:waiting={!known} role="group" aria-label="Project" data-no-drawer-swipe style:--pill-reach={frame?.cornerRoom ? `${PILL_REACH}px` : undefined}>
	<div class="view">
		<div class="row" class:before={!phone && before} class:after={!phone && after} bind:this={row} onscroll={phone ? undefined : readEnds}>
			{#if known}
				{#each list.names as name (name.id)}
					<button type="button" class="name" data-name={name.name} aria-pressed={name.id === list.picked} onmousedown={keepFocus} onclick={() => { if (name.id !== list.picked) pickProject(name); }}>{name.name}</button>
				{/each}
			{/if}
			{#if phone}{@render more()}{/if}
		</div>
		{#if !phone}
			<!-- For the mouse only: the keyboard reaches every name, which brings it into view. -->
			<button type="button" class="arrow left" class:on={before} tabindex="-1" aria-hidden="true" onmousedown={keepFocus} onclick={() => step(-1)}><ChevronLeft size={18} strokeWidth={2} /></button>
			<button type="button" class="arrow right" class:on={after} tabindex="-1" aria-hidden="true" onmousedown={keepFocus} onclick={() => step(1)}><ChevronRight size={18} strokeWidth={2} /></button>
		{/if}
	</div>
	{#if !phone}{@render more()}{/if}
</div>

<style>
	.project-names { position: relative; display: flex; flex: 1; align-items: center; min-width: 0; height: 100%; }
	.view { position: relative; flex: 0 1 auto; min-width: 0; height: 100%; }
	.phone .view { flex: 1; }
	.row {
		position: relative;
		display: flex;
		align-items: center;
		height: 100%;
		overflow-x: auto;
		overscroll-behavior-x: contain;
		scrollbar-width: none;
	}
	.row::-webkit-scrollbar { display: none; }
	.phone .row { padding-right: 28px; mask-image: linear-gradient(to right, black calc(100% - 36px), transparent); }
	/* The names fade out before the arrow over them. */
	.row:is(.before, .after) { --l: 0px; --r: 0px; mask-image: linear-gradient(to right, transparent calc(var(--l) * 0.6), black var(--l), black calc(100% - var(--r)), transparent calc(100% - var(--r) * 0.6)); }
	.row.before { --l: 56px; }
	.row.after { --r: 56px; }
	.arrow {
		position: absolute;
		top: calc(50% - 16px);
		display: grid;
		place-items: center;
		width: 32px;
		height: 32px;
		padding: 0;
		border: 0;
		border-radius: min(calc(var(--radius, 10px) * 4), 16px);
		background: transparent;
		color: var(--muted-foreground);
		cursor: pointer;
		opacity: 0;
		pointer-events: none;
		transition: opacity 0.16s, color 0.2s, background 0.2s;
	}
	.arrow.left { left: 1px; }
	.arrow.right { right: 0; }
	.arrow.on { opacity: 1; pointer-events: auto; }
	.arrow:hover { color: var(--foreground); background: color-mix(in oklab, var(--foreground) 8%, transparent); }
	.name {
		display: inline-flex;
		flex-direction: column;
		flex: none;
		justify-content: center;
		min-width: 44px;
		max-width: 62vw;
		height: 44px;
		padding: 0 9px;
		border: 0;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 1rem;
		white-space: nowrap;
		cursor: pointer;
		transition: color 0.2s;
		-webkit-tap-highlight-color: transparent;
	}
	.name[aria-pressed='true'] { color: var(--foreground); font-weight: 620; }
	/* Holds the bold width, so a pick never shifts the names beside it. */
	.name::after { content: attr(data-name); height: 0; overflow: hidden; visibility: hidden; font-weight: 620; }
	/* The names push it along as they come in, so it shows alone only when they
	   take long. Unseen, it still holds the shortcut's picker. */
	.waiting .more { visibility: hidden; animation: more-alone 0s 1.5s forwards; }
	@keyframes more-alone { to { visibility: visible; } }
	.name:focus-visible { outline: 2px solid var(--ring); outline-offset: -4px; border-radius: 12px; }
	/* Never part of the strip that moves the desktop window (MainPanel). The whole
	   row, not each name: names scroll, and the wheel is the row's too. */
	.view, .more { -webkit-app-region: no-drag; app-region: no-drag; }
</style>
