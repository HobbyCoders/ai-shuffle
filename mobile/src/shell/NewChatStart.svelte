<script lang="ts">
	/**
	 * NewChatStart — what the phone's new-chat screen offers above its question:
	 * recent projects to start in, and chats to go back to.
	 *
	 * It lives in the hero's spare height and takes none of its own, so it can
	 * come and go without moving the question or the composer. On a short screen
	 * whole rows drop out, chats first. It steps aside while the keyboard is up
	 * or a message is being written, and shows nothing until a list has arrived.
	 */
	import { onMount } from 'svelte';
	import { FolderClosed } from 'lucide-svelte';
	import type { NewChatStartProps } from '$lib/components/chat/composer-shell';
	import { chatPlace, chatTitle, recentChats, splitWaiting } from '$lib/components/layout/recent-chats';
	import { buildWorkspacePickerItems, projectRecency, rankPickerItems, type WorkspacePickerItem } from '$lib/components/layout/workspace-catalog';
	import { openSessionFromList } from '$lib/services/session-navigation';
	import { activeSession } from '$lib/stores/active-session';
	import { clusterProjects, projectCatalogReady, projects, sessions } from '$lib/stores/app-data.svelte';
	import { needsYou } from '$lib/stores/needs-you.svelte';
	import { hasComposerDraft } from '$lib/stores/session/composer-suggestion';

	let { onProjectPicked }: NewChatStartProps = $props();

	const MAX_PROJECTS = 4;
	const MAX_CHATS = 3;
	/** A chat row, its heading, and the gap between the two blocks (see mobile.css). */
	const ROW = 56;
	const LABEL = 28;
	const BORDERS = 2;
	const GAP = 16;

	// ── The keyboard: the visible height is well short of the tallest it has been ──
	let keyboardUp = $state(false);
	let now = $state(Date.now());
	onMount(() => {
		const viewport = window.visualViewport;
		let width = 0;
		let tallest = 0;
		const measure = () => {
			const height = viewport?.height ?? window.innerHeight;
			if (window.innerWidth !== width) {
				width = window.innerWidth;
				tallest = 0;
			}
			tallest = Math.max(tallest, height);
			keyboardUp = tallest - height > 120;
		};
		measure();
		viewport?.addEventListener('resize', measure);
		window.addEventListener('resize', measure);
		const clock = setInterval(() => (now = Date.now()), 60_000);
		return () => {
			viewport?.removeEventListener('resize', measure);
			window.removeEventListener('resize', measure);
			clearInterval(clock);
		};
	});
	const shown = $derived(!keyboardUp && !hasComposerDraft($activeSession.draft));

	// ── Projects: the composer's own picker list and its own pick. One that is
	// only on another worker stays in that picker, where the worker is named. ──
	const recentProjects = $derived.by(() => {
		if (!$projectCatalogReady || $activeSession.project || $activeSession.projectV2Id) return [];
		const items = buildWorkspacePickerItems($projects, $clusterProjects);
		return rankPickerItems(items, '', projectRecency(items, $sessions)).filter((item) => !item.remoteOnly).slice(0, MAX_PROJECTS);
	});
	function startIn(item: WorkspacePickerItem) {
		activeSession.setProject(item.project, item.projectV2Id, { user: true });
		onProjectPicked();
	}

	const chats = $derived.by(() => {
		const { waiting, rest } = splitWaiting($recentChats, needsYou.ids);
		return [...waiting, ...rest.filter((s) => s.is_active)].slice(0, MAX_CHATS);
	});

	// ── What fits ──
	let room = $state(0);
	let projectsHeight = $state(0);
	const projectsFit = $derived(recentProjects.length > 0 && projectsHeight > 0 && projectsHeight <= room);
	const chatRoom = $derived(room - LABEL - BORDERS - (projectsFit ? projectsHeight + GAP : 0));
	const fittingChats = $derived(chats.slice(0, Math.max(0, Math.floor(chatRoom / ROW))));
</script>

<div class="new-chat-start" bind:clientHeight={room}>
	{#if shown}
		{#if recentProjects.length > 0}
			<section class="start-projects" class:no-room={!projectsFit} aria-label="Start in" bind:offsetHeight={projectsHeight}>
				<h2>Start in</h2>
				<div class="start-chips">
					{#each recentProjects as item (item.id)}
						<button type="button" class="start-chip" onclick={() => startIn(item)}>
							<FolderClosed size={16} strokeWidth={1.75} aria-hidden="true" /><span>{item.name}</span>
						</button>
					{/each}
				</div>
			</section>
		{/if}
		{#if fittingChats.length > 0}
			<section class="start-chats" aria-label="Continue">
				<h2>Continue</h2>
				<div class="start-list">
					{#each fittingChats as chat (chat.id)}
						<button type="button" class="start-chat" onclick={() => openSessionFromList(chat.id)}>
							<span class="start-title">{chatTitle(chat)}</span>
							<small class="chat-place">{#if needsYou.ids.includes(chat.id)}<span class="chat-waits" class:failed={needsYou.failed.includes(chat.id)}>{needsYou.failed.includes(chat.id) ? 'Failed' : 'Needs you'}</span>{' · '}{/if}{chatPlace(chat, $projects, now)}</small>
						</button>
					{/each}
				</div>
			</section>
		{/if}
	{/if}
</div>
