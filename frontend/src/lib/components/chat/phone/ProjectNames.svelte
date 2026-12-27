<script lang="ts">
	/**
	 * ProjectNames: the projects of a new chat, along the top of its page. Tap a
	 * name, or swipe sideways anywhere on the page. The phone app has them in its
	 * top bar beside Back (AppTopBar), a web window on the page.
	 */
	import { tick } from 'svelte';
	import { reducedMotion } from '$lib/motion/spring';
	import { activeSession } from '$lib/stores/active-session';
	import { clusterProjects, projectCatalogReady, projects, sessions } from '$lib/stores/app-data.svelte';
	import { pickProject, projectNames, projectPicker } from './new-chat-projects.svelte';

	const list = $derived(projectNames({
		projects: $projects, clusterProjects: $clusterProjects, sessions: $sessions, project: $activeSession.project, projectV2Id: $activeSession.projectV2Id
	}));
	let row = $state<HTMLElement | null>(null);
	let placed = false;
	// The picked name comes to the row's start, so what follows it shows too.
	$effect(() => {
		void list.picked;
		void list.names.length;
		void tick().then(() => {
			const name = row?.querySelector<HTMLElement>('[aria-pressed="true"]');
			if (!row || !name) return;
			row.scrollTo?.({ left: Math.max(0, name.offsetLeft - 8), behavior: placed && !reducedMotion() ? 'smooth' : 'instant' });
			placed = true;
		});
	});
	/** The keyboard stays up over a pick. */
	const keepFocus = (event: MouseEvent) => event.preventDefault();
</script>

{#if $projectCatalogReady}
	<div class="project-names" role="group" aria-label="Project" data-no-drawer-swipe bind:this={row}>
		{#each list.names as name (name.id)}
			<button type="button" data-name={name.name} aria-pressed={name.id === list.picked} onmousedown={keepFocus} onclick={() => { if (name.id !== list.picked) pickProject(name); }}>{name.name}</button>
		{/each}
		{#if projectPicker.open}<button type="button" class="more" data-name="More" data-project-control aria-haspopup="dialog" aria-label="More projects" onclick={(event) => { event.stopPropagation(); projectPicker.open?.(); }}>More</button>{/if}
	</div>
{/if}

<style>
	.project-names {
		position: relative;
		display: flex;
		flex: 1;
		align-items: center;
		min-width: 0;
		height: 100%;
		padding-right: 28px;
		overflow-x: auto;
		overscroll-behavior-x: contain;
		scrollbar-width: none;
		mask-image: linear-gradient(to right, black calc(100% - 36px), transparent);
	}
	.project-names::-webkit-scrollbar { display: none; }
	button {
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
	button[aria-pressed='true'] { color: var(--foreground); font-weight: 620; }
	/* Holds the bold width, so a pick never shifts the names beside it. */
	button::after { content: attr(data-name); height: 0; overflow: hidden; visibility: hidden; font-weight: 620; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -4px; border-radius: 12px; }
</style>
